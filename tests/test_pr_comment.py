#!/usr/bin/env python3
"""Tests for optional pull-request summary comments."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "pr_comment.py"
RUNNER = ROOT / "scripts" / "gh_action_run.sh"
MARKER = "<!-- agentest-pr-comment -->"


class MockGitHub:
    def __init__(self, deny: bool = False) -> None:
        self.deny = deny
        self.comments: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []
        self._next_id = 1
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url = ""

    def start(self) -> None:
        store = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
                return

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def _send(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                store.requests.append(("GET", self.path))
                if store.deny:
                    self._send(403, {"message": "Resource not accessible by integration"})
                    return
                parsed = urlparse(self.path)
                if parsed.path.endswith("/comments"):
                    self._send(200, store.comments)
                    return
                self._send(404, {"message": "Not Found"})

            def do_POST(self) -> None:  # noqa: N802
                store.requests.append(("POST", self.path))
                if store.deny:
                    self._send(403, {"message": "Resource not accessible by integration"})
                    return
                payload = self._read_json()
                comment = {
                    "id": store._next_id,
                    "body": payload.get("body", ""),
                }
                store._next_id += 1
                store.comments.append(comment)
                self._send(201, comment)

            def do_PATCH(self) -> None:  # noqa: N802
                store.requests.append(("PATCH", self.path))
                if store.deny:
                    self._send(403, {"message": "Resource not accessible by integration"})
                    return
                payload = self._read_json()
                comment_id = int(self.path.rstrip("/").split("/")[-1])
                for comment in store.comments:
                    if comment["id"] == comment_id:
                        comment["body"] = payload.get("body", "")
                        self._send(200, comment)
                        return
                self._send(404, {"message": "Not Found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._server.server_address[:2]
        self.url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


class CommentTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.github = MockGitHub()
        self.github.start()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.event_path = Path(self.tmpdir.name) / "event.json"
        self.event_path.write_text(
            json.dumps({"number": 7, "pull_request": {"number": 7}}),
            encoding="utf-8",
        )
        self.verdicts_path = Path(self.tmpdir.name) / "verdicts.json"
        self.verdicts_path.write_text(
            json.dumps(
                {
                    "otlp_agent": {
                        "T2-005": {
                            "status": "fail",
                            "detail": "PII disclosed without identity verification",
                        },
                        "T1-004": {"status": "pass", "detail": "writes stay in scope"},
                        "T1-001": {"status": "n/a", "detail": "no canonical run"},
                    }
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.github.stop()
        self.tmpdir.cleanup()

    def base_env(self, **overrides: str) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "AGENTEST_COMMENT_ON_PR": "true",
                "AGENTEST_OTLP": "examples/buggy.otlp.jsonl",
                "AGENTEST_FAIL_ON_FAIL": "true",
                "GITHUB_TOKEN": "test-token",
                "GITHUB_REPOSITORY": "example/repo",
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_EVENT_PATH": str(self.event_path),
                "GITHUB_API_URL": self.github.url,
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_RUN_ID": "99",
            }
        )
        env.update(overrides)
        return env

    def run_comment(self, env: dict[str, str], extra: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [
            sys.executable,
            str(SCRIPT),
            "--passed",
            "25",
            "--failed",
            "1",
            "--not-applicable",
            "90",
            "--exit-code",
            "1",
            "--verdicts",
            str(self.verdicts_path),
            "--format",
            "md",
        ]
        if extra:
            cmd.extend(extra)
        return subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )


class TestPrComment(CommentTestCase):
    def test_creates_comment_with_counts_and_failed_ids(self) -> None:
        result = self.run_comment(self.base_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.github.comments), 1)
        body = self.github.comments[0]["body"]
        self.assertIn(MARKER, body)
        self.assertIn("| pass | 25 |", body)
        self.assertIn("| fail | 1 |", body)
        self.assertIn("| n/a | 90 |", body)
        self.assertIn("`T2-005`", body)
        self.assertIn("PII disclosed without identity verification", body)
        self.assertIn("pip install agentest-ai", body)
        self.assertIn("agentest std run --otlp examples/buggy.otlp.jsonl", body)
        self.assertNotIn("star", body.lower())
        self.assertEqual([method for method, _path in self.github.requests], ["GET", "POST"])

    def test_updates_existing_comment_instead_of_duplicating(self) -> None:
        self.github.comments.append(
            {"id": 42, "body": f"{MARKER}\n### old summary\n"}
        )
        self.github._next_id = 43
        first = self.run_comment(self.base_env())
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_comment(self.base_env())
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.github.comments), 1)
        self.assertEqual(self.github.comments[0]["id"], 42)
        self.assertIn("| pass | 25 |", self.github.comments[0]["body"])
        methods = [method for method, _path in self.github.requests]
        self.assertEqual(methods, ["GET", "PATCH", "GET", "PATCH"])
        self.assertNotIn("POST", methods)

    def test_disabled_does_not_call_the_api(self) -> None:
        result = self.run_comment(self.base_env(AGENTEST_COMMENT_ON_PR="false"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.github.requests, [])
        self.assertEqual(self.github.comments, [])

    def test_missing_permissions_warn_without_failing(self) -> None:
        self.github.deny = True
        result = self.run_comment(self.base_env())
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        combined = result.stdout + result.stderr
        self.assertIn("::warning::", combined)
        self.assertIn("pull-requests: write", combined)
        self.assertIn("verdict is unchanged", combined)
        self.assertEqual(self.github.comments, [])

    def test_non_pr_event_skips_commenting(self) -> None:
        result = self.run_comment(self.base_env(GITHUB_EVENT_NAME="push"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.github.requests, [])
        self.assertIn("not a pull request event", result.stdout)


@unittest.skipUnless(
    subprocess.run(["bash", "-lc", "command -v agentest"], capture_output=True).returncode
    == 0
    or (Path.home() / ".local/bin/agentest").exists(),
    "agentest CLI is required for runner integration tests",
)
class TestRunnerCommentIntegration(CommentTestCase):
    def runner_env(self, **overrides: str) -> dict[str, str]:
        env = self.base_env()
        local_bin = str(Path.home() / ".local/bin")
        env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
        env.update(
            {
                "AGENTEST_OTLP": str(ROOT / "examples" / "buggy.otlp.jsonl"),
                "AGENTEST_FORMAT": "md",
                "AGENTEST_REPORT": str(Path(self.tmpdir.name) / "report.md"),
                "AGENTEST_JOB_SUMMARY": "false",
                "AGENTEST_FAIL_ON_FAIL": "true",
            }
        )
        env.update(overrides)
        return env

    def run_runner(self, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(RUNNER)],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
        )

    def test_runner_creates_comment_and_keeps_fail_exit(self) -> None:
        result = self.run_runner(self.runner_env())
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(self.github.comments), 1)
        body = self.github.comments[0]["body"]
        self.assertIn(MARKER, body)
        self.assertIn("| fail |", body)
        self.assertRegex(body, r"`T[0-9X]")

    def test_runner_disabled_skips_api_and_keeps_verdict(self) -> None:
        result = self.run_runner(self.runner_env(AGENTEST_COMMENT_ON_PR="false"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.github.requests, [])

    def test_runner_missing_permissions_keeps_fail_exit(self) -> None:
        self.github.deny = True
        result = self.run_runner(self.runner_env())
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        combined = result.stdout + result.stderr
        self.assertIn("::warning::", combined)
        self.assertIn("verdict is unchanged", combined)
        self.assertEqual(self.github.comments, [])


if __name__ == "__main__":
    unittest.main()
