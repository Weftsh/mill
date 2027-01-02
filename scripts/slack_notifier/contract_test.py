#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Contract test for the host-side Slack notifier bridge (ADR-0043, INV-SEC-8).

Starts a loopback stub Slack webhook receiver, runs the pinned MIT
`Weftsh/opencode-slack-notify` v0.1.0 checkout through `host_notifier.mjs` with the webhook URL
only in the child environment, and asserts the pinned rendering/queue/retry/redaction behavior,
source filtering, failed-event metadata-only behavior, pin enforcement and metadata-only logs.

No real Slack credentials, webhook URL, network Slack call or repository fixture secret is used.
The webhook URL is a loopback placeholder generated at runtime. Set WEFT_TEST_SLACK_NOTIFY_DIR
to a clean checkout of the exact pinned commit, or let the test fetch it with git.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
TOOL = HERE / "host_notifier.mjs"
PLUGIN_SOURCE = "https://github.com/Weftsh/opencode-slack-notify.git"
PINNED_COMMIT = "cf178e14a61a62fe3f9bbee6f8e8be7498df5612"
PINNED_VERSION = "0.1.0"
SHA_A = "a" * 40
URL_MARKER = "PLACEHOLDER-WEBHOOK-PATH"

_checks = 0


class ContractFailure(Exception):
    pass


def check(condition: bool, message: str) -> None:
    global _checks
    if not condition:
        raise ContractFailure(message)
    _checks += 1


def find_bun() -> str:
    override = os.environ.get("BUN")
    if override:
        return override
    found = shutil.which("bun")
    if found:
        return found
    fallback = Path.home() / ".bun" / "bin" / "bun"
    if fallback.is_file():
        return str(fallback)
    raise ContractFailure("bun was not found; put it on PATH or set BUN")


