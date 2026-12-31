#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for server registration and hosted plan server limits.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies all db/migrations, seeds console users/sessions/memberships,
billing states and server rows, builds `mill.http_service.main`, starts two service processes
against the same schema (for cross-process workspace-lock concurrency) plus one service without
auth config, and drives real HTTP requests against `POST /api/workspaces/{id}/servers` and the
existing `GET /api/workspaces/{id}/servers` list. It verifies session auth, CSRF Origin/JSON
Content-Type ordering, body cap and name validation, role/tenant denials without mutation,
metadata-only ServerView responses, DB defaults and credential columns, extra-field ignoring,
plan-limit enforcement (included 2, live active/past_due hosted subscription quantity,
canceled/incomplete/no-subscription/non-hosted/invalid fallbacks, self_host/enterprise
uncapped, cancel_at_period_end ignored), duplicate-name handling, cross-process concurrent
registration serialization, metadata-only logs/DB scans and temporary-schema cleanup. No real
credentials are used; output redacts the database URL and all test-only tokens/sentinels.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_server_register.py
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
CLIENT_ID = "server-register-oauth-client-id"
CLIENT_SECRET = "server-register-oauth-client-secret-placeholder"
SESSION_SECRET = "server-register-session-secret-placeholder-0123456789"
HOOK_TOKEN = "server-register-hook-credential-placeholder"
SESSION_COOKIE = "weft_session"
SESSION_DOMAIN = "weft-console-session-v1"
SENTINEL_SECRET = "SENTINEL_SERVER_REGISTER_SECRET_MARKER"
SENTINEL_METADATA = "SENTINEL_SERVER_REGISTER_METADATA_MARKER"
SENTINEL_CHOSEN_ID = "srv_chosen_00000000000000000000000000000000"
def stripe_customer_marker(ws: str) -> str:
    return "cus_SERVERREGISTER" + ws.replace("_", "").upper()


def stripe_subscription_marker(ws: str) -> str:
    return "sub_SERVERREGISTER" + ws.replace("_", "").upper()


BILLING_WORKSPACES = (
    "ws_active4", "ws_pastdue3", "ws_nosub", "ws_canceled4", "ws_incomplete",
    "ws_qty1", "ws_nonhosted", "ws_cape",
)
STRIPE_MARKERS = [
    marker
    for ws in BILLING_WORKSPACES
    for marker in (stripe_customer_marker(ws), stripe_subscription_marker(ws))
]
MARKER_STRIPE_CUSTOMER = stripe_customer_marker("ws_extra")
SERVER_VIEW_KEYS = {
    "id", "name", "status", "channel", "delivery_mode", "worker_version", "opencode_image",
    "current_version", "previous_version", "total_slots", "leased_slots", "reserved_slots",
    "free_slots", "last_heartbeat_at", "created_at", "updated_at",
}
FORBIDDEN_KEYS = {
    "metadata", "settings", "connect_digest", "connect_digest_issued_at", "connect_revoked_at",
    "connection_epoch", "runtime_supported", "reported_cores", "reported_mem_gb",
    "reported_disk_gb", "secret", "secrets", "token", "cookie", "authorization",
    "password", "stripe_customer_id", "stripe_subscription_id", "plan", "role", "server_quantity",
    "transcript", "diff", "logs", "prompt",
}
AUTH_ENV_KEYS = (
    "GITHUB_OAUTH_CLIENT_ID", "GITHUB_OAUTH_CLIENT_SECRET", "WEFT_OAUTH_REDIRECT_URI",
    "WEFT_PUBLIC_URL", "WEFT_SESSION_SECRET", "WEFT_SESSION_TTL_SECS", "WEFT_CONSOLE_URL",
    "WEFT_DEV_LOCAL", "GITHUB_OAUTH_AUTHORIZE_URL", "GITHUB_OAUTH_TOKEN_URL",
    "GITHUB_OAUTH_USER_URL",
)

USER_OWNER = 6001
USER_ADMIN = 6002
USER_MEMBER = 6003
USER_OUTSIDER = 6004
USER_EXTRA_OWNER = 6005

OWNED_WORKSPACES = (
    "ws_self", "ws_enterprise", "ws_extra", "ws_nobill", "ws_active4",
    "ws_pastdue3", "ws_nosub", "ws_canceled4", "ws_incomplete", "ws_qty1", "ws_nonhosted",
    "ws_cape", "ws_race", "ws_race_name",
)

SEED_SQL = f"""
INSERT INTO console_user (github_user_id, login) VALUES
    ({USER_OWNER}, 'reg-owner'),
    ({USER_ADMIN}, 'reg-admin'),
    ({USER_MEMBER}, 'reg-member'),
    ({USER_OUTSIDER}, 'reg-outsider'),
    ({USER_EXTRA_OWNER}, 'reg-owner-two');

INSERT INTO workspace (id, name, plan) VALUES
    ('ws_hosted', 'Hosted Workspace', 'hosted'),
    ('ws_self', 'Self Host Workspace', 'self_host'),
    ('ws_enterprise', 'Enterprise Workspace', 'enterprise'),
    ('ws_extra', 'Extra Fields Workspace', 'hosted'),
    ('ws_nobill', 'No Billing Workspace', 'hosted'),
    ('ws_active4', 'Active Four Workspace', 'hosted'),
    ('ws_pastdue3', 'Past Due Three Workspace', 'hosted'),
    ('ws_nosub', 'Active No Subscription Workspace', 'hosted'),
    ('ws_canceled4', 'Canceled Four Workspace', 'hosted'),
    ('ws_incomplete', 'Incomplete Workspace', 'hosted'),
    ('ws_qty1', 'Quantity One Workspace', 'hosted'),
    ('ws_nonhosted', 'Non Hosted Billing Plan Workspace', 'hosted'),
    ('ws_cape', 'Cancel At Period End Workspace', 'hosted'),
    ('ws_race', 'Race Workspace', 'hosted'),
    ('ws_race_name', 'Race Name Workspace', 'hosted'),
    ('ws_other', 'Other Tenant Workspace', 'hosted');

INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_hosted', {USER_OWNER}, 'owner'),
    ('ws_hosted', {USER_ADMIN}, 'admin'),
    ('ws_hosted', {USER_MEMBER}, 'member'),
    ('ws_other', {USER_OUTSIDER}, 'owner')
"""

