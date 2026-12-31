#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for the tenant-scoped metadata-only console read API.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies all db/migrations, seeds two workspaces with users, sessions,
memberships, projects, repositories, jobs in every state, servers, and usage rows (plus JSONB
fixture markers that must never be returned), builds `mill.http_service.main`, starts the
service against that schema with dummy local auth configuration, and drives real HTTP requests
for the console read routes. It verifies 401 session failures, owner/admin/member access,
non-member/unknown-workspace and cross-tenant project 404s, strict query validation, projects /
jobs (filters/ordering/limits/cap) / servers / usage (totals/breakdown/date/project scoping) /
overview metadata and counts, allowlisted response keys, metadata-only logs, and temporary
schema cleanup. It also verifies workspace member management (list allowlist/order,
session/tenant/role/CSRF checks, strict bodies, role changes, removal, the last-owner guard under
a held workspace lock and across two concurrent service processes, the members page and
metadata-only logs). No real credentials are used; output redacts the database URL and all test-only
token/marker values.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_console_read.py
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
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

HOST = "127.0.0.1"
CLIENT_ID = "console-read-oauth-client-id"
CLIENT_SECRET = "console-read-oauth-client-secret-placeholder"
SESSION_SECRET = "console-read-session-secret-placeholder-0123456789"
HOOK_TOKEN = "console-read-hook-credential"
CONSOLE_URL = "/console"
SESSION_COOKIE = "weft_session"
MARKER_SETTINGS = "fixture-settings-marker"
MARKER_PROJECT_CREDS = "fixture-project-creds-marker"
MARKER_REPO_META = "fixture-repo-meta-marker"
MARKER_SERVER_META = "fixture-server-meta-marker"
MARKER_STRIPE_CUSTOMER = "cus_UICONSOLEMARKER123"
MARKER_STRIPE_SUBSCRIPTION = "sub_UICONSOLEMARKER123"
MARKER_CHECKOUT_SESSION = "cs_ui_success_marker_never_render"
UI_WS_NAME = "UI <script>alert(\"ws\")</script> & \"quoted\""
UI_CONTROL_CHARS = ("\u061c", "\u2028", "\u2029", "\u202e", "\u200b", "\u2066", "\u2069", "\u00ad")
UI_PROJECT_NAME = "<script>alert('proj')</script>" + "".join(UI_CONTROL_CHARS) + "end"
UI_BUDGET_PROJECT_ID = "<script>alert('budget')</script>" + "".join(UI_CONTROL_CHARS) + "end"
UI_SERVER_NAME = "<img src=x onerror=alert(1)>"
UI_JOB_STAGE = "<script>alert('stage')</script>"
UI_JOB_KEY = "Weftsh/webui:issue:42:<script>alert('key')</script>:web"
UI_JOB_MODEL = "<b>model</b>"
UI_RELEASE_VERSION = "<script>alert('rel')</script>" + "".join(UI_CONTROL_CHARS) + "end"
UI_RELEASE_ERROR = "<img src=x onerror=alert(9)>"
RELEASE_CHANGELOG_MARKER = "fixture-release-changelog-marker"
RELEASE_SIGNATURE_MARKER = "fixture-release-signature-marker"
HTML_CSP = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
CSS_CSP = "default-src 'none'; style-src 'self'; base-uri 'none'; frame-ancestors 'none'"
JS_CSP = "default-src 'none'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'"

AUTH_ENV_KEYS = (
    "GITHUB_OAUTH_CLIENT_ID",
    "GITHUB_OAUTH_CLIENT_SECRET",
    "WEFT_OAUTH_REDIRECT_URI",
    "WEFT_PUBLIC_URL",
    "WEFT_SESSION_SECRET",
    "WEFT_SESSION_TTL_SECS",
    "WEFT_CONSOLE_URL",
    "WEFT_DEV_LOCAL",
    "GITHUB_OAUTH_AUTHORIZE_URL",
    "GITHUB_OAUTH_TOKEN_URL",
    "GITHUB_OAUTH_USER_URL",
)