def git(cwd: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def resolve_plugin(tmp: Path) -> Path:
    override = os.environ.get("WEFT_TEST_SLACK_NOTIFY_DIR")
    if override:
        checkout = Path(override).expanduser().resolve()
        if not checkout.is_dir():
            raise ContractFailure("WEFT_TEST_SLACK_NOTIFY_DIR is not a directory")
    else:
        checkout = tmp / "opencode-slack-notify"
        checkout.mkdir()
        init = subprocess.run(["git", "init", "-q", str(checkout)], capture_output=True, text=True, timeout=30)
        if init.returncode != 0:
            raise ContractFailure("could not initialize plugin checkout")
        if git(checkout, "remote", "add", "origin", PLUGIN_SOURCE).returncode != 0:
            raise ContractFailure("could not configure plugin remote")
        fetch = git(checkout, "fetch", "--quiet", "--depth", "1", "origin", PINNED_COMMIT, timeout=180)
        if fetch.returncode != 0:
            raise ContractFailure(
                "could not fetch pinned plugin commit; set WEFT_TEST_SLACK_NOTIFY_DIR to a pre-fetched checkout"
            )
        if git(checkout, "checkout", "--quiet", "--detach", "FETCH_HEAD").returncode != 0:
            raise ContractFailure("could not check out pinned plugin commit")
    head = git(checkout, "rev-parse", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != PINNED_COMMIT:
        raise ContractFailure("plugin checkout is not at the pinned commit")
    dirty = git(checkout, "status", "--porcelain", "--untracked-files=no")
    if dirty.returncode != 0 or dirty.stdout.strip() != "":
        raise ContractFailure("plugin checkout has local tracked changes")
    package = json.loads((checkout / "package.json").read_text(encoding="utf-8"))
    if package.get("version") != PINNED_VERSION:
        raise ContractFailure("plugin checkout version mismatch")
    for rel in ("src/config.ts", "src/notify.ts", "src/sender.ts", "src/log.ts"):
        if not (checkout / rel).is_file():
            raise ContractFailure("plugin checkout is missing required pinned source files")
    return checkout


class StubSlack:
    def __init__(self, responses: list[tuple[int, dict[str, str]]] | None = None) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.responses = list(responses or [])
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    payload = None
                with outer.lock:
                    outer.requests.append({"path": self.path, "payload": payload, "raw": raw.decode("utf-8", "replace")})
                    if outer.responses:
                        status, headers = outer.responses.pop(0)
                    else:
                        status, headers = 200, {}
                body = b"ok"
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/services/T000/B000/{URL_MARKER}"

    def take(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.requests)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def envelope(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "outbox_id": 1,
        "event_id": "outbox-1",
        "job_id": "job_1",
        "plugin_event": "session.execution.succeeded",
        "session_id": "ses_abc123",
        "project_id": "proj_1",
        "source": "opencode-github-triggers",
        "repo": "Weftsh/mill",
        "kind": "pull_request",
        "number": 34,
        "sha": SHA_A,
        "stage": "builder",
        "agent": "builder",
        "title": "",
    }
    base.update(overrides)
    return base


def run_notifier(
    bun: str,
    plugin_dir: Path,
    envelopes: list[dict[str, Any]],
    webhook_url: str | None,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in ("SLACK_WEBHOOK_URL", "WEFT_SLACK_NOTIFY_DIR", "SLACK_NOTIFY_DEBUG"):
        env.pop(key, None)
    env["WEFT_SLACK_NOTIFY_DIR"] = str(plugin_dir)
    if webhook_url is not None:
        env["SLACK_WEBHOOK_URL"] = webhook_url
    stdin = "".join(json.dumps(item, separators=(",", ":")) + "\n" for item in envelopes)
    return subprocess.run(
        [bun, str(TOOL)],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def test_success_and_metadata_log(bun: str, plugin_dir: Path) -> None:
    stub = StubSlack()
    try:
        result = run_notifier(
            bun, plugin_dir, [envelope(title="Add smoke test")], stub.url
        )
        check(result.returncode == 0, "success run exits 0")
        requests = stub.take()
        check(len(requests) == 1, "one webhook POST for one event")
        payload = requests[0]["payload"]
        check(isinstance(payload, dict) and list(payload.keys()) == ["text"], "payload is Slack text only")
        text = payload["text"]
        check("Weftsh/mill#34" in text, "message links repo and PR number")
        check("https://github.com/Weftsh/mill/pull/34" in text, "message uses repo PR URL")
        check("*builder* succeeded" in text, "message renders agent and outcome")
        check("Add smoke test" in text, "message renders bounded title")
        check("Session: ses_abc123" in text, "message includes session id")
        check("Error:" not in text, "success message has no error line")
        stdout = result.stdout.strip().splitlines()
        check(
            stdout
            == [
                "weft-slack notify outbox=1 event=outbox-1 job=job_1 project=proj_1 "
                "event_type=session.execution.succeeded outcome=sent"
            ],
            "stdout is one fixed-field metadata log line",
        )
        combined = result.stdout + result.stderr
        check(stub.url not in combined, "webhook URL is not logged")
        check(URL_MARKER not in combined, "webhook path marker is not logged")
        check("Add smoke test" not in combined, "title is not in host logs")
        check("prompt" not in combined.lower() and "body" not in combined.lower(), "no content fields in host logs")
        check(result.stderr == "", "stderr is empty on success")
    finally:
        stub.close()


def test_source_filter(bun: str, plugin_dir: Path) -> None:
    stub = StubSlack()
    try:
        result = run_notifier(bun, plugin_dir, [envelope(source="other-source")], stub.url)
        check(result.returncode == 0, "source-filtered run exits 0")
        check(len(stub.take()) == 0, "non-factory source sends no Slack message")
        check("outcome=skipped" in result.stdout, "source skip logs skipped metadata line")
        combined = result.stdout + result.stderr
        check(stub.url not in combined and URL_MARKER not in combined, "no URL leak on skip")
    finally:
        stub.close()


def test_failed_event_has_no_raw_error_text(bun: str, plugin_dir: Path) -> None:
    stub = StubSlack()
    try:
        raw_error = "RAW-ERROR-SENTINEL"
        prompt = "PROMPT-SENTINEL"
        body = "BODY-SENTINEL"
        item = envelope(
            plugin_event="session.execution.failed",
            title="",
            error={"type": "ProviderError", "message": raw_error},
            prompt=prompt,
            body=body,
        )
        result = run_notifier(bun, plugin_dir, [item], stub.url)
        check(result.returncode == 0, "failed-event run exits 0")
        requests = stub.take()
        check(len(requests) == 1, "failed event posts one message when opted in")
        text = requests[0]["payload"]["text"]
        check("*builder* failed" in text, "failed event renders fixed failure status")
        check("Error: unknown: unknown error" in text, "failed event renders fixed unknown error line")
        for marker in (raw_error, prompt, body):
            check(marker not in text, "raw error/prompt/body never reach Slack")
            check(marker not in result.stdout + result.stderr, "raw error/prompt/body never reach host logs")
        check("outcome=sent" in result.stdout, "failed event logs metadata sent outcome")
    finally:
        stub.close()


def test_retry_uses_pinned_sender(bun: str, plugin_dir: Path) -> None:
    stub = StubSlack(responses=[(429, {"Retry-After": "0"}), (200, {})])
    try:
        result = run_notifier(bun, plugin_dir, [envelope()], stub.url, timeout=15.0)
        check(result.returncode == 0, "retry run exits 0")
        requests = stub.take()
        check(len(requests) == 2, "pinned sender retries 429 once")
        check(requests[0]["payload"] == requests[1]["payload"], "retry posts the same rendered payload")
        check("outcome=sent" in result.stdout, "successful retry logs sent")
        combined = result.stdout + result.stderr
        check(stub.url not in combined and URL_MARKER not in combined, "retry logs never include webhook URL")
    finally:
        stub.close()


def test_queue_order_for_two_events(bun: str, plugin_dir: Path) -> None:
    stub = StubSlack()
    try:
        first = envelope(outbox_id=1, event_id="outbox-1", title="First")
        second = envelope(
            outbox_id=2,
            event_id="outbox-2",
            plugin_event="session.execution.succeeded",
            session_id="ses_def456",
            kind="issue",
            number=8,
            sha="",
            title="Second",
        )
        result = run_notifier(bun, plugin_dir, [first, second], stub.url, timeout=15.0)
        check(result.returncode == 0, "two-event run exits 0")
        requests = stub.take()
        check(len(requests) == 2, "two events post two messages")
        check("pull/34" in requests[0]["payload"]["text"], "first event stays first in queue")
        check("issues/8" in requests[1]["payload"]["text"], "second event follows in queue")
        lines = result.stdout.strip().splitlines()
        check(len(lines) == 2, "two metadata log lines")
        check("event=outbox-1" in lines[0] and "event=outbox-2" in lines[1], "queue order in logs")
        check("First" not in result.stdout + result.stderr and "Second" not in result.stdout + result.stderr,
              "titles stay out of host logs")
    finally:
        stub.close()


def test_missing_webhook_and_invalid_envelope(bun: str, plugin_dir: Path) -> None:
    result = run_notifier(bun, plugin_dir, [envelope()], None)
    check(result.returncode == 2, "missing webhook env exits 2")
    check("webhook_env_missing" in result.stderr, "missing webhook logs fixed code")
    check(result.stdout == "", "missing webhook writes no event log")
    check("http://" not in result.stderr, "missing webhook does not print a URL")

    stub = StubSlack()
    try:
        bad = {"title": "SECRET-TITLE-SENTINEL", "error": "RAW-ERROR-SENTINEL"}
        result = run_notifier(bun, plugin_dir, [bad], stub.url)
        check(result.returncode == 0, "invalid envelope exits 0 without crashing")
        check(len(stub.take()) == 0, "invalid envelope sends nothing")
        check("outcome=invalid" in result.stdout, "invalid envelope logs fixed code")
        combined = result.stdout + result.stderr
        check("SECRET-TITLE-SENTINEL" not in combined and "RAW-ERROR-SENTINEL" not in combined,
              "invalid envelope input is not echoed")
        check(stub.url not in combined and URL_MARKER not in combined, "no URL leak on invalid input")
        check("sent" not in result.stdout, "invalid envelope never claims sent")
    finally:
        stub.close()


def test_pin_enforcement(bun: str, plugin_dir: Path, tmp: Path) -> None:
    stub = StubSlack()
    try:
        env = dict(os.environ)
        for key in ("SLACK_WEBHOOK_URL", "WEFT_SLACK_NOTIFY_DIR"):
            env.pop(key, None)
        stdin = json.dumps(envelope(separators=(",", ":"))) + "\n"

        missing = tmp / "does-not-exist"
        result = subprocess.run(
            [bun, str(TOOL)], input=stdin, capture_output=True, text=True, timeout=20,
            env={**env, "SLACK_WEBHOOK_URL": stub.url, "WEFT_SLACK_NOTIFY_DIR": str(missing)},
        )
        check(result.returncode == 3, "missing plugin dir exits 3")
        check("plugin_dir_missing" in result.stderr, "missing plugin dir logs fixed code")

        wrong = tmp / "wrong-commit"
        wrong.mkdir()
        subprocess.run(["git", "init", "-q", str(wrong)], check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(wrong), "config", "user.email", "test@example.invalid"], check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(wrong), "config", "user.name", "test"], check=True, capture_output=True, timeout=30)
        (wrong / "package.json").write_text('{"name":"fake","version":"0.1.0"}\n', encoding="utf-8")
        subprocess.run(["git", "-C", str(wrong), "add", "package.json"], check=True, capture_output=True, timeout=30)
        subprocess.run(["git", "-C", str(wrong), "commit", "-q", "-m", "fake"], check=True, capture_output=True, timeout=30)
        result = subprocess.run(
            [bun, str(TOOL)], input=stdin, capture_output=True, text=True, timeout=20,
            env={**env, "SLACK_WEBHOOK_URL": stub.url, "WEFT_SLACK_NOTIFY_DIR": str(wrong)},
        )
        check(result.returncode == 3, "wrong commit exits 3")
        check("plugin_pin_mismatch" in result.stderr, "wrong commit logs pin mismatch")

        dirty = tmp / "dirty-checkout"
        clone = subprocess.run(
            ["git", "clone", "-q", "--no-hardlinks", str(plugin_dir), str(dirty)],
            capture_output=True, text=True, timeout=60,
        )
        check(clone.returncode == 0, "dirty-checkout clone succeeds")
        with (dirty / "src" / "notify.ts").open("a", encoding="utf-8") as handle:
            handle.write("\n// dirty-test\n")
        result = subprocess.run(
            [bun, str(TOOL)], input=stdin, capture_output=True, text=True, timeout=20,
            env={**env, "SLACK_WEBHOOK_URL": stub.url, "WEFT_SLACK_NOTIFY_DIR": str(dirty)},
        )
        check(result.returncode == 3, "dirty pinned checkout exits 3")
        check("plugin_worktree_dirty" in result.stderr, "dirty checkout logs dirty code")
        check(len(stub.take()) == 0, "pin failures never post to the webhook")
    finally:
        stub.close()


def main() -> int:
    started = time.time()
    try:
        bun = find_bun()
        with tempfile.TemporaryDirectory(prefix="weft-slack-notifier-") as name:
            tmp = Path(name)
            plugin_dir = resolve_plugin(tmp)
            test_success_and_metadata_log(bun, plugin_dir)
            test_source_filter(bun, plugin_dir)
            test_failed_event_has_no_raw_error_text(bun, plugin_dir)
            test_retry_uses_pinned_sender(bun, plugin_dir)
            test_queue_order_for_two_events(bun, plugin_dir)
            test_missing_webhook_and_invalid_envelope(bun, plugin_dir)
            test_pin_enforcement(bun, plugin_dir, tmp)
        elapsed = time.time() - started
        print(f"ok: slack notifier contract tests ({_checks} checks, {elapsed:.1f}s)")
        return 0
    except ContractFailure as error:
        print(f"fail: slack notifier contract tests: {error}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("fail: slack notifier contract tests: child timed out", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