for _ws in OWNED_WORKSPACES:
    SEED_SQL += (
        f",\n    ('{_ws}', {USER_OWNER}, 'owner')"
    )
SEED_SQL += ";\n"

SEED_SQL += f"""
INSERT INTO workspace_billing (workspace_id, stripe_customer_id, stripe_subscription_id, plan, server_quantity, status, cancel_at_period_end, last_event_created) VALUES
    ('ws_active4', '{stripe_customer_marker("ws_active4")}', '{stripe_subscription_marker("ws_active4")}', 'hosted', 4, 'active', false, 1),
    ('ws_pastdue3', '{stripe_customer_marker("ws_pastdue3")}', '{stripe_subscription_marker("ws_pastdue3")}', 'hosted', 3, 'past_due', false, 1),
    ('ws_nosub', '{stripe_customer_marker("ws_nosub")}', NULL, 'hosted', 4, 'active', false, 1),
    ('ws_canceled4', '{stripe_customer_marker("ws_canceled4")}', '{stripe_subscription_marker("ws_canceled4")}', 'hosted', 5, 'canceled', false, 1),
    ('ws_incomplete', '{stripe_customer_marker("ws_incomplete")}', '{stripe_subscription_marker("ws_incomplete")}', 'hosted', 5, 'incomplete', false, 1),
    ('ws_qty1', '{stripe_customer_marker("ws_qty1")}', '{stripe_subscription_marker("ws_qty1")}', 'hosted', 1, 'active', false, 1),
    ('ws_nonhosted', '{stripe_customer_marker("ws_nonhosted")}', '{stripe_subscription_marker("ws_nonhosted")}', 'self_host', 10, 'active', false, 1),
    ('ws_cape', '{stripe_customer_marker("ws_cape")}', '{stripe_subscription_marker("ws_cape")}', 'hosted', 4, 'active', true, 1);

INSERT INTO server (id, workspace_id, name, status, channel, delivery_mode, total_slots, leased_slots, reserved_slots, metadata) VALUES
    ('srv_canceled_seed_1', 'ws_canceled4', 'seed-1', 'ready', 'stable', 'automatic', 4, 1, 0, '{{}}'::jsonb),
    ('srv_canceled_seed_2', 'ws_canceled4', 'seed-2', 'offline', 'stable', 'automatic', 1, 0, 0, '{{}}'::jsonb),
    ('srv_canceled_seed_3', 'ws_canceled4', 'seed-3', 'error', 'canary', 'approve', 2, 1, 0, '{{}}'::jsonb),
    ('srv_canceled_seed_4', 'ws_canceled4', 'seed-4', 'draining', 'stable', 'automatic', 1, 0, 0, '{{}}'::jsonb),
    ('srv_race_seed_1', 'ws_race', 'race-seed', 'offline', 'stable', 'automatic', 1, 0, 0, '{{}}'::jsonb);
"""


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


def session_digest(token: str) -> str:
    return hmac_hex(SESSION_SECRET, SESSION_DOMAIN, token)


def sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def json_obj(data: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception:  # noqa: BLE001 - test assertion helper
        return {}
    return parsed if isinstance(parsed, dict) else {}


def has_forbidden_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, inner in value.items():
            if str(key).lower() in FORBIDDEN_KEYS:
                return True
            if has_forbidden_key(inner):
                return True
        return False
    if isinstance(value, list):
        return any(has_forbidden_key(item) for item in value)
    return False


class Browser:
    def __init__(self, port: int, session_token: str | None = None) -> None:
        self.port = port
        self.cookies: dict[str, str] = {}
        if session_token is not None:
            self.cookies[SESSION_COOKIE] = session_token

    def raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers: dict[str, str] = {"Connection": "close"}
        if headers:
            req_headers.update(headers)
        if self.cookies:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if body is not None:
            req_headers.setdefault("Content-Length", str(len(body)))
        conn = http.client.HTTPConnection(HOST, self.port, timeout=20)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
            raw_headers = resp.getheaders()
        finally:
            conn.close()
        lower: dict[str, str] = {}
        for name, value in raw_headers:
            lname = name.lower()
            if lname not in lower:
                lower[lname] = value
        return status, lower, data


def read_log(path: Path) -> str:
    if path.exists():
        return path.read_text(encoding="utf-8", errors="replace")
    return ""


def wait_ready(client: Browser, proc: subprocess.Popen[bytes], log_path: Path, redact) -> None:
    deadline = time.monotonic() + 20.0
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise CheckFailure(
                f"service exited early with {proc.returncode}; logs: {redact(read_log(log_path))}"
            )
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
        "WEFT_HOOK_WORKSPACE_ID": "ws_hook",
        "WEFT_HOOK_PROJECT_ID": "proj_hook",
        "WEFT_HOOK_REPO_ID": "repo_hook",
        "WEFT_HOOK_REPO": "Weftsh/mill",
        "WEFT_HTTP_PORT": str(port),
        "GITHUB_OAUTH_CLIENT_ID": CLIENT_ID,
        "GITHUB_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
        "WEFT_OAUTH_REDIRECT_URI": f"http://{HOST}:{port}/auth/github/callback",
        "WEFT_SESSION_SECRET": SESSION_SECRET,
        "WEFT_CONSOLE_URL": f"http://{HOST}:{port}/console-home",
        "WEFT_DEV_LOCAL": "1",
    })
    return env


