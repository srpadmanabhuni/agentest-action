#!/usr/bin/env python3
"""Post or update the agentest pull-request summary comment.

The runner calls this after `agentest std run`. Failures here never change the
agentest exit code: missing permissions and API errors are logged as warnings.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MARKER = "<!-- agentest-pr-comment -->"
USER_AGENT = "agentest-action"
MAX_FAILED_ROWS = 40
MAX_DETAIL_LEN = 240
PR_EVENTS = {"pull_request", "pull_request_target"}


def warn(message: str) -> None:
    print(f"::warning::agentest action: {message}", flush=True)


def info(message: str) -> None:
    print(f"agentest action: {message}", flush=True)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def comment_enabled() -> bool:
    return env("AGENTEST_COMMENT_ON_PR", "false").strip().lower() == "true"


def md_cell(text: str) -> str:
    cleaned = " ".join(str(text).replace("\r", " ").replace("\n", " ").split())
    cleaned = cleaned.replace("|", "\\|")
    if len(cleaned) > MAX_DETAIL_LEN:
        cleaned = cleaned[: MAX_DETAIL_LEN - 1] + "…"
    return cleaned


def load_json(path: str) -> Any | None:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None


def failed_from_verdicts_doc(data: Any) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if not isinstance(data, dict):
        return rows
    results = data.get("results")
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, dict) or item.get("status") != "fail":
                continue
            check_id = str(item.get("id") or "").strip()
            if not check_id:
                continue
            title = str(item.get("title") or "").strip()
            detail = str(item.get("detail") or "").strip()
            summary = title if title and title != "None" else detail
            if title and title != "None" and detail:
                summary = f"{title}: {detail}"
            agent = str(item.get("agent") or "").strip()
            rows.append({"id": check_id, "agent": agent, "summary": summary})
        return rows
    # Internal --json map: {agent: {id: {status, detail}}}
    for agent, checks in data.items():
        if not isinstance(checks, dict):
            continue
        for check_id, payload in checks.items():
            if not isinstance(payload, dict) or payload.get("status") != "fail":
                continue
            rows.append(
                {
                    "id": str(check_id),
                    "agent": str(agent),
                    "summary": str(payload.get("detail") or "").strip(),
                }
            )
    return rows


MD_FAIL_ROW = re.compile(
    r"^\|\s*\[?(?P<id>[A-Za-z0-9._-]+)\]?(?:\([^)]*\))?\s*\|\s*fail\s*\|\s*(?P<detail>.*?)\s*\|?\s*$"
)
LOG_FAIL_IDS = re.compile(
    r"^(?P<agent>.+): \d+ pass, \d+ fail \((?P<ids>[^)]+)\)\s*$"
)


def failed_from_markdown(path: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if not path or not os.path.isfile(path):
        return rows
    agent = ""
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                heading = re.match(r"^##\s+(.+?)\s*$", line)
                if heading:
                    agent = heading.group(1).strip()
                    continue
                match = MD_FAIL_ROW.match(line.rstrip("\n"))
                if match:
                    rows.append(
                        {
                            "id": match.group("id"),
                            "agent": agent,
                            "summary": match.group("detail").strip(),
                        }
                    )
    except OSError:
        return []
    return rows


def failed_from_log(path: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if not path or not os.path.isfile(path):
        return rows
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                match = LOG_FAIL_IDS.match(line.strip())
                if not match:
                    continue
                agent = match.group("agent").strip()
                for check_id in match.group("ids").split(","):
                    check_id = check_id.strip()
                    if check_id:
                        rows.append({"id": check_id, "agent": agent, "summary": ""})
    except OSError:
        return []
    return rows


def collect_failed_checks(
    verdicts_path: str, report_path: str, report_format: str, log_path: str
) -> list[dict[str, str]]:
    if report_format == "json":
        rows = failed_from_verdicts_doc(load_json(report_path))
        if rows:
            return rows
    rows = failed_from_verdicts_doc(load_json(verdicts_path))
    if rows:
        return rows
    if report_format == "md":
        rows = failed_from_markdown(report_path)
        if rows:
            return rows
    return failed_from_log(log_path)


def sort_failed_checks(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(rows, key=lambda row: (row.get("agent") or "", row.get("id") or ""))


def reproduce_command() -> str:
    parts = ["agentest", "std", "run"]
    otlp = env("AGENTEST_OTLP").strip()
    if otlp:
        files = otlp.split()
        parts.append("--otlp")
        parts.extend(files)
        card = env("AGENTEST_CARD").strip()
        tools = env("AGENTEST_TOOLS").strip()
        if card:
            parts.extend(["--card", card])
        if tools:
            parts.extend(["--tools", tools])
    else:
        parts.extend(["--agents", env("AGENTEST_AGENTS", "agents").strip() or "agents"])
        agent = env("AGENTEST_AGENT").strip()
        if agent:
            parts.extend(["--agent", agent])
    ids = env("AGENTEST_IDS").strip()
    mode = env("AGENTEST_MODE").strip()
    config = env("AGENTEST_CONFIG").strip()
    if ids:
        parts.extend(["--ids", ids])
    if mode:
        parts.extend(["--mode", mode])
    if config:
        parts.extend(["--config", config])
    if env("AGENTEST_FAIL_ON_FAIL", "true").strip() == "true":
        parts.append("--strict")
    parts.extend(["--format", "md"])
    return " ".join(parts)


def run_url() -> str:
    server = env("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo = env("GITHUB_REPOSITORY")
    run_id = env("GITHUB_RUN_ID")
    if repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def build_comment(
    passed: str,
    failed: str,
    not_applicable: str,
    exit_code: str,
    failed_checks: list[dict[str, str]],
) -> str:
    lines = [
        MARKER,
        "### AiEnsured agentest",
        "",
        "| Verdict | Count |",
        "| --- | ---: |",
        f"| pass | {passed} |",
        f"| fail | {failed} |",
        f"| n/a | {not_applicable} |",
        "",
    ]
    try:
        failed_n = int(failed)
    except ValueError:
        failed_n = len(failed_checks)
    if failed_n > 0 or failed_checks:
        lines.append("#### Failed checks")
        lines.append("")
        if failed_checks:
            lines.append("| ID | Summary |")
            lines.append("| --- | --- |")
            shown = failed_checks[:MAX_FAILED_ROWS]
            for row in shown:
                check_id = md_cell(row.get("id") or "")
                summary = md_cell(row.get("summary") or "")
                agent = (row.get("agent") or "").strip()
                if agent and agent not in {"otlp_agent"}:
                    label = f"`{check_id}` ({md_cell(agent)})"
                else:
                    label = f"`{check_id}`"
                lines.append(f"| {label} | {summary} |")
            remaining = len(failed_checks) - len(shown)
            if remaining > 0:
                lines.append("")
                lines.append(
                    f"{remaining} more failed check(s) are in the job summary and the step log."
                )
        else:
            lines.append(
                "Failed check IDs were not parsed from this run. See the job summary and the step log."
            )
        lines.append("")
    else:
        lines.append("No fail verdicts in this run.")
        lines.append("")

    if exit_code not in {"0", "1"}:
        lines.append(f"agentest exited with code {exit_code}. See the step log.")
        lines.append("")

    lines.extend(
        [
            "Reproduce locally:",
            "",
            "```bash",
            "pip install agentest-ai",
            "```",
            "",
            "```bash",
            reproduce_command(),
            "```",
            "",
        ]
    )
    url = run_url()
    if url:
        lines.append(f"Full report: [workflow run]({url})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def api_root() -> str:
    return env("GITHUB_API_URL", "https://api.github.com").rstrip("/")


def github_token() -> str:
    return env("GITHUB_TOKEN") or env("GH_TOKEN")


def request_json(
    method: str, url: str, token: str, payload: dict[str, Any] | None = None
) -> tuple[int, Any, dict[str, str]]:
    data = None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            body = response.read().decode("utf-8")
            parsed: Any = json.loads(body) if body else None
            return response.status, parsed, dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        parsed = None
        if body:
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = {"message": body}
        return exc.code, parsed, dict(exc.headers.items()) if exc.headers else {}


def next_link(headers: dict[str, str]) -> str:
    link = headers.get("Link") or headers.get("link") or ""
    for part in link.split(","):
        section = part.strip()
        if 'rel="next"' in section:
            start = section.find("<")
            end = section.find(">")
            if start != -1 and end != -1:
                return section[start + 1 : end]
    return ""


def permission_warning(status: int, payload: Any) -> str:
    detail = ""
    if isinstance(payload, dict) and payload.get("message"):
        detail = f" GitHub said: {payload['message']}."
    return (
        "could not post the pull request comment because the workflow token "
        f"does not have permission to write pull request comments (HTTP {status})."
        f"{detail} Grant `permissions: pull-requests: write` to comment. "
        "The agentest verdict is unchanged."
    )


def list_issue_comments(repo: str, number: int, token: str) -> tuple[int, list[dict[str, Any]], Any]:
    url = f"{api_root()}/repos/{repo}/issues/{number}/comments?per_page=100"
    comments: list[dict[str, Any]] = []
    last_payload: Any = None
    while url:
        status, payload, headers = request_json("GET", url, token)
        last_payload = payload
        if status != 200 or not isinstance(payload, list):
            return status, comments, payload
        comments.extend(item for item in payload if isinstance(item, dict))
        url = next_link(headers)
    return 200, comments, last_payload


def find_marker_comment(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    for comment in comments:
        body = comment.get("body") or ""
        if MARKER in body:
            return comment
    return None


def pull_request_number() -> int | None:
    event_path = env("GITHUB_EVENT_PATH")
    data = load_json(event_path) if event_path else None
    if isinstance(data, dict):
        pull = data.get("pull_request")
        if isinstance(pull, dict) and pull.get("number"):
            return int(pull["number"])
        if data.get("number") and env("GITHUB_EVENT_NAME") in PR_EVENTS:
            return int(data["number"])
    ref = env("GITHUB_REF")
    match = re.match(r"^refs/pull/(\d+)/", ref)
    if match:
        return int(match.group(1))
    return None


def upsert_comment(body: str) -> int:
    token = github_token()
    repo = env("GITHUB_REPOSITORY")
    if not token:
        warn(
            "comment-on-pr is enabled but GITHUB_TOKEN is empty, so no pull request "
            "comment was posted. The agentest verdict is unchanged."
        )
        return 0
    if not repo or "/" not in repo:
        warn(
            "comment-on-pr is enabled but GITHUB_REPOSITORY is missing, so no pull "
            "request comment was posted. The agentest verdict is unchanged."
        )
        return 0
    number = pull_request_number()
    if number is None:
        warn(
            "comment-on-pr is enabled but the pull request number could not be read "
            "from the event payload. The agentest verdict is unchanged."
        )
        return 0

    status, comments, payload = list_issue_comments(repo, number, token)
    if status in {401, 403, 404}:
        warn(permission_warning(status, payload))
        return 0
    if status != 200:
        warn(
            f"could not list pull request comments (HTTP {status}). "
            "The agentest verdict is unchanged."
        )
        return 0

    existing = find_marker_comment(comments)
    if existing and existing.get("id") is not None:
        comment_id = existing["id"]
        url = f"{api_root()}/repos/{repo}/issues/comments/{comment_id}"
        status, payload, _headers = request_json("PATCH", url, token, {"body": body})
        if status in {401, 403, 404}:
            warn(permission_warning(status, payload))
            return 0
        if status not in {200, 201}:
            warn(
                f"could not update the pull request comment (HTTP {status}). "
                "The agentest verdict is unchanged."
            )
            return 0
        info(f"updated the agentest summary comment on pull request #{number}.")
        return 0

    url = f"{api_root()}/repos/{repo}/issues/{number}/comments"
    status, payload, _headers = request_json("POST", url, token, {"body": body})
    if status in {401, 403, 404}:
        warn(permission_warning(status, payload))
        return 0
    if status not in {200, 201}:
        warn(
            f"could not create the pull request comment (HTTP {status}). "
            "The agentest verdict is unchanged."
        )
        return 0
    info(f"posted the agentest summary comment on pull request #{number}.")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--passed", default="0")
    parser.add_argument("--failed", default="0")
    parser.add_argument("--not-applicable", default="0")
    parser.add_argument("--exit-code", default="0")
    parser.add_argument("--verdicts", default="")
    parser.add_argument("--log", default="")
    parser.add_argument("--report", default="")
    parser.add_argument("--format", default="md")
    parser.add_argument(
        "--print-only",
        action="store_true",
        help="Print the comment body and do not call the GitHub API.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not comment_enabled() and not args.print_only:
        return 0
    event = env("GITHUB_EVENT_NAME")
    if not args.print_only and event not in PR_EVENTS:
        info(
            "comment-on-pr is enabled, but this run is not a pull request event, "
            "so no comment was posted."
        )
        return 0

    failed_checks = sort_failed_checks(
        collect_failed_checks(args.verdicts, args.report, args.format, args.log)
    )
    body = build_comment(
        args.passed, args.failed, args.not_applicable, args.exit_code, failed_checks
    )
    if args.print_only:
        sys.stdout.write(body)
        return 0
    try:
        return upsert_comment(body)
    except Exception as exc:  # noqa: BLE001 - never hide the agentest verdict
        warn(
            f"could not post the pull request comment ({exc}). "
            "The agentest verdict is unchanged."
        )
        return 0


if __name__ == "__main__":
    sys.exit(main())