FORBIDDEN_KEYS = {
    "transcript", "transcripts", "diff", "diffs", "log", "logs", "prompt", "prompts",
    "session", "sessions", "session_content", "content", "settings", "metadata",
    "installation_id", "model_credential_refs", "token_ref", "build_token_ref",
    "qa_token_ref", "review_token_ref", "merge_token_ref", "ops_token_ref", "credentials",
    "credential", "secret", "password", "cookie", "authorization", "body", "payload",
    "email", "avatar", "headers",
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


def hmac_hex(secret: str, domain: str, token: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        f"{domain}:{token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def url_with_database(url: str, database: str) -> str:
    match = re.match(r"^(postgres(?:ql)?://[^/]+/)([^/?]+)(.*)$", url)
    if not match:
        raise CheckFailure("WEFT_TEST_DATABASE_URL must include a database path segment")
    return f"{match.group(1)}{database}{match.group(3)}"


def iso_utc(value: str) -> str:
    return value.replace(" ", "T") + (".000000Z" if "+00" in value else "")


def session_digest(token: str) -> str:
    return hmac_hex(SESSION_SECRET, "weft-console-session-v1", token)


def scalar(psql: Psql, sql: str) -> str:
    return psql.scalar(sql)


def scrub_hints(psql: Psql, extra: list[str]) -> list[str]:
    hints = list(url_redaction_hints(os.environ.get("WEFT_TEST_DATABASE_URL", "")))
    for value in extra:
        if value:
            hints.append(value)
    return hints


def redact_with(psql: Psql, hints: list[str], text: str) -> str:
    return redact_secrets(psql.redact(text), hints)


class Browser:
    def __init__(self, port: int) -> None:
        self.port = port

    def raw(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers: dict[str, str] = {"Connection": "close"}
        if headers:
            req_headers.update(headers)
        if token is not None:
            req_headers["Cookie"] = f"{SESSION_COOKIE}={token}"
        conn = http.client.HTTPConnection(HOST, self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
            lower = {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()
        return status, lower, data


def wait_ready(client: Browser, proc: subprocess.Popen[bytes], log_path: Path, redact) -> None:
    deadline = time.monotonic() + 20.0
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            raise CheckFailure(f"service exited early with {proc.returncode}; logs: {redact(text)}")
        try:
            status, _, _ = client.raw("GET", "/healthz")
            if status == 200:
                return
            last = f"status={status}"
        except Exception as exc:  # noqa: BLE001 - startup retry
            last = str(exc)
        time.sleep(0.1)
    raise CheckFailure(f"service did not become ready: {redact(last)}")


def build_service(blood: str, binary: Path, redact) -> None:
    build = subprocess.run(
        [blood, "build", "mill.http_service.main", "-o", str(binary)],
        cwd=str(ROOT), env=os.environ.copy(), text=True, capture_output=True, timeout=300,
    )
    if build.returncode != 0:
        raise CheckFailure(f"blood build failed: {redact((build.stderr or build.stdout or '').strip())}")


def service_env(url: str, schema: str, port: int) -> dict[str, str]:
    env = os.environ.copy()
    for key in AUTH_ENV_KEYS:
        env.pop(key, None)
    env.update({
        "WEFT_DATABASE_URL": url,
        "WEFT_DATABASE_SCHEMA": schema,
        "FACTORY_HOOK_TOKEN": HOOK_TOKEN,
        "WEFT_HOOK_WORKSPACE_ID": "ws_console_a",
        "WEFT_HOOK_PROJECT_ID": "proj_a1",
        "WEFT_HOOK_REPO_ID": "repo_a1",
        "WEFT_HOOK_REPO": "Weftsh/console-a1",
        "WEFT_HTTP_PORT": str(port),
        "GITHUB_OAUTH_CLIENT_ID": CLIENT_ID,
        "GITHUB_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
        "WEFT_OAUTH_REDIRECT_URI": f"http://{HOST}:{port}/auth/github/callback",
        "WEFT_SESSION_SECRET": SESSION_SECRET,
        "WEFT_CONSOLE_URL": CONSOLE_URL,
        "WEFT_DEV_LOCAL": "1",
    })
    return env


def assert_forbidden_keys(value: Any) -> bool:
    if isinstance(value, dict):
        for key, inner in value.items():
            if str(key).lower() in FORBIDDEN_KEYS:
                return False
            if not assert_forbidden_keys(inner):
                return False
        return True
    if isinstance(value, list):
        return all(assert_forbidden_keys(item) for item in value)
    return True


def job_dict(
    job_id: str,
    *,
    project_id: str,
    repo_id: str,
    kind: str,
    number: int | None,
    stage: str,
    state: str,
    updated_at: str,
    created_at: str,
    head_sha: str | None = None,
    schedule_slot: str | None = None,
    job_key: str | None = None,
    model: str = "glm-5",
    provider: str = "vercel",
    error_class: str | None = None,
) -> dict[str, Any]:
    return {
        "id": job_id,
        "job_key": job_key if job_key is not None else f"{repo_id}:{kind}:{number if number is not None else schedule_slot}:{stage}:{job_id}",
        "project_id": project_id,
        "repo_id": repo_id,
        "kind": kind,
        "number": number,
        "stage": stage,
        "state": state,
        "head_sha": head_sha,
        "priority": "normal",
        "hold": False,
        "model": model,
        "provider": provider,
        "error_class": error_class,
        "failover_count": 0,
        "created_at": created_at,
        "updated_at": updated_at,
        "queued_at": created_at,
        "started_at": None,
        "finished_at": None,
    }


def member_checks(
    psql: Psql,
    browser: Browser,
    second: Browser,
    log_path: Path,
    record,
    tokens: dict[str, str],
) -> None:
    ws = "ws_members"
    base = f"/api/workspaces/{ws}/members"
    page_path = f"/w/{ws}/members"
    origin = f"http://{HOST}:{browser.port}"
    psql.run(f"""
INSERT INTO workspace (id, name, plan, settings, build_token_ref) VALUES
    ('{ws}', 'Members Workspace', 'hosted', '{{"fixture":"{MARKER_SETTINGS}"}}'::jsonb,
     '{MARKER_SETTINGS}'),
    ('ws_members_other', 'Other Members Workspace', 'hosted', '{{}}'::jsonb, NULL);
INSERT INTO console_user (github_user_id, login) VALUES
    (3001, 'mowner'), (3002, 'madmin'), (3003, 'mmember'), (3004, 'msecond'), (3005, 'moutsider');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at) VALUES
    ('{session_digest(tokens["owner"])}', 3001, now() + interval '1 day'),
    ('{session_digest(tokens["admin"])}', 3002, now() + interval '1 day'),
    ('{session_digest(tokens["member"])}', 3003, now() + interval '1 day'),
    ('{session_digest(tokens["second"])}', 3004, now() + interval '1 day'),
    ('{session_digest(tokens["outsider"])}', 3005, now() + interval '1 day');
INSERT INTO workspace_member (workspace_id, github_user_id, role, created_at) VALUES
    ('{ws}', 3001, 'owner', '2026-01-01 00:00:00+00'),
    ('{ws}', 3003, 'member', '2026-01-02 00:00:00+00'),
    ('{ws}', 3002, 'admin', '2026-01-02 00:00:00+00'),
    ('{ws}', 3004, 'member', '2026-01-01 12:00:00.5+00'),
    ('ws_members_other', 3005, 'owner', '2026-01-01 00:00:00+00'),
    ('ws_members_other', 3003, 'member', '2026-01-01 00:00:00+00');
INSERT INTO workspace_billing (workspace_id, stripe_customer_id, stripe_subscription_id, plan,
    server_quantity, status, current_period_end, cancel_at_period_end, last_event_created) VALUES
    ('{ws}', 'cus_MEMBERSMARKER', 'sub_MEMBERSMARKER', 'hosted', 1, 'active',
     '2027-01-30 00:00:00+00', false, 1);
""")

    def call(method, path, who, *, body=None, req_origin=origin, content_type="application/json",
             client=browser):
        headers = {}
        if req_origin == origin:
            req_origin = f"http://{HOST}:{client.port}"
        if req_origin is not None:
            headers["Origin"] = req_origin
        if content_type is not None and body is not None:
            headers["Content-Type"] = content_type
        token = tokens.get(who, who) if who is not None else None
        return client.raw(method, path, token=token, headers=headers, body=body)

    def parsed(raw: bytes):
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            return None

    def safe(headers) -> bool:
        return (headers.get("cache-control") == "no-store"
                and headers.get("x-content-type-options") == "nosniff")

    def role_body(role: str) -> bytes:
        return json.dumps({"role": role}).encode()

    def state() -> str:
        return psql.scalar(
            "SELECT string_agg(github_user_id || ':' || role, ',' ORDER BY github_user_id) "
            f"FROM workspace_member WHERE workspace_id = '{ws}';"
        )

    def owners() -> str:
        return psql.scalar(
            f"SELECT count(*) FROM workspace_member WHERE workspace_id = '{ws}' AND role = 'owner';"
        )

    def ensure_owners(*ids: int) -> None:
        created = {3001: "2026-01-01 00:00:00+00", 3004: "2026-01-01 12:00:00.5+00"}
        for user_id in ids:
            psql.run(
                "INSERT INTO workspace_member (workspace_id, github_user_id, role, created_at) "
                f"VALUES ('{ws}', {user_id}, 'owner', '{created[user_id]}') "
                "ON CONFLICT (workspace_id, github_user_id) DO UPDATE SET role = 'owner';"
            )

    initial = state()
    member_path = f"{base}/3003"

    for label, who in (("missing", None), ("invalid", "bad")):
        results = [
            call("GET", base, who),
            call("PATCH", member_path, who, body=role_body("admin")),
            call("DELETE", member_path, who),
        ]
        record(
            all(s_ == 401 and parsed(r) == {"error": "unauthorized"} and safe(h)
                for s_, h, r in results)
            and call("GET", page_path, who)[0] == 401 and state() == initial,
            f"member API and page with {label} session return 401 without changes",
        )

    expected_body = {
        "workspace_id": ws,
        "members": [
            {"github_user_id": i, "login": login, "role": role, "created_at": created}
            for i, login, role, created in (
                ("3001", "mowner", "owner", "2026-01-01T00:00:00.000000Z"),
                ("3004", "msecond", "member", "2026-01-01T12:00:00.500000Z"),
                ("3002", "madmin", "admin", "2026-01-02T00:00:00.000000Z"),
                ("3003", "mmember", "member", "2026-01-02T00:00:00.000000Z"),
            )
        ],
    }
    for who in ("owner", "admin", "member"):
        status, headers, raw = call("GET", base, who)
        record(
            status == 200 and safe(headers) and parsed(raw) == expected_body,
            f"GET members as {who} returns the allowlisted rows in created_at, id order",
        )
    for label, path in (("non-member", base), ("unknown workspace", "/api/workspaces/ws_nope/members")):
        status, headers, raw = call("GET", path, "outsider")
        record(
            status == 404 and parsed(raw) == {"error": "not_found"} and safe(headers),
            f"GET members for {label} is a non-enumerating 404",
        )
    status, headers, raw = call("GET", base + "?limit=1", "owner")
    record(status == 400 and safe(headers), "GET members rejects query parameters")

    for label, bad_origin in (("missing", None), ("foreign", "https://evil.example")):
        results = [
            call("PATCH", member_path, "owner", body=role_body("admin"), req_origin=bad_origin),
            call("DELETE", member_path, "owner", req_origin=bad_origin),
        ]
        record(
            all(s_ == 403 and safe(h) for s_, h, _ in results) and state() == initial,
            f"PATCH/DELETE with {label} Origin are 403 without changes",
        )
    for who, want in (("admin", 403), ("member", 403), ("outsider", 404)):
        results = [
            call("PATCH", member_path, who, body=role_body("owner")),
            call("DELETE", member_path, who),
        ]
        record(
            all(s_ == want and safe(h) for s_, h, _ in results) and state() == initial,
            f"PATCH/DELETE as {who} are {want} without changes",
        )
    bad_bodies = [
        b"", b"{}", b"[]", b"nope", role_body("root"), b'{"role":1}',
        b'{"role":"admin","plan":"x"}', b'{"role":"admin","role":"owner"}',
    ]
    results = [call("PATCH", member_path, "owner", body=b) for b in bad_bodies]
    record(
        all(s_ == 400 and safe(h) for s_, h, _ in results) and state() == initial,
        "PATCH rejects malformed, unknown, duplicate and invalid role bodies with 400",
    )
    wrong_type = call("PATCH", member_path, "owner", body=role_body("admin"), content_type="text/plain")
    oversize = call("PATCH", member_path, "owner", body=role_body("admin") + b" " * 9000)
    record(
        wrong_type[0] == 415 and oversize[0] == 413 and safe(wrong_type[1]) and safe(oversize[1])
        and state() == initial,
        "PATCH requires bounded application/json",
    )
    for target in ("3005", "99999", "0", "03003", "abc", "9223372036854775808"):
        results = [
            call("PATCH", f"{base}/{target}", "owner", body=role_body("admin")),
            call("DELETE", f"{base}/{target}", "owner"),
        ]
        record(
            all(s_ == 404 and safe(h) for s_, h, _ in results) and state() == initial,
            f"PATCH/DELETE of non-member target {target} is 404 without changes",
        )

    results = [
        call("PATCH", f"{base}/3001", "owner", body=role_body("admin")),
        call("PATCH", f"{base}/3001", "owner", body=role_body("member")),
        call("DELETE", f"{base}/3001", "owner"),
    ]
    record(
        all(s_ == 409 and parsed(r) == {"error": "last_owner"} and safe(h) for s_, h, r in results)
        and state() == initial,
        "demoting or removing the only owner is 409 last_owner",
    )

    status, headers, raw = call("PATCH", member_path, "owner", body=role_body("admin"))
    record(
        status == 200 and safe(headers)
        and parsed(raw) == {"github_user_id": "3003", "login": "mmember", "role": "admin",
                            "created_at": "2026-01-02T00:00:00.000000Z"}
        and "3003:admin" in state(),
        "owner changes a role and receives the allowlisted member",
    )
    promoted = call("PATCH", member_path, "owner", body=role_body("owner"))
    demoted = call("PATCH", f"{base}/3001", "owner", body=role_body("member"))
    record(
        promoted[0] == 200 and demoted[0] == 200 and owners() == "1"
        and call("PATCH", member_path, "owner", body=role_body("member"))[0] == 403,
        "an owner can self-demote once another owner exists and loses owner rights at once",
    )
    ensure_owners(3001)
    psql.run(
        "UPDATE workspace_member SET role = 'member' "
        f"WHERE workspace_id = '{ws}' AND github_user_id = 3003;"
    )

    status, headers, raw = call("DELETE", member_path, "owner")
    kept = psql.scalar(
        "SELECT (SELECT count(*) FROM console_user WHERE github_user_id = 3003) || ':' || "
        "(SELECT count(*) FROM console_login_session WHERE github_user_id = 3003 AND revoked_at IS NULL) "
        "|| ':' || (SELECT string_agg(workspace_id, ',') FROM workspace_member WHERE github_user_id = 3003);"
    )
    record(
        status == 204 and raw == b"" and safe(headers) and "3003:" not in state()
        and kept == "1:1:ws_members_other"
        and call("GET", base, "member")[0] == 404
        and call("DELETE", member_path, "owner")[0] == 404,
        "DELETE removes only the membership, effective immediately",
    )

    ensure_owners(3004)
    removed_self = call("DELETE", f"{base}/3004", "second")
    record(
        removed_self[0] == 204 and owners() == "1" and call("GET", base, "second")[0] == 404,
        "an owner can remove themselves while another owner remains",
    )
    ensure_owners(3004)

    # Deterministic lock check: another transaction holds the workspace row, demotes the other
    # owner and commits; the request must wait and then see that only one owner is left.
    holder = threading.Thread(target=psql.run, args=(
        "BEGIN; "
        f"SELECT id FROM workspace WHERE id = '{ws}' FOR NO KEY UPDATE; "
        "SELECT pg_sleep(3) /* weft-members-lock-holder */; "
        f"UPDATE workspace_member SET role = 'member' WHERE workspace_id = '{ws}' AND github_user_id = 3004; "
        "COMMIT;",
    ))
    holder.start()
    deadline = time.monotonic() + 10.0
    holding = False
    while not holding and time.monotonic() < deadline:
        holding = psql.scalar(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'PgSleep' "
            "AND query LIKE '%weft-members-lock-holder%';"
        ) != "0"
        time.sleep(0.05)
    status, _, raw = call("PATCH", f"{base}/3001", "owner", body=role_body("member"))
    holder.join(timeout=30)
    record(
        holding and status == 409 and parsed(raw) == {"error": "last_owner"} and owners() == "1",
        "a role change waits for the workspace lock and re-reads the owner count",
    )

    def race(first, other) -> list[int]:
        barrier = threading.Barrier(2)
        statuses = [0, 0]

        def run(index: int, args, client: Browser) -> None:
            method, path, who, body = args
            barrier.wait()
            statuses[index] = call(method, path, who, body=body, client=client)[0]

        threads = [
            threading.Thread(target=run, args=(0, first, browser)),
            threading.Thread(target=run, args=(1, other, second)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        return sorted(statuses)

    scenarios = [
        ("self-demotions", [200, 409],
         ("PATCH", f"{base}/3001", "owner", role_body("member")),
         ("PATCH", f"{base}/3004", "second", role_body("member"))),
        ("mutual demotions", [200, 403],
         ("PATCH", f"{base}/3004", "owner", role_body("member")),
         ("PATCH", f"{base}/3001", "second", role_body("member"))),
        ("self-removals", [204, 409],
         ("DELETE", f"{base}/3001", "owner", None),
         ("DELETE", f"{base}/3004", "second", None)),
    ]
    for label, want, first, other in scenarios:
        ok = True
        for _ in range(5):
            ensure_owners(3001, 3004)
            ok = race(first, other) == want and owners() == "1" and ok
        record(ok, f"concurrent {label} across two service processes keep exactly one owner")
    ensure_owners(3001)

    status, headers, raw = call("GET", page_path, "owner")
    owner_page = raw.decode("utf-8", errors="replace")
    record(
        status == 200 and safe(headers)
        and headers.get("content-security-policy") == HTML_CSP
        and '<h1 class="page-heading">Members</h1>' in owner_page
        and f'href="{page_path}"' in owner_page
        and f'data-endpoint="{base}/3002"' in owner_page
        and 'data-member-action="role"' in owner_page
        and 'data-member-action="remove"' in owner_page
        and '<span class="badge">admin</span>' in owner_page
        and "onclick" not in owner_page and "style=" not in owner_page,
        "owner members page renders role words and controls under the strict CSP",
    )
    status, headers, raw = call("GET", page_path, "admin")
    admin_page = raw.decode("utf-8", errors="replace")
    record(
        status == 200 and safe(headers)
        and "Only the workspace owner can change roles or remove members." in admin_page
        and "data-member-action" not in admin_page and "<select" not in admin_page,
        "non-owner members page is read-only",
    )
    record(
        call("GET", page_path, "outsider")[0] == 404
        and call("GET", "/w/ws_nope/members", "owner")[0] == 404
        and call("GET", page_path + "?x=1", "owner")[0] == 400,
        "members page is tenant-scoped and rejects query parameters",
    )
    script = call("GET", "/assets/console.js", None)[2].decode("utf-8")
    record(
        "options.method = 'PATCH';" in script and "options.method = 'DELETE';" in script
        and "innerHTML" not in script and "eval(" not in script,
        "console script carries the member actions without unsafe DOM APIs",
    )

    rendered = owner_page + admin_page + call("GET", base, "owner")[2].decode("utf-8")
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    private = [
        MARKER_SETTINGS, "cus_MEMBERSMARKER", "sub_MEMBERSMARKER",
        *tokens.values(), *(session_digest(t) for t in tokens.values()),
    ]
    record(
        not any(value in rendered for value in private)
        and not any(value in log_text for value in [*private, "mowner", "madmin", ws])
        and all(re.fullmatch(r"weft-http route=\d+ status=\d{3}", line)
                for line in log_text.splitlines() if line.startswith("weft-http route="))
        and all(f"route={route} " in log_text for route in (42, 43, 44, 45)),
        "member responses leak no private values and logs stay route/status only",
    )


def server_form_checks(
    psql: Psql,
    browser: Browser,
    log_path: Path,
    record,
    tokens: dict[str, str],
) -> None:
    ws = "ws_form"
    ws_self = "ws_form_self"
    base = f"/api/workspaces/{ws}/servers"
    page_path = f"/w/{ws}/servers"
    origin = f"http://{HOST}:{browser.port}"
    psql.run(f"""
INSERT INTO workspace (id, name, plan, settings, build_token_ref) VALUES
    ('{ws}', 'Form Workspace', 'hosted', '{{}}'::jsonb, NULL),
    ('{ws_self}', 'Form Self Host', 'self_host', '{{}}'::jsonb, NULL);
INSERT INTO console_user (github_user_id, login) VALUES
    (4001, 'fowner'), (4002, 'fadmin'), (4003, 'fmember'), (4004, 'foutsider');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at) VALUES
    ('{session_digest(tokens["owner"])}', 4001, now() + interval '1 day'),
    ('{session_digest(tokens["admin"])}', 4002, now() + interval '1 day'),
    ('{session_digest(tokens["member"])}', 4003, now() + interval '1 day'),
    ('{session_digest(tokens["outsider"])}', 4004, now() + interval '1 day');
INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('{ws}', 4001, 'owner'), ('{ws}', 4002, 'admin'), ('{ws}', 4003, 'member'),
    ('{ws_self}', 4001, 'owner');
""")

    def page(who, path=page_path):
        status, headers, raw = browser.raw("GET", path, token=tokens.get(who))
        return status, headers, raw.decode("utf-8", errors="replace")

    def register(name, who, *, path=base, req_origin=origin, content_type="application/json"):
        headers = {"Content-Type": content_type}
        if req_origin is not None:
            headers["Origin"] = req_origin
        status, _, raw = browser.raw(
            "POST", path, token=tokens.get(who), headers=headers,
            body=json.dumps({"name": name}).encode(),
        )
        return status, json.loads(raw.decode("utf-8"))

    def rows() -> str:
        return psql.scalar(
            f"SELECT count(*) FROM server WHERE workspace_id IN ('{ws}', '{ws_self}');"
        )

    for who in ("owner", "admin"):
        status, headers, html = page(who)
        record(
            status == 200
            and headers.get("content-security-policy") == HTML_CSP
            and 'id="register-server-form"' in html
            and f'data-endpoint="{base}"' in html
            and '<label for="server-name">Server name</label>' in html
            and "No servers registered." in html
            and "onsubmit" not in html and "style=" not in html,
            f"servers page offers the registration form to the {who} under the strict CSP",
        )
    status, _, html = page("member")
    record(
        status == 200
        and "Only a workspace owner or admin can register servers." in html
        and "data-register-server" not in html and "<form" not in html and "<input" not in html,
        "servers page is read-only for a member",
    )
    record(
        page(None)[0] == 401 and page("outsider")[0] == 404,
        "servers page needs a session and a membership",
    )

    record(
        register("denied", None)[0] == 401
        and register("denied", "member")[0] == 403
        and register("denied", "outsider")[0] == 404
        and register("denied", "owner", req_origin=None)[0] == 403
        and register("denied", "owner", req_origin="https://evil.example")[0] == 403
        and register("denied", "owner", content_type="application/x-www-form-urlencoded")[0] == 415
        and rows() == "0",
        "registration without session, role, same origin or JSON changes nothing",
    )
    record(
        all(register(name, "owner") == (400, {"error": "bad_request"})
            for name in ("", "   ", "x" * 201, "bad\u0007name"))
        and rows() == "0",
        "registration rejects empty, blank, over-long and control-character names",
    )

    hostile = '<img src=x onerror=alert(1)>"&'
    created = register(hostile, "owner")
    _, _, html = page("owner")
    record(
        created[0] == 201
        and "&lt;img src=x onerror=alert(1)&gt;" in html and "<img" not in html
        and '<span class="badge">offline</span>' in html and "<dt>Free</dt><dd>1</dd>" in html,
        "a registered server is listed offline with its hostile name escaped",
    )
    record(
        register(hostile, "owner") == (409, {"error": "server_name_taken"}) and rows() == "1",
        "a duplicate name is 409 server_name_taken without a new row",
    )
    second = register("form-second", "admin")
    record(
        second[0] == 201 and "form-second" in page("member")[2],
        "an admin registration is visible to a member",
    )
    record(
        register("form-third", "owner") == (409, {"error": "server_limit", "limit": 2})
        and rows() == "2",
        "registration past the hosted limit is 409 server_limit without a new row",
    )

    long_name = "\U0001F600" * 200
    status, _ = register(long_name, "owner", path=f"/api/workspaces/{ws_self}/servers")
    record(
        status == 201 and long_name in page("owner", f"/w/{ws_self}/servers")[2],
        "a 200-scalar astral name registers and is listed",
    )

    script = browser.raw("GET", "/assets/console.js")[2].decode("utf-8")
    record(
        all(text in script for text in (
            "data-register-server", "serverErrorMessage", "server_limit", "server_name_taken",
            "window.location.reload();",
        ))
        and "innerHTML" not in script and "eval(" not in script,
        "console script carries the registration glue without unsafe DOM APIs",
    )

    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    record(
        not any(value in log_text for value in (
            *tokens.values(), *(session_digest(t) for t in tokens.values()),
            "form-second", "onerror", "fowner", ws,
        ))
        and all(re.fullmatch(r"weft-http route=\d+ status=\d{3}", line)
                for line in log_text.splitlines() if line.startswith("weft-http route="))
        and "route=41 status=201" in log_text,
        "registration logs stay route/status only",
    )


def intake_checks(
    psql: Psql,
    browser: Browser,
    log_path: Path,
    record,
    tokens: dict[str, str],
) -> None:
    """Console intake configuration; `browser` serves a hook bound to ws_intake/proj_in/repo_in."""
    ws = "ws_intake"
    stage_path = f"/api/workspaces/{ws}/intake/stage"
    models_path = f"/api/workspaces/{ws}/intake/models"
    page_path = f"/w/{ws}/intake"
    origin = f"http://{HOST}:{browser.port}"
    psql.run(f"""
INSERT INTO workspace (id, name, plan) VALUES
    ('{ws}', 'Intake Workspace', 'self_host'), ('ws_intake_other', 'Other Intake', 'self_host');
INSERT INTO project (id, workspace_id, name) VALUES
    ('proj_in', '{ws}', 'Intake project'), ('proj_in2', '{ws}', 'Second project'),
    ('proj_other', 'ws_intake_other', 'Foreign project');
INSERT INTO repository (id, workspace_id, full_name) VALUES
    ('repo_in', '{ws}', 'Weftsh/intake'), ('repo_in2', '{ws}', 'Weftsh/intake-two'),
    ('repo_other', 'ws_intake_other', 'Weftsh/foreign-repo');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('{ws}', 'proj_in', 'repo_in'), ('{ws}', 'proj_in2', 'repo_in2'),
    ('ws_intake_other', 'proj_other', 'repo_other');
INSERT INTO console_user (github_user_id, login) VALUES
    (5001, 'iowner'), (5002, 'iadmin'), (5003, 'imember'), (5004, 'ioutsider');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at) VALUES
    ('{session_digest(tokens["owner"])}', 5001, now() + interval '1 day'),
    ('{session_digest(tokens["admin"])}', 5002, now() + interval '1 day'),
    ('{session_digest(tokens["member"])}', 5003, now() + interval '1 day'),
    ('{session_digest(tokens["outsider"])}', 5004, now() + interval '1 day');
INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('{ws}', 5001, 'owner'), ('{ws}', 5002, 'admin'), ('{ws}', 5003, 'member'),
    ('ws_intake_other', 5004, 'owner');
""")

    def page(who):
        status, headers, raw = browser.raw("GET", page_path, token=tokens.get(who))
        return status, headers, raw.decode("utf-8", errors="replace")

    def put(path, body, who="owner", *, req_origin=origin, content_type="application/json"):
        headers = {"Content-Type": content_type}
        if req_origin is not None:
            headers["Origin"] = req_origin
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        status, _, raw = browser.raw(
            "PUT", path, token=tokens.get(who), headers=headers, body=data,
        )
        try:  # the framework's own 413 is not JSON
            return status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return status, None

    def stage(**changes):
        body = {
            "project_id": "proj_in", "repo_id": "repo_in", "stage": "builder",
            "budget_reserve_micro_usd": "2500000", "max_tokens": "100000",
            "max_time_seconds": "3600", "environment_name": None, "codex_first": False,
        }
        body.update(changes)
        return body

    def models(entries, tier="build", **changes):
        body = {
            "project_id": "proj_in", "repo_id": "repo_in", "tier": tier,
            "models": [
                {"provider": provider, "model": model, "image_input": False}
                for provider, model in entries
            ],
        }
        body.update(changes)
        return body

    def rows() -> str:
        return psql.scalar(
            "SELECT (SELECT count(*) FROM job_intake_config) || ':' || "
            "(SELECT count(*) FROM job_intake_model);"
        )

    def hook(delivery: str, number: int, agent: str):
        payload = {
            "version": 1, "delivery_id": delivery, "repo": "Weftsh/intake", "kind": "issue",
            "number": number, "rule": "build", "agent": agent, "label": "build", "head_sha": "",
            "url": f"https://github.com/Weftsh/intake/issues/{number}",
        }
        status, _, raw = browser.raw(
            "POST", "/api/job-hook", body=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {HOOK_TOKEN}", "Content-Type": "application/json"},
        )
        return status, json.loads(raw.decode("utf-8"))

    def job_payload(job_id: str) -> str:
        return psql.scalar(
            "SELECT concat_ws('|', coalesce(budget_reserve_micro_usd::text, '-'), "
            "coalesce(max_tokens::text, '-'), coalesce(max_time_seconds::text, '-'), "
            "coalesce(environment_name, '-'), coalesce((SELECT string_agg(provider || ':' || model, "
            "',' ORDER BY position) FROM job_model_chain c WHERE c.job_id = job.id), '-')) "
            f"FROM job WHERE id = {sql_literal(job_id)};"
        )

    for who in ("owner", "admin"):
        status, headers, html = page(who)
        record(
            status == 200
            and headers.get("content-security-policy") == HTML_CSP
            and headers.get("cache-control") == "no-store"
            and f'data-endpoint="{stage_path}"' in html
            and f'data-endpoint="{models_path}"' in html
            and 'id="intake-model-row"' in html
            and "Weftsh/intake-two" in html and "foreign-repo" not in html
            and "onsubmit" not in html and "onclick" not in html and "style=" not in html,
            f"intake page offers the {who} forms for this workspace's repos under the strict CSP",
        )
    status, _, html = page("member")
    record(
        status == 200
        and "Only a workspace owner or admin can change intake configuration." in html
        and "Weftsh/intake" in html
        and "data-endpoint" not in html and "<form" not in html and "<input" not in html,
        "intake page is read-only for a member",
    )
    record(
        page(None)[0] == 401 and page("outsider")[0] == 404,
        "intake page needs a session and a membership",
    )

    for path, body in ((stage_path, stage()), (models_path, models([("openai", "m-a")]))):
        record(
            put(path, body, None)[0] == 401
            and put(path, body, "member")[0] == 403
            and put(path, body, "outsider")[0] == 404
            and put(path, body, req_origin=None)[0] == 403
            and put(path, body, req_origin="https://evil.example")[0] == 403
            and put(path, body, content_type="text/plain")[0] == 415
            and put(path, b"x" * 70000)[0] == 413
            and rows() == "0:0",
            f"{path.rsplit('/', 1)[1]} write without session, role, same origin or JSON changes nothing",
        )
    record(
        all(put(stage_path, stage(**changes)) == (400, {"error": code}) for changes, code in (
            ({"budget_reserve_micro_usd": "0"}, "invalid_budget"),
            ({"budget_reserve_micro_usd": "9223372036854775808"}, "invalid_budget"),
            ({"budget_reserve_micro_usd": 5}, "invalid_budget"),
            ({"max_tokens": "2147483648"}, "invalid_max_tokens"),
            ({"max_time_seconds": "-1"}, "invalid_max_time"),
            ({"stage": "nope"}, "invalid_stage"),
            ({"environment_name": "a\u0085b"}, "invalid_environment"),
            ({"workspace_id": ws}, "invalid_request"),
        ))
        and all(put(models_path, body) == (400, {"error": code}) for body, code in (
            (models([("google", "m")]), "invalid_provider"),
            (models([("openai", "")]), "invalid_model"),
            (models([("openai", "m")], tier="utility"), "invalid_tier"),
            (models([("openai", "m"), ("openai", "m")]), "duplicate_model"),
            (models([("openai", f"m{i}") for i in range(65)]), "too_many_models"),
        ))
        and rows() == "0:0",
        "invalid caps, stage, environment, provider, model and tier get fixed codes and write nothing",
    )
    record(
        all(put(path, make(project_id=project, repo_id=repo))[0] == 404
            for path, make in (
                (stage_path, stage),
                (models_path, lambda **kw: models([("openai", "m")], **kw)),
            )
            for project, repo in (
                ("proj_other", "repo_other"), ("proj_in", "repo_other"), ("proj_in", "repo_in2"),
            ))
        and put("/api/workspaces/ws_intake_other/intake/stage",
                stage(project_id="proj_other", repo_id="repo_other"))[0] == 404
        and rows() == "0:0",
        "another tenant's or an unmapped project/repo is 404 and writes nothing",
    )

    before = hook("intake-before", 1, "builder")
    record(
        before[0] == 201 and job_payload(before[1]["job_id"]) == "-|-|-|-|-",
        "an unconfigured repo is accepted without a payload",
    )
    record(
        put(stage_path, stage())[0] == 204
        and ">Incomplete</span>" in page("owner")[2],
        "a saved stage without models is listed as incomplete",
    )
    record(
        put(models_path, models([("openai", "m-b"), ("openai", "m-a")]), "admin")[0] == 204
        and put(stage_path, stage(environment_name="web", max_tokens="5000"), "admin")[0] == 204
        and rows() == "1:2",
        "an admin adds ordered models and updates the stage in place",
    )
    _, _, html = page("member")
    record(
        "$2.500000" in html and "5,000" in html and ">Complete</span>" in html
        and 0 <= html.find("m-b") < html.find("m-a"),
        "a member sees the saved stage and model order",
    )
    after = hook("intake-after", 2, "builder")
    record(
        after[0] == 201
        and job_payload(after[1]["job_id"]) == "2500000|5000|3600|web|openai:m-b,openai:m-a"
        and job_payload(before[1]["job_id"]) == "-|-|-|-|-",
        "a newly configured repo/stage gets its payload through the job hook; old jobs do not change",
    )
    record(
        put(models_path, models([("openai", "m-a")]))[0] == 204 and rows() == "1:1"
        and job_payload(after[1]["job_id"]).endswith("openai:m-b,openai:m-a"),
        "saving a tier replaces its whole list without rewriting accepted jobs",
    )
    record(
        put(stage_path, stage(stage="merger", budget_reserve_micro_usd="7"))[0] == 204
        and job_payload(hook("intake-script", 3, "merger")[1]["job_id"]) == "7|100000|3600|-|-",
        "a configured script stage gets caps and no model chain",
    )
    hostile = '<img src=x onerror=alert(1)>"&'
    record(
        put(models_path, models([("xai", hostile)], tier="judgment"))[0] == 204
        and "&lt;img src=x onerror=alert(1)&gt;" in page("owner")[2]
        and "<img" not in page("owner")[2],
        "a hostile model id is escaped on the page",
    )
    record(
        put(models_path, models([], tier="judgment"))[0] == 204 and rows() == "2:1",
        "an empty list clears a tier",
    )

    script = browser.raw("GET", "/assets/console.js")[2].decode("utf-8")
    record(
        all(text in script for text in (
            "data-intake-stage", "data-intake-models", "intakeErrorMessage", "method: 'PUT'",
            "window.location.reload();",
        ))
        and "innerHTML" not in script and "eval(" not in script,
        "console script carries the intake glue without unsafe DOM APIs",
    )

    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    record(
        not any(value in log_text for value in (
            *tokens.values(), *(session_digest(t) for t in tokens.values()),
            "m-a", "m-b", "onerror", "iowner", ws, HOOK_TOKEN,
        ))
        and "route=47 status=204" in log_text and "route=48 status=204" in log_text,
        "intake configuration logs stay route/status only",
    )


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_console_read.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_console_read_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_console_read_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    proc: subprocess.Popen[bytes] | None = None
    proc_tz: subprocess.Popen[bytes] | None = None
    member_procs: list[subprocess.Popen[bytes]] = []
    tz_db = ""
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    passed = 0
    failed = 0
    hints: list[str] = []

    token_owner = secrets.token_hex(32)
    token_admin = secrets.token_hex(32)
    token_member = secrets.token_hex(32)
    token_b = secrets.token_hex(32)
    token_expired = secrets.token_hex(32)
    token_revoked = secrets.token_hex(32)
    token_many = secrets.token_hex(32)
    token_locale = secrets.token_hex(32)
    token_unicode = secrets.token_hex(32)
    token_web = secrets.token_hex(32)
    hints.extend([
        token_owner, token_admin, token_member, token_b, token_expired, token_revoked,
        token_many, token_locale, token_unicode, token_web,
        CLIENT_SECRET, SESSION_SECRET, HOOK_TOKEN,
        MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
        MARKER_STRIPE_CUSTOMER, MARKER_STRIPE_SUBSCRIPTION, MARKER_CHECKOUT_SESSION,
        UI_WS_NAME, UI_PROJECT_NAME, UI_BUDGET_PROJECT_ID, UI_SERVER_NAME, UI_JOB_STAGE, UI_JOB_KEY,
        UI_RELEASE_VERSION, UI_RELEASE_ERROR, RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
    ])

    now_utc = datetime.now(timezone.utc)
    day1 = (now_utc - timedelta(days=5)).date().isoformat()
    day2 = (now_utc - timedelta(days=4)).date().isoformat()
    day1_ts = f"{day1} 10:00:00+00"
    day1_ts_later = f"{day1} 12:00:00+00"
    day2_ts = f"{day2} 09:00:00+00"

    owners_sha = "a" * 40
    main_jobs = [
        job_dict("job_a_queued", project_id="proj_a1", repo_id="repo_a1", kind="issue", number=1,
                 stage="builder", state="queued", updated_at="2026-12-20 12:09:00+00",
                 created_at="2026-12-20 12:09:00+00"),
        job_dict("job_a_running", project_id="proj_a1", repo_id="repo_a1", kind="pr", number=2,
                 stage="reviewer", state="running", updated_at="2026-12-20 12:08:00+00",
                 created_at="2026-12-20 12:08:00+00", head_sha=owners_sha),
        job_dict("job_a_failed", project_id="proj_a2", repo_id="repo_a3", kind="issue", number=3,
                 stage="fixer", state="failed", updated_at="2026-12-20 12:07:00+00",
                 created_at="2026-12-20 12:07:00+00"),
        job_dict("job_a_timed_out", project_id="proj_a2", repo_id="repo_a3", kind="issue", number=4,
                 stage="builder", state="timed_out", updated_at="2026-12-20 12:06:00+00",
                 created_at="2026-12-20 12:06:00+00"),
        job_dict("job_a_cancelled", project_id="proj_a2", repo_id="repo_a3", kind="issue", number=5,
                 stage="builder", state="cancelled", updated_at="2026-12-20 12:05:00+00",
                 created_at="2026-12-20 12:05:00+00"),
        job_dict("job_a_skipped", project_id="proj_a2", repo_id="repo_a3", kind="issue", number=6,
                 stage="builder", state="skipped", updated_at="2026-12-20 12:04:00+00",
                 created_at="2026-12-20 12:04:00+00"),
        job_dict("job_a_env_failed", project_id="proj_a2", repo_id="repo_a3", kind="issue", number=7,
                 stage="builder", state="environment_failed", updated_at="2026-12-20 12:03:00+00",
                 created_at="2026-12-20 12:03:00+00"),
        job_dict("job_a_leased", project_id="proj_a1", repo_id="repo_a1", kind="issue", number=8,
                 stage="builder", state="leased", updated_at="2026-12-20 12:02:00+00",
                 created_at="2026-12-20 12:02:00+00"),
        job_dict("job_a_succeeded", project_id="proj_a1", repo_id="repo_a1", kind="issue", number=9,
                 stage="builder", state="succeeded", updated_at="2026-12-20 12:01:00+00",
                 created_at="2026-12-20 12:01:00+00"),
    ]

    def insert_job_sql(job: dict[str, Any], workspace: str) -> str:
        number = "NULL" if job["number"] is None else str(job["number"])
        head_sha = "NULL" if job["head_sha"] is None else sql_literal(job["head_sha"])
        error_class = "NULL" if job["error_class"] is None else sql_literal(job["error_class"])
        return (
            "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, "
            "head_sha, state, priority, hold, model, provider, error_class, failover_count, "
            "created_at, updated_at, queued_at) VALUES "
            f"({sql_literal(job['id'])}, {sql_literal(workspace)}, {sql_literal(job['project_id'])}, "
            f"{sql_literal(job['repo_id'])}, {sql_literal(job['job_key'])}, {sql_literal(job['kind'])}, "
            f"{number}, {sql_literal(job['stage'])}, {head_sha}, {sql_literal(job['state'])}, "
            f"'normal', false, {sql_literal(job['model'])}, {sql_literal(job['provider'])}, "
            f"{error_class}, 0, {sql_literal(job['created_at'])}::timestamptz, "
            f"{sql_literal(job['updated_at'])}::timestamptz, {sql_literal(job['created_at'])}::timestamptz);"
        )

    try:
        psql = Psql(url)
        psql.schema = schema
        redact = lambda text: redact_with(psql, hints, text)
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            psql.run(path.read_text(encoding="utf-8"))

        e32 = "é" * 32
        e64 = "é" * 64
        e120 = "é" * 120
        e128 = "é" * 128
        e150 = "é" * 150
        e200 = "é" * 200
        e256 = "é" * 256
        e1024 = "é" * 1024
        unicode_repo_name = "Weftsh/" + e120
        locale_usage = [
            ("Review", "review-model"),
            ("builder", "gpt-4o"),
            ("builder", "gpt-4-mini"),
            ("builder", "gpt-5.1"),
            ("builder", "gpt-5-mini"),
            ("builder", "claude-sonnet-4.1"),
            ("builder", "claude-sonnet-4-5"),
            ("builder", "éclair"),
            ("builder", "zebra"),
        ]
        seed_sql = f"""
INSERT INTO workspace (id, name, plan, settings, build_token_ref) VALUES
    ('ws_console_a', 'Console Workspace A', 'hosted',
     '{{"fixture":"{MARKER_SETTINGS}"}}'::jsonb, '{MARKER_SETTINGS}'),
    ('ws_console_b', 'Console Workspace B', 'hosted', '{{}}'::jsonb, NULL),
    ('ws_console_many', 'Console Workspace Many', 'hosted', '{{}}'::jsonb, NULL),
    ('ws_console_locale', 'Console Workspace Locale', 'hosted', '{{}}'::jsonb, NULL),
    ('ws_console_unicode', 'Console Workspace Unicode', 'hosted', '{{}}'::jsonb, NULL);

INSERT INTO console_user (github_user_id, login) VALUES
    (1001, 'alice'), (1002, 'adminuser'), (1003, 'memberuser'), (2001, 'bob'),
    (2002, 'carol'), (2003, 'erin'), (2004, 'dave');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at) VALUES
    ('{session_digest(token_owner)}', 1001, now() + interval '1 day'),
    ('{session_digest(token_admin)}', 1002, now() + interval '1 day'),
    ('{session_digest(token_member)}', 1003, now() + interval '1 day'),
    ('{session_digest(token_b)}', 2001, now() + interval '1 day'),
    ('{session_digest(token_many)}', 2002, now() + interval '1 day'),
    ('{session_digest(token_locale)}', 2003, now() + interval '1 day'),
    ('{session_digest(token_unicode)}', 2004, now() + interval '1 day');
INSERT INTO console_login_session (session_digest, github_user_id, created_at, expires_at) VALUES
    ('{session_digest(token_expired)}', 1001, now() - interval '2 days', now() - interval '1 hour');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at, revoked_at) VALUES
    ('{session_digest(token_revoked)}', 1001, now() + interval '1 day', now() - interval '1 minute');
INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_console_a', 1001, 'owner'),
    ('ws_console_a', 1002, 'admin'),
    ('ws_console_a', 1003, 'member'),
    ('ws_console_b', 2001, 'owner'),
    ('ws_console_many', 2002, 'owner'),
    ('ws_console_locale', 2003, 'owner'),
    ('ws_console_unicode', 2004, 'owner');

INSERT INTO project (id, workspace_id, name, timezone, model_credential_refs, created_at, updated_at) VALUES
    ('proj_a1', 'ws_console_a', 'Project A1', 'UTC',
     '{{"fixture":"{MARKER_PROJECT_CREDS}"}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('proj_a2', 'ws_console_a', 'Project A2', 'UTC', '{{}}'::jsonb,
     '2026-12-02 00:00:00+00', '2026-12-02 00:00:00+00'),
    ('proj_b1', 'ws_console_b', 'Project B1', 'UTC', '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('proj_many', 'ws_console_many', 'Project Many', 'UTC', '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('proj_locale', 'ws_console_locale', 'Project Locale', 'UTC', '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('proj_unicode', 'ws_console_unicode', {sql_literal(e150)}, 'UTC', '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('proj_unicode_max', 'ws_console_unicode', {sql_literal(e200)}, {sql_literal(e64)}, '{{}}'::jsonb,
     '2026-12-02 00:00:00+00', '2026-12-02 00:00:00+00');

INSERT INTO repository (id, workspace_id, full_name, default_branch, installation_id, metadata, created_at, updated_at) VALUES
    ('repo_a1', 'ws_console_a', 'Weftsh/console-a1', 'main', 'inst-a1',
     '{{"fixture":"{MARKER_REPO_META}"}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('repo_a2', 'ws_console_a', 'Weftsh/console-a2', 'develop', 'inst-a2', '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('repo_a3', 'ws_console_a', 'Weftsh/console-a3', 'main', NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('repo_b1', 'ws_console_b', 'Weftsh/console-b', 'main', NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('repo_many', 'ws_console_many', 'Weftsh/console-many', 'main', NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('repo_locale', 'ws_console_locale', 'Weftsh/locale', 'main', NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00'),
    ('repo_unicode', 'ws_console_unicode', {sql_literal(unicode_repo_name)}, {sql_literal(e200)}, NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00');

INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_console_a', 'proj_a1', 'repo_a1'),
    ('ws_console_a', 'proj_a1', 'repo_a2'),
    ('ws_console_a', 'proj_a2', 'repo_a3'),
    ('ws_console_b', 'proj_b1', 'repo_b1'),
    ('ws_console_many', 'proj_many', 'repo_many'),
    ('ws_console_locale', 'proj_locale', 'repo_locale'),
    ('ws_console_unicode', 'proj_unicode', 'repo_unicode');

INSERT INTO server (id, workspace_id, name, status, channel, delivery_mode, worker_version,
    opencode_image, current_version, previous_version, total_slots, leased_slots,
    reserved_slots, last_heartbeat_at, metadata, created_at, updated_at) VALUES
    ('srv_a_ready', 'ws_console_a', 'worker-a', 'ready', 'stable', 'automatic', '0.0.28',
     'ghcr.io/weft/opencode@sha256:deadbeef', '2026.12.1', '2026.11.1', 4, 1, 1,
     '2026-12-20 12:00:00+00', '{{"fixture":"{MARKER_SERVER_META}"}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-20 12:00:00+00'),
    ('srv_a_error', 'ws_console_a', 'worker-b', 'error', 'canary', 'approve', NULL,
     NULL, NULL, NULL, 2, 3, 0, NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-20 12:00:00+00'),
    ('srv_b_ready', 'ws_console_b', 'worker-c', 'ready', 'stable', 'automatic', NULL,
     NULL, NULL, NULL, 8, 0, 0, NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-20 12:00:00+00'),
    ('srv_locale', 'ws_console_locale', 'worker-locale', 'ready', 'stable', 'automatic', NULL,
     NULL, NULL, NULL, 1, 0, 0, NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-20 12:00:00+00'),
    ('srv_unicode', 'ws_console_unicode', {sql_literal(e200)}, 'ready', 'stable', 'automatic',
     {sql_literal(e64)}, {sql_literal(e128)}, {sql_literal(e64)}, {sql_literal(e32)},
     1, 0, 0, NULL, '{{}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-20 12:00:00+00');
"""
        for job in main_jobs:
            seed_sql += insert_job_sql(job, "ws_console_a") + "\n"
        seed_sql += insert_job_sql(
            job_dict("job_b_one", project_id="proj_b1", repo_id="repo_b1", kind="issue",
                     number=99, stage="builder", state="queued",
                     updated_at="2026-12-20 12:10:00+00", created_at="2026-12-20 12:10:00+00"),
            "ws_console_b",
        ) + "\n"
        seed_sql += insert_job_sql(
            job_dict("job_many", project_id="proj_many", repo_id="repo_many", kind="issue",
                     number=1, stage="builder", state="succeeded",
                     updated_at="2026-12-18 00:00:00+00", created_at="2026-12-18 00:00:00+00"),
            "ws_console_many",
        ) + "\n"
        seed_sql += insert_job_sql(
            job_dict("job_locale", project_id="proj_locale", repo_id="repo_locale", kind="issue",
                     number=1, stage="builder", state="succeeded",
                     updated_at="2026-12-18 00:00:00+00", created_at="2026-12-18 00:00:00+00"),
            "ws_console_locale",
        ) + "\n"
        seed_sql += insert_job_sql(
            job_dict("job_unicode", project_id="proj_unicode", repo_id="repo_unicode", kind="issue",
                     number=1, stage=e128, state="succeeded",
                     updated_at="2026-12-18 00:00:00+00", created_at="2026-12-18 00:00:00+00",
                     job_key=e1024, model=e1024, provider=e1024, error_class=e1024),
            "ws_console_unicode",
        ) + "\n"
        # 55 older terminal jobs in proj_a2 to exercise default-limit 50 and max-limit 200.
        seed_sql += """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, state,
    priority, hold, model, provider, failover_count, created_at, updated_at, queued_at)
SELECT
    'job_a_bulk_' || lpad(i::text, 3, '0'),
    'ws_console_a', 'proj_a2', 'repo_a3',
    'Weftsh/console-a3:issue:' || (100 + i)::text || ':builder:bulk-' || i::text,
    'issue', 100 + i, 'builder', 'succeeded', 'normal', false, 'glm-5', 'vercel', 0,
    TIMESTAMPTZ '2026-12-19 00:00:00+00' + (i || ' minutes')::interval,
    TIMESTAMPTZ '2026-12-19 00:00:00+00' + (i || ' minutes')::interval,
    TIMESTAMPTZ '2026-12-19 00:00:00+00' + (i || ' minutes')::interval
FROM generate_series(1, 55) AS g(i);
"""
        seed_sql += f"""
INSERT INTO job_usage (run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd, billing_kind,
    price_table_version, report_seq, estimated, recorded_at) VALUES
    ('job_a_queued', 1, 'ws_console_a', 'proj_a1', 'repo_a1', 'builder', 'glm-5',
     100, 10, 50, 1000, 'api', 'price-v1', 1, false, {sql_literal(day1_ts)}::timestamptz),
    ('job_a_queued', 1, 'ws_console_a', 'proj_a1', 'repo_a1', 'reviewer', 'opus',
     200, 20, 100, 2000, 'api', 'price-v1', 1, true, {sql_literal(day1_ts_later)}::timestamptz),
    ('job_a_failed', 1, 'ws_console_a', 'proj_a2', 'repo_a3', 'fixer', 'glm-5',
     300, 30, 150, 3000, 'api', 'price-v1', 1, false, {sql_literal(day2_ts)}::timestamptz),
    ('job_a_running', 1, 'ws_console_a', 'proj_a1', 'repo_a1', 'builder', 'glm-5',
     400, 40, 200, 4000, 'api', 'price-v1', 1, false, now() - interval '1 hour'),
    ('job_b_one', 1, 'ws_console_b', 'proj_b1', 'repo_b1', 'builder', 'glm-5',
     900, 90, 450, 9000, 'api', 'price-v1', 1, false, {sql_literal(day1_ts)}::timestamptz);
INSERT INTO job_usage (run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd, billing_kind,
    price_table_version, report_seq, estimated, recorded_at)
SELECT 'job_many', 1, 'ws_console_many', 'proj_many', 'repo_many', 'builder',
    'model-' || lpad(i::text, 3, '0'), 1, 0, 1, 1, 'api', 'price-v1', 1, false,
    TIMESTAMPTZ '2026-12-18 00:00:00+00'
FROM generate_series(1, 205) AS g(i);
"""
        for stage, model in locale_usage:
            seed_sql += f"""
INSERT INTO job_usage (run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd, billing_kind,
    price_table_version, report_seq, estimated, recorded_at) VALUES
    ('job_locale', 1, 'ws_console_locale', 'proj_locale', 'repo_locale',
     {sql_literal(stage)}, {sql_literal(model)}, 1, 0, 1, 1, 'api', 'price-v1', 1, false,
     {sql_literal(day1_ts)}::timestamptz);
"""
        seed_sql += f"""
INSERT INTO job_usage (run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd, billing_kind,
    price_table_version, report_seq, estimated, recorded_at) VALUES
    ('job_unicode', 1, 'ws_console_unicode', 'proj_unicode', 'repo_unicode',
     {sql_literal(e128)}, {sql_literal(e256)}, 1, 0, 1, 1, 'api', 'price-v1', 1, false,
     {sql_literal(day1_ts)}::timestamptz);
"""
        psql.run(seed_sql)
        ui_seed_sql = f"""
INSERT INTO workspace (id, name, plan, settings) VALUES
    ('ws_console_web', {sql_literal(UI_WS_NAME)}, 'hosted', '{{}}'::jsonb);
INSERT INTO console_user (github_user_id, login) VALUES (2005, 'webui');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at) VALUES
    ('{session_digest(token_web)}', 2005, now() + interval '1 day');
INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_console_web', 2005, 'owner'),
    ('ws_console_b', 1003, 'member');
INSERT INTO project (id, workspace_id, name, timezone, model_credential_refs, created_at, updated_at) VALUES
    ('proj_web', 'ws_console_web', {sql_literal(UI_PROJECT_NAME)}, 'UTC',
     '{{"fixture":"{MARKER_PROJECT_CREDS}"}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00');
INSERT INTO repository (id, workspace_id, full_name, default_branch, metadata, created_at, updated_at) VALUES
    ('repo_web', 'ws_console_web', 'Weftsh/webui', 'main', '{{"fixture":"{MARKER_REPO_META}"}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_console_web', 'proj_web', 'repo_web');
INSERT INTO server (id, workspace_id, name, status, channel, delivery_mode, worker_version,
    opencode_image, current_version, previous_version, total_slots, leased_slots,
    reserved_slots, last_heartbeat_at, metadata, created_at, updated_at) VALUES
    ('srv_web', 'ws_console_web', {sql_literal(UI_SERVER_NAME)}, 'ready', 'stable', 'automatic',
     '0.0.28', 'ghcr.io/weft/webui@sha256:feed', '2026.12.2', '2026.11.2',
     3, 1, 0, '2026-12-20 12:00:00+00', '{{"fixture":"{MARKER_SERVER_META}"}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-20 12:00:00+00');
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, state,
    priority, hold, model, provider, failover_count, created_at, updated_at, queued_at) VALUES
    ('job_web', 'ws_console_web', 'proj_web', 'repo_web', {sql_literal(UI_JOB_KEY)}, 'issue', 42,
     {sql_literal(UI_JOB_STAGE)}, 'failed', 'normal', false, {sql_literal(UI_JOB_MODEL)},
     'vercel', 0, '2026-12-20 12:00:00+00', '2026-12-20 12:00:00+00', '2026-12-20 12:00:00+00');
INSERT INTO job_usage (run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd, billing_kind,
    price_table_version, report_seq, estimated, recorded_at) VALUES
    ('job_web', 1, 'ws_console_web', 'proj_web', 'repo_web', {sql_literal(UI_JOB_STAGE)},
     {sql_literal(UI_JOB_MODEL)}, 1000000, 0, 999, 1234567890, 'api', 'price-v1', 1, true,
     {sql_literal(day1_ts)}::timestamptz);
INSERT INTO workspace_billing (workspace_id, stripe_customer_id, stripe_subscription_id, plan,
    server_quantity, status, current_period_end, cancel_at_period_end, last_event_created) VALUES
    ('ws_console_a', '{MARKER_STRIPE_CUSTOMER}', '{MARKER_STRIPE_SUBSCRIPTION}', 'hosted', 2,
     'active', '2027-01-30 00:00:00+00', false, 1);
"""
        psql.run(ui_seed_sql)
        budget_seed_sql = f"""
INSERT INTO project (id, workspace_id, name, timezone, model_credential_refs, created_at, updated_at) VALUES
    ({sql_literal(UI_BUDGET_PROJECT_ID)}, 'ws_console_web', 'Budget Hostile Project', 'UTC',
     '{{"fixture":"{MARKER_PROJECT_CREDS}"}}'::jsonb,
     '2026-12-01 00:00:00+00', '2026-12-01 00:00:00+00');
INSERT INTO budget_period (workspace_id, project_id, window_kind, period_start,
    soft_cap_micro_usd, hard_cap_micro_usd, reserved_micro_usd, spent_micro_usd,
    overrun_micro_usd, has_estimated, hard_stop, gate, created_at, updated_at) VALUES
    ('ws_console_a', 'proj_a1', 'daily', '2026-12-21'::date, 1000000, 2000000, 50000,
     100000, 0, true, false, 'clear', '2026-12-21 09:00:00+00'::timestamptz,
     '2026-12-21 10:00:00+00'::timestamptz),
    ('ws_console_a', 'proj_a1', 'monthly', '2026-12-01'::date, NULL, NULL,
     9007199254740993, 9223372036854775807, 1, false, true, 'paused',
     '2026-12-01 00:00:00+00'::timestamptz, '2026-12-21 10:05:00+00'::timestamptz),
    ('ws_console_a', 'proj_a2', 'daily', '2026-12-20'::date, NULL, NULL, 10, 42, 2,
     false, false, 'acked', '2026-12-20 00:00:00+00'::timestamptz,
     '2026-12-20 11:00:00+00'::timestamptz),
    ('ws_console_a', 'proj_a2', 'monthly', '2026-12-01'::date, 3000000, NULL, 0, 3000000, 5,
     true, false, 'clear', '2026-12-01 00:00:00+00'::timestamptz,
     '2026-12-21 08:00:00+00'::timestamptz),
    ('ws_console_b', 'proj_b1', 'daily', '2026-12-21'::date, 2000000, 4000000, 1000, 2000, 0,
     false, false, 'clear', '2026-12-21 00:00:00+00'::timestamptz,
     '2026-12-21 09:30:00+00'::timestamptz),
    ('ws_console_web', 'proj_web', 'monthly', '2026-12-01'::date, 1000000000, 2000000000,
     250000, 750000, 50000, true, true, 'paused', '2026-12-01 00:00:00+00'::timestamptz,
     '2026-12-21 12:00:00+00'::timestamptz),
    ('ws_console_web', {sql_literal(UI_BUDGET_PROJECT_ID)}, 'daily', '2026-12-21'::date,
     NULL, NULL, 0, 0, 0, false, false, 'clear', '2026-12-21 00:00:00+00'::timestamptz,
     '2026-12-21 12:30:00+00'::timestamptz);
"""
        psql.run(budget_seed_sql)
        release_seed_sql = f"""
INSERT INTO release (id, version, channel, manifest_sha256, opencode_image, worker_version,
    min_compatible_version, changelog, signature, published_at, created_at) VALUES
    ('rel_stable_1', '2026.12.1', 'stable', '{"a" * 64}',
     'ghcr.io/weft/opencode@sha256:relstable1', '0.0.28', '2026.11.0',
     {sql_literal(RELEASE_CHANGELOG_MARKER + "-stable1")},
     {sql_literal(RELEASE_SIGNATURE_MARKER + "-stable1")},
     '2026-12-10 10:00:00+00', '2026-12-10 09:00:00+00'),
    ('rel_stable_2', '2026.12.2', 'stable', '{"b" * 64}',
     'ghcr.io/weft/opencode@sha256:relstable2', '0.0.28', NULL,
     {sql_literal(RELEASE_CHANGELOG_MARKER + "-stable2")},
     {sql_literal(RELEASE_SIGNATURE_MARKER + "-stable2")},
     '2026-12-20 10:00:00+00', '2026-12-20 09:00:00+00'),
    ('rel_canary_1', '2026.12.3-canary', 'canary', '{"c" * 64}',
     'ghcr.io/weft/opencode@sha256:relcanary1', '0.0.28', '2026.12.2',
     {sql_literal(RELEASE_CHANGELOG_MARKER + "-canary1")},
     {sql_literal(RELEASE_SIGNATURE_MARKER + "-canary1")},
     '2026-12-21 10:00:00+00', '2026-12-21 09:00:00+00'),
    ('rel_canary_null', '2026.12.4-canary', 'canary', '{"d" * 64}',
     'ghcr.io/weft/opencode@sha256:relcanarynull', '0.0.28', NULL,
     {sql_literal(RELEASE_CHANGELOG_MARKER + "-canarynull")},
     {sql_literal(RELEASE_SIGNATURE_MARKER + "-canarynull")},
     NULL, '2026-12-22 09:00:00+00'),
    ('rel_web_hostile', {sql_literal(UI_RELEASE_VERSION)}, 'stable', '{"e" * 64}',
     'ghcr.io/weft/opencode@sha256:relweb', '0.0.28', NULL,
     {sql_literal(RELEASE_CHANGELOG_MARKER + "-web")},
     {sql_literal(RELEASE_SIGNATURE_MARKER + "-web")},
     '2026-12-05 10:00:00+00', '2026-12-05 09:00:00+00');
INSERT INTO server (id, workspace_id, name, status, channel, delivery_mode, worker_version,
    opencode_image, current_version, previous_version, total_slots, leased_slots,
    reserved_slots, last_heartbeat_at, metadata, created_at, updated_at) VALUES
    ('srv_many_rel', 'ws_console_many', 'worker-many-rel', 'ready', 'stable', 'automatic',
     '0.0.28', 'ghcr.io/weft/opencode@sha256:manyrel', '2026.12.1', NULL, 1, 0, 0,
     NULL, '{{}}'::jsonb, '2026-12-01 00:00:00+00', '2026-12-20 12:00:00+00');
INSERT INTO server_release (workspace_id, server_id, release_id, channel, delivery_mode,
    status, current_version, previous_version, offered_at, staged_at, activated_at,
    failed_at, error_class, created_at, updated_at) VALUES
    ('ws_console_a', 'srv_a_ready', 'rel_stable_2', 'stable', 'automatic', 'active',
     '2026.12.2', '2026.12.1', '2026-12-20 10:00:00+00', '2026-12-20 10:05:00+00',
     '2026-12-20 10:10:00+00', NULL, NULL, '2026-12-20 10:00:00+00',
     '2026-12-20 10:10:00+00'),
    ('ws_console_a', 'srv_a_ready', 'rel_stable_1', 'stable', 'automatic', 'previous',
     '2026.12.1', NULL, '2026-12-10 10:00:00+00', '2026-12-10 10:05:00+00',
     '2026-12-10 10:10:00+00', NULL, NULL, '2026-12-10 10:00:00+00',
     '2026-12-10 10:10:00+00'),
    ('ws_console_a', 'srv_a_error', 'rel_canary_1', 'canary', 'approve', 'pending',
     NULL, NULL, '2026-12-21 10:00:00+00', NULL, NULL, NULL, NULL,
     '2026-12-21 10:00:00+00', '2026-12-21 10:00:00+00'),
    ('ws_console_a', 'srv_a_error', 'rel_canary_1', 'canary', 'approve', 'failed',
     NULL, NULL, '2026-12-21 11:00:00+00', NULL, NULL, '2026-12-21 11:05:00+00',
     'healthcheck_failed', '2026-12-21 11:00:00+00', '2026-12-21 11:05:00+00'),
    ('ws_console_b', 'srv_b_ready', 'rel_stable_1', 'stable', 'automatic', 'active',
     '2026.12.1', NULL, '2026-12-10 10:00:00+00', '2026-12-10 10:05:00+00',
     '2026-12-10 10:10:00+00', NULL, NULL, '2026-12-10 10:00:00+00',
     '2026-12-10 10:10:00+00'),
    ('ws_console_web', 'srv_web', 'rel_web_hostile', 'stable', 'automatic', 'failed',
     NULL, NULL, '2026-12-05 10:00:00+00', NULL, NULL, '2026-12-05 10:05:00+00',
     {sql_literal(UI_RELEASE_ERROR)}, '2026-12-05 10:00:00+00',
     '2026-12-05 10:05:00+00');
INSERT INTO server_release (workspace_id, server_id, release_id, channel, delivery_mode,
    status, current_version, previous_version, offered_at, staged_at, activated_at,
    failed_at, error_class, created_at, updated_at)
SELECT 'ws_console_many', 'srv_many_rel', 'rel_stable_1', 'stable', 'automatic', 'previous',
    '2026.12.1', NULL, NULL, NULL, NULL, NULL, NULL,
    TIMESTAMPTZ '2026-12-01 00:00:00+00' + (i || ' minutes')::interval,
    TIMESTAMPTZ '2026-12-01 00:00:00+00' + (i || ' minutes')::interval
FROM generate_series(1, 201) AS g(i);
"""
        psql.run(release_seed_sql)

        def record(ok: bool, name: str) -> None:
            nonlocal passed, failed
            if ok:
                passed += 1
            else:
                failed += 1
            print(f"{'PASS' if ok else 'FAIL'} {name}")

        blood = find_blood()
        tmp_dir = tempfile.TemporaryDirectory(prefix="weft-console-read-")
        tmp = Path(tmp_dir.name)
        binary = tmp / "http_service"
        build_service(blood, binary, redact)
        service_port = free_port()
        log_path = tmp / "service.log"
        log_file = log_path.open("wb")
        proc = subprocess.Popen(
            [str(binary)], cwd=str(ROOT),
            env=service_env(url, schema, service_port),
            stdout=subprocess.DEVNULL, stderr=log_file,
        )
        log_file.close()
        browser = Browser(service_port)
        wait_ready(browser, proc, log_path, redact)

        ws_a = "ws_console_a"
        ws_b = "ws_console_b"
        routes = [
            f"/api/workspaces/{ws_a}/projects",
            f"/api/workspaces/{ws_a}/jobs",
            f"/api/workspaces/{ws_a}/servers",
            f"/api/workspaces/{ws_a}/usage",
            f"/api/workspaces/{ws_a}/overview",
            f"/api/workspaces/{ws_a}/budgets",
            f"/api/workspaces/{ws_a}/releases",
        ]

        def get_json(path: str, token: str | None, expected: int = 200) -> tuple[int, dict[str, str], Any, bytes]:
            status, headers, raw = browser.raw("GET", path, token=token)
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else None
            except Exception:  # noqa: BLE001
                parsed = None
            return status, headers, parsed, raw

        # Health metadata-only check.
        status, headers, raw = browser.raw("GET", "/healthz")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff",
            "GET /healthz is ready with metadata-only headers",
        )

        # 401 no/invalid/expired/revoked session on every console read route.
        for path in routes:
            for label, token in (
                ("missing", None),
                ("invalid", "bad"),
                ("expired", token_expired),
                ("revoked", token_revoked),
            ):
                status, headers, body, raw = get_json(path, token)
                record(
                    status == 401 and body == {"error": "unauthorized"}
                    and headers.get("cache-control") == "no-store"
                    and headers.get("x-content-type-options") == "nosniff",
                    f"GET {path} with {label} session returns 401 metadata-only error",
                )

        # Owner/admin/member can all read; member can read every endpoint.
        status, headers, body, _ = get_json(f"/api/workspaces/{ws_a}/overview", token_admin)
        record(status == 200 and headers.get("cache-control") == "no-store"
               and headers.get("x-content-type-options") == "nosniff"
               and isinstance(body, dict) and body.get("projects") == 2,
               "workspace admin can read overview")
        all_member_ok = True
        for path in routes:
            status, headers, _, _ = get_json(path, token_member)
            if status != 200 or headers.get("cache-control") != "no-store" \
                    or headers.get("x-content-type-options") != "nosniff":
                all_member_ok = False
        record(all_member_ok, "workspace member can read projects/jobs/servers/usage/overview/budgets with no-store/nosniff")

        # Non-member/unknown workspace -> non-enumerating 404.
        nonmember_ok = True
        for suffix in ("projects", "jobs", "servers", "usage", "overview", "budgets", "releases"):
            status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/{suffix}", token_b)
            if status != 404 or body != {"error": "not_found"} \
                    or headers.get("cache-control") != "no-store" \
                    or headers.get("x-content-type-options") != "nosniff":
                nonmember_ok = False
            status2, _, body2, raw2 = get_json(f"/api/workspaces/{ws_b}/{suffix}", token_owner)
            if status2 != 404 or body2 != {"error": "not_found"}:
                nonmember_ok = False
            status3, _, body3, _ = get_json(f"/api/workspaces/ws_missing/{suffix}", token_owner)
            if status3 != 404 or body3 != {"error": "not_found"}:
                nonmember_ok = False
        record(nonmember_ok, "non-member/unknown-workspace requests return non-enumerating 404 on all read routes")

        # GET only: POST is not served (404/405) without leaking data.
        status, headers, raw = browser.raw("POST", f"/api/workspaces/{ws_a}/projects", token=token_owner)
        record(
            status in (404, 405) and MARKER_SETTINGS.encode() not in raw and b"proj_a1" not in raw,
            "console read routes are GET-only (POST rejected without data)",
        )

        # Strict query validation.
        bad_queries = [
            f"/api/workspaces/{ws_a}/projects?limit=1",
            f"/api/workspaces/{ws_a}/servers?x=1",
            f"/api/workspaces/{ws_a}/overview?project_id=proj_a1",
            f"/api/workspaces/{ws_a}/jobs?state=bogus",
            f"/api/workspaces/{ws_a}/jobs?limit=0",
            f"/api/workspaces/{ws_a}/jobs?limit=201",
            f"/api/workspaces/{ws_a}/jobs?limit=abc",
            f"/api/workspaces/{ws_a}/jobs?limit=1&limit=2",
            f"/api/workspaces/{ws_a}/jobs?project_id=proj_a1&project_id=proj_a2",
            f"/api/workspaces/{ws_a}/jobs?unknown=1",
            f"/api/workspaces/{ws_a}/jobs?project_id=",
            f"/api/workspaces/{ws_a}/usage?project_id=",
            f"/api/workspaces/{ws_a}/jobs?project_id=bad%0Aid",
            f"/api/workspaces/{ws_a}/jobs?project_id=%ff",
            f"/api/workspaces/{ws_a}/jobs?project_id=bad%C2%85id",
            f"/api/workspaces/{ws_a}/jobs?limit=1&&state=queued",
            f"/api/workspaces/{ws_a}/usage?from=2026-02-30",
            f"/api/workspaces/{ws_a}/usage?from=2026-12-21&to=2026-12-20",
            f"/api/workspaces/{ws_a}/usage?from=2026-12-20&from=2026-12-20",
            f"/api/workspaces/{ws_a}/usage?state=queued",
            f"/api/workspaces/{ws_a}/usage?project_id=proj_a1&unknown=1",
            f"/api/workspaces/{ws_a}/budgets?project_id=",
            f"/api/workspaces/{ws_a}/budgets?project_id=proj_a1&project_id=proj_a2",
            f"/api/workspaces/{ws_a}/budgets?unknown=1",
            f"/api/workspaces/{ws_a}/budgets?limit=1",
            f"/api/workspaces/{ws_a}/budgets?project_id=bad%0Aid",
            f"/api/workspaces/{ws_a}/releases?channel=beta",
            f"/api/workspaces/{ws_a}/releases?channel=",
            f"/api/workspaces/{ws_a}/releases?channel=stable&channel=canary",
            f"/api/workspaces/{ws_a}/releases?channel=bad%0Aid",
            f"/api/workspaces/{ws_a}/releases?channel=%ff",
            f"/api/workspaces/{ws_a}/releases?limit=0",
            f"/api/workspaces/{ws_a}/releases?limit=201",
            f"/api/workspaces/{ws_a}/releases?limit=abc",
            f"/api/workspaces/{ws_a}/releases?limit=1&limit=2",
            f"/api/workspaces/{ws_a}/releases?project_id=proj_a1",
            f"/api/workspaces/{ws_a}/releases?unknown=1",
        ]
        bad_ok = True
        for path in bad_queries:
            status, headers, body, raw = get_json(path, token_owner)
            if status != 400 or body != {"error": "bad_request"} \
                    or headers.get("cache-control") != "no-store" \
                    or headers.get("x-content-type-options") != "nosniff":
                bad_ok = False
        record(bad_ok, "unknown/duplicate/empty/malformed query parameters return strict 400")
        status, _, raw = browser.raw("GET", f"/api/workspaces/{ws_a}/jobs?limit=%ZZ", token=token_owner)
        record(
            status == 400 and len(raw) < 64 and b"proj_" not in raw and b"job_" not in raw,
            "malformed URL escape is rejected 400 at the HTTP boundary without data",
        )

        # Cross-tenant project filters fail closed 404 with no leak.
        for suffix in ("jobs", "usage", "budgets"):
            status, headers, body, raw = get_json(
                f"/api/workspaces/{ws_a}/{suffix}?project_id=proj_b1", token_owner,
            )
            record(
                status == 404 and body == {"error": "not_found"}
                and b"job_b_one" not in raw and b"proj_b1" not in raw,
                f"{suffix} with cross-tenant project_id returns 404 without leak",
            )
            status, _, body, raw = get_json(
                f"/api/workspaces/{ws_a}/{suffix}?project_id=proj_missing", token_owner,
            )
            record(status == 404 and body == {"error": "not_found"} and b"job_" not in raw,
                   f"{suffix} with unknown project_id returns 404 without leak")

        # Projects/repos metadata allowlist.
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/projects", token_owner)
        expected_projects = {
            "workspace_id": ws_a,
            "projects": [
                {
                    "id": "proj_a1",
                    "name": "Project A1",
                    "timezone": "UTC",
                    "repos": [
                        {"id": "repo_a1", "full_name": "Weftsh/console-a1", "default_branch": "main"},
                        {"id": "repo_a2", "full_name": "Weftsh/console-a2", "default_branch": "develop"},
                    ],
                },
                {
                    "id": "proj_a2",
                    "name": "Project A2",
                    "timezone": "UTC",
                    "repos": [
                        {"id": "repo_a3", "full_name": "Weftsh/console-a3", "default_branch": "main"},
                    ],
                },
            ],
        }
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and body == expected_projects and body is not None
            and set(body.keys()) == {"workspace_id", "projects"}
            and all(set(p.keys()) == {"id", "name", "timezone", "repos"} for p in body["projects"])
            and all(set(r.keys()) == {"id", "full_name", "default_branch"}
                    for p in body["projects"] for r in p["repos"])
            and assert_forbidden_keys(body)
            and all(marker.encode() not in raw for marker in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            )),
            "projects response is ordered metadata-only allowlist with repos and no markers",
        )
        status, _, body, raw = get_json(f"/api/workspaces/{ws_b}/projects", token_b)
        record(
            status == 200 and body is not None
            and body.get("workspace_id") == ws_b
            and len(body.get("projects", [])) == 1
            and body["projects"][0]["id"] == "proj_b1"
            and [r["id"] for r in body["projects"][0]["repos"]] == ["repo_b1"]
            and b"ws_console_a" not in raw and b"proj_a1" not in raw,
            "projects for workspace B contain only B projects/repos",
        )

        # Jobs list: allowlist, ordering, filters, limits/cap and tenant scope.
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/jobs", token_owner)
        expected_ids = psql.rows(
            "SELECT id FROM job WHERE workspace_id = 'ws_console_a' "
            "ORDER BY updated_at DESC, created_at DESC, id ASC LIMIT 50;"
        )
        resp_ids = [job["id"] for job in body.get("jobs", [])] if isinstance(body, dict) else []
        job_keys = {
            "id", "job_key", "project_id", "repo_id", "kind", "number", "stage", "state",
            "head_sha", "priority", "hold", "model", "provider", "error_class",
            "failover_count", "created_at", "updated_at", "queued_at", "started_at", "finished_at",
        }
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict)
            and set(body.keys()) == {"workspace_id", "project_id", "state", "limit", "jobs"}
            and body["workspace_id"] == ws_a and body["project_id"] is None
            and body["state"] is None and body["limit"] == 50
            and len(resp_ids) == 50 and resp_ids == expected_ids
            and all(set(job.keys()) == job_keys for job in body["jobs"])
            and all(job["project_id"] in ("proj_a1", "proj_a2") for job in body["jobs"])
            and "job_b_one" not in raw.decode("utf-8", errors="replace")
            and assert_forbidden_keys(body),
            "jobs default limit returns 50 newest workspace jobs in deterministic order with allowlisted metadata",
        )
        status, _, body, raw = get_json(f"/api/workspaces/{ws_a}/jobs?limit=200", token_owner)
        record(
            status == 200 and isinstance(body, dict) and len(body.get("jobs", [])) == 64
            and body.get("limit") == 200
            and "job_b_one" not in raw.decode("utf-8", errors="replace"),
            "jobs limit=200 returns all 64 workspace jobs and no cross-workload rows",
        )
        status, _, body, _ = get_json(f"/api/workspaces/{ws_a}/jobs?limit=1", token_owner)
        record(status == 200 and len(body.get("jobs", [])) == 1 and body["jobs"][0]["id"] == "job_a_queued",
               "jobs limit=1 returns the newest job")
        status, _, body, _ = get_json(
            f"/api/workspaces/{ws_a}/jobs?project_id=proj_a1&limit=200", token_owner,
        )
        record(
            status == 200 and body.get("project_id") == "proj_a1"
            and [j["id"] for j in body.get("jobs", [])] == [
                "job_a_queued", "job_a_running", "job_a_leased", "job_a_succeeded",
            ],
            "jobs project_id filter is workspace/project scoped and ordered",
        )
        status, _, body, _ = get_json(f"/api/workspaces/{ws_a}/jobs?state=failed", token_owner)
        record(
            status == 200 and body.get("state") == "failed"
            and [j["id"] for j in body.get("jobs", [])] == ["job_a_failed"],
            "jobs state filter returns only failed workspace jobs",
        )
        status, _, body, _ = get_json(
            f"/api/workspaces/{ws_a}/jobs?project_id=proj_a2&state=succeeded&limit=200", token_owner,
        )
        record(
            status == 200 and len(body.get("jobs", [])) == 55
            and all(j["project_id"] == "proj_a2" and j["state"] == "succeeded"
                    and j["id"].startswith("job_a_bulk_") for j in body["jobs"]),
            "jobs project_id+state combined filter returns only matching rows",
        )
        status, _, body, _ = get_json(
            f"/api/workspaces/{ws_a}/jobs?project_id=proj_a1&state=failed", token_owner,
        )
        record(status == 200 and body.get("jobs") == [], "jobs combined filter with no match returns empty list")

        # Servers metadata allowlist and computed occupancy.
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/servers", token_owner)
        expected_servers = [
            {
                "id": "srv_a_ready", "name": "worker-a", "status": "ready", "channel": "stable",
                "delivery_mode": "automatic", "worker_version": "0.0.28",
                "opencode_image": "ghcr.io/weft/opencode@sha256:deadbeef",
                "current_version": "2026.12.1", "previous_version": "2026.11.1",
                "total_slots": 4, "leased_slots": 1, "reserved_slots": 1, "free_slots": 3,
                "last_heartbeat_at": "2026-12-20 12:00:00+00",
                "created_at": "2026-12-01 00:00:00+00", "updated_at": "2026-12-20 12:00:00+00",
            },
            {
                "id": "srv_a_error", "name": "worker-b", "status": "error", "channel": "canary",
                "delivery_mode": "approve", "worker_version": None, "opencode_image": None,
                "current_version": None, "previous_version": None,
                "total_slots": 2, "leased_slots": 3, "reserved_slots": 0, "free_slots": 0,
                "last_heartbeat_at": None,
                "created_at": "2026-12-01 00:00:00+00", "updated_at": "2026-12-20 12:00:00+00",
            },
        ]
        server_keys = {
            "id", "name", "status", "channel", "delivery_mode", "worker_version",
            "opencode_image", "current_version", "previous_version", "total_slots",
            "leased_slots", "reserved_slots", "free_slots", "last_heartbeat_at",
            "created_at", "updated_at",
        }
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict) and set(body.keys()) == {"workspace_id", "servers"}
            and body["workspace_id"] == ws_a and body["servers"] == expected_servers
            and all(set(s.keys()) == server_keys for s in body["servers"])
            and assert_forbidden_keys(body)
            and MARKER_SERVER_META.encode() not in raw
            and b"token_ref" not in raw and b"metadata" not in raw,
            "servers response is sorted explicit metadata with computed free_slots and no metadata/token refs",
        )
        status, _, body, raw = get_json(f"/api/workspaces/{ws_b}/servers", token_b)
        record(
            status == 200 and isinstance(body, dict) and len(body.get("servers", [])) == 1
            and body["servers"][0]["id"] == "srv_b_ready" and body["servers"][0]["free_slots"] == 8
            and b"srv_a" not in raw,
            "servers for workspace B contain only B server",
        )

        # Usage aggregation: totals/breakdown/date/project scoping and no cross-tenant leak.
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/usage", token_owner)
        expected_totals = {
            "input_tokens": "1000", "cached_tokens": "100", "output_tokens": "500",
            "cost_micro_usd": "10000", "estimated": True, "records": 4,
        }
        expected_breakdown = [
            {
                "project_id": "proj_a1", "stage": "builder", "model": "glm-5",
                "input_tokens": "500", "cached_tokens": "50", "output_tokens": "250",
                "cost_micro_usd": "5000", "estimated": False,
            },
            {
                "project_id": "proj_a1", "stage": "reviewer", "model": "opus",
                "input_tokens": "200", "cached_tokens": "20", "output_tokens": "100",
                "cost_micro_usd": "2000", "estimated": True,
            },
            {
                "project_id": "proj_a2", "stage": "fixer", "model": "glm-5",
                "input_tokens": "300", "cached_tokens": "30", "output_tokens": "150",
                "cost_micro_usd": "3000", "estimated": False,
            },
        ]
        breakdown_keys = {
            "project_id", "stage", "model", "input_tokens", "cached_tokens",
            "output_tokens", "cost_micro_usd", "estimated",
        }
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict)
            and set(body.keys()) == {
                "workspace_id", "project_id", "from", "to", "totals",
                "breakdown", "breakdown_limit", "breakdown_truncated",
            }
            and body["workspace_id"] == ws_a and body["project_id"] is None
            and body["from"] is None and body["to"] is None
            and body["totals"] == expected_totals
            and body["breakdown"] == expected_breakdown
            and body["breakdown_limit"] == 200 and body["breakdown_truncated"] is False
            and all(set(row.keys()) == breakdown_keys for row in body["breakdown"])
            and all(isinstance(body["totals"][k], str) and body["totals"][k].isdigit()
                    for k in ("input_tokens", "cached_tokens", "output_tokens", "cost_micro_usd"))
            and all(isinstance(row[k], str) and row[k].isdigit()
                    for row in body["breakdown"]
                    for k in ("input_tokens", "cached_tokens", "output_tokens", "cost_micro_usd"))
            and assert_forbidden_keys(body)
            and b"ws_console_b" not in raw and b"job_b_one" not in raw
            and b"9000" not in raw,
            "usage returns exact integer-string totals and deterministic bounded breakdown scoped to workspace A",
        )
        status, _, body, _ = get_json(
            f"/api/workspaces/{ws_a}/usage?project_id=proj_a1", token_owner,
        )
        record(
            status == 200 and body.get("project_id") == "proj_a1"
            and body.get("totals") == {
                "input_tokens": "700", "cached_tokens": "70", "output_tokens": "350",
                "cost_micro_usd": "7000", "estimated": True, "records": 3,
            }
            and [row["stage"] for row in body.get("breakdown", [])] == ["builder", "reviewer"],
            "usage project_id filter scopes totals and breakdown",
        )
        status, _, body, _ = get_json(
            f"/api/workspaces/{ws_a}/usage?from={day1}&to={day1}", token_owner,
        )
        record(
            status == 200 and body.get("from") == day1 and body.get("to") == day1
            and body.get("totals") == {
                "input_tokens": "300", "cached_tokens": "30", "output_tokens": "150",
                "cost_micro_usd": "3000", "estimated": True, "records": 2,
            }
            and len(body.get("breakdown", [])) == 2,
            "usage UTC date-range filter is inclusive and excludes workspace B rows on the same date",
        )
        status, _, body, _ = get_json(
            f"/api/workspaces/{ws_a}/usage?project_id=proj_a2&from={day1}&to={day2}", token_owner,
        )
        record(
            status == 200 and body.get("totals") == {
                "input_tokens": "300", "cached_tokens": "30", "output_tokens": "150",
                "cost_micro_usd": "3000", "estimated": False, "records": 1,
            }
            and body.get("breakdown") == [expected_breakdown[2]],
            "usage project_id+date filter returns only matching project rows",
        )
        status, _, body, _ = get_json(
            f"/api/workspaces/{ws_a}/usage?from=2030-01-01&to=2030-01-02", token_owner,
        )
        record(
            status == 200 and body.get("totals") == {
                "input_tokens": "0", "cached_tokens": "0", "output_tokens": "0",
                "cost_micro_usd": "0", "estimated": False, "records": 0,
            } and body.get("breakdown") == [] and body.get("breakdown_truncated") is False,
            "usage empty date range returns zero digit-string totals and empty breakdown",
        )
        status, _, body, raw = get_json(f"/api/workspaces/{ws_b}/usage", token_b)
        record(
            status == 200 and body is not None
            and body.get("totals") == {
                "input_tokens": "900", "cached_tokens": "90", "output_tokens": "450",
                "cost_micro_usd": "9000", "estimated": False, "records": 1,
            }
            and len(body.get("breakdown", [])) == 1
            and body["breakdown"][0]["project_id"] == "proj_b1"
            and b"proj_a1" not in raw and b"10000" not in raw,
            "usage for workspace B contains only B totals/breakdown",
        )
        status, headers, body, raw = get_json(
            "/api/workspaces/ws_console_many/usage", token_many,
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and isinstance(body, dict)
            and body.get("totals") == {
                "input_tokens": "205", "cached_tokens": "0", "output_tokens": "205",
                "cost_micro_usd": "205", "estimated": False, "records": 205,
            }
            and len(body.get("breakdown", [])) == 200
            and body.get("breakdown_limit") == 200
            and body.get("breakdown_truncated") is True
            and body["breakdown"][0]["model"] == "model-001"
            and body["breakdown"][199]["model"] == "model-200"
            and assert_forbidden_keys(body)
            and len(raw) < 4096 * 20,
            "usage breakdown is bounded to 200 rows with a truncation flag",
        )

        # Locale-sensitive ordering regression: COLLATE "C" byte order matches validator byte order.
        status, headers, body, raw = get_json("/api/workspaces/ws_console_locale/usage", token_locale)
        expected_locale = [
            ("Review", "review-model"),
            ("builder", "claude-sonnet-4-5"),
            ("builder", "claude-sonnet-4.1"),
            ("builder", "gpt-4-mini"),
            ("builder", "gpt-4o"),
            ("builder", "gpt-5-mini"),
            ("builder", "gpt-5.1"),
            ("builder", "zebra"),
            ("builder", "éclair"),
        ]
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and isinstance(body, dict)
            and body.get("totals") == {
                "input_tokens": "9", "cached_tokens": "0", "output_tokens": "9",
                "cost_micro_usd": "9", "estimated": False, "records": 9,
            }
            and [(row["stage"], row["model"]) for row in body.get("breakdown", [])] == expected_locale
            and assert_forbidden_keys(body),
            "usage breakdown uses COLLATE C byte order matching validator on locale-sensitive names",
        )

        # Multibyte schema-valid metadata at/near PostgreSQL character bounds must not 503.
        status, _, body, raw = get_json("/api/workspaces/ws_console_unicode/projects", token_unicode)
        record(
            status == 200 and isinstance(body, dict) and len(body.get("projects", [])) == 2
            and body["projects"][0]["id"] == "proj_unicode"
            and body["projects"][0]["name"] == e150
            and body["projects"][0]["repos"] == [{
                "id": "repo_unicode", "full_name": unicode_repo_name, "default_branch": e200,
            }]
            and body["projects"][1]["id"] == "proj_unicode_max"
            and body["projects"][1]["name"] == e200
            and body["projects"][1]["timezone"] == e64
            and body["projects"][1]["repos"] == []
            and assert_forbidden_keys(body),
            "projects accept multibyte names/timezone/repo/branch near PostgreSQL character bounds",
        )
        status, _, body, raw = get_json(
            "/api/workspaces/ws_console_unicode/jobs?project_id=proj_unicode", token_unicode,
        )
        record(
            status == 200 and isinstance(body, dict) and len(body.get("jobs", [])) == 1
            and body["jobs"][0]["job_key"] == e1024
            and body["jobs"][0]["stage"] == e128
            and body["jobs"][0]["model"] == e1024
            and body["jobs"][0]["provider"] == e1024
            and body["jobs"][0]["error_class"] == e1024
            and assert_forbidden_keys(body),
            "jobs accept multibyte job_key/stage/model/provider/error_class near bounds",
        )
        status, _, body, raw = get_json("/api/workspaces/ws_console_unicode/servers", token_unicode)
        record(
            status == 200 and isinstance(body, dict) and len(body.get("servers", [])) == 1
            and body["servers"][0]["id"] == "srv_unicode"
            and body["servers"][0]["name"] == e200
            and body["servers"][0]["worker_version"] == e64
            and body["servers"][0]["opencode_image"] == e128
            and body["servers"][0]["current_version"] == e64
            and body["servers"][0]["previous_version"] == e32
            and body["servers"][0]["free_slots"] == 1
            and assert_forbidden_keys(body),
            "servers accept multibyte name/version/image metadata near bounds",
        )
        status, _, body, raw = get_json("/api/workspaces/ws_console_unicode/usage", token_unicode)
        record(
            status == 200 and isinstance(body, dict)
            and body.get("totals") == {
                "input_tokens": "1", "cached_tokens": "0", "output_tokens": "1",
                "cost_micro_usd": "1", "estimated": False, "records": 1,
            }
            and body.get("breakdown") == [{
                "project_id": "proj_unicode", "stage": e128, "model": e256,
                "input_tokens": "1", "cached_tokens": "0", "output_tokens": "1",
                "cost_micro_usd": "1", "estimated": False,
            }]
            and assert_forbidden_keys(body),
            "usage accepts multibyte stage/model near PostgreSQL character bounds",
        )
        status, _, body, raw = get_json("/api/workspaces/ws_console_unicode/overview", token_unicode)
        record(
            status == 200 and isinstance(body, dict)
            and body.get("workspace_id") == "ws_console_unicode"
            and body.get("projects") == 2
            and body.get("servers") == {
                "total": 1, "total_slots": 1, "leased_slots": 0, "reserved_slots": 0,
            }
            and body.get("jobs_total") == 1
            and body.get("usage_all_time", {}).get("records") == 1
            and assert_forbidden_keys(body),
            "overview succeeds for multibyte workspace metadata",
        )

        # Overview counts and metadata-only shape.
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/overview", token_owner)
        expected_states = [
            {"state": "queued", "count": 1},
            {"state": "leased", "count": 1},
            {"state": "running", "count": 1},
            {"state": "succeeded", "count": 56},
            {"state": "failed", "count": 1},
            {"state": "timed_out", "count": 1},
            {"state": "cancelled", "count": 1},
            {"state": "skipped", "count": 1},
            {"state": "environment_failed", "count": 1},
        ]
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict)
            and set(body.keys()) == {
                "workspace_id", "projects", "servers", "jobs_total", "jobs_by_state",
                "usage_all_time", "usage_last_24h",
            }
            and body["workspace_id"] == ws_a and body["projects"] == 2
            and body["servers"] == {
                "total": 2, "total_slots": 6, "leased_slots": 4, "reserved_slots": 1,
            }
            and body["jobs_total"] == 64 and body["jobs_by_state"] == expected_states
            and body["usage_all_time"] == expected_totals
            and body["usage_last_24h"] == {
                "input_tokens": "400", "cached_tokens": "40", "output_tokens": "200",
                "cost_micro_usd": "4000", "estimated": False, "records": 1,
            }
            and assert_forbidden_keys(body)
            and all(marker.encode() not in raw for marker in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            )),
            "overview returns deterministic project/server/job-state counts and all-time plus 24h usage",
        )
        status, _, body, raw = get_json(f"/api/workspaces/{ws_b}/overview", token_b)
        record(
            status == 200 and body is not None
            and body.get("workspace_id") == ws_b and body.get("projects") == 1
            and body.get("servers") == {
                "total": 1, "total_slots": 8, "leased_slots": 0, "reserved_slots": 0,
            }
            and body.get("jobs_total") == 1
            and body.get("jobs_by_state") == [{"state": "queued", "count": 1}]
            and body.get("usage_all_time") == {
                "input_tokens": "900", "cached_tokens": "90", "output_tokens": "450",
                "cost_micro_usd": "9000", "estimated": False, "records": 1,
            }
            and body.get("usage_last_24h") == {
                "input_tokens": "0", "cached_tokens": "0", "output_tokens": "0",
                "cost_micro_usd": "0", "estimated": False, "records": 0,
            }
            and b"ws_console_a" not in raw and b"proj_a1" not in raw,
            "overview for workspace B contains only B counts/usage",
        )

        # Budget-state metadata read API: explicit allowlist, exact integer decimal strings,
        # deterministic order, caps/uncapped, gate/hard_stop/estimated flags and tenant scope.
        budget_keys = {
            "workspace_id", "project_id", "window_kind", "period_start",
            "soft_cap_micro_usd", "hard_cap_micro_usd", "reserved_micro_usd",
            "spent_micro_usd", "overrun_micro_usd", "has_estimated", "hard_stop",
            "gate", "updated_at",
        }
        budget_money_keys = (
            "soft_cap_micro_usd", "hard_cap_micro_usd", "reserved_micro_usd",
            "spent_micro_usd", "overrun_micro_usd",
        )
        expected_a_budgets = [
            {
                "workspace_id": ws_a, "project_id": "proj_a1", "window_kind": "daily",
                "period_start": "2026-12-21", "soft_cap_micro_usd": "1000000",
                "hard_cap_micro_usd": "2000000", "reserved_micro_usd": "50000",
                "spent_micro_usd": "100000", "overrun_micro_usd": "0",
                "has_estimated": True, "hard_stop": False, "gate": "clear",
                "updated_at": "2026-12-21 10:00:00+00",
            },
            {
                "workspace_id": ws_a, "project_id": "proj_a1", "window_kind": "monthly",
                "period_start": "2026-12-01", "soft_cap_micro_usd": None,
                "hard_cap_micro_usd": None, "reserved_micro_usd": "9007199254740993",
                "spent_micro_usd": "9223372036854775807", "overrun_micro_usd": "1",
                "has_estimated": False, "hard_stop": True, "gate": "paused",
                "updated_at": "2026-12-21 10:05:00+00",
            },
            {
                "workspace_id": ws_a, "project_id": "proj_a2", "window_kind": "daily",
                "period_start": "2026-12-20", "soft_cap_micro_usd": None,
                "hard_cap_micro_usd": None, "reserved_micro_usd": "10",
                "spent_micro_usd": "42", "overrun_micro_usd": "2",
                "has_estimated": False, "hard_stop": False, "gate": "acked",
                "updated_at": "2026-12-20 11:00:00+00",
            },
            {
                "workspace_id": ws_a, "project_id": "proj_a2", "window_kind": "monthly",
                "period_start": "2026-12-01", "soft_cap_micro_usd": "3000000",
                "hard_cap_micro_usd": None, "reserved_micro_usd": "0",
                "spent_micro_usd": "3000000", "overrun_micro_usd": "5",
                "has_estimated": True, "hard_stop": False, "gate": "clear",
                "updated_at": "2026-12-21 08:00:00+00",
            },
        ]
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/budgets", token_owner)
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict)
            and set(body.keys()) == {"workspace_id", "project_id", "budgets"}
            and body["workspace_id"] == ws_a and body["project_id"] is None
            and body["budgets"] == expected_a_budgets
            and all(set(row.keys()) == budget_keys for row in body["budgets"])
            and all(
                row[key] is None or (isinstance(row[key], str) and row[key].isdigit())
                for row in body["budgets"] for key in budget_money_keys
            )
            and assert_forbidden_keys(body)
            and b"\"spent_micro_usd\":\"9223372036854775807\"" in raw
            and b"\"reserved_micro_usd\":\"9007199254740993\"" in raw
            and b"created_at" not in raw and b"budget_reservation" not in raw
            and all(marker.encode() not in raw for marker in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            )),
            "budgets response is ordered metadata-only allowlist with exact strings, caps and flags",
        )
        budget_bad_queries = [
            f"/api/workspaces/{ws_a}/budgets?project_id=",
            f"/api/workspaces/{ws_a}/budgets?project_id=proj_a1&project_id=proj_a2",
            f"/api/workspaces/{ws_a}/budgets?unknown=1",
            f"/api/workspaces/{ws_a}/budgets?limit=1",
            f"/api/workspaces/{ws_a}/budgets?project_id=bad%0Aid",
            f"/api/workspaces/{ws_a}/budgets?project_id=%ff",
        ]
        budget_strict_ok = True
        for path in budget_bad_queries:
            status, headers, body, raw = get_json(path, token_owner)
            if (
                status != 400 or body != {"error": "bad_request"}
                or headers.get("cache-control") != "no-store"
                or headers.get("x-content-type-options") != "nosniff"
                or b"proj_" in raw or b"9223372036854775807" in raw
            ):
                budget_strict_ok = False
        record(budget_strict_ok, "budgets API rejects unknown/duplicate/empty/malformed query parameters with strict 400")
        status, headers, body, raw = get_json(
            f"/api/workspaces/{ws_a}/budgets?project_id=proj_a1", token_owner,
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict) and body.get("project_id") == "proj_a1"
            and body.get("budgets") == expected_a_budgets[:2]
            and all(row["project_id"] == "proj_a1" for row in body.get("budgets", []))
            and b"proj_a2" not in raw and b"9223372036854775807" in raw
            and assert_forbidden_keys(body),
            "budgets project_id filter scopes rows to that workspace project",
        )
        expected_b_budgets = [{
            "workspace_id": ws_b, "project_id": "proj_b1", "window_kind": "daily",
            "period_start": "2026-12-21", "soft_cap_micro_usd": "2000000",
            "hard_cap_micro_usd": "4000000", "reserved_micro_usd": "1000",
            "spent_micro_usd": "2000", "overrun_micro_usd": "0",
            "has_estimated": False, "hard_stop": False, "gate": "clear",
            "updated_at": "2026-12-21 09:30:00+00",
        }]
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_b}/budgets", token_b)
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict) and body.get("workspace_id") == ws_b
            and body.get("project_id") is None and body.get("budgets") == expected_b_budgets
            and b"ws_console_a" not in raw and b"proj_a1" not in raw
            and b"9223372036854775807" not in raw and assert_forbidden_keys(body),
            "budgets for workspace B contain only B rows with exact strings",
        )

        # Releases/updates metadata read API: global product release metadata allowlist (no
        # changelog/signature/JSONB), workspace-scoped server rollout rows, deterministic
        # ordering, optional channel filter and bounded limit, strict query and tenant isolation.
        release_keys = {
            "id", "version", "channel", "manifest_sha256", "opencode_image", "worker_version",
            "min_compatible_version", "published_at", "created_at",
        }
        rollout_keys = {
            "server_id", "server_name", "release_id", "release_version", "channel",
            "delivery_mode", "status", "current_version", "previous_version", "offered_at",
            "staged_at", "activated_at", "failed_at", "error_class", "created_at", "updated_at",
        }
        expected_releases = [
            {
                "id": "rel_canary_1", "version": "2026.12.3-canary", "channel": "canary",
                "manifest_sha256": "c" * 64,
                "opencode_image": "ghcr.io/weft/opencode@sha256:relcanary1",
                "worker_version": "0.0.28", "min_compatible_version": "2026.12.2",
                "published_at": "2026-12-21T10:00:00.000000Z",
                "created_at": "2026-12-21T09:00:00.000000Z",
            },
            {
                "id": "rel_stable_2", "version": "2026.12.2", "channel": "stable",
                "manifest_sha256": "b" * 64,
                "opencode_image": "ghcr.io/weft/opencode@sha256:relstable2",
                "worker_version": "0.0.28", "min_compatible_version": None,
                "published_at": "2026-12-20T10:00:00.000000Z",
                "created_at": "2026-12-20T09:00:00.000000Z",
            },
            {
                "id": "rel_stable_1", "version": "2026.12.1", "channel": "stable",
                "manifest_sha256": "a" * 64,
                "opencode_image": "ghcr.io/weft/opencode@sha256:relstable1",
                "worker_version": "0.0.28", "min_compatible_version": "2026.11.0",
                "published_at": "2026-12-10T10:00:00.000000Z",
                "created_at": "2026-12-10T09:00:00.000000Z",
            },
            {
                "id": "rel_web_hostile", "version": UI_RELEASE_VERSION, "channel": "stable",
                "manifest_sha256": "e" * 64,
                "opencode_image": "ghcr.io/weft/opencode@sha256:relweb",
                "worker_version": "0.0.28", "min_compatible_version": None,
                "published_at": "2026-12-05T10:00:00.000000Z",
                "created_at": "2026-12-05T09:00:00.000000Z",
            },
            {
                "id": "rel_canary_null", "version": "2026.12.4-canary", "channel": "canary",
                "manifest_sha256": "d" * 64,
                "opencode_image": "ghcr.io/weft/opencode@sha256:relcanarynull",
                "worker_version": "0.0.28", "min_compatible_version": None,
                "published_at": None, "created_at": "2026-12-22T09:00:00.000000Z",
            },
        ]
        expected_a_rollouts = [
            {
                "server_id": "srv_a_error", "server_name": "worker-b",
                "release_id": "rel_canary_1", "release_version": "2026.12.3-canary",
                "channel": "canary", "delivery_mode": "approve", "status": "failed",
                "current_version": None, "previous_version": None,
                "offered_at": "2026-12-21T11:00:00.000000Z", "staged_at": None,
                "activated_at": None, "failed_at": "2026-12-21T11:05:00.000000Z",
                "error_class": "healthcheck_failed",
                "created_at": "2026-12-21T11:00:00.000000Z",
                "updated_at": "2026-12-21T11:05:00.000000Z",
            },
            {
                "server_id": "srv_a_error", "server_name": "worker-b",
                "release_id": "rel_canary_1", "release_version": "2026.12.3-canary",
                "channel": "canary", "delivery_mode": "approve", "status": "pending",
                "current_version": None, "previous_version": None,
                "offered_at": "2026-12-21T10:00:00.000000Z", "staged_at": None,
                "activated_at": None, "failed_at": None, "error_class": None,
                "created_at": "2026-12-21T10:00:00.000000Z",
                "updated_at": "2026-12-21T10:00:00.000000Z",
            },
            {
                "server_id": "srv_a_ready", "server_name": "worker-a",
                "release_id": "rel_stable_2", "release_version": "2026.12.2",
                "channel": "stable", "delivery_mode": "automatic", "status": "active",
                "current_version": "2026.12.2", "previous_version": "2026.12.1",
                "offered_at": "2026-12-20T10:00:00.000000Z",
                "staged_at": "2026-12-20T10:05:00.000000Z",
                "activated_at": "2026-12-20T10:10:00.000000Z",
                "failed_at": None, "error_class": None,
                "created_at": "2026-12-20T10:00:00.000000Z",
                "updated_at": "2026-12-20T10:10:00.000000Z",
            },
            {
                "server_id": "srv_a_ready", "server_name": "worker-a",
                "release_id": "rel_stable_1", "release_version": "2026.12.1",
                "channel": "stable", "delivery_mode": "automatic", "status": "previous",
                "current_version": "2026.12.1", "previous_version": None,
                "offered_at": "2026-12-10T10:00:00.000000Z",
                "staged_at": "2026-12-10T10:05:00.000000Z",
                "activated_at": "2026-12-10T10:10:00.000000Z",
                "failed_at": None, "error_class": None,
                "created_at": "2026-12-10T10:00:00.000000Z",
                "updated_at": "2026-12-10T10:10:00.000000Z",
            },
        ]
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/releases", token_owner)
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict)
            and set(body.keys()) == {
                "workspace_id", "channel", "limit", "releases", "server_releases",
                "server_releases_limit", "server_releases_truncated",
            }
            and body["workspace_id"] == ws_a and body["channel"] is None
            and body["limit"] == 50 and body["server_releases_limit"] == 200
            and body["server_releases_truncated"] is False
            and body["releases"] == expected_releases
            and body["server_releases"] == expected_a_rollouts
            and all(set(row.keys()) == release_keys for row in body["releases"])
            and all(set(row.keys()) == rollout_keys for row in body["server_releases"])
            and all(row["server_id"].startswith("srv_a_") for row in body["server_releases"])
            and assert_forbidden_keys(body)
            and b"changelog" not in raw and b"signature" not in raw
            and b"srv_b_ready" not in raw and b"srv_web" not in raw
            and b"worker-c" not in raw and b"UI_WS" not in raw
            and all(marker.encode() not in raw for marker in (
                RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            ))
            and psql.rows(
                "SELECT id FROM release "
                "ORDER BY published_at DESC NULLS LAST, created_at DESC, id COLLATE \"C\" ASC "
                "LIMIT 50;"
            ) == [row["id"] for row in body["releases"]],
            "releases API returns ordered metadata-only global releases plus own-workspace rollouts without changelog/signature",
        )
        status, headers, body, raw = get_json(
            f"/api/workspaces/{ws_a}/releases?channel=stable", token_member,
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and isinstance(body, dict) and body.get("channel") == "stable"
            and [row["id"] for row in body.get("releases", [])]
                == ["rel_stable_2", "rel_stable_1", "rel_web_hostile"]
            and all(row["channel"] == "stable" for row in body["releases"])
            and [row["status"] for row in body.get("server_releases", [])] == ["active", "previous"]
            and all(row["channel"] == "stable" for row in body["server_releases"])
            and b"2026.12.3-canary" not in raw and b"rel_canary" not in raw
            and b"changelog" not in raw and b"signature" not in raw
            and assert_forbidden_keys(body),
            "releases channel=stable filters release and rollout lists strictly",
        )
        status, headers, body, raw = get_json(
            f"/api/workspaces/{ws_a}/releases?channel=canary&limit=1", token_admin,
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and isinstance(body, dict) and body.get("channel") == "canary"
            and body.get("limit") == 1
            and [row["id"] for row in body.get("releases", [])] == ["rel_canary_1"]
            and [row["status"] for row in body.get("server_releases", [])] == ["failed", "pending"]
            and all(row["channel"] == "canary" for row in body["server_releases"])
            and b"rel_canary_null" not in raw and b"rel_stable" not in raw
            and assert_forbidden_keys(body),
            "releases channel=canary&limit=1 bounds releases while keeping bounded own-workspace rollouts",
        )
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/releases?limit=2", token_owner)
        record(
            status == 200 and isinstance(body, dict) and body.get("limit") == 2
            and [row["id"] for row in body.get("releases", [])] == ["rel_canary_1", "rel_stable_2"]
            and len(body.get("server_releases", [])) == 4
            and body.get("server_releases_truncated") is False
            and assert_forbidden_keys(body),
            "releases limit=2 bounds only the global release list and keeps rollout rows",
        )
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_b}/releases", token_b)
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and isinstance(body, dict) and body.get("workspace_id") == ws_b
            and body.get("releases") == expected_releases
            and len(body.get("server_releases", [])) == 1
            and body["server_releases"][0]["server_id"] == "srv_b_ready"
            and body["server_releases"][0]["server_name"] == "worker-c"
            and body["server_releases"][0]["status"] == "active"
            and b"srv_a_" not in raw and b"srv_web" not in raw
            and b"worker-a" not in raw and b"healthcheck_failed" not in raw
            and b"changelog" not in raw and b"signature" not in raw
            and all(marker.encode() not in raw for marker in (
                RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
            ))
            and assert_forbidden_keys(body),
            "releases API for workspace B returns global metadata but only workspace B rollout rows",
        )
        status, headers, body, raw = get_json("/api/workspaces/ws_console_web/releases", token_web)
        record(
            status == 200 and isinstance(body, dict)
            and body.get("workspace_id") == "ws_console_web"
            and body.get("releases") == expected_releases
            and len(body.get("server_releases", [])) == 1
            and body["server_releases"][0]["server_id"] == "srv_web"
            and body["server_releases"][0]["server_name"] == UI_SERVER_NAME
            and body["server_releases"][0]["release_version"] == UI_RELEASE_VERSION
            and body["server_releases"][0]["error_class"] == UI_RELEASE_ERROR
            and body["server_releases"][0]["status"] == "failed"
            and b"srv_a_" not in raw and b"srv_b_" not in raw
            and all(marker.encode() not in raw for marker in (
                RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            ))
            and assert_forbidden_keys(body),
            "releases API for hostile workspace exposes escaped-later metadata but only its own rollout",
        )
        status, headers, body, raw = get_json(
            "/api/workspaces/ws_console_many/releases", token_many,
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and isinstance(body, dict)
            and len(body.get("server_releases", [])) == 200
            and body.get("server_releases_limit") == 200
            and body.get("server_releases_truncated") is True
            and all(row["server_id"] == "srv_many_rel" and row["status"] == "previous"
                    for row in body["server_releases"])
            and assert_forbidden_keys(body),
            "releases rollout rows are bounded to 200 with a truncation flag",
        )
        status, headers, body, raw = get_json(f"/api/workspaces/{ws_a}/releases", token_b)
        record(
            status == 404 and body == {"error": "not_found"}
            and headers.get("cache-control") == "no-store"
            and b"rel_stable_1" not in raw and b"2026.12.1" not in raw
            and b"srv_a_" not in raw,
            "releases API non-member 404 does not leak global release metadata or rollouts",
        )

        # Hosted multi-tenant HTML console UI checks (ADR-0020): session/redirects,
        # workspace picker/list/create form, metadata pages, owner-only billing controls,
        # fixed landing/error pages, trusted assets/headers, escaping and metadata-only output.
        ui_pages: list[str] = []

        def get_html(path: str, token: str | None = None):
            status, headers, raw = browser.raw("GET", path, token=token)
            text = raw.decode("utf-8", errors="replace")
            if status == 200 and headers.get("content-type", "").startswith("text/html"):
                ui_pages.append(text)
            return status, headers, text, raw

        def html_headers_ok(headers: dict[str, str], csp: str = HTML_CSP) -> bool:
            return (
                headers.get("content-type", "").lower() == "text/html; charset=utf-8"
                and headers.get("cache-control") == "no-store"
                and headers.get("x-content-type-options") == "nosniff"
                and headers.get("referrer-policy") == "no-referrer"
                and headers.get("x-frame-options") == "DENY"
                and headers.get("content-security-policy") == csp
            )

        def asset_headers_ok(headers: dict[str, str], content_type: str, csp: str) -> bool:
            return (
                headers.get("content-type", "").lower() == content_type.lower()
                and headers.get("cache-control") == "no-store"
                and headers.get("x-content-type-options") == "nosniff"
                and headers.get("referrer-policy") == "no-referrer"
                and headers.get("x-frame-options") == "DENY"
                and headers.get("content-security-policy") == csp
            )

        # GET / signed out/invalid/valid: plain GitHub sign-in page, valid session 303.
        status, headers, home_text, home_raw = get_html("/")
        record(
            status == 200 and html_headers_ok(headers)
            and '<a class="button" href="/auth/github/login">Sign in with GitHub</a>' in home_text
            and "Claude" not in home_text and "ChatGPT" not in home_text
            and "Sign in with GitHub" in home_text
            and not any(x in home_text for x in ("Session-Id", "OAuth", "email", "avatar")),
            "GET / signed out renders the plain GitHub sign-in page with no-store/nosniff/CSP headers",
        )
        status, headers, invalid_home, _ = get_html("/", token="not-a-session-token")
        record(
            status == 200 and html_headers_ok(headers)
            and 'href="/auth/github/login"' in invalid_home,
            "GET / with an invalid session still renders the signed-out sign-in page",
        )
        status, headers, raw = browser.raw("GET", "/", token=token_owner)
        record(
            status == 303 and headers.get("location") == "/workspaces"
            and headers.get("cache-control") == "no-store"
            and headers.get("x-frame-options") == "DENY"
            and headers.get("content-security-policy") == HTML_CSP
            and b"Sign in with GitHub" not in raw,
            "GET / with a live session redirects 303 to /workspaces with console headers",
        )

        # GET /workspaces: sign-in required, member-scoped list, create form.
        status, headers, unauth_ws, _ = get_html("/workspaces")
        record(
            status == 401 and html_headers_ok(headers)
            and "<h1>Sign in required</h1>" in unauth_ws
            and "Please sign in to continue." in unauth_ws
            and 'href="/auth/github/login"' in unauth_ws,
            "GET /workspaces without a session returns 401 HTML sign-in page",
        )
        status, headers, ws_a_html, ws_a_raw = get_html("/workspaces", token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and "<h1>Workspaces</h1>" in ws_a_html
            and "Console Workspace A" in ws_a_html
            and "Plan: hosted" in ws_a_html and "Role: owner" in ws_a_html
            and 'href="/w/ws_console_a/overview"' in ws_a_html
            and 'href="/w/ws_console_a/projects"' in ws_a_html
            and 'href="/w/ws_console_a/jobs"' in ws_a_html
            and 'href="/w/ws_console_a/servers"' in ws_a_html
            and 'href="/w/ws_console_a/usage"' in ws_a_html
            and 'href="/w/ws_console_a/budgets"' in ws_a_html
            and 'href="/w/ws_console_a/billing"' in ws_a_html
            and 'id="create-workspace-form"' in ws_a_html
            and 'data-create-workspace' in ws_a_html
            and 'id="workspace-name"' in ws_a_html
            and "ws_console_b" not in ws_a_html
            and b"ws_console_b" not in ws_a_raw
            and MARKER_SETTINGS.encode() not in ws_a_raw
            and token_owner.encode() not in ws_a_raw,
            "GET /workspaces lists member workspaces with plan/role/links and create-workspace form",
        )
        status, _, ws_b_html, _ = get_html("/workspaces", token=token_b)
        record(
            status == 200 and "Console Workspace B" in ws_b_html
            and "ws_console_b" in ws_b_html and "ws_console_a" not in ws_b_html,
            "GET /workspaces for another tenant lists only its own workspace",
        )
        status, _, ws_web_html, _ = get_html("/workspaces", token=token_web)
        record(
            status == 200 and "&lt;script&gt;alert(&quot;ws&quot;)&lt;/script&gt; &amp; &quot;quoted&quot;" in ws_web_html
            and "<script>alert" not in ws_web_html
            and UI_WS_NAME not in ws_web_html,
            "GET /workspaces escapes hostile workspace metadata with html.strict",
        )

        # Overview page: auth/tenant/escaping/empty query, counts/slots/jobs/usage.
        status, headers, overview_html, overview_raw = get_html("/w/ws_console_a/overview", token=token_member)
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Overview</h1>' in overview_html
            and "<dt>Projects</dt><dd>2</dd>" in overview_html
            and "<dt>Servers</dt><dd>2</dd>" in overview_html
            and "<dt>Total slots</dt><dd>6</dd>" in overview_html
            and "<dt>Leased slots</dt><dd>4</dd>" in overview_html
            and "<dt>Reserved slots</dt><dd>1</dd>" in overview_html
            and "<dt>Free slots</dt><dd>2</dd>" in overview_html
            and "<td>queued</td><td>1</td>" in overview_html
            and "All-time usage" in overview_html and "Last 24 hours usage" in overview_html
            and "$0.010000" in overview_html and "data-micro-usd=\"10000\"" in overview_html
            and "(est)" in overview_html
            and all(m.encode() not in overview_raw for m in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            ))
            and b"transcript" not in overview_raw and b"session_id" not in overview_raw,
            "GET /w/{id}/overview renders member-scoped counts, slots, states and estimated usage",
        )
        admin_member_ok = True
        for token in (token_owner, token_admin):
            st, hd, ht, _ = get_html("/w/ws_console_a/overview", token=token)
            if st != 200 or not html_headers_ok(hd) or "<h1 class=\"page-heading\">Overview</h1>" not in ht:
                admin_member_ok = False
        record(admin_member_ok, "overview page is readable by owner, admin and member roles")
        status, headers, nonmember_html, nonmember_raw = get_html("/w/ws_console_a/overview", token=token_b)
        status2, _, unknown_html, unknown_raw = get_html("/w/ws_missing/overview", token=token_owner)
        record(
            status == 404 and status2 == 404 and html_headers_ok(headers)
            and nonmember_html == unknown_html
            and "<h1>Workspace not found</h1>" in nonmember_html
            and "Console Workspace A" not in nonmember_html
            and b"proj_a1" not in nonmember_raw and b"job_a_" not in nonmember_raw
            and b"proj_a1" not in unknown_raw,
            "overview non-member and unknown workspace return identical non-enumerating 404 HTML",
        )
        status, _, _, _ = get_html("/w/ws_console_a/overview")
        record(status == 401 and b"<h1>Sign in required</h1>" in browser.raw("GET", "/w/ws_console_a/overview")[2],
               "workspace page routes require a live session (401 HTML)")
        status, _, bad_query_html, _ = get_html("/w/ws_console_a/overview?x=1", token=token_owner)
        record(
            status == 400 and "<h1>Invalid request</h1>" in bad_query_html
            and "The request is not valid." in bad_query_html,
            "workspace page routes reject unexpected query parameters with fixed 400 HTML",
        )
        status, headers, web_overview_html, _ = get_html("/w/ws_console_web/overview", token=token_web)
        record(
            status == 200 and html_headers_ok(headers)
            and "&lt;script&gt;alert(&quot;ws&quot;)&lt;/script&gt;" in web_overview_html
            and "<script>alert" not in web_overview_html
            and UI_WS_NAME not in web_overview_html,
            "overview nav escapes hostile workspace name",
        )

        # Projects page: allowlist, escaping, empty/error states.
        status, headers, projects_html, projects_raw = get_html("/w/ws_console_a/projects", token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Projects</h1>' in projects_html
            and "Project A1" in projects_html and "Project A2" in projects_html
            and "Weftsh/console-a1" in projects_html and "Weftsh/console-a2" in projects_html
            and "<code>repo_a1</code>" in projects_html
            and "default branch <code>develop</code>" in projects_html
            and all(m.encode() not in projects_raw for m in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            ))
            and b"installation_id" not in projects_raw and b"metadata" not in projects_raw,
            "GET /w/{id}/projects renders ordered project/repo metadata with no JSONB markers",
        )
        status, _, web_projects_html, web_projects_raw = get_html("/w/ws_console_web/projects", token=token_web)
        record(
            status == 200 and "&lt;script&gt;alert(&#39;proj&#39;)&lt;/script&gt;  end" in web_projects_html
            and "<script>alert" not in web_projects_html
            and UI_PROJECT_NAME not in web_projects_html
            and not any(ch in web_projects_html for ch in UI_CONTROL_CHARS)
            and MARKER_PROJECT_CREDS.encode() not in web_projects_raw,
            "projects page escapes hostile project metadata and strips U+061C/U+2028/U+2029 and bidi/format controls",
        )
        status, _, no_proj_html, _ = get_html("/w/ws_console_a/projects", token=token_b)
        record(status == 404 and "<h1>Workspace not found</h1>" in no_proj_html,
               "projects page non-member gets fixed 404")

        # Jobs page: filters, deterministic list, escaping, invalid query.
        status, headers, jobs_html, jobs_raw = get_html("/w/ws_console_a/jobs", token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Jobs</h1>' in jobs_html
            and "data-filter-form" in jobs_html
            and 'name="project_id"' in jobs_html and 'name="state"' in jobs_html
            and 'name="limit"' in jobs_html and 'value="50"' in jobs_html
            and "job_a_queued" in jobs_html and "job_b_one" not in jobs_html
            and "Showing 50 jobs (limit 50)." in jobs_html
            and b"job_b_one" not in jobs_raw and b"transcript" not in jobs_raw
            and b"session_id" not in jobs_raw,
            "GET /w/{id}/jobs renders filter form and deterministic default-50 metadata rows",
        )
        status, _, filtered_jobs, _ = get_html(
            "/w/ws_console_a/jobs?project_id=proj_a1&state=queued&limit=5", token=token_owner,
        )
        record(
            status == 200 and 'value="proj_a1"' in filtered_jobs
            and 'value="queued"' in filtered_jobs and 'value="5"' in filtered_jobs
            and 'action="/w/ws_console_a/jobs?project_id=proj_a1&amp;state=queued&amp;limit=5"' in filtered_jobs
            and "job_a_queued" in filtered_jobs and "job_a_running" not in filtered_jobs
            and "Showing 1 jobs (limit 5)." in filtered_jobs,
            "jobs page reflects strict API query filters in form values, action and rows",
        )
        status, _, empty_jobs, _ = get_html(
            "/w/ws_console_a/jobs?project_id=proj_a1&state=failed", token=token_owner,
        )
        record(status == 200 and "No jobs match." in empty_jobs, "jobs page renders empty match state")
        status, headers, nojs_jobs, _ = get_html(
            "/w/ws_console_a/jobs?project_id=&state=&limit=", token=token_owner,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and nojs_jobs == jobs_html
            and "job_a_queued" in nojs_jobs
            and "<h1>Invalid request</h1>" not in nojs_jobs,
            "jobs HTML page treats empty no-JS filter fields as absent and renders default results",
        )
        status, headers, mixed_jobs, _ = get_html(
            "/w/ws_console_a/jobs?project_id=&state=queued&limit=5", token=token_owner,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "job_a_queued" in mixed_jobs and "job_a_running" not in mixed_jobs
            and "Showing 1 jobs (limit 5)." in mixed_jobs
            and 'action="/w/ws_console_a/jobs?state=queued&amp;limit=5"' in mixed_jobs,
            "jobs HTML page drops only empty filter fields while keeping valid filters",
        )
        status, _, bad_jobs, _ = get_html("/w/ws_console_a/jobs?state=bogus", token=token_owner)
        status2, _, cross_jobs, _ = get_html("/w/ws_console_a/jobs?project_id=proj_b1", token=token_owner)
        status3, _, malformed_jobs, _ = get_html("/w/ws_console_a/jobs?limit=%ZZ", token=token_owner)
        record(
            status == 400 and status2 == 404 and status3 == 400
            and "<h1>Invalid request</h1>" in bad_jobs
            and "<h1>Workspace not found</h1>" in cross_jobs
            and "job_b_one" not in cross_jobs
            and "job_" not in malformed_jobs,
            "jobs page invalid query/malformed escape 400 and cross-tenant project filter 404",
        )
        status, _, unknown_empty_jobs, _ = get_html(
            "/w/ws_console_a/jobs?bogus=", token=token_owner,
        )
        status2, _, dup_empty_jobs, _ = get_html(
            "/w/ws_console_a/jobs?limit=&limit=5", token=token_owner,
        )
        status3, _, dup_empty_state_jobs, _ = get_html(
            "/w/ws_console_a/jobs?state=&state=queued", token=token_owner,
        )
        record(
            status == 400 and status2 == 400 and status3 == 400
            and "<h1>Invalid request</h1>" in unknown_empty_jobs
            and "<h1>Invalid request</h1>" in dup_empty_jobs
            and "<h1>Invalid request</h1>" in dup_empty_state_jobs
            and "job_a_queued" not in unknown_empty_jobs
            and "job_a_queued" not in dup_empty_jobs
            and "job_a_queued" not in dup_empty_state_jobs,
            "jobs HTML page rejects unknown and duplicate empty filter keys with fixed 400",
        )
        status, _, web_jobs_html, _ = get_html("/w/ws_console_web/jobs", token=token_web)
        record(
            status == 200 and "&lt;script&gt;alert(&#39;stage&#39;)&lt;/script&gt;" in web_jobs_html
            and "&lt;script&gt;alert(&#39;key&#39;)&lt;/script&gt;" in web_jobs_html
            and "&lt;b&gt;model&lt;/b&gt;" in web_jobs_html
            and "<script>alert" not in web_jobs_html
            and UI_JOB_STAGE not in web_jobs_html and UI_JOB_KEY not in web_jobs_html,
            "jobs page escapes hostile job stage/key/model metadata",
        )

        # Servers page: slots/metadata, no credentials/refs, escaping.
        status, headers, servers_html, servers_raw = get_html("/w/ws_console_a/servers", token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Servers</h1>' in servers_html
            and "worker-a" in servers_html and "worker-b" in servers_html
            and "<dt>Total slots</dt><dd>4</dd>" in servers_html
            and "<dt>Leased</dt><dd>1</dd>" in servers_html
            and "<dt>Reserved</dt><dd>1</dd>" in servers_html
            and "<dt>Free</dt><dd>3</dd>" in servers_html
            and "0.0.28" in servers_html
            and "ghcr.io/weft/opencode@sha256:deadbeef" in servers_html
            and "2026.12.1" in servers_html and "2026.11.1" in servers_html
            and "2026-12-20 12:00:00+00" in servers_html
            and all(m.encode() not in servers_raw for m in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            ))
            and b"token_ref" not in servers_raw and b"metadata" not in servers_raw
            and b"credential" not in servers_raw,
            "GET /w/{id}/servers renders slot/version/image/heartbeat metadata with no refs or markers",
        )
        status, _, web_servers_html, web_servers_raw = get_html("/w/ws_console_web/servers", token=token_web)
        record(
            status == 200 and "&lt;img src=x onerror=alert(1)&gt;" in web_servers_html
            and "<img src=x onerror=alert(1)>" not in web_servers_html
            and UI_SERVER_NAME not in web_servers_html
            and MARKER_SERVER_META.encode() not in web_servers_raw,
            "servers page escapes hostile server metadata",
        )

        # Usage page: exact decimals, estimates, truncation, filters, escaping.
        status, headers, usage_html, usage_raw = get_html("/w/ws_console_a/usage", token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Usage</h1>' in usage_html
            and 'data-micro-usd="10000"' in usage_html and "$0.010000" in usage_html
            and "(est)" in usage_html
            and 'data-tokens="1000"' in usage_html and "1,000" in usage_html
            and "<td><code>proj_a1</code></td>" in usage_html
            and "<td>builder</td>" in usage_html and "<td>glm-5</td>" in usage_html
            and "Up to 200 rows." in usage_html
            and "Showing the first 200 breakdown rows" not in usage_html
            and all(m.encode() not in usage_raw for m in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            )),
            "GET /w/{id}/usage renders exact decimal totals, estimates and breakdown metadata",
        )
        status, _, filtered_usage, _ = get_html(
            f"/w/ws_console_a/usage?project_id=proj_a1&from={day1}&to={day1}", token=token_owner,
        )
        record(
            status == 200 and 'value="proj_a1"' in filtered_usage
            and f'value="{day1}"' in filtered_usage
            and 'data-micro-usd="3000"' in filtered_usage and "$0.003000" in filtered_usage
            and "Project A1" not in filtered_usage
            and f'action="/w/ws_console_a/usage?project_id=proj_a1&amp;from={day1}&amp;to={day1}"' in filtered_usage,
            "usage page reflects project/date filters with scoped totals",
        )
        status, headers, nojs_usage, _ = get_html(
            "/w/ws_console_a/usage?project_id=&from=&to=", token=token_owner,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and nojs_usage == usage_html
            and "<h1>Invalid request</h1>" not in nojs_usage,
            "usage HTML page treats empty no-JS filter fields as absent and renders default results",
        )
        status, _, trunc_usage, _ = get_html("/w/ws_console_many/usage", token=token_many)
        record(
            status == 200
            and "Showing the first 200 breakdown rows; totals cover all matching usage." in trunc_usage
            and "Up to 200 rows." in trunc_usage,
            "usage page shows the bounded breakdown truncation notice",
        )
        status, _, bad_usage, _ = get_html("/w/ws_console_a/usage?from=2026-02-30", token=token_owner)
        status2, _, cross_usage, _ = get_html("/w/ws_console_a/usage?project_id=proj_b1", token=token_owner)
        record(
            status == 400 and "<h1>Invalid request</h1>" in bad_usage
            and status2 == 404 and "<h1>Workspace not found</h1>" in cross_usage
            and "job_b_one" not in cross_usage,
            "usage page invalid date 400 and cross-tenant project filter 404",
        )
        status, _, unknown_empty_usage, _ = get_html(
            "/w/ws_console_a/usage?bogus=", token=token_owner,
        )
        status2, _, unsupported_empty_usage, _ = get_html(
            "/w/ws_console_a/usage?limit=", token=token_owner,
        )
        status3, _, dup_empty_usage, _ = get_html(
            "/w/ws_console_a/usage?from=&from=2026-12-20", token=token_owner,
        )
        record(
            status == 400 and status2 == 400 and status3 == 400
            and "<h1>Invalid request</h1>" in unknown_empty_usage
            and "<h1>Invalid request</h1>" in unsupported_empty_usage
            and "<h1>Invalid request</h1>" in dup_empty_usage
            and "Project A1" not in unsupported_empty_usage,
            "usage HTML page rejects unknown, unsupported and duplicate empty filter keys with fixed 400",
        )
        status, _, web_usage_html, web_usage_raw = get_html("/w/ws_console_web/usage", token=token_web)
        record(
            status == 200 and 'data-micro-usd="1234567890"' in web_usage_html
            and "$1,234.567890" in web_usage_html and "(est)" in web_usage_html
            and "1,000,000" in web_usage_html
            and "&lt;script&gt;alert(&#39;stage&#39;)&lt;/script&gt;" in web_usage_html
            and "&lt;b&gt;model&lt;/b&gt;" in web_usage_html
            and "<script>alert" not in web_usage_html
            and MARKER_PROJECT_CREDS.encode() not in web_usage_raw,
            "usage page formats large exact micro-USD/token decimals and escapes hostile stage/model",
        )

        # Budgets page: caps/uncapped, exact decimals, labels, filters, escaping, empty state.
        status, headers, budgets_html, budgets_raw = get_html("/w/ws_console_a/budgets", token=token_member)
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Budgets</h1>' in budgets_html
            and "data-filter-form" in budgets_html and 'name="project_id"' in budgets_html
            and 'action="/w/ws_console_a/budgets"' in budgets_html
            and 'href="/w/ws_console_a/budgets"' in budgets_html
            and 'data-cap-soft="1000000">$1.000000</td>' in budgets_html
            and 'data-cap-hard="2000000">$2.000000</td>' in budgets_html
            and 'data-micro-usd="50000">$0.050000</td>' in budgets_html
            and 'data-micro-usd="100000">$0.100000 (est)</td>' in budgets_html
            and 'data-micro-usd="0">$0.000000</td>' in budgets_html
            and 'data-cap-soft="uncapped">Uncapped</td>' in budgets_html
            and 'data-cap-hard="uncapped">Uncapped</td>' in budgets_html
            and 'data-micro-usd="9223372036854775807">$9,223,372,036,854.775807</td>' in budgets_html
            and 'data-micro-usd="9007199254740993">$9,007,199,254.740993</td>' in budgets_html
            and '<span class="badge">clear</span>' in budgets_html
            and '<span class="badge">paused</span>' in budgets_html
            and '<span class="badge">acked</span>' in budgets_html
            and '<td>no hard stop</td>' in budgets_html and '<td>hard stop</td>' in budgets_html
            and "Showing 4 budgets." in budgets_html
            and all(marker.encode() not in budgets_raw for marker in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            ))
            and b"transcript" not in budgets_raw and b"session_id" not in budgets_raw
            and b"created_at" not in budgets_raw,
            "GET /w/{id}/budgets renders caps/uncapped, exact micro-USD, estimates and gate/hard_stop labels",
        )
        budget_roles_ok = True
        for token in (token_owner, token_admin, token_member):
            st, hd, ht, _ = get_html("/w/ws_console_a/budgets", token=token)
            if st != 200 or not html_headers_ok(hd) or '<h1 class="page-heading">Budgets</h1>' not in ht:
                budget_roles_ok = False
        record(budget_roles_ok, "budgets page is readable by owner, admin and member roles")
        status, headers, nonmember_budgets, nonmember_budgets_raw = get_html(
            "/w/ws_console_a/budgets", token=token_b,
        )
        status2, _, unknown_budgets, unknown_budgets_raw = get_html(
            "/w/ws_missing/budgets", token=token_owner,
        )
        record(
            status == 404 and status2 == 404 and html_headers_ok(headers)
            and nonmember_budgets == unknown_budgets
            and "<h1>Workspace not found</h1>" in nonmember_budgets
            and b"proj_a1" not in nonmember_budgets_raw
            and b"9223372036854775807" not in nonmember_budgets_raw
            and b"9223372036854775807" not in unknown_budgets_raw,
            "budgets page non-member and unknown workspace return identical non-enumerating 404 HTML",
        )
        status, headers, unauth_budgets, _ = get_html("/w/ws_console_a/budgets")
        record(
            status == 401 and html_headers_ok(headers)
            and "<h1>Sign in required</h1>" in unauth_budgets
            and "Please sign in to continue." in unauth_budgets
            and "9223372036854775807" not in unauth_budgets,
            "budgets page requires a live session (401 HTML)",
        )
        status, headers, filtered_budgets, _ = get_html(
            "/w/ws_console_a/budgets?project_id=proj_a1", token=token_owner,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and 'value="proj_a1"' in filtered_budgets
            and 'action="/w/ws_console_a/budgets?project_id=proj_a1"' in filtered_budgets
            and 'data-micro-usd="100000">$0.100000 (est)</td>' in filtered_budgets
            and 'data-micro-usd="9223372036854775807">$9,223,372,036,854.775807</td>' in filtered_budgets
            and "proj_a2" not in filtered_budgets
            and "Showing 2 budgets." in filtered_budgets,
            "budgets page reflects project_id filter in form, action and scoped rows",
        )
        status, headers, nojs_budgets, _ = get_html(
            "/w/ws_console_a/budgets?project_id=", token=token_member,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and nojs_budgets == budgets_html
            and "<h1>Invalid request</h1>" not in nojs_budgets,
            "budgets HTML page treats empty no-JS project_id filter as absent",
        )
        status_u, _, unknown_budgets_q, _ = get_html(
            "/w/ws_console_a/budgets?bogus=", token=token_owner,
        )
        status_d, _, dup_budgets_q, _ = get_html(
            "/w/ws_console_a/budgets?project_id=&project_id=proj_a1", token=token_owner,
        )
        status_l, _, unsupported_budgets_q, _ = get_html(
            "/w/ws_console_a/budgets?limit=", token=token_owner,
        )
        status_m, _, malformed_budgets_q, _ = get_html(
            "/w/ws_console_a/budgets?project_id=%ZZ", token=token_owner,
        )
        record(
            status_u == 400 and status_d == 400 and status_l == 400 and status_m == 400
            and "<h1>Invalid request</h1>" in unknown_budgets_q
            and "<h1>Invalid request</h1>" in dup_budgets_q
            and "<h1>Invalid request</h1>" in unsupported_budgets_q
            and "proj_a1" not in unknown_budgets_q and "proj_a1" not in dup_budgets_q
            and "proj_a1" not in unsupported_budgets_q and "proj_a1" not in malformed_budgets_q,
            "budgets HTML page rejects unknown, duplicate, unsupported and malformed filter keys with 400",
        )
        status, _, cross_budgets, cross_budgets_raw = get_html(
            "/w/ws_console_a/budgets?project_id=proj_b1", token=token_owner,
        )
        record(
            status == 404 and "<h1>Workspace not found</h1>" in cross_budgets
            and "proj_b1" not in cross_budgets
            and b"proj_b1" not in cross_budgets_raw and b"2000" not in cross_budgets_raw,
            "budgets page cross-tenant project filter returns 404 without leak",
        )
        status, headers, web_budgets_html, web_budgets_raw = get_html(
            "/w/ws_console_web/budgets", token=token_web,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "&lt;script&gt;alert(&quot;ws&quot;)&lt;/script&gt;" in web_budgets_html
            and "&lt;script&gt;alert(&#39;budget&#39;)&lt;/script&gt;  end" in web_budgets_html
            and "<script>alert" not in web_budgets_html
            and UI_BUDGET_PROJECT_ID not in web_budgets_html
            and not any(ch in web_budgets_html for ch in UI_CONTROL_CHARS)
            and 'data-cap-soft="1000000000">$1,000.000000</td>' in web_budgets_html
            and 'data-cap-hard="2000000000">$2,000.000000</td>' in web_budgets_html
            and 'data-micro-usd="750000">$0.750000 (est)</td>' in web_budgets_html
            and MARKER_PROJECT_CREDS.encode() not in web_budgets_raw,
            "budgets page escapes hostile workspace/project metadata and strips bidi/format controls",
        )
        status, headers, empty_budgets_html, _ = get_html(
            "/w/ws_console_locale/budgets", token=token_locale,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "No budgets yet." in empty_budgets_html
            and "Showing 0 budgets." in empty_budgets_html
            and "<table" not in empty_budgets_html,
            "budgets page renders empty state when workspace has no budget rows",
        )

        # Releases/updates page: metadata table, workspace rollout summary, strict filters,
        # escaping, empty/truncation states, no-JS behavior and auth/tenant errors.
        status, headers, releases_html, releases_raw = get_html(
            "/w/ws_console_a/releases", token=token_member,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Updates</h1>' in releases_html
            and 'href="/w/ws_console_a/releases"' in releases_html
            and '>Updates</a>' in releases_html
            and "data-filter-form" in releases_html
            and 'name="channel"' in releases_html and 'name="limit"' in releases_html
            and 'action="/w/ws_console_a/releases"' in releases_html
            and 'value="50"' in releases_html
            and "Showing 5 releases (limit 50)." in releases_html
            and "<code>2026.12.2</code>" in releases_html
            and "<code>0.0.28</code>" in releases_html
            and "<code>ghcr.io/weft/opencode@sha256:relstable2</code>" in releases_html
            and "2026-12-20T10:00:00.000000Z" in releases_html
            and "<span class=\"state\">active</span>" in releases_html
            and "<span class=\"state\">failed</span>" in releases_html
            and "healthcheck_failed" in releases_html
            and "current 2026.12.2" in releases_html
            and "Workspace servers only, up to 200 rows." in releases_html
            and "Showing the first 200 server rollout rows" not in releases_html
            and b"srv_b_ready" not in releases_raw and b"srv_web" not in releases_raw
            and b"changelog" not in releases_raw and b"signature" not in releases_raw
            and all(marker.encode() not in releases_raw for marker in (
                RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            )),
            "GET /w/{id}/releases renders release metadata and own-workspace rollout statuses without content fields",
        )
        release_roles_ok = True
        for token in (token_owner, token_admin, token_member):
            st, hd, ht, _ = get_html("/w/ws_console_a/releases", token=token)
            if st != 200 or not html_headers_ok(hd) or '<h1 class="page-heading">Updates</h1>' not in ht:
                release_roles_ok = False
        record(release_roles_ok, "releases page is readable by owner, admin and member roles")
        status, headers, nonmember_releases, nonmember_releases_raw = get_html(
            "/w/ws_console_a/releases", token=token_b,
        )
        status2, _, unknown_releases, unknown_releases_raw = get_html(
            "/w/ws_missing/releases", token=token_owner,
        )
        record(
            status == 404 and status2 == 404 and html_headers_ok(headers)
            and nonmember_releases == unknown_releases
            and "<h1>Workspace not found</h1>" in nonmember_releases
            and b"rel_stable_1" not in nonmember_releases_raw
            and b"2026.12.1" not in nonmember_releases_raw
            and b"rel_stable_1" not in unknown_releases_raw
            and b"srv_a_" not in nonmember_releases_raw,
            "releases page non-member and unknown workspace return identical non-enumerating 404 HTML",
        )
        status, headers, unauth_releases, _ = get_html("/w/ws_console_a/releases")
        record(
            status == 401 and html_headers_ok(headers)
            and "<h1>Sign in required</h1>" in unauth_releases
            and "Please sign in to continue." in unauth_releases
            and "2026.12.2" not in unauth_releases,
            "releases page requires a live session (401 HTML)",
        )
        status, headers, stable_releases, stable_raw = get_html(
            "/w/ws_console_a/releases?channel=stable&limit=2", token=token_owner,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and 'value="stable"' in stable_releases and 'value="2"' in stable_releases
            and 'action="/w/ws_console_a/releases?channel=stable&amp;limit=2"' in stable_releases
            and "Showing 2 releases (limit 2)." in stable_releases
            and "<code>2026.12.2</code>" in stable_releases
            and "<code>2026.12.1</code>" in stable_releases
            and "<code>2026.12.4-canary</code>" not in stable_releases
            and "healthcheck_failed" not in stable_releases
            and "current 2026.12.2" in stable_releases
            and b"rel_canary_1" not in stable_raw,
            "releases page reflects channel/limit filters in form, action and scoped rows",
        )
        status, headers, canary_releases, _ = get_html(
            "/w/ws_console_a/releases?channel=canary", token=token_owner,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "<code>2026.12.3-canary</code>" in canary_releases
            and "<code>2026.12.4-canary</code>" in canary_releases
            and "<code>2026.12.2</code>" not in canary_releases
            and "healthcheck_failed" in canary_releases
            and 'action="/w/ws_console_a/releases?channel=canary"' in canary_releases
            and "Showing 2 releases (limit 50)." in canary_releases,
            "releases page channel=canary filters release and rollout rows",
        )
        status, headers, nojs_releases, _ = get_html(
            "/w/ws_console_a/releases?channel=&limit=", token=token_member,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and nojs_releases == releases_html
            and "<h1>Invalid request</h1>" not in nojs_releases,
            "releases HTML page treats empty no-JS channel/limit fields as absent",
        )
        rq_bad: list[tuple[int, str]] = []
        for path in (
            "/w/ws_console_a/releases?channel=beta",
            "/w/ws_console_a/releases?limit=0",
            "/w/ws_console_a/releases?limit=abc",
            "/w/ws_console_a/releases?bogus=",
            "/w/ws_console_a/releases?project_id=",
            "/w/ws_console_a/releases?channel=&channel=stable",
        ):
            st, _, ht, _ = get_html(path, token=token_owner)
            rq_bad.append((st, ht))
        malformed_status, _, malformed_html, _ = get_html(
            "/w/ws_console_a/releases?channel=%ZZ", token=token_owner,
        )
        record(
            all(st == 400 and "<h1>Invalid request</h1>" in ht
                and "2026.12.2" not in ht for st, ht in rq_bad)
            and malformed_status == 400 and "2026.12.2" not in malformed_html,
            "releases HTML page rejects unknown, duplicate, unsupported, empty-invalid and malformed filters with 400",
        )
        status, headers, web_releases, web_releases_raw = get_html(
            "/w/ws_console_web/releases", token=token_web,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "&lt;script&gt;alert(&quot;ws&quot;)&lt;/script&gt;" in web_releases
            and "&lt;script&gt;alert(&#39;rel&#39;)&lt;/script&gt;  end" in web_releases
            and "&lt;img src=x onerror=alert(9)&gt;" in web_releases
            and "&lt;img src=x onerror=alert(1)&gt;" in web_releases
            and "<script>alert" not in web_releases
            and "<img src=x" not in web_releases
            and UI_RELEASE_VERSION not in web_releases
            and UI_RELEASE_ERROR not in web_releases
            and not any(ch in web_releases for ch in UI_CONTROL_CHARS)
            and all(marker.encode() not in web_releases_raw for marker in (
                RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
            )),
            "releases page escapes hostile release/server/error metadata and strips control/bidi characters",
        )
        status, headers, empty_rollouts, _ = get_html(
            "/w/ws_console_locale/releases", token=token_locale,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "No server rollouts yet." in empty_rollouts
            and "Showing 5 releases (limit 50)." in empty_rollouts
            and "<table class=\"data-table rollouts-table\">" not in empty_rollouts,
            "releases page renders empty workspace rollout state while showing global releases",
        )
        status, headers, empty_canary_rollouts, _ = get_html(
            "/w/ws_console_locale/releases?channel=canary", token=token_locale,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "No server rollouts match this channel." in empty_canary_rollouts
            and "<table class=\"data-table rollouts-table\">" not in empty_canary_rollouts,
            "releases page renders channel-filtered empty rollout state",
        )
        status, headers, many_releases, many_raw = get_html(
            "/w/ws_console_many/releases", token=token_many,
        )
        record(
            status == 200 and html_headers_ok(headers)
            and "Showing the first 200 server rollout rows ordered by server id; additional workspace rollouts may be omitted." in many_releases
            and "Workspace servers only, up to 200 rows." in many_releases
            and many_releases.count("srv_many_rel") >= 200,
            "releases page shows rollout truncation notice at the 200-row bound",
        )
        status, headers, ws_overview_link, _ = get_html(
            "/w/ws_console_a/overview", token=token_owner,
        )
        status2, _, ws_list_links, _ = get_html("/workspaces", token=token_owner)
        record(
            status == 200 and status2 == 200
            and 'href="/w/ws_console_a/releases"' in ws_overview_link
            and '>Updates</a>' in ws_overview_link
            and 'href="/w/ws_console_a/releases"' in ws_list_links,
            "workspace nav and workspaces cards link the Updates/releases page",
        )

        # Billing page: owner buttons vs admin/member, metadata only, missing row.
        status, headers, billing_html, billing_raw = get_html("/w/ws_console_a/billing", token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and '<h1 class="page-heading">Billing</h1>' in billing_html
            and "<dt>Workspace plan</dt><dd>hosted</dd>" in billing_html
            and "<dt>Billing plan</dt><dd>hosted</dd>" in billing_html
            and "<dt>Subscription status</dt><dd>active</dd>" in billing_html
            and "<dt>Server quantity</dt><dd>2</dd>" in billing_html
            and "<dt>Current period end</dt><dd>2027-01-30 00:00 UTC</dd>" in billing_html
            and "<dt>Cancel at period end</dt><dd>No</dd>" in billing_html
            and "<dt>Has subscription</dt><dd>Yes</dd>" in billing_html
            and 'data-billing-action="checkout"' in billing_html
            and 'data-billing-action="portal"' in billing_html
            and '>Start checkout</button>' in billing_html
            and '>Manage billing</button>' in billing_html
            and 'data-endpoint="/api/workspaces/ws_console_a/billing/checkout"' in billing_html
            and 'data-endpoint="/api/workspaces/ws_console_a/billing/portal"' in billing_html
            and 'id="billing-message"' in billing_html
            and MARKER_STRIPE_CUSTOMER.encode() not in billing_raw
            and MARKER_STRIPE_SUBSCRIPTION.encode() not in billing_raw
            and b"cus_" not in billing_raw and b"sub_" not in billing_raw
            and b"stripe" not in billing_raw.lower()
            and b"card" not in billing_raw.lower() and b"email" not in billing_raw.lower()
            and b"session_id" not in billing_raw,
            "GET /w/{id}/billing for owner shows metadata and checkout/portal buttons without Stripe ids/PII",
        )
        non_owner_ok = True
        for token in (token_admin, token_member):
            st, hd, ht, raw = get_html("/w/ws_console_a/billing", token=token)
            if (
                st != 200 or not html_headers_ok(hd)
                or "<dt>Subscription status</dt><dd>active</dd>" not in ht
                or "data-billing-action" in ht
                or ">Start checkout</button>" in ht
                or ">Manage billing</button>" in ht
                or "/billing/checkout" in ht or "/billing/portal" in ht
                or "Only the workspace owner can start checkout or manage billing." not in ht
                or MARKER_STRIPE_CUSTOMER.encode() in raw
            ):
                non_owner_ok = False
        record(non_owner_ok, "billing page admin/member sees status but no owner-only checkout/portal buttons")
        status, _, missing_billing, _ = get_html("/w/ws_console_b/billing", token=token_member)
        record(
            status == 200 and "<dt>Billing plan</dt><dd>none</dd>" in missing_billing
            and "<dt>Subscription status</dt><dd>none</dd>" in missing_billing
            and "<dt>Server quantity</dt><dd>Not set</dd>" in missing_billing
            and "<dt>Current period end</dt><dd>Not scheduled</dd>" in missing_billing
            and "<dt>Has subscription</dt><dd>No</dd>" in missing_billing
            and "data-billing-action" not in missing_billing,
            "billing page renders missing workspace_billing row as none/null with no buttons for member",
        )
        status, _, billing_cross, _ = get_html("/w/ws_console_a/billing", token=token_b)
        status2, _, _, _ = get_html("/w/ws_console_a/billing")
        record(
            status == 404 and status2 == 401
            and "<h1>Workspace not found</h1>" in billing_cross
            and MARKER_STRIPE_CUSTOMER not in billing_cross,
            "billing page non-member 404 and unauthenticated 401 without leaking Stripe ids",
        )
        status, _, bad_billing, _ = get_html("/w/ws_console_a/billing?x=1", token=token_owner)
        record(status == 400 and "<h1>Invalid request</h1>" in bad_billing,
               "billing page rejects unexpected query parameters with fixed 400")
        status, _, web_billing, _ = get_html("/w/ws_console_web/billing", token=token_web)
        record(
            status == 200 and "&lt;script&gt;alert(&quot;ws&quot;)&lt;/script&gt;" in web_billing
            and "<script>alert" not in web_billing,
            "billing page nav escapes hostile workspace name",
        )

        # Fixed billing landing pages (never read/render/log session_id).
        status, headers, landing_html, _ = get_html("/billing")
        record(
            status == 200 and html_headers_ok(headers)
            and "<h1>Billing</h1>" in landing_html
            and 'href="/workspaces"' in landing_html and 'href="/"' in landing_html,
            "GET /billing renders fixed billing landing page with relative links",
        )
        success_path = f"/billing/success?session_id={MARKER_CHECKOUT_SESSION}"
        status, headers, success_html, success_raw = get_html(success_path, token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and "<h1>Billing success</h1>" in success_html
            and "Checkout complete." in success_html
            and 'href="/workspaces"' in success_html and 'href="/billing"' in success_html
            and "session_id" not in success_html
            and MARKER_CHECKOUT_SESSION.encode() not in success_raw,
            "GET /billing/success renders fixed copy and ignores session_id",
        )
        status, headers, cancel_html, _ = get_html("/billing/cancel?session_id=ignored", token=token_owner)
        record(
            status == 200 and html_headers_ok(headers)
            and "<h1>Checkout canceled</h1>" in cancel_html
            and "Checkout was canceled. No changes were made." in cancel_html
            and 'href="/workspaces"' in cancel_html and 'href="/billing"' in cancel_html
            and "ignored" not in cancel_html,
            "GET /billing/cancel renders fixed cancel copy with relative links",
        )

        # Trusted static assets served by Blood: headers/CSP/content and JS contract.
        status, headers, css_raw = browser.raw("GET", "/assets/console.css")
        css_text_s = css_raw.decode("utf-8", errors="replace")
        record(
            status == 200 and asset_headers_ok(headers, "text/css; charset=utf-8", CSS_CSP)
            and ".workspace-card" in css_text_s and ".data-table" in css_text_s
            and "url(" not in css_text_s and "@import" not in css_text_s
            and "<script" not in css_text_s,
            "GET /assets/console.css serves trusted CSS with asset headers/CSP and no external fetches",
        )
        status, headers, js_raw = browser.raw("GET", "/assets/console.js")
        js_text = js_raw.decode("utf-8", errors="replace")
        billing_map_at = js_text.find("if (code === 'billing_config') { return 'Billing is not configured right now.'; }")
        store_map_at = js_text.find("if (code === 'store_unavailable') { return 'The service is temporarily unavailable.'; }")
        unavailable_at = js_text.find("if (status === 503) { return 'The service is temporarily unavailable.'; }")
        record(
            status == 200 and asset_headers_ok(headers, "text/javascript; charset=utf-8", JS_CSP)
            and "fetch(endpoint, {" in js_text
            and "method: 'POST'" in js_text
            and "credentials: 'same-origin'" in js_text
            and "'Content-Type': 'application/json'" in js_text
            and "'Accept': 'application/json'" in js_text
            and "'/api/workspaces'" in js_text
            and "'/auth/logout'" in js_text
            and "window.location.assign('/')" in js_text
            and "parsed.protocol === 'https:'" in js_text
            and "parsed.protocol === 'http:' && isLoopbackHost(window.location.hostname)" in js_text
            and "already_subscribed" in js_text and "billing_config" in js_text
            and billing_map_at != -1 and store_map_at != -1 and unavailable_at != -1
            and billing_map_at < unavailable_at and store_map_at < unavailable_at
            and "textContent" in js_text
            and not any(x in js_text for x in (
                "innerHTML", "outerHTML", "document.write", "eval(", "document.cookie",
                "localStorage", "console.log", "session_id", "Origin", "Cookie", "Set-Cookie",
            )),
            "GET /assets/console.js serves trusted fetch/redirect/logout glue with prioritised billing error mapping and no forbidden APIs or session data",
        )
        record(
            all(marker not in js_text and marker not in css_text_s for marker in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
                MARKER_STRIPE_CUSTOMER, MARKER_STRIPE_SUBSCRIPTION, UI_WS_NAME, UI_PROJECT_NAME,
                UI_BUDGET_PROJECT_ID, UI_SERVER_NAME, UI_JOB_STAGE, UI_JOB_KEY, token_owner,
                token_web, SESSION_SECRET,
            )),
            "trusted assets never contain metadata, fixtures, tokens or secrets",
        )

        # Scope/security scans over every HTML page fetched above, and GET-only behavior.
        pages_ok = True
        for page in ui_pages:
            for marker in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
                MARKER_STRIPE_CUSTOMER, MARKER_STRIPE_SUBSCRIPTION, MARKER_CHECKOUT_SESSION,
                UI_BUDGET_PROJECT_ID, UI_RELEASE_VERSION, UI_RELEASE_ERROR,
                RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
                token_owner, token_admin, token_member, token_b, token_web, SESSION_SECRET,
            ):
                if marker in page:
                    pages_ok = False
            if any(x in page for x in (
                " onclick=", " onload=", " style=", "<script>", "<script>alert",
                "<style>", "<img", "<svg", "javascript:", "session_id", "transcript",
                "diff", "log tail", "postgres://", "changelog", "signature",
            )):
                pages_ok = False
            if "<script src=\"/assets/console.js\" defer></script>" not in page:
                pages_ok = False
            if any(ch in page for ch in UI_CONTROL_CHARS):
                pages_ok = False
        record(pages_ok, "all rendered HTML pages have external assets only, no inline handlers/styles and no source/secret markers")
        post_status, _, post_raw = browser.raw("POST", "/w/ws_console_a/overview", token=token_owner)
        post_status2, _, _ = browser.raw("POST", "/assets/console.js")
        record(
            post_status in (404, 405) and post_status2 in (404, 405)
            and b"proj_a1" not in post_raw and b"job_a_" not in post_raw,
            "web console page and asset routes are GET-only",
        )

        # Stop service and verify metadata-only logs.
        proc.terminate()
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            rc = -9
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        log_ok = (
            rc in (0, 143, -15)
            and "weft-http route=14 status=200" in log_text
            and "weft-http route=15 status=200" in log_text
            and "weft-http route=16 status=200" in log_text
            and "weft-http route=17 status=200" in log_text
            and "weft-http route=18 status=200" in log_text
            and "weft-http route=14 status=401" in log_text
            and "weft-http route=14 status=404" in log_text
            and "weft-http route=15 status=400" in log_text
            and "weft-http route=19 status=200" in log_text
            and "weft-http route=19 status=303" in log_text
            and "weft-http route=20 status=200" in log_text
            and "weft-http route=20 status=401" in log_text
            and "weft-http route=21 status=200" in log_text
            and "weft-http route=21 status=404" in log_text
            and "weft-http route=22 status=200" in log_text
            and "weft-http route=23 status=200" in log_text
            and "weft-http route=23 status=400" in log_text
            and "weft-http route=24 status=200" in log_text
            and "weft-http route=25 status=200" in log_text
            and "weft-http route=25 status=404" in log_text
            and "weft-http route=26 status=200" in log_text
            and "weft-http route=26 status=404" in log_text
            and "weft-http route=27 status=200" in log_text
            and "weft-http route=28 status=200" in log_text
            and "weft-http route=29 status=200" in log_text
            and "weft-http route=30 status=200" in log_text
            and "weft-http route=31 status=200" in log_text
            and "weft-http route=32 status=200" in log_text
            and "weft-http route=32 status=401" in log_text
            and "weft-http route=32 status=404" in log_text
            and "weft-http route=32 status=400" in log_text
            and "weft-http route=33 status=200" in log_text
            and "weft-http route=33 status=401" in log_text
            and "weft-http route=33 status=404" in log_text
            and "weft-http route=33 status=400" in log_text
            and "weft-http route=39 status=200" in log_text
            and "weft-http route=39 status=401" in log_text
            and "weft-http route=39 status=404" in log_text
            and "weft-http route=39 status=400" in log_text
            and "weft-http route=40 status=200" in log_text
            and "weft-http route=40 status=401" in log_text
            and "weft-http route=40 status=404" in log_text
            and "weft-http route=40 status=400" in log_text
            and "postgres://" not in log_text
            and "Cookie" not in log_text and "Set-Cookie" not in log_text
            and "Authorization" not in log_text and "Bearer" not in log_text
            and "proj_" not in log_text and "ws_console" not in log_text
            and "job_a_" not in log_text
            and CLIENT_SECRET not in log_text and SESSION_SECRET not in log_text
            and HOOK_TOKEN not in log_text
            and all(token not in log_text for token in (
                token_owner, token_admin, token_member, token_b, token_expired, token_revoked,
            ))
            and all(marker not in log_text for marker in (
                MARKER_SETTINGS, MARKER_PROJECT_CREDS, MARKER_REPO_META, MARKER_SERVER_META,
                MARKER_STRIPE_CUSTOMER, MARKER_STRIPE_SUBSCRIPTION, MARKER_CHECKOUT_SESSION,
                UI_WS_NAME, UI_PROJECT_NAME, UI_BUDGET_PROJECT_ID, UI_SERVER_NAME, UI_JOB_STAGE,
                UI_JOB_KEY, UI_RELEASE_VERSION, UI_RELEASE_ERROR,
                RELEASE_CHANGELOG_MARKER, RELEASE_SIGNATURE_MARKER,
                "session_id", "?project_id", "?state=", "?limit=", "?from=", "?to=",
                "?channel=",
            ))
            and all(tok not in log_text for tok in (token_web,))
        )
        record(log_ok, "service logs are route/status only with no cookie, token, query, id, marker or DB URL")
        proc = None

        # Repeated DST hour regression under a non-UTC database session timezone:
        # SQL orders instants correctly while naive ::text timestamps would compare
        # incorrectly ("01:10:00-05" vs "01:30:00-04") and fail DTO ordering with 503.
        token_tz = secrets.token_hex(32)
        hints.append(token_tz)
        tz_db = f"weft_console_read_tz_{os.getpid()}_{secrets.token_hex(4)}"
        if not re.fullmatch(r"weft_console_read_tz_[a-z0-9_]{1,40}", tz_db):
            raise CheckFailure("internal error: unsafe temporary database name")
        tz_url = url_with_database(url, tz_db)
        hints.append(tz_url)
        psql.run(f'CREATE DATABASE "{tz_db}";', use_schema=False)
        psql.run(
            f'ALTER DATABASE "{tz_db}" SET timezone = \'America/New_York\';',
            use_schema=False,
        )
        tz_psql = Psql(tz_url)
        tz_psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        tz_psql.schema = schema
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            tz_psql.run(path.read_text(encoding="utf-8"))
        tz_digest = session_digest(token_tz)
        tz_psql.run(f"""
INSERT INTO workspace (id, name, plan) VALUES ('ws_tz', 'Timezone Workspace', 'hosted');
INSERT INTO console_user (github_user_id, login) VALUES (9901, 'tzuser');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at) VALUES
    ('{tz_digest}', 9901, now() + interval '1 day');
INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_tz', 9901, 'owner');
INSERT INTO release (id, version, channel, manifest_sha256, opencode_image, worker_version,
    min_compatible_version, changelog, signature, published_at, created_at) VALUES
    ('rel_tz_old', '2026.11.1', 'stable', '{"1" * 64}',
     'ghcr.io/weft/opencode@sha256:tzold', '0.0.28', NULL,
     'changelog-tz-old', 'signature-tz-old',
     '2026-11-01 05:30:00+00', '2026-11-01 04:00:00+00'),
    ('rel_tz_new', '2026.11.2', 'stable', '{"2" * 64}',
     'ghcr.io/weft/opencode@sha256:tznew', '0.0.28', NULL,
     'changelog-tz-new', 'signature-tz-new',
     '2026-11-01 06:10:00+00', '2026-11-01 06:10:00+00');
INSERT INTO server (id, workspace_id, name) VALUES ('srv_tz', 'ws_tz', 'worker-tz');
INSERT INTO server_release (workspace_id, server_id, release_id, channel, delivery_mode,
    status, current_version, previous_version, offered_at, staged_at, activated_at,
    failed_at, error_class, created_at, updated_at) VALUES
    ('ws_tz', 'srv_tz', 'rel_tz_old', 'stable', 'automatic', 'failed',
     NULL, NULL, '2026-11-01 05:30:00+00', NULL, NULL, '2026-11-01 05:35:00+00',
     'healthcheck_failed', '2026-11-01 05:30:00+00', '2026-11-01 05:35:00+00'),
    ('ws_tz', 'srv_tz', 'rel_tz_new', 'stable', 'automatic', 'pending',
     NULL, NULL, '2026-11-01 06:10:00+00', NULL, NULL, NULL, NULL,
     '2026-11-01 06:10:00+00', '2026-11-01 06:10:00+00');
""")
        tz_zone = tz_psql.scalar("SHOW timezone;")
        port_tz = free_port()
        log_path_tz = tmp / "service_tz.log"
        log_file_tz = log_path_tz.open("wb")
        proc_tz = subprocess.Popen(
            [str(binary)], cwd=str(ROOT),
            env=service_env(tz_url, schema, port_tz),
            stdout=subprocess.DEVNULL, stderr=log_file_tz,
        )
        log_file_tz.close()
        browser_tz = Browser(port_tz)
        wait_ready(browser_tz, proc_tz, log_path_tz, redact)
        tz_status, tz_headers, tz_raw = browser_tz.raw(
            "GET", "/api/workspaces/ws_tz/releases", token=token_tz,
        )
        try:
            tz_body = json.loads(tz_raw.decode("utf-8")) if tz_raw else None
        except Exception:  # noqa: BLE001
            tz_body = None
        expected_tz_releases = [
            {
                "id": "rel_tz_new",
                "published_at": "2026-11-01T06:10:00.000000Z",
                "created_at": "2026-11-01T06:10:00.000000Z",
            },
            {
                "id": "rel_tz_old",
                "published_at": "2026-11-01T05:30:00.000000Z",
                "created_at": "2026-11-01T04:00:00.000000Z",
            },
        ]
        expected_tz_rollouts = [
            {
                "release_id": "rel_tz_new",
                "status": "pending",
                "offered_at": "2026-11-01T06:10:00.000000Z",
                "created_at": "2026-11-01T06:10:00.000000Z",
                "updated_at": "2026-11-01T06:10:00.000000Z",
            },
            {
                "release_id": "rel_tz_old",
                "status": "failed",
                "offered_at": "2026-11-01T05:30:00.000000Z",
                "failed_at": "2026-11-01T05:35:00.000000Z",
                "created_at": "2026-11-01T05:30:00.000000Z",
                "updated_at": "2026-11-01T05:35:00.000000Z",
            },
        ]
        record(
            tz_zone == "America/New_York"
            and tz_status == 200
            and tz_headers.get("cache-control") == "no-store"
            and tz_headers.get("x-content-type-options") == "nosniff"
            and isinstance(tz_body, dict)
            and [
                (row["id"], row["published_at"], row["created_at"])
                for row in tz_body.get("releases", [])
            ] == [
                (row["id"], row["published_at"], row["created_at"])
                for row in expected_tz_releases
            ]
            and [
                (row["release_id"], row["status"], row["offered_at"], row["created_at"],
                 row["updated_at"], row["failed_at"])
                for row in tz_body.get("server_releases", [])
            ] == [
                (row["release_id"], row["status"], row["offered_at"], row["created_at"],
                 row["updated_at"], row.get("failed_at"))
                for row in expected_tz_rollouts
            ]
            and b"changelog-tz" not in tz_raw and b"signature-tz" not in tz_raw
            and b"rel_tz_new" in tz_raw
            and assert_forbidden_keys(tz_body),
            "releases API normalizes timestamps to UTC and orders repeated DST-hour rows correctly in America/New_York",
        )
        tz_page_status, tz_page_headers, tz_page_raw = browser_tz.raw(
            "GET", "/w/ws_tz/releases", token=token_tz,
        )
        tz_page = tz_page_raw.decode("utf-8", errors="replace")
        record(
            tz_page_status == 200
            and html_headers_ok(tz_page_headers)
            and '<h1 class="page-heading">Updates</h1>' in tz_page
            and "<code>2026.11.2</code>" in tz_page
            and "<code>2026.11.1</code>" in tz_page
            and "2026-11-01T06:10:00.000000Z" in tz_page
            and "2026-11-01T05:30:00.000000Z" in tz_page
            and "01:10:00-05" not in tz_page and "01:30:00-04" not in tz_page
            and "changelog-tz" not in tz_page and "signature-tz" not in tz_page
            and "changelog" not in tz_page.lower() and "signature" not in tz_page.lower(),
            "releases page renders repeated DST-hour rows in normalized UTC under America/New_York",
        )
        proc_tz.terminate()
        try:
            proc_tz.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc_tz.kill()
            proc_tz.wait(timeout=5)
        proc_tz = None
        psql.run(f'DROP DATABASE IF EXISTS "{tz_db}" WITH (FORCE);', use_schema=False)
        tz_db = ""

        # Final DB marker and session-digest checks.
        marker_count = scalar(
            psql,
            "SELECT count(*) FROM workspace WHERE settings::text LIKE '%fixture-settings-marker%';",
        )
        release_marker_count = scalar(
            psql,
            "SELECT count(*) FROM release WHERE changelog LIKE '%fixture-release-%' "
            "AND signature LIKE '%fixture-release-%';",
        )
        record(
            marker_count == "1" and release_marker_count == "5",
            "fixture JSONB and release changelog/signature markers stayed in DB fixtures and were never emitted",
        )
        all_tokens = (
            token_owner, token_admin, token_member, token_b, token_expired, token_revoked,
            token_many, token_locale, token_unicode, token_web,
        )
        raw_tokens_in_db = 0
        for token in all_tokens:
            raw_tokens_in_db += int(scalar(
                psql,
                "SELECT count(*) FROM console_login_session WHERE session_digest = "
                f"{sql_literal(token)};",
            ))
        record(
            raw_tokens_in_db == 0
            and scalar(psql, "SELECT count(*) FROM console_login_session WHERE session_digest !~ '^[0-9a-f]{64}$';") == "0"
            and scalar(psql, "SELECT count(*) FROM console_login_session;") == str(len(all_tokens))
            and scalar(psql, "SELECT count(*) FROM console_login_session WHERE session_digest IN (" + ",".join(sql_literal(session_digest(t)) for t in all_tokens) + ");") == str(len(all_tokens)),
            "DB stores only keyed HMAC session digests; raw session tokens are absent",
        )

        member_tokens = {
            key: secrets.token_hex(32)
            for key in ("owner", "admin", "member", "second", "outsider")
        }
        hints.extend(member_tokens.values())
        member_logs = [tmp / "service-members-a.log", tmp / "service-members-b.log"]
        member_clients: list[Browser] = []
        for member_log in member_logs:
            port = free_port()
            env = service_env(url, schema, port)
            with member_log.open("wb") as member_file:
                member_proc = subprocess.Popen(
                    [str(binary)], cwd=str(ROOT), env=env,
                    stdout=subprocess.DEVNULL, stderr=member_file,
                )
            member_procs.append(member_proc)
            client = Browser(port)
            wait_ready(client, member_proc, member_log, redact)
            member_clients.append(client)
        member_checks(
            psql, member_clients[0], member_clients[1], member_logs[0], record, member_tokens,
        )

        form_tokens = {
            key: secrets.token_hex(32) for key in ("owner", "admin", "member", "outsider")
        }
        hints.extend(form_tokens.values())
        server_form_checks(psql, member_clients[1], member_logs[1], record, form_tokens)

        intake_tokens = {
            key: secrets.token_hex(32) for key in ("owner", "admin", "member", "outsider")
        }
        hints.extend(intake_tokens.values())
        intake_log = tmp / "service-intake.log"
        intake_port = free_port()
        intake_env = service_env(url, schema, intake_port)
        intake_env.update({
            "WEFT_HOOK_WORKSPACE_ID": "ws_intake",
            "WEFT_HOOK_PROJECT_ID": "proj_in",
            "WEFT_HOOK_REPO_ID": "repo_in",
            "WEFT_HOOK_REPO": "Weftsh/intake",
            "WEFT_HOOK_PATH": "/api/job-hook",
        })
        with intake_log.open("wb") as intake_file:
            intake_proc = subprocess.Popen(
                [str(binary)], cwd=str(ROOT), env=intake_env,
                stdout=subprocess.DEVNULL, stderr=intake_file,
            )
        member_procs.append(intake_proc)
        intake_client = Browser(intake_port)
        wait_ready(intake_client, intake_proc, intake_log, redact)
        intake_checks(psql, intake_client, intake_log, record, intake_tokens)

        print(f"INTEGRATION: {passed} passed, {failed} failed")
        code = 0 if failed == 0 else 1
    except Exception as exc:  # noqa: BLE001 - fail with a redacted message
        message = str(exc)
        if psql is not None:
            message = redact_with(psql, hints, message)
        else:
            message = redact_secrets(message, hints)
        print(f"FAIL: {message}")
        code = 1
    finally:
        if proc_tz is not None and proc_tz.poll() is None:
            proc_tz.terminate()
            try:
                proc_tz.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc_tz.kill()
        if tz_db and psql is not None:
            try:
                psql.run(
                    f'DROP DATABASE IF EXISTS "{tz_db}" WITH (FORCE);',
                    use_schema=False, check=False, timeout=30,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"FAIL cleanup temporary database: {redact_with(psql, hints, str(exc))}")
                code = 1
        for member_proc in member_procs:
            if member_proc.poll() is None:
                member_proc.terminate()
                try:
                    member_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    member_proc.kill()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if tmp_dir is not None:
            tmp_dir.cleanup()
        if created and psql is not None:
            try:
                cleanup = psql.run(
                    f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;',
                    use_schema=False, check=False, timeout=30,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"FAIL cleanup temporary schema: {redact_with(psql, hints, str(exc))}")
                code = 1
            else:
                if cleanup.returncode == 0:
                    print("PASS cleanup temporary schema")
                else:
                    detail = redact_with(psql, hints, (cleanup.stderr or cleanup.stdout or "").strip())
                    print(f"FAIL cleanup temporary schema: {detail}")
                    code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