def start_service(
    binary: Path, env: dict[str, str], tmp: Path, name: str, port: int, redact,
) -> tuple[subprocess.Popen[bytes], Path, Browser]:
    log_path = tmp / f"{name}.log"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(
        [str(binary)], cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=log_file,
    )
    log_file.close()
    browser = Browser(port)
    wait_ready(browser, proc, log_path, redact)
    return proc, log_path, browser


def stop_service(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_server_register.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_server_register_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_server_register_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    procs: list[subprocess.Popen[bytes]] = []
    log_paths: list[Path] = []
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    hints: list[str] = [
        CLIENT_ID, CLIENT_SECRET, SESSION_SECRET, HOOK_TOKEN, SENTINEL_SECRET,
        SENTINEL_METADATA, SENTINEL_CHOSEN_ID, MARKER_STRIPE_CUSTOMER, *STRIPE_MARKERS,
        "Authorization", "Cookie", "weft_session",
    ]
    tokens: dict[str, str] = {}
    passed = 0
    failed = 0
    try:
        psql = Psql(url)
        psql.schema = schema
        redact = lambda text: redact_secrets(psql.redact(text), hints)
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            psql.run(path.read_text(encoding="utf-8"))
        psql.run(SEED_SQL)

        def record(ok: bool, name: str) -> None:
            nonlocal passed, failed
            if ok:
                passed += 1
            else:
                failed += 1
            print(f"{'PASS' if ok else 'FAIL'} {name}")

        def new_session(
            label: str,
            *,
            created_sql: str = "now()",
            expires_sql: str = "now() + interval '1 day'",
            revoked: bool = False,
        ) -> str:
            assert psql is not None
            token = secrets.token_hex(32)
            digest = session_digest(token)
            tokens[label] = token
            hints.extend([token, digest])
            revoked_sql = "now()" if revoked else "NULL"
            psql.run(
                "INSERT INTO console_login_session (session_digest, github_user_id, created_at, expires_at, revoked_at) "
                f"VALUES ({sql_literal(digest)}, {USER_OWNER}, {created_sql}, {expires_sql}, {revoked_sql});"
            )
            return token

        owner_token = new_session("owner")
        expired_token = new_session(
            "expired",
            created_sql="now() - interval '2 minutes'",
            expires_sql="now() - interval '1 second'",
        )
        revoked_token = new_session("revoked", revoked=True)

        def user_session(user_id: int) -> str:
            assert psql is not None
            token = secrets.token_hex(32)
            digest = session_digest(token)
            hints.extend([token, digest])
            psql.run(
                "INSERT INTO console_login_session (session_digest, github_user_id, expires_at) "
                f"VALUES ({sql_literal(digest)}, {user_id}, now() + interval '1 day');"
            )
            return token

        admin_token = user_session(USER_ADMIN)
        member_token = user_session(USER_MEMBER)
        outsider_token = user_session(USER_OUTSIDER)

        port1 = free_port()
        port2 = free_port()
        port_noauth = free_port()
        origin1 = f"http://{HOST}:{port1}"
        origin2 = f"http://{HOST}:{port2}"
        blood = find_blood()
        tmp_dir = tempfile.TemporaryDirectory(prefix="weft-server-register-")
        tmp = Path(tmp_dir.name)
        binary = tmp / "http_service"
        build_service(blood, binary, redact)

        proc1, log1, _ = start_service(binary, service_env(url, schema, port1), tmp, "service1", port1, redact)
        procs.append(proc1)
        log_paths.append(log1)
        proc2, log2, _ = start_service(binary, service_env(url, schema, port2), tmp, "service2", port2, redact)
        procs.append(proc2)
        log_paths.append(log2)
        noauth_env = service_env(url, schema, port_noauth)
        for key in AUTH_ENV_KEYS:
            noauth_env.pop(key, None)
        proc_noauth, log_noauth, _ = start_service(binary, noauth_env, tmp, "noauth", port_noauth, redact)
        procs.append(proc_noauth)
        log_paths.append(log_noauth)

        owner = Browser(port1, owner_token)
        admin = Browser(port1, admin_token)
        member = Browser(port1, member_token)
        outsider = Browser(port1, outsider_token)
        owner2 = Browser(port2, owner_token)

        def post_register(
            browser: Browser,
            ws: str,
            body: bytes,
            *,
            origin: str | None = origin1,
            content_type: str | None = "application/json",
            expected_port: int = port1,
        ) -> tuple[int, dict[str, str], bytes]:
            headers: dict[str, str] = {}
            if origin is not None:
                headers["Origin"] = origin
            if content_type is not None:
                headers["Content-Type"] = content_type
            path = f"/api/workspaces/{ws}/servers" if ws else "/api/workspaces//servers"
            return browser.raw("POST", path, body=body, headers=headers)

        def post_name(
            browser: Browser,
            ws: str,
            name: str,
            *,
            origin: str | None = origin1,
            extra: dict[str, Any] | None = None,
        ) -> tuple[int, dict[str, str], bytes]:
            payload: dict[str, Any] = {"name": name}
            if extra:
                payload.update(extra)
            return post_register(browser, ws, json.dumps(payload).encode("utf-8"), origin=origin)

        def server_count(ws: str) -> int:
            assert psql is not None
            return int(psql.scalar(
                f"SELECT count(*) FROM server WHERE workspace_id = {sql_literal(ws)};"
            ))

        def is_metadata_view(status: int, headers: dict[str, str], body: dict[str, Any], expected_name: str | None = None) -> bool:
            return (
                status == 201
                and headers.get("cache-control") == "no-store"
                and headers.get("x-content-type-options") == "nosniff"
                and "application/json" in headers.get("content-type", "")
                and set(body.keys()) == SERVER_VIEW_KEYS
                and not has_forbidden_key(body)
                and re.fullmatch(r"srv_[0-9a-f]{32}", str(body.get("id", ""))) is not None
                and body.get("status") == "offline"
                and body.get("channel") == "stable"
                and body.get("delivery_mode") == "automatic"
                and body.get("total_slots") == 1
                and body.get("leased_slots") == 0
                and body.get("reserved_slots") == 0
                and body.get("free_slots") == 1
                and body.get("worker_version") is None
                and body.get("opencode_image") is None
                and body.get("current_version") is None
                and body.get("previous_version") is None
                and body.get("last_heartbeat_at") is None
                and isinstance(body.get("created_at"), str) and bool(body.get("created_at"))
                and isinstance(body.get("updated_at"), str) and bool(body.get("updated_at"))
                and (expected_name is None or body.get("name") == expected_name)
            )

        # ------------------------------------------------------------- preserved health/routes
        status, headers, raw = Browser(port1).raw("GET", "/healthz")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and '"metadata_only":true' in raw.decode("utf-8", errors="replace"),
            "healthz still works metadata-only alongside server registration",
        )
        status, _, _ = Browser(port1).raw("GET", "/api/jobs")
        record(status == 401, "existing bearer GET /api/jobs still rejects missing auth with 401")

        # ------------------------------------------------------------- auth/csrf/role/tenant
        valid_body = json.dumps({"name": "Owner Box"}).encode("utf-8")
        no_session = post_register(Browser(port1), "ws_hosted", valid_body)
        record(
            no_session[0] == 401 and json_obj(no_session[2]) == {"error": "unauthorized"}
            and no_session[1].get("cache-control") == "no-store"
            and server_count("ws_hosted") == 0,
            "missing session returns 401 unauthorized with no server mutation",
        )
        status, headers, raw = post_register(Browser(port1, "bad"), "ws_hosted", valid_body)
        record(status == 401 and json_obj(raw) == {"error": "unauthorized"}, "invalid session returns 401 unauthorized")
        status_exp, _, raw_exp = post_register(Browser(port1, expired_token), "ws_hosted", valid_body)
        status_rev, _, raw_rev = post_register(Browser(port1, revoked_token), "ws_hosted", valid_body)
        record(
            status_exp == 401 and json_obj(raw_exp) == {"error": "unauthorized"}
            and status_rev == 401 and json_obj(raw_rev) == {"error": "unauthorized"},
            "expired and revoked sessions return 401 unauthorized",
        )
        noauth = Browser(port_noauth, owner_token)
        status, headers, raw = noauth.raw(
            "POST", "/api/workspaces/ws_hosted/servers", body=valid_body,
            headers={"Origin": f"http://{HOST}:{port_noauth}", "Content-Type": "application/json"},
        )
        record(status == 503 and server_count("ws_hosted") == 0, "missing auth config fails closed 503 on registration")
        status, _, raw = post_register(owner, "ws_hosted", valid_body, origin=None)
        status_evil, _, raw_evil = post_register(owner, "ws_hosted", valid_body, origin="https://evil.example")
        record(
            status == 403 and json_obj(raw) == {"error": "forbidden"}
            and status_evil == 403 and json_obj(raw_evil) == {"error": "forbidden"}
            and server_count("ws_hosted") == 0,
            "missing or mismatched Origin returns 403 forbidden before body/DB",
        )
        status, _, raw = post_register(owner, "ws_hosted", valid_body, content_type="text/plain")
        status_none, _, raw_none = post_register(owner, "ws_hosted", valid_body, content_type=None)
        record(
            status == 415 and json_obj(raw) == {"error": "unsupported_media_type"}
            and status_none == 415 and json_obj(raw_none) == {"error": "unsupported_media_type"},
            "missing or non-JSON Content-Type returns 415 unsupported_media_type",
        )
        def boundary_body(size: int, name: str) -> bytes:
            prefix = '{"name":"' + name + '","pad":"'
            suffix = '"}'
            pad_len = size - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8"))
            body_bytes = (prefix + "x" * pad_len + suffix).encode("utf-8")
            assert len(body_bytes) == size
            return body_bytes

        exact_8192 = boundary_body(8192, "Boundary Box")
        status_boundary, headers_boundary, raw_boundary = post_register(owner, "ws_self", exact_8192)
        record(
            is_metadata_view(status_boundary, headers_boundary, json_obj(raw_boundary), "Boundary Box"),
            "body of exactly 8192 bytes is accepted (ignored pad field)",
        )
        big_body = boundary_body(8193, "Too Big")
        status, headers, raw = post_register(owner, "ws_hosted", big_body)
        record(
            status == 413 and json_obj(raw) == {"error": "payload_too_large"}
            and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and server_count("ws_hosted") == 0,
            "body of 8193 bytes returns 413 payload_too_large JSON",
        )
        status, _, raw = Browser(port1).raw("GET", "/api/workspaces/ws_hosted/servers")
        record(
            status == 401 and json_obj(raw) == {"error": "unauthorized"},
            "existing GET /servers still rejects missing session with 401",
        )
        status, _, raw = outsider.raw("GET", "/api/workspaces/ws_hosted/servers")
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"},
            "existing GET /servers still hides workspace from non-members with 404",
        )
        status_noauth, _, _ = post_register(Browser(port1), "ws_hosted", big_body)
        status_badorigin, _, _ = post_register(owner, "ws_hosted", big_body, origin="https://evil.example")
        record(
            status_noauth == 401 and status_badorigin == 403,
            "auth and CSRF checks run before the 8192-byte body cap",
        )
        status, _, raw = post_register(member, "ws_hosted", valid_body)
        record(
            status == 403 and json_obj(raw) == {"error": "forbidden"}
            and server_count("ws_hosted") == 0,
            "member role is forbidden (403) with no server mutation",
        )
        status, _, raw = post_register(outsider, "ws_hosted", valid_body)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"}
            and server_count("ws_hosted") == 0,
            "non-member returns non-enumerating 404 with no mutation",
        )
        status, _, raw = post_register(owner, "ws_missing", valid_body)
        record(status == 404 and json_obj(raw) == {"error": "not_found"}, "unknown workspace returns 404 not_found")
        status, _, raw = post_name(outsider, "ws_other", "Other Box")
        status_cross, _, raw_cross = post_register(outsider, "ws_hosted", valid_body)
        record(
            status == 201 and status_cross == 404 and json_obj(raw_cross) == {"error": "not_found"}
            and server_count("ws_other") == 1 and server_count("ws_hosted") == 0,
            "cross-tenant registration on another workspace returns 404 with no mutation",
        )
        long_ws = "w" * 129
        status, _, raw = post_register(owner, long_ws, valid_body)
        record(status == 404 and json_obj(raw) == {"error": "not_found"}, "invalid workspace id returns 404")

        # ------------------------------------------------------------- body/name validation
        malformed_bodies = [b"", b"not json", b"[]", b"\"worker\"", b"null"]
        malformed_ok = True
        for bad_body in malformed_bodies:
            status, headers, raw = post_register(owner, "ws_hosted", bad_body)
            malformed_ok = malformed_ok and status == 400 and json_obj(raw) == {"error": "bad_request"} and headers.get("cache-control") == "no-store"
        record(malformed_ok, "empty/malformed/non-object JSON bodies return 400 bad_request")
        shape_bodies = [
            b"{}",
            b"{\"other\":\"value\"}",
            b"{\"name\":123}",
            b"{\"name\":null}",
            b"{\"name\":[\"x\"]}",
        ]
        shape_ok = True
        for bad_body in shape_bodies:
            status, _, raw = post_register(owner, "ws_hosted", bad_body)
            shape_ok = shape_ok and status == 400 and json_obj(raw) == {"error": "bad_request"}
        record(shape_ok, "missing or non-string name bodies return 400 bad_request")
        invalid_name_bodies = [
            b"{\"name\":\"\"}",
            b"{\"name\":\"   \"}",
            b"{\"name\":\"\\u3000\\u00a0\"}",
            b"{\"name\":\"bad\\u0000name\"}",
            b"{\"name\":\"bad\\nname\"}",
            b"{\"name\":\"bad\\tname\"}",
            b"{\"name\":\"bad\\u007fname\"}",
            b"{\"name\":\"bad\\u0085name\"}",
        ]
        invalid_name_ok = True
        for bad_body in invalid_name_bodies:
            status, _, raw = post_register(owner, "ws_hosted", bad_body)
            invalid_name_ok = invalid_name_ok and status == 400 and json_obj(raw) == {"error": "bad_request"}
        record(invalid_name_ok, "empty/whitespace-only/control-scalar names return 400 bad_request")
        status, _, raw = post_register(owner, "ws_hosted", b"{\"name\":\"one\",\"name\":\"two\"}")
        record(
            status == 400 and json_obj(raw) == {"error": "bad_request"} and server_count("ws_hosted") == 0,
            "duplicate name JSON keys return 400 bad_request with no DB row",
        )
        status_a, _, raw_a = post_name(owner, "ws_hosted", "a" * 201)
        status_e, _, raw_e = post_name(owner, "ws_hosted", "é" * 201)
        record(
            status_a == 400 and json_obj(raw_a) == {"error": "bad_request"}
            and status_e == 400 and json_obj(raw_e) == {"error": "bad_request"}
            and server_count("ws_hosted") == 0,
            "201-scalar ASCII and multibyte names return 400 bad_request",
        )
        status_e200 = post_name(owner, "ws_self", "é" * 200)
        record(
            status_e200[0] == 201 and json_obj(status_e200[2]).get("name") == "é" * 200,
            "200-scalar multibyte name is accepted with 201 and exact name echoed",
        )
        assert psql is not None
        record(
            psql.scalar(
                "SELECT count(*) FROM server WHERE workspace_id='ws_self' AND length(name)=200 "
                "AND name = repeat('é', 200);"
            ) == "1",
            "200-char multibyte server name stored losslessly with PostgreSQL character length 200",
        )
        status_pad, _, raw_pad = post_name(owner, "ws_enterprise", "  padded  ")
        record(
            status_pad == 201 and json_obj(raw_pad).get("name") == "  padded  ",
            "server name with surrounding spaces is accepted and preserved without trimming",
        )

        # ------------------------------------------------------------- extra fields ignored
        extra_payload = {
            "name": "Extra Box",
            "id": SENTINEL_CHOSEN_ID,
            "workspace_id": "ws_other",
            "plan": "self_host",
            "role": "owner",
            "status": "ready",
            "channel": "canary",
            "delivery_mode": "approve",
            "total_slots": 99,
            "leased_slots": 9,
            "reserved_slots": 8,
            "metadata": {"injected": SENTINEL_METADATA},
            "connect_digest": SENTINEL_SECRET,
            "connection_epoch": 7,
            "stripe_customer_id": MARKER_STRIPE_CUSTOMER,
            "server_quantity": 99,
            "secret": SENTINEL_SECRET,
        }
        status, headers, raw = post_register(owner, "ws_extra", json.dumps(extra_payload).encode("utf-8"))
        body = json_obj(raw)
        text = raw.decode("utf-8", errors="replace")
        record(
            is_metadata_view(status, headers, body, "Extra Box")
            and body.get("id") != SENTINEL_CHOSEN_ID
            and SENTINEL_METADATA not in text and SENTINEL_SECRET not in text
            and MARKER_STRIPE_CUSTOMER not in text,
            "extra body fields are ignored and cannot choose id/status/slots/metadata/credentials",
        )
        extra_id = str(body.get("id", ""))
        status, headers, raw = post_name(owner, "ws_extra", "Extra Two")
        record(is_metadata_view(status, headers, json_obj(raw), "Extra Two"), "second server within hosted base limit succeeds")
        status, headers, raw = post_register(
            owner, "ws_extra",
            json.dumps({"name": "Extra Three", "plan": "self_host", "server_quantity": 99, "role": "owner"}).encode("utf-8"),
        )
        record(
            status == 409 and json_obj(raw) == {"error": "server_limit", "limit": 2}
            and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and server_count("ws_extra") == 2,
            "extra plan/quantity fields cannot bypass the hosted base limit (409 server_limit limit 2)",
        )
        assert psql is not None
        db_ok = psql.scalar(
            "SELECT (status='offline' AND channel='stable' AND delivery_mode='automatic' "
            "AND total_slots=1 AND leased_slots=0 AND reserved_slots=0 AND metadata='{}'::jsonb "
            "AND connect_digest IS NULL AND connect_digest_issued_at IS NULL AND connect_revoked_at IS NULL "
            "AND connection_epoch=0 AND runtime_supported=false AND worker_version IS NULL "
            "AND opencode_image IS NULL AND current_version IS NULL AND previous_version IS NULL "
            "AND current_release_id IS NULL AND previous_release_id IS NULL AND last_heartbeat_at IS NULL) "
            f"FROM server WHERE workspace_id='ws_extra' AND name='Extra Box' AND id={sql_literal(extra_id)};"
        )
        record(db_ok == "t", "registered row keeps server defaults and null credential columns in Postgres")

        # ------------------------------------------------------------- owner/admin success + list
        status, headers, raw = post_name(owner, "ws_hosted", "Owner Box")
        owner_body = json_obj(raw)
        owner_id = str(owner_body.get("id", ""))
        record(is_metadata_view(status, headers, owner_body, "Owner Box"), "owner registers server: 201 exact metadata-only ServerView")
        status, headers, raw = post_name(admin, "ws_hosted", "Admin Box")
        admin_body = json_obj(raw)
        admin_id = str(admin_body.get("id", ""))
        record(
            is_metadata_view(status, headers, admin_body, "Admin Box")
            and admin_id != owner_id and server_count("ws_hosted") == 2,
            "admin registers server within limit: 201 metadata-only ServerView with distinct id",
        )
        status, headers, raw = owner.raw("GET", "/api/workspaces/ws_hosted/servers")
        listed = json_obj(raw)
        servers = listed.get("servers") if isinstance(listed.get("servers"), list) else []
        by_id = {item.get("id"): item for item in servers if isinstance(item, dict)}
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and listed.get("workspace_id") == "ws_hosted"
            and len(servers) == 2
            and owner_id in by_id and admin_id in by_id
            and all(by_id[sid].get("free_slots") == 1 and by_id[sid].get("total_slots") == 1 for sid in [owner_id, admin_id])
            and all(set(item.keys()) == SERVER_VIEW_KEYS for item in by_id.values())
            and not has_forbidden_key(listed),
            "GET /servers lists newly registered offline servers with free_slots=1 metadata-only",
        )
        status, _, raw = post_name(owner, "ws_hosted", "Third Box")
        record(
            status == 409 and json_obj(raw) == {"error": "server_limit", "limit": 2}
            and server_count("ws_hosted") == 2,
            "hosted workspace without billing row is limited to 2 servers (409 limit 2)",
        )

        # ------------------------------------------------------------- duplicate / cross-workspace names
        status, headers, raw = post_name(owner, "ws_self", "Self Box One")
        record(is_metadata_view(status, headers, json_obj(raw), "Self Box One"), "self-host owner registers first server")
        status_s, headers_s, raw_s = post_name(owner, "ws_self", "Shared Box")
        status_s2, _, raw_s2 = post_name(owner, "ws_self", "Shared Box")
        status_other_ws, headers_other_ws, raw_other_ws = post_name(owner, "ws_enterprise", "Shared Box")
        record(
            is_metadata_view(status_s, headers_s, json_obj(raw_s), "Shared Box")
            and status_s2 == 409
            and json_obj(raw_s2) == {"error": "server_name_taken"}
            and server_count("ws_self") == 4,
            "duplicate name in same workspace returns 409 server_name_taken (no row)",
        )
        record(
            is_metadata_view(status_other_ws, headers_other_ws, json_obj(raw_other_ws), "Shared Box")
            and json_obj(raw_other_ws).get("id") != json_obj(raw_s).get("id")
            and server_count("ws_enterprise") == 2,
            "same server name in a different workspace is allowed with a distinct server id",
        )
        status, headers, raw = post_name(owner, "ws_self", "Shared Box")
        record(
            status == 409 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and json_obj(raw) == {"error": "server_name_taken"}
            and psql.scalar("SELECT count(*) FROM server WHERE workspace_id='ws_self' AND name='Shared Box';") == "1",
            "duplicate-name 409 is metadata-only and leaves exactly one row",
        )

        # ------------------------------------------------------------- self-host/enterprise uncapped
        status_a, _, raw_a = post_name(owner, "ws_self", "Self Box Two")
        status_b, _, raw_b = post_name(owner, "ws_self", "Self Box Three")
        status_c, _, raw_c = post_name(owner, "ws_self", "Self Box Four")
        record(
            status_a == 201 and status_b == 201 and status_c == 201 and server_count("ws_self") == 7,
            "self_host workspace registers 4+ servers uncapped",
        )
        ent_results = []
        for name in ["Ent Box Two", "Ent Box Three", "Ent Box Four"]:
            s, headers_e, raw_e = post_name(owner, "ws_enterprise", name)
            ent_results.append(s == 201 and is_metadata_view(s, headers_e, json_obj(raw_e), name))
        record(
            all(ent_results) and server_count("ws_enterprise") == 5,
            "enterprise workspace registers more than 2 servers uncapped",
        )

        # ------------------------------------------------------------- plan limit matrix
        def limit_case(ws: str, max_success: int, limit: int, label: str, *, extra_success: dict[str, Any] | None = None) -> None:
            statuses = []
            for i in range(max_success):
                s, headers, raw = post_name(
                    owner, ws, f"srv-{i}", extra=(extra_success if i == 0 else None),
                )
                statuses.append(is_metadata_view(s, headers, json_obj(raw), f"srv-{i}"))
            s_block, headers, raw = post_name(owner, ws, "srv-over")
            record(
                all(statuses) and s_block == 409
                and json_obj(raw) == {"error": "server_limit", "limit": limit}
                and headers.get("cache-control") == "no-store"
                and headers.get("x-content-type-options") == "nosniff"
                and server_count(ws) == max_success,
                label,
            )

        limit_case("ws_nobill", 2, 2, "hosted no billing row: 2 succeed, third refused 409 limit 2")
        limit_case("ws_active4", 4, 4, "active hosted subscription quantity 4: 4 succeed, fifth refused 409 limit 4")
        limit_case("ws_pastdue3", 3, 3, "past_due hosted subscription quantity 3: 3 succeed, fourth refused 409 limit 3")
        limit_case("ws_nosub", 2, 2, "active hosted without subscription id quantity 4 falls back to base 2")
        limit_case("ws_incomplete", 2, 2, "incomplete hosted subscription quantity 5 falls back to base 2")
        limit_case("ws_qty1", 2, 2, "active hosted subscription quantity 1 floors at included 2")
        limit_case("ws_nonhosted", 2, 2, "non-hosted billing plan with high quantity falls back to base 2")
        limit_case(
            "ws_cape", 4, 4,
            "cancel_at_period_end active hosted quantity 4 still grants limit 4",
            extra_success={"cancel_at_period_end": True},
        )
        before_rows = psql.rows(
            "SELECT id || '|' || name || '|' || status || '|' || total_slots || '|' || leased_slots || '|' || metadata::text "
            "FROM server WHERE workspace_id='ws_canceled4' ORDER BY id;"
        )
        status, headers, raw = post_name(owner, "ws_canceled4", "fifth-refused")
        after_rows = psql.rows(
            "SELECT id || '|' || name || '|' || status || '|' || total_slots || '|' || leased_slots || '|' || metadata::text "
            "FROM server WHERE workspace_id='ws_canceled4' ORDER BY id;"
        )
        record(
            status == 409 and json_obj(raw) == {"error": "server_limit", "limit": 2}
            and before_rows == after_rows and len(after_rows) == 4
            and statuses_ok_rows(before_rows),
            "canceled subscription with 4 existing servers refuses fifth 409 limit 2 and leaves existing rows untouched",
        )

        # ------------------------------------------------------------- cross-process concurrency
        race_results: list[tuple[int, dict[str, Any], bool]] = []
        race_barrier = threading.Barrier(2)

        def race_limit(browser: Browser, origin: str) -> None:
            race_barrier.wait(timeout=20)
            s, headers_r, raw = post_name(browser, "ws_race", "Race Box", origin=origin)
            body_r = json_obj(raw)
            race_results.append((s, body_r, is_metadata_view(s, headers_r, body_r, "Race Box")))

        b1 = Browser(port1, owner_token)
        b2 = Browser(port2, owner_token)
        t1 = threading.Thread(target=race_limit, args=(b1, origin1))
        t2 = threading.Thread(target=race_limit, args=(b2, origin2))
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        race_statuses = sorted(item[0] for item in race_results)
        record(
            len(race_results) == 2 and race_statuses == [201, 409]
            and any(s == 409 and body == {"error": "server_limit", "limit": 2} for s, body, _ in race_results)
            and any(view_ok for _, _, view_ok in race_results)
            and server_count("ws_race") == 2,
            "two service processes serialize concurrent registrations at limit-1: [201, 409 server_limit], exactly 2 rows",
        )
        name_results: list[tuple[int, dict[str, Any]]] = []
        name_barrier = threading.Barrier(2)

        def race_name(browser: Browser, origin: str) -> None:
            name_barrier.wait(timeout=20)
            s, _, raw = post_name(browser, "ws_race_name", "Race Same", origin=origin)
            name_results.append((s, json_obj(raw)))

        b3 = Browser(port1, owner_token)
        b4 = Browser(port2, owner_token)
        t3 = threading.Thread(target=race_name, args=(b3, origin1))
        t4 = threading.Thread(target=race_name, args=(b4, origin2))
        t3.start(); t4.start(); t3.join(timeout=30); t4.join(timeout=30)
        name_statuses = sorted(item[0] for item in name_results)
        record(
            len(name_results) == 2 and name_statuses == [201, 409]
            and any(s == 409 and body == {"error": "server_name_taken"} for s, body in name_results)
            and server_count("ws_race_name") == 1,
            "two service processes serialize concurrent same-name registrations: [201, 409 server_name_taken], exactly 1 row",
        )

        # ------------------------------------------------------------- metadata-only scans
        logs = [read_log(path) for path in log_paths]
        all_logs = "\n".join(logs)
        log_lines_ok = True
        route41_statuses: set[str] = set()
        for text in logs:
            for line in text.splitlines():
                if not line.strip():
                    continue
                if line.startswith("weft-http listening on "):
                    continue
                stripped = line.strip()
                m = re.fullmatch(r"weft-http route=(\d+) status=(\d{3})", stripped)
                if m is None:
                    log_lines_ok = False
                elif m.group(1) == "41":
                    route41_statuses.add(m.group(2))
        log_forbidden = [
            SENTINEL_SECRET, SENTINEL_METADATA, SENTINEL_CHOSEN_ID, MARKER_STRIPE_CUSTOMER,
            CLIENT_SECRET, SESSION_SECRET, "Owner Box", "Extra Box",
            "Admin Box", "Race Box", "weft_session", "Authorization", "Cookie", "payload",
        ] + [tok for tok in tokens.values()] + STRIPE_MARKERS
        record(
            log_lines_ok and not any(marker in all_logs for marker in log_forbidden),
            "service logs contain only route/status metadata with no names, bodies, headers, cookies, sentinels or Stripe ids",
        )
        record(
            {"201", "400", "401", "403", "404", "409", "413", "415", "503"}.issubset(route41_statuses),
            "registration logs use route=41 status=CODE for every response class",
        )
        assert psql is not None
        server_rows = psql.scalar("SELECT count(*) FROM server;")
        stripe_conditions = " OR ".join(
            f"row_to_json(server)::text LIKE '%' || {sql_literal(marker)} || '%'"
            for marker in STRIPE_MARKERS
        )
        sentinel_rows = psql.scalar(
            "SELECT count(*) FROM server WHERE row_to_json(server)::text ILIKE '%SENTINEL%' "
            f"OR {stripe_conditions};"
        )
        credential_bad = psql.scalar(
            "SELECT count(*) FROM server WHERE connect_digest IS NOT NULL OR connect_digest_issued_at IS NOT NULL "
            "OR connect_revoked_at IS NOT NULL OR connection_epoch <> 0 OR runtime_supported OR metadata <> '{}'::jsonb;"
        )
        record(
            sentinel_rows == "0" and credential_bad == "0",
            "DB scan finds no injected sentinel/metadata/credential values; all server rows keep metadata '{}' and null digests",
        )
        record(
            server_count("ws_other") == 1 and server_count("ws_hosted") == 2
            and server_count("ws_extra") == 2 and server_count("ws_self") == 7
            and server_count("ws_enterprise") == 5 and server_count("ws_active4") == 4
            and server_count("ws_pastdue3") == 3 and server_count("ws_race") == 2
            and server_count("ws_race_name") == 1,
            "final per-workspace row counts match accepted registrations only",
        )

        # ------------------------------------------------------------- errors / cleanup
    except Exception as exc:  # noqa: BLE001 - report every failure clearly
        safe = redact(str(exc)) if psql is not None else str(exc)
        print(f"ERROR {safe}", file=sys.stderr)
        failed += 1
    finally:
        for proc in procs:
            stop_service(proc)
        if tmp_dir is not None:
            tmp_dir.cleanup()
        if psql is not None and created:
            try:
                psql.run(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    f"WHERE datname = current_database() AND application_name = 'weft-test';",
                    use_schema=False, check=False,
                )
                psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False)
            except Exception:  # noqa: BLE001 - cleanup best effort
                pass
    print(f"SUMMARY: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


def statuses_ok_rows(rows: list[str]) -> bool:
    return len(rows) == 4 and all(row.startswith("srv_canceled_seed_") for row in rows)


if __name__ == "__main__":
    raise SystemExit(main())
