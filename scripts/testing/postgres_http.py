#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for the minimal control-plane HTTP slice.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies db/migrations, seeds two workspaces plus two projects/repos in
one workspace, builds `mill.http_service.main`, starts two services with separate tokens on
loopback ports with `FACTORY_HOOK_TOKEN` set in the child environment only, drives real HTTP
requests (including cross-project isolation and non-loopback startup rejection), verifies
metadata-only responses/rows/logs and cleans up the temporary schema. Credentials stay in the
environment; output redacts the database URL and bearer tokens.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_http.py
"""

from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from postgres_schema import (  # noqa: E402 - reuse the redacting psql harness
    MIGRATIONS_DIR,
    CheckFailure,
    Psql,
    redact_secrets,
    url_redaction_hints,
)

SEED_SQL = """
INSERT INTO workspace (id, name) VALUES
    ('ws_a', 'Workspace A'),
    ('ws_b', 'Workspace B');
INSERT INTO project (id, workspace_id, name) VALUES
    ('proj_a', 'ws_a', 'Project A'),
    ('proj_c', 'ws_a', 'Project C'),
    ('proj_b', 'ws_b', 'Project B');
INSERT INTO repository (id, workspace_id, full_name) VALUES
    ('repo_a', 'ws_a', 'Weftsh/mill'),
    ('repo_c', 'ws_a', 'Weftsh/secret'),
    ('repo_b', 'ws_b', 'Weftsh/other');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_a', 'proj_a', 'repo_a'),
    ('ws_a', 'proj_c', 'repo_c'),
    ('ws_b', 'proj_b', 'repo_b');
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, state)
VALUES ('job_other', 'ws_b', 'proj_b', 'repo_b', 'Weftsh/other:issue:9:builder:rule-other', 'issue', 9, 'builder', 'queued');
"""

HOST = "127.0.0.1"
HOOK_PATH = "/hooks/job"
JOB_KEYS = {
    "id", "job_key", "state", "stage", "kind", "number", "repo_id", "created_at", "updated_at",
}
FORBIDDEN_KEYS = {
    "transcript", "diff", "logs", "log", "secret", "token", "password", "prompt",
    "authorization", "headers", "body",
}


def find_blood() -> str:
    override = os.environ.get("BLOOD")
    if override:
        return override
    found = os.path.join(os.path.dirname(sys.executable), "blood")
    if os.path.exists(found):
        return found
    home = Path.home() / ".blood" / "bin" / "blood"
    if home.exists():
        return str(home)
    import shutil

    which = shutil.which("blood")
    if which:
        return which
    raise CheckFailure("blood was not found; put it on PATH or set BLOOD")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "version": 1,
        "delivery_id": "http-delivery-1",
        "repo": "Weftsh/mill",
        "kind": "issue",
        "number": 1,
        "rule": "rule-1",
        "agent": "builder",
        "label": "building",
        "head_sha": "",
        "url": "https://github.com/Weftsh/mill/issues/1",
    }
    base.update(overrides)
    return base


class Client:
    def __init__(self, port: int, token: str):
        self.port = port
        self.token = token

    def raw(
        self,
        method: str,
        path: str,
        *,
        auth: str | None = None,
        body: bytes | None = None,
        auth_header: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers: dict[str, str] = {"Connection": "close"}
        if auth_header is not None:
            headers["Authorization"] = auth_header
        elif auth is not None:
            headers["Authorization"] = auth
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(HOST, self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def bearer(self, header_token: str | None = None) -> str:
        value = self.token if header_token is None else header_token
        return "Bearer " + value


def redactor(psql: Psql, token: str, extra_tokens: tuple[str, ...] = ()):
    hints = list(url_redaction_hints(os.environ.get("WEFT_TEST_DATABASE_URL", "")))
    for item in (token, *extra_tokens):
        hints.extend([item, "Bearer " + item])

    def redact(text: str) -> str:
        if not text:
            return ""
        out = psql.redact(text)
        out = redact_secrets(out, hints)
        return re.sub(r"(?i)(authorization\s*:\s*bearer\s+)\S+", r"\1<redacted>", out)

    return redact


def wait_ready(client: Client, proc: subprocess.Popen[bytes], redact) -> None:
    deadline = time.monotonic() + 20.0
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise CheckFailure(f"service exited early with {proc.returncode}; logs: {redact(read_log(proc))}")
        try:
            status, _, body = client.raw("GET", "/healthz")
            if status == 200:
                return
            last = f"status={status} body={body[:120]!r}"
        except Exception as exc:  # noqa: BLE001 - startup retry
            last = str(exc)
        time.sleep(0.1)
    raise CheckFailure(f"service did not become ready: {redact(last)}")


def read_log(proc: subprocess.Popen[bytes], path: Path | None = None) -> str:
    if path is not None and path.exists():
        return path.read_text(encoding="utf-8", errors="replace")
    return ""


def scalar(psql: Psql, sql: str) -> str:
    return psql.scalar(sql)


def check(condition: bool, name: str) -> int:
    if condition:
        print(f"PASS {name}")
        return 1
    print(f"FAIL {name}")
    return 0


def assert_json_keys(value: Any) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() in FORBIDDEN_KEYS:
                return False
            if not assert_json_keys(v):
                return False
        return True
    if isinstance(value, list):
        return all(assert_json_keys(v) for v in value)
    return True


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_http.py",
            file=sys.stderr,
        )
        return 1

    token = os.environ.get("FACTORY_HOOK_TOKEN") or "local-test-hook-credential"
    token_c = token + "-project-c"
    schema = f"weft_http_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_http_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    proc: subprocess.Popen[bytes] | None = None
    log_path: Path | None = None
    proc_c: subprocess.Popen[bytes] | None = None
    log_path_c: Path | None = None
    passed = 0
    failed = 0
    try:
        psql = Psql(url)
        psql.schema = schema
        redact = redactor(psql, token, (token_c,))
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            psql.run(path.read_text(encoding="utf-8"))
        psql.run(SEED_SQL)

        port = free_port()
        blood = find_blood()
        with tempfile.TemporaryDirectory(prefix="weft-http-") as tmp:
            binary = Path(tmp) / "http_service"
            log_path = Path(tmp) / "service.log"
            build = subprocess.run(
                [blood, "build", "mill.http_service.main", "-o", str(binary)],
                cwd=str(ROOT), env=os.environ.copy(), text=True, capture_output=True, timeout=300,
            )
            if build.returncode != 0:
                raise CheckFailure(f"blood build failed: {redact((build.stderr or build.stdout or '').strip())}")

            svc_env = os.environ.copy()
            svc_env.update({
                "WEFT_DATABASE_URL": url,
                "WEFT_DATABASE_SCHEMA": schema,
                "FACTORY_HOOK_TOKEN": token,
                "WEFT_HOOK_WORKSPACE_ID": "ws_a",
                "WEFT_HOOK_PROJECT_ID": "proj_a",
                "WEFT_HOOK_REPO_ID": "repo_a",
                "WEFT_HOOK_REPO": "Weftsh/mill",
                "WEFT_HTTP_PORT": str(port),
                "WEFT_HOOK_PATH": HOOK_PATH,
            })
            log_file = log_path.open("wb")
            proc = subprocess.Popen(
                [str(binary)], cwd=str(ROOT), env=svc_env,
                stdout=subprocess.DEVNULL, stderr=log_file,
            )
            log_file.close()
            client = Client(port, token)
            wait_ready(client, proc, redact)

            def record(ok: bool, name: str) -> None:
                nonlocal passed, failed
                if ok:
                    passed += 1
                else:
                    failed += 1
                print(f"{'PASS' if ok else 'FAIL'} {name}")

            # Health metadata only.
            status, headers, raw = client.raw("GET", "/healthz")
            try:
                health = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                health = {}
            health_text = raw.decode("utf-8", errors="replace")
            record(
                status == 200
                and health.get("status") == "ok"
                and health.get("metadata_only") is True
                and headers.get("cache-control") == "no-store"
                and token not in health_text
                and url not in health_text
                and "postgres" not in health_text,
                "GET /healthz returns 200 metadata-only JSON without secrets",
            )

            body = json.dumps(payload()).encode()
            status, _, _ = client.raw("POST", HOOK_PATH, body=body)
            record(status == 401, "POST hook without Authorization returns 401")
            record(
                scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a';") == "0"
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a';") == "0",
                "unauthorized request creates no job or delivery",
            )

            status, _, _ = client.raw("POST", HOOK_PATH, auth=client.bearer("wrong-credential"), body=b"{not json")
            record(status == 401, "wrong bearer with malformed body returns 401 before parsing")
            status, _, _ = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=b"{not json")
            record(status == 400, "malformed JSON with good bearer returns 400")
            record(
                scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a';") == "0"
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a';") == "0",
                "malformed/unauthorized requests leave tables unchanged",
            )

            bad_field = json.dumps(payload(delivery_id="http-bad-1", kind="bogus")).encode()
            status, _, _ = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=bad_field)
            record(status == 422, "invalid trigger fields return 422 without mutation")
            bad_version = json.dumps(payload(delivery_id="http-bad-2", version=2)).encode()
            status, _, _ = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=bad_version)
            record(status == 400, "malformed trigger shape/version returns 400 without mutation")

            wrong_repo = json.dumps(payload(delivery_id="http-wrong-repo", repo="Weftsh/other")).encode()
            status, _, _ = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=wrong_repo)
            record(status == 403, "repo outside the configured binding returns 403")
            record(
                scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a';") == "0"
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a';") == "0",
                "rejected/forbidden requests create no job or delivery",
            )

            huge = b"{" + b" " * 70000 + b"}"
            oversized_status = 0
            oversized_headers: dict[str, str] = {}
            oversized_body = b""
            for _attempt in range(2):
                try:
                    status, headers, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=huge)
                    oversized_status = status
                    oversized_headers = headers
                    oversized_body = raw
                    break
                except (http.client.HTTPException, ConnectionError, OSError):
                    continue
            record(
                oversized_status == 413
                and oversized_headers.get("content-type", "").startswith("text/plain")
                and b"Content Too Large" in oversized_body,
                "oversized hook body is refused with observed 413 plain-text response",
            )
            record(
                scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a';") == "0",
                "oversized body does not mutate jobs",
            )

            # Created.
            status, _, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(payload()).encode())
            try:
                created = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                created = {}
            job_id = str(created.get("job_id", ""))
            job_key = str(created.get("job_key", ""))
            record(
                status == 201
                and created.get("status") == "created"
                and re.fullmatch(r"job_[0-9a-f]{64}", job_id) is not None
                and job_key == "Weftsh/mill:issue:1:builder:rule-1",
                "valid issue trigger returns 201 created with metadata job id/key",
            )
            record(
                scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a' AND id='%s' AND project_id='proj_a' AND repo_id='repo_a' AND state='queued' AND job_key='%s';" % (job_id, job_key)) == "1",
                "created job is persisted queued with captured workspace/project/repo",
            )
            record(
                scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a' AND delivery_id='http-delivery-1' AND job_id='%s' AND status='processed';" % job_id) == "1",
                "delivery row is linked to the created job",
            )
            record(
                scalar(psql, "SELECT count(*) FROM outbox WHERE workspace_id='ws_a' AND aggregate_id='%s' AND event_type='job.queued' AND payload ? 'state' AND NOT (payload ? 'transcript' OR payload ? 'diff' OR payload ? 'log');" % job_id) == "1",
                "job.queued outbox row is committed metadata-only in the same transaction",
            )

            # Duplicate delivery ID.
            status, _, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(payload()).encode())
            try:
                duplicate = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                duplicate = {}
            record(
                status == 200
                and duplicate.get("status") == "existing"
                and duplicate.get("job_id") == job_id
                and duplicate.get("job_key") == job_key
                and scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a';") == "1"
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a';") == "1"
                and scalar(psql, "SELECT count(*) FROM outbox WHERE workspace_id='ws_a';") == "1",
                "duplicate delivery id is idempotent 200 existing with no new rows",
            )

            # Active-job conflict: same job_key, new delivery ID.
            conflict_payload = payload(delivery_id="http-delivery-2")
            status, _, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(conflict_payload).encode())
            try:
                conflict = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                conflict = {}
            record(
                status == 409
                and conflict.get("status") == "conflict"
                and conflict.get("job_id") == job_id
                and conflict.get("job_key") == job_key
                and scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a';") == "1"
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a';") == "2"
                and scalar(psql, "SELECT count(*) FROM outbox WHERE workspace_id='ws_a';") == "1",
                "new delivery id for an active job_key returns 409 conflict and records delivery",
            )

            # New job with a new key, then a valid PR trigger.
            second = payload(delivery_id="http-delivery-3", number=2, rule="rule-2", url="https://github.com/Weftsh/mill/issues/2")
            status, _, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(second).encode())
            try:
                second_resp = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                second_resp = {}
            second_id = str(second_resp.get("job_id", ""))
            record(
                status == 201
                and second_resp.get("status") == "created"
                and second_id != job_id
                and second_resp.get("job_key") == "Weftsh/mill:issue:2:builder:rule-2",
                "a different job_key creates a second job",
            )
            pr_payload = payload(
                delivery_id="http-delivery-4", kind="pull_request", number=7, rule="review",
                agent="reviewer", label="review", head_sha="a" * 40,
                url="https://github.com/Weftsh/mill/pull/7",
            )
            status, _, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(pr_payload).encode())
            try:
                pr_resp = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                pr_resp = {}
            record(
                status == 201
                and pr_resp.get("status") == "created"
                and pr_resp.get("job_key") == "Weftsh/mill:pr:7:reviewer:" + ("a" * 40),
                "valid pull_request trigger creates a PR job with head_sha in job_key",
            )
            record(
                scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a';") == "3"
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a';") == "4"
                and scalar(psql, "SELECT count(*) FROM outbox WHERE workspace_id='ws_a';") == "3",
                "created jobs commit one delivery and one outbox row each",
            )

            # Metadata-only jobs list with auth and cross-project isolation.
            status, _, _ = client.raw("GET", "/api/jobs")
            record(status == 401, "GET /api/jobs without Authorization returns 401")
            status, _, _ = client.raw("GET", "/api/jobs", auth=client.bearer("wrong-credential"))
            record(status == 401, "GET /api/jobs with wrong bearer returns 401")
            status, headers, raw = client.raw("GET", "/api/jobs", auth=client.bearer())
            list_text = raw.decode("utf-8", errors="replace")
            try:
                listed = json.loads(list_text)
            except Exception:  # noqa: BLE001
                listed = {}
            jobs_list = listed.get("jobs") if isinstance(listed, dict) else None
            ids = {str(j.get("id")) for j in jobs_list} if isinstance(jobs_list, list) else set()
            record(
                status == 200
                and headers.get("cache-control") == "no-store"
                and listed.get("project_id") == "proj_a"
                and isinstance(jobs_list, list)
                and len(jobs_list) == 3
                and job_id in ids and second_id in ids
                and "job_other" not in ids
                and "Weftsh/other" not in list_text,
                "GET /api/jobs returns only the configured project's jobs",
            )
            keys_ok = isinstance(jobs_list, list) and all(
                isinstance(j, dict) and set(j.keys()) == JOB_KEYS for j in jobs_list
            )
            record(
                keys_ok and assert_json_keys(listed)
                and token not in list_text and url not in list_text
                and "transcript" not in list_text and "diff" not in list_text
                and "secret" not in list_text and "prompt" not in list_text,
                "GET /api/jobs response is metadata-only with no secret or content fields",
            )

            # Cross-project isolation with two services in the same workspace and different tokens.
            port_c = free_port()
            log_path_c = Path(tmp) / "service_c.log"
            svc_env_c = svc_env.copy()
            svc_env_c.update({
                "FACTORY_HOOK_TOKEN": token_c,
                "WEFT_HOOK_PROJECT_ID": "proj_c",
                "WEFT_HOOK_REPO_ID": "repo_c",
                "WEFT_HOOK_REPO": "Weftsh/secret",
                "WEFT_HTTP_PORT": str(port_c),
            })
            log_file_c = log_path_c.open("wb")
            proc_c = subprocess.Popen(
                [str(binary)], cwd=str(ROOT), env=svc_env_c,
                stdout=subprocess.DEVNULL, stderr=log_file_c,
            )
            log_file_c.close()
            client_c = Client(port_c, token_c)
            wait_ready(client_c, proc_c, redact)

            shared_delivery = "cross-project-shared-1"
            c_payload = payload(
                delivery_id=shared_delivery, repo="Weftsh/secret", number=5, rule="rule-s",
                url="https://github.com/Weftsh/secret/issues/5",
            )
            status, _, raw = client_c.raw("POST", HOOK_PATH, auth=client_c.bearer(), body=json.dumps(c_payload).encode())
            try:
                c_resp = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                c_resp = {}
            c_job_id = str(c_resp.get("job_id", ""))
            record(
                status == 201
                and c_resp.get("status") == "created"
                and c_resp.get("job_key") == "Weftsh/secret:issue:5:builder:rule-s"
                and re.fullmatch(r"job_[0-9a-f]{64}", c_job_id) is not None,
                "second same-workspace project service creates its own job",
            )

            a_same_delivery = payload(
                delivery_id=shared_delivery, number=6, rule="rule-a",
                url="https://github.com/Weftsh/mill/issues/6",
            )
            status, _, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(a_same_delivery).encode())
            raw_text = raw.decode("utf-8", errors="replace")
            try:
                a_resp = json.loads(raw_text)
            except Exception:  # noqa: BLE001
                a_resp = {}
            a_job_id = str(a_resp.get("job_id", ""))
            record(
                status == 201
                and a_resp.get("status") == "created"
                and a_job_id != c_job_id
                and a_resp.get("job_key") == "Weftsh/mill:issue:6:builder:rule-a"
                and c_job_id not in raw_text
                and "Weftsh/secret" not in raw_text
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a' AND delivery_id='%s';" % shared_delivery) == "2"
                and scalar(psql, "SELECT count(DISTINCT scope_repo_id) FROM delivery WHERE workspace_id='ws_a' AND delivery_id='%s';" % shared_delivery) == "2",
                "same delivery id in another repo of the workspace neither leaks nor blocks",
            )
            status_a, _, raw_a = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(a_same_delivery).encode())
            status_c, _, raw_c = client_c.raw("POST", HOOK_PATH, auth=client_c.bearer(), body=json.dumps(c_payload).encode())
            try:
                replay_a = json.loads(raw_a.decode("utf-8"))
                replay_c = json.loads(raw_c.decode("utf-8"))
            except Exception:  # noqa: BLE001
                replay_a, replay_c = {}, {}
            record(
                status_a == 200 and status_c == 200
                and replay_a.get("status") == "existing" and replay_a.get("job_id") == a_job_id
                and replay_a.get("job_key") == "Weftsh/mill:issue:6:builder:rule-a"
                and replay_c.get("status") == "existing" and replay_c.get("job_id") == c_job_id
                and replay_c.get("job_key") == "Weftsh/secret:issue:5:builder:rule-s"
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a' AND delivery_id='%s';" % shared_delivery) == "2",
                "duplicate delivery replay stays scoped to each project's own job",
            )

            precomputed = "cross-project-precomputed-2"
            pre_a = payload(delivery_id=precomputed, number=8, rule="rule-pre", url="https://github.com/Weftsh/mill/issues/8")
            status, _, raw = client.raw("POST", HOOK_PATH, auth=client.bearer(), body=json.dumps(pre_a).encode())
            try:
                pre_a_resp = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                pre_a_resp = {}
            pre_a_id = str(pre_a_resp.get("job_id", ""))
            pre_c = payload(
                delivery_id=precomputed, repo="Weftsh/secret", number=9, rule="rule-c-real",
                url="https://github.com/Weftsh/secret/issues/9",
            )
            status, _, raw = client_c.raw("POST", HOOK_PATH, auth=client_c.bearer(), body=json.dumps(pre_c).encode())
            pre_c_text = raw.decode("utf-8", errors="replace")
            try:
                pre_c_resp = json.loads(pre_c_text)
            except Exception:  # noqa: BLE001
                pre_c_resp = {}
            record(
                status == 201
                and pre_c_resp.get("status") == "created"
                and pre_c_resp.get("job_id") != pre_a_id
                and pre_c_resp.get("job_key") == "Weftsh/secret:issue:9:builder:rule-c-real"
                and pre_a_id not in pre_c_text
                and "Weftsh/mill" not in pre_c_text
                and scalar(psql, "SELECT count(*) FROM delivery WHERE workspace_id='ws_a' AND delivery_id='%s';" % precomputed) == "2"
                and scalar(psql, "SELECT count(*) FROM job WHERE workspace_id='ws_a' AND id='%s';" % pre_a_id) == "1",
                "pre-posting a delivery id in one project cannot suppress another project's trigger",
            )

            # Non-loopback database hosts must fail closed before any connection attempt (the
            # local/dev entrypoint wires audited crypto.awslc and tls.awslc and has no test-only
            # crypto layers), without echoing the URL or token.
            for bad_url, expected_error in [
                ("postgres://user@192.0.2.1:5432/db", "NonLoopbackDatabase"),
                ("postgres://user@localhost:5432/db?host=192.0.2.1", "InvalidDatabaseUrl"),
            ]:
                bad_env = svc_env.copy()
                bad_env["WEFT_DATABASE_URL"] = bad_url
                bad_proc = subprocess.run(
                    [str(binary)], cwd=str(ROOT), env=bad_env,
                    text=True, capture_output=True, timeout=10,
                )
                bad_out = redact((bad_proc.stdout or "") + (bad_proc.stderr or ""))
                record(
                    bad_proc.returncode != 0
                    and expected_error in bad_out
                    and "192.0.2.1" not in bad_out
                    and "postgres://" not in bad_out
                    and token not in bad_out
                    and token_c not in bad_out,
                    f"service startup rejects non-loopback database host ({expected_error}) without leaking URL/token",
                )

            # Service output log redaction/metadata-only check.
            proc.terminate()
            try:
                rc = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                rc = -9
            log_text = read_log(proc, log_path)
            record(
                token not in log_text
                and url not in log_text
                and "postgres://" not in log_text
                and "Authorization" not in log_text
                and "Bearer" not in log_text
                and "weft-http listening" in log_text
                and "weft-http route=" in log_text,
                "service logs are metadata-only and never include the token, DB URL or auth header",
            )
            record(rc in (0, 143, -15), "service stopped cleanly on SIGTERM")
            proc = None
            proc_c.terminate()
            try:
                rc_c = proc_c.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc_c.kill()
                proc_c.wait(timeout=5)
                rc_c = -9
            log_text_c = read_log(proc_c, log_path_c)
            record(
                token_c not in log_text_c
                and url not in log_text_c
                and "postgres://" not in log_text_c
                and "Authorization" not in log_text_c
                and "Bearer" not in log_text_c
                and "weft-http listening" in log_text_c
                and "weft-http route=" in log_text_c
                and rc_c in (0, 143, -15),
                "second service logs are metadata-only and it stopped cleanly on SIGTERM",
            )
            proc_c = None

            print(f"INTEGRATION: {passed} passed, {failed} failed")
        code = 0 if failed == 0 else 1
    except Exception as exc:  # noqa: BLE001 - fail with a redacted message
        message = str(exc)
        if psql is not None:
            message = redactor(psql, token, (token_c,))(message)
        else:
            message = redact_secrets(message, url_redaction_hints(url) + [token, token_c])
        print(f"FAIL: {message}")
        code = 1
    finally:
        for running in (proc, proc_c):
            if running is not None and running.poll() is None:
                running.terminate()
                try:
                    running.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    running.kill()
        if created and psql is not None:
            try:
                cleanup = psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False, timeout=30)
            except Exception as exc:  # noqa: BLE001 - never traceback with unredacted output
                print(f"FAIL cleanup temporary schema: {redactor(psql, token, (token_c,))(str(exc))}")
                code = 1
            else:
                if cleanup.returncode == 0:
                    print("PASS cleanup temporary schema")
                else:
                    detail = redactor(psql, token, (token_c,))((cleanup.stderr or cleanup.stdout or "").strip())
                    print(f"FAIL cleanup temporary schema: {detail}")
                    code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
