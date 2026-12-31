#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for billing status and Stripe Billing Portal sessions.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies all db/migrations, seeds console users/sessions/workspaces/
memberships/billing metadata, starts a loopback stdlib mock Stripe HTTPS-API stand-in on plain
HTTP under WEFT_DEV_LOCAL=1, builds `mill.http_service.main`, and drives `GET
/api/workspaces/{id}/billing` and owner-only `POST /api/workspaces/{id}/billing/portal` over real
HTTP. It verifies session auth, member-read/owner-portal tenant boundaries, CSRF/Origin/JSON
Content-Type policy, missing-customer fail-closed behavior, exact Stripe portal request fields/
auth/return URL, metadata-only `{url}` responses, config fail-closed behavior, upstream failure
handling, preserved non-portal routes, metadata-only DB/log scans and temporary-schema cleanup. No
real Stripe keys, card data, customer PII or live secrets are used; output redacts the database
URL and all test-only credential/token/customer values.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_billing_portal.py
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
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
)

HOST = "127.0.0.1"
CLIENT_ID = "local-oauth-client-id"
CLIENT_SECRET = "local-oauth-client-secret-placeholder"
SESSION_SECRET = "local-test-session-secret-placeholder-0123456789"
HOOK_TOKEN = "local-test-hook-credential"
CONSOLE_URL = "https://console.example.test"
RETURN_URL = f"{CONSOLE_URL}/billing"
STRIPE_SECRET = "local-stripe-secret-placeholder-0123456789"
BASE_PRICE = "price_test_hosted_base"
EXTRA_PRICE = "price_test_hosted_extra"
SESSION_COOKIE = "__Host-weft_session"
STRIPE_API_VERSION = "2025-03-31.basil"
SESSION_DOMAIN = "weft-console-session-v1"
MOCK_EMAIL_MARKER = "portal-buyer@example.invalid"
MOCK_SECRET_MARKER = "bps_secret_marker_should_not_leak"
MOCK_CARD_MARKER = "card_fixture_4242"
MOCK_BODY_MARKER = "STRIPE_PORTAL_BODY_MARKER_should_not_leak"
MOCK_CUSTOMER_MARKER = "cus_should_not_leak"
MOCK_SUB_MARKER = "sub_should_not_leak"
PORTAL_URL_PREFIX = "https://billing.stripe.com/p/session/test_"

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
CHECKOUT_ENV_KEYS = (
    "STRIPE_SECRET_KEY",
    "STRIPE_PRICE_HOSTED_BASE",
    "STRIPE_PRICE_HOSTED_EXTRA_SERVER",
    "STRIPE_API_BASE",
    "STRIPE_WEBHOOK_SECRET",
)

SEED_SQL = """
INSERT INTO console_user (github_user_id, login) VALUES
    (3101, 'owner'),
    (3102, 'member'),
    (3103, 'outsider'),
    (3104, 'admin');

INSERT INTO workspace (id, name, plan) VALUES
    ('ws_portal_hosted', 'Portal Hosted', 'hosted'),
    ('ws_portal_norow', 'Portal No Row', 'hosted'),
    ('ws_portal_nocustomer', 'Portal No Customer', 'hosted'),
    ('ws_portal_customeronly', 'Portal Customer Only', 'hosted'),
    ('ws_portal_canceled', 'Portal Canceled', 'hosted'),
    ('ws_portal_self', 'Portal Self', 'self_host'),
    ('ws_portal_other', 'Portal Other', 'hosted');

INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_portal_hosted', 3101, 'owner'),
    ('ws_portal_hosted', 3102, 'member'),
    ('ws_portal_hosted', 3104, 'admin'),
    ('ws_portal_norow', 3101, 'owner'),
    ('ws_portal_nocustomer', 3101, 'owner'),
    ('ws_portal_customeronly', 3101, 'owner'),
    ('ws_portal_canceled', 3101, 'owner'),
    ('ws_portal_self', 3101, 'owner'),
    ('ws_portal_other', 3103, 'owner');

INSERT INTO workspace_billing (
    workspace_id, stripe_customer_id, stripe_subscription_id, plan, server_quantity,
    status, current_period_end, cancel_at_period_end, last_event_created
) VALUES
    ('ws_portal_hosted', 'cus_portal_active', 'sub_portal_active', 'hosted', 4,
     'active', to_timestamp(1800000000), true, 1700000000),
    ('ws_portal_nocustomer', NULL, NULL, 'hosted', 1, 'incomplete', NULL, false, 1700000000),
    ('ws_portal_customeronly', 'cus_portal_only', NULL, 'hosted', 2,
     'incomplete', NULL, false, 1700000000),
    ('ws_portal_canceled', 'cus_portal_canceled', 'sub_portal_canceled', 'hosted', 2,
     'canceled', to_timestamp(1700000000), false, 1700000000),
    ('ws_portal_other', 'cus_other_tenant', 'sub_other_tenant', 'hosted', 2,
     'active', to_timestamp(1800000000), false, 1700000000);
"""


def find_blood() -> str:
    override = os.environ.get("BLOOD")
    if override:
        return override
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


class MockStripe:
    """Loopback test-only Stripe Billing Portal Sessions stand-in. Never logs request data."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.mode = "ok"
        self.seq = 0
        self.server = ThreadingHTTPServer((HOST, 0), self._handler())
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{HOST}:{self.port}"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def set_mode(self, mode: str) -> None:
        with self.lock:
            self.mode = mode

    def clear(self) -> None:
        with self.lock:
            self.requests.clear()

    def count(self) -> int:
        with self.lock:
            return len(self.requests)

    def last(self) -> dict[str, Any] | None:
        with self.lock:
            return self.requests[-1] if self.requests else None

    def _handler(self):
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length < 0 or length > 65536:
                    self._send(413, b'{"error":"too_large"}')
                    return
                raw = self.rfile.read(length) if length else b""
                pairs = urllib.parse.parse_qsl(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
                form: dict[str, str] = {}
                duplicate_keys: list[str] = []
                for key, value in pairs:
                    if key in form:
                        duplicate_keys.append(key)
                    else:
                        form[key] = value
                headers = {k.lower(): v for k, v in self.headers.items()}
                with mock.lock:
                    mock.seq += 1
                    seq = mock.seq
                    mode = mock.mode
                    mock.requests.append({
                        "seq": seq,
                        "path": self.path,
                        "method": "POST",
                        "headers": headers,
                        "form": form,
                        "pairs": pairs,
                        "duplicate_keys": duplicate_keys,
                        "raw_contains_secret": STRIPE_SECRET.encode("utf-8") in raw,
                        "raw": raw.decode("utf-8", errors="replace") if mode != "ok" else "",
                    })
                if self.path != "/v1/billing_portal/sessions":
                    self._send(404, b'{"error":"not_found"}')
                    return
                if mode == "http500":
                    self._send(500, json.dumps({"error": {"message": MOCK_BODY_MARKER}}).encode())
                    return
                if mode == "badjson":
                    self._send(200, b"not-json")
                    return
                if mode == "missingurl":
                    self._send(200, json.dumps({
                        "id": f"bps_test_{seq}",
                        "object": "billing_portal.session",
                        "customer": MOCK_CUSTOMER_MARKER,
                    }).encode())
                    return
                if mode == "badurl":
                    self._send(200, json.dumps({
                        "id": f"bps_test_{seq}",
                        "object": "billing_portal.session",
                        "url": "http://billing.example.test/p/session/test",
                    }).encode())
                    return
                if mode == "badscheme":
                    self._send(200, json.dumps({
                        "id": f"bps_test_{seq}",
                        "object": "billing_portal.session",
                        "url": "javascript:alert(1)",
                    }).encode())
                    return
                if mode == "huge":
                    self._send(200, json.dumps({
                        "url": f"{PORTAL_URL_PREFIX}{seq}",
                        "pad": "a" * 70000,
                    }).encode())
                    return
                payload = {
                    "id": f"bps_test_{seq}",
                    "object": "billing_portal.session",
                    "url": f"{PORTAL_URL_PREFIX}{seq}",
                    "customer": MOCK_CUSTOMER_MARKER,
                    "subscription": MOCK_SUB_MARKER,
                    "customer_email": MOCK_EMAIL_MARKER,
                    "client_secret": MOCK_SECRET_MARKER,
                    "card": MOCK_CARD_MARKER,
                    "return_url": RETURN_URL,
                }
                self._send(200, json.dumps(payload).encode())

        return Handler


class Client:
    def __init__(self, port: int) -> None:
        self.port = port

    def raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], list[str], bytes]:
        req_headers: dict[str, str] = {"Connection": "close"}
        if headers:
            req_headers.update(headers)
        if body is not None:
            req_headers.setdefault("Content-Length", str(len(body)))
        conn = http.client.HTTPConnection(HOST, self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            raw_headers = resp.getheaders()
            status = resp.status
        finally:
            conn.close()
        lower: dict[str, str] = {}
        set_cookies: list[str] = []
        for name, value in raw_headers:
            lname = name.lower()
            if lname == "set-cookie":
                set_cookies.append(value)
            elif lname not in lower:
                lower[lname] = value
        return status, lower, set_cookies, data


def read_log(path: Path) -> str:
    if path.exists():
        return path.read_text(encoding="utf-8", errors="replace")
    return ""


def wait_ready(client: Client, proc: subprocess.Popen[bytes], log_path: Path, redact) -> None:
    deadline = time.monotonic() + 20.0
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise CheckFailure(
                f"service exited early with {proc.returncode}; logs: {redact(read_log(log_path))}"
            )
        try:
            status, _, _, _ = client.raw("GET", "/healthz")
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


def base_service_env(url: str, schema: str, port: int) -> dict[str, str]:
    env = os.environ.copy()
    for key in AUTH_ENV_KEYS + CHECKOUT_ENV_KEYS:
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
    })
    return env


def main_service_env(url: str, schema: str, port: int, stripe_base: str) -> dict[str, str]:
    env = base_service_env(url, schema, port)
    env.update({
        "GITHUB_OAUTH_CLIENT_ID": CLIENT_ID,
        "GITHUB_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
        "WEFT_OAUTH_REDIRECT_URI": f"{CONSOLE_URL}/auth/github/callback",
        "WEFT_SESSION_SECRET": SESSION_SECRET,
        "WEFT_CONSOLE_URL": CONSOLE_URL,
        "WEFT_DEV_LOCAL": "1",
        "STRIPE_SECRET_KEY": STRIPE_SECRET,
        "STRIPE_PRICE_HOSTED_BASE": BASE_PRICE,
        "STRIPE_PRICE_HOSTED_EXTRA_SERVER": EXTRA_PRICE,
        "STRIPE_API_BASE": stripe_base,
    })
    return env


def get_billing(
    client: Client,
    workspace_id: str,
    token: str | None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["Cookie"] = f"{SESSION_COOKIE}={token}"
    if extra_headers:
        headers.update(extra_headers)
    status, lower, _, data = client.raw(
        "GET",
        f"/api/workspaces/{workspace_id}/billing",
        headers=headers,
    )
    return status, lower, data


def post_portal(
    client: Client,
    workspace_id: str,
    token: str | None,
    body: bytes = b"{}",
    *,
    origin: str | None = CONSOLE_URL,
    content_type: str | None = "application/json",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {}
    if origin is not None:
        headers["Origin"] = origin
    if content_type is not None:
        headers["Content-Type"] = content_type
    if token is not None:
        headers["Cookie"] = f"{SESSION_COOKIE}={token}"
    if extra_headers:
        headers.update(extra_headers)
    status, lower, _, data = client.raw(
        "POST",
        f"/api/workspaces/{workspace_id}/billing/portal",
        body=body,
        headers=headers,
    )
    return status, lower, data


def json_obj(data: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception:  # noqa: BLE001 - test assertion helper
        return {}
    return parsed if isinstance(parsed, dict) else {}


def start_service(
    binary: Path, env: dict[str, str], tmp: Path, name: str, port: int, redact,
) -> tuple[subprocess.Popen[bytes], Path, Client]:
    log_path = tmp / f"{name}.log"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(
        [str(binary)], cwd=str(ROOT), env=env,
        stdout=subprocess.DEVNULL, stderr=log_file,
    )
    log_file.close()
    client = Client(port)
    wait_ready(client, proc, log_path, redact)
    return proc, log_path, client


def stop_service(proc: subprocess.Popen[bytes]) -> int:
    if proc.poll() is None:
        proc.terminate()
        try:
            return proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            return -9
    return proc.returncode if proc.returncode is not None else -1


def exact_status(
    workspace_id: str,
    plan: str,
    billing_plan: str,
    status: str,
    server_quantity: int | None,
    period_end: int | None,
    cancel: bool,
    has_subscription: bool,
) -> dict[str, Any]:
    return {
        "workspace_id": workspace_id,
        "plan": plan,
        "billing_plan": billing_plan,
        "status": status,
        "server_quantity": server_quantity,
        "current_period_end": period_end,
        "cancel_at_period_end": cancel,
        "has_subscription": has_subscription,
    }


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_billing_portal.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_portal_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_portal_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    mock: MockStripe | None = None
    procs: list[subprocess.Popen[bytes]] = []
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    hints: list[str] = [
        CLIENT_SECRET, SESSION_SECRET, HOOK_TOKEN, STRIPE_SECRET,
        MOCK_EMAIL_MARKER, MOCK_SECRET_MARKER, MOCK_CARD_MARKER, MOCK_BODY_MARKER,
        MOCK_CUSTOMER_MARKER, MOCK_SUB_MARKER,
        "cus_portal_active", "sub_portal_active", "cus_portal_only",
        "cus_portal_canceled", "sub_portal_canceled", "cus_other_tenant", "sub_other_tenant",
        "bps_test_", PORTAL_URL_PREFIX, "local-stripe-secret-placeholder",
    ]
    customer_ids = [
        "cus_portal_active", "sub_portal_active", "cus_portal_only",
        "cus_portal_canceled", "sub_portal_canceled", "cus_other_tenant", "sub_other_tenant",
        MOCK_CUSTOMER_MARKER, MOCK_SUB_MARKER,
    ]
    sessions: dict[str, str] = {}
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

        owner_ids = {
            "owner": 3101,
            "member": 3102,
            "outsider": 3103,
            "admin": 3104,
            "expired": 3101,
            "revoked": 3101,
        }

        def new_session(
            label: str,
            *,
            created_sql: str = "now()",
            expires_sql: str = "now() + interval '1 day'",
            revoked: bool = False,
        ) -> str:
            assert psql is not None
            token = secrets.token_hex(32)
            digest = hmac_hex(SESSION_SECRET, SESSION_DOMAIN, token)
            sessions[label] = token
            hints.append(token)
            hints.append(digest)
            revoked_sql = "now()" if revoked else "NULL"
            psql.run(
                "INSERT INTO console_login_session (session_digest, github_user_id, created_at, expires_at, revoked_at) "
                f"VALUES ({sql_literal(digest)}, {owner_ids[label]}, {created_sql}, {expires_sql}, {revoked_sql});"
            )
            return token

        owner_session = new_session("owner")
        member_session = new_session("member")
        outsider_session = new_session("outsider")
        admin_session = new_session("admin")
        expired_session = new_session(
            "expired",
            created_sql="now() - interval '2 minutes'",
            expires_sql="now() - interval '1 second'",
        )
        revoked_session = new_session("revoked", revoked=True)

        def record(ok: bool, name: str) -> None:
            nonlocal passed, failed
            if ok:
                passed += 1
            else:
                failed += 1
            print(f"{'PASS' if ok else 'FAIL'} {name}")

        def billing_count() -> str:
            assert psql is not None
            return psql.scalar("SELECT count(*) FROM workspace_billing;")

        def billing_fingerprint() -> str:
            assert psql is not None
            return psql.scalar(
                "SELECT coalesce(string_agg(workspace_id || ':' || coalesce(stripe_customer_id, '') || ':' || "
                "coalesce(stripe_subscription_id, '') || ':' || plan || ':' || server_quantity || ':' || status || ':' || "
                "coalesce(extract(epoch from current_period_end)::bigint::text, '') || ':' || cancel_at_period_end::text, "
                "'|' ORDER BY workspace_id), '') FROM workspace_billing;"
            )

        billing_before = billing_count()
        billing_fp_before = billing_fingerprint()
        webhook_events_before = psql.scalar("SELECT count(*) FROM stripe_webhook_event;")

        service_port = free_port()
        mock = MockStripe()
        mock.start()
        hints.append(mock.base_url)
        blood = find_blood()
        tmp_dir = tempfile.TemporaryDirectory(prefix="weft-portal-")
        tmp = Path(tmp_dir.name)
        binary = tmp / "http_service"
        build_service(blood, binary, redact)

        env_main = main_service_env(url, schema, service_port, mock.base_url)
        proc, log_path, client = start_service(binary, env_main, tmp, "main", service_port, redact)
        procs.append(proc)

        # ------------------------------------------------------------------ preserved routes
        status, headers, _, raw = client.raw("GET", "/healthz")
        health_text = raw.decode("utf-8", errors="replace")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and '"metadata_only":true' in health_text and STRIPE_SECRET not in health_text,
            "GET /healthz remains metadata-only without Stripe secrets",
        )
        status, headers, _, raw = client.raw(
            "GET", "/api/me", headers={"Cookie": f"{SESSION_COOKIE}={owner_session}"},
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"github_user_id": 3101, "login": "owner"},
            "seeded console session still works on GET /api/me",
        )
        status, _, _, raw = client.raw(
            "GET", "/api/workspaces", headers={"Cookie": f"{SESSION_COOKIE}={owner_session}"},
        )
        listed = json_obj(raw)
        items = listed.get("workspaces") if isinstance(listed, dict) else []
        record(
            status == 200 and isinstance(items, list)
            and any(item.get("id") == "ws_portal_hosted" and item.get("role") == "owner" for item in items if isinstance(item, dict)),
            "GET /api/workspaces still lists member workspaces metadata-only",
        )
        status, _, _, raw = client.raw(
            "GET", "/api/workspaces/ws_portal_hosted",
            headers={"Cookie": f"{SESSION_COOKIE}={owner_session}"},
        )
        record(
            status == 200 and json_obj(raw) == {
                "id": "ws_portal_hosted", "name": "Portal Hosted", "plan": "hosted", "role": "owner",
            },
            "GET /api/workspaces/{id} workspace detail route is preserved",
        )
        status, _, _, _ = client.raw("GET", "/api/jobs")
        record(status == 401, "existing bearer GET /api/jobs still rejects missing auth with 401")
        status, _, _, _ = client.raw("POST", "/webhooks/stripe", body=b"{}", headers={"Content-Type": "application/json"})
        record(status == 503, "existing Stripe webhook route still fails closed 503 without STRIPE_WEBHOOK_SECRET")
        status, _, _, raw = client.raw(
            "POST",
            "/api/workspaces/ws_portal_hosted/billing/checkout",
            body=b"{}",
            headers={
                "Cookie": f"{SESSION_COOKIE}={member_session}",
                "Origin": CONSOLE_URL,
                "Content-Type": "application/json",
            },
        )
        record(
            status == 403 and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
            "existing checkout route is preserved and still rejects non-owner member with 403",
        )

        # ------------------------------------------------------------------ GET billing status
        hosted_status = exact_status(
            "ws_portal_hosted", "hosted", "hosted", "active", 4, 1800000000, True, True,
        )
        for label, token in [("owner", owner_session), ("admin", admin_session), ("member", member_session)]:
            status, headers, raw = get_billing(client, "ws_portal_hosted", token)
            text = raw.decode("utf-8", errors="replace")
            record(
                status == 200 and headers.get("cache-control") == "no-store"
                and headers.get("x-content-type-options") == "nosniff"
                and headers.get("content-type", "").startswith("application/json")
                and json_obj(raw) == hosted_status
                and set(json_obj(raw).keys()) == {
                    "workspace_id", "plan", "billing_plan", "status", "server_quantity",
                    "current_period_end", "cancel_at_period_end", "has_subscription",
                }
                and STRIPE_SECRET not in text
                and all(cid not in text for cid in customer_ids)
                and token not in text,
                f"{label} reads hosted billing status metadata-only without Stripe ids/secrets",
            )

        status, headers, raw = get_billing(client, "ws_portal_norow", owner_session)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == exact_status(
                "ws_portal_norow", "hosted", "none", "none", None, None, False, False,
            )
            and all(cid not in text for cid in customer_ids),
            "owner reads missing-billing-row workspace as plan/status none/null metadata",
        )
        status, _, raw = get_billing(client, "ws_portal_self", owner_session)
        record(
            status == 200 and json_obj(raw) == exact_status(
                "ws_portal_self", "self_host", "none", "none", None, None, False, False,
            ),
            "self_host workspace billing status reports workspace plan self_host and no billing row",
        )
        status, _, raw = get_billing(client, "ws_portal_nocustomer", owner_session)
        record(
            status == 200 and json_obj(raw) == exact_status(
                "ws_portal_nocustomer", "hosted", "hosted", "incomplete", 1, None, False, False,
            ),
            "billing row without customer/subscription reports incomplete metadata and has_subscription false",
        )
        status, _, raw = get_billing(client, "ws_portal_canceled", owner_session)
        record(
            status == 200 and json_obj(raw) == exact_status(
                "ws_portal_canceled", "hosted", "hosted", "canceled", 2, 1700000000, False, True,
            ),
            "canceled billing row reports status canceled, stored period and has_subscription true",
        )

        cases_401 = [
            ("no session cookie", None),
            ("invalid short cookie", "bad"),
            ("unknown hex session", "c" * 64),
            ("expired session", expired_session),
            ("revoked session", revoked_session),
        ]
        for label, token in cases_401:
            status, headers, raw = get_billing(client, "ws_portal_hosted", token)
            record(
                status == 401 and headers.get("cache-control") == "no-store"
                and json_obj(raw) == {"error": "unauthorized"},
                f"GET billing rejects {label} with 401",
            )

        status, headers, raw = get_billing(client, "ws_portal_hosted", outsider_session)
        record(
            status == 404 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"error": "not_found"},
            "GET billing rejects non-member with non-enumerating 404",
        )
        status, _, raw = get_billing(client, "ws_missing", owner_session)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"},
            "GET billing rejects unknown workspace with 404",
        )
        status, _, raw = get_billing(client, "ws_portal_other", owner_session)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"},
            "GET billing denies cross-tenant workspace read with 404",
        )

        # ------------------------------------------------------------------ POST portal auth/CSRF
        mock.clear()
        for label, token in cases_401:
            status, headers, raw = post_portal(client, "ws_portal_hosted", token)
            record(
                status == 401 and headers.get("cache-control") == "no-store"
                and json_obj(raw) == {"error": "unauthorized"} and mock.count() == 0,
                f"portal rejects {label} with 401 and no Stripe call",
            )

        status, headers, raw = post_portal(
            client, "ws_portal_hosted", owner_session, origin="https://evil.example",
        )
        record(
            status == 403 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
            "portal rejects mismatched Origin with 403 before Stripe call",
        )
        for bad_origin, label in [
            (None, "missing Origin"),
            ("null", "invalid/null Origin"),
            (f"{CONSOLE_URL}/path", "non-origin Origin"),
        ]:
            status, _, raw = post_portal(
                client, "ws_portal_hosted", owner_session, origin=bad_origin,
            )
            record(
                status == 403 and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
                f"portal rejects {label} with 403 before Stripe call",
            )
        for bad_ct, label in [
            (None, "missing Content-Type"),
            ("application/x-www-form-urlencoded", "form Content-Type"),
            ("text/plain", "text Content-Type"),
        ]:
            status, headers, raw = post_portal(
                client, "ws_portal_hosted", owner_session, content_type=bad_ct,
            )
            record(
                status == 415 and headers.get("cache-control") == "no-store"
                and json_obj(raw) == {"error": "unsupported_media_type"} and mock.count() == 0,
                f"portal rejects {label} with 415 before Stripe call",
            )

        for label, token in [("member", member_session), ("admin", admin_session)]:
            status, _, raw = post_portal(client, "ws_portal_hosted", token)
            record(
                status == 403 and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
                f"non-owner {label} is rejected by portal with 403 and no Stripe call",
            )
        status, _, raw = post_portal(client, "ws_portal_hosted", outsider_session)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"} and mock.count() == 0,
            "cross-tenant non-member portal request gets non-enumerating 404 and no Stripe call",
        )
        status, _, raw = post_portal(client, "ws_portal_other", owner_session)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"} and mock.count() == 0,
            "owner portal request for another tenant workspace gets 404 and no Stripe call",
        )
        status, _, raw = post_portal(client, "ws_missing", owner_session)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"} and mock.count() == 0,
            "portal request for unknown workspace gets 404 and no Stripe call",
        )

        for ws_id, label in [("ws_portal_norow", "missing billing row"), ("ws_portal_nocustomer", "null customer id")]:
            status, headers, raw = post_portal(client, ws_id, owner_session)
            text = raw.decode("utf-8", errors="replace")
            record(
                status == 409 and headers.get("cache-control") == "no-store"
                and json_obj(raw) == {"error": "no_customer"} and mock.count() == 0
                and STRIPE_SECRET not in text
                and all(cid not in text for cid in customer_ids),
                f"portal fails closed 409 no_customer for {label} with no Stripe call or id leak",
            )

        # ------------------------------------------------------------------ owner portal success
        mock.clear()
        status, headers, raw = post_portal(client, "ws_portal_hosted", owner_session)
        response_text = raw.decode("utf-8", errors="replace")
        first_request = mock.last()
        expected_url = (
            f"{PORTAL_URL_PREFIX}{first_request['seq']}" if first_request is not None else ""
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and headers.get("content-type", "").startswith("application/json")
            and json_obj(raw) == {"url": expected_url}
            and set(json_obj(raw).keys()) == {"url"}
            and STRIPE_SECRET not in response_text
            and MOCK_EMAIL_MARKER not in response_text
            and MOCK_SECRET_MARKER not in response_text
            and MOCK_CARD_MARKER not in response_text
            and MOCK_CUSTOMER_MARKER not in response_text
            and all(cid not in response_text for cid in customer_ids),
            "owner portal returns 200 metadata-only {url} with no secret/Stripe ids/extra fields",
        )
        record(
            mock.count() == 1 and first_request is not None
            and first_request["path"] == "/v1/billing_portal/sessions"
            and first_request["method"] == "POST"
            and first_request["headers"].get("authorization") == f"Bearer {STRIPE_SECRET}"
            and first_request["headers"].get("stripe-version") == STRIPE_API_VERSION
            and first_request["headers"].get("content-type", "").startswith("application/x-www-form-urlencoded")
            and "application/json" in first_request["headers"].get("accept", "")
            and first_request["headers"].get("user-agent") == "weft-factory"
            and first_request["form"] == {
                "customer": "cus_portal_active",
                "return_url": RETURN_URL,
            }
            and first_request["duplicate_keys"] == []
            and len(first_request["pairs"]) == 2
            and not first_request["raw_contains_secret"],
            "Stripe portal request has exact path/form customer+return_url and bearer auth headers",
        )

        mock.clear()
        status, _, raw = post_portal(client, "ws_portal_customeronly", owner_session)
        req_customer_only = mock.last()
        record(
            status == 200 and set(json_obj(raw).keys()) == {"url"}
            and MOCK_CUSTOMER_MARKER not in raw.decode("utf-8", errors="replace")
            and req_customer_only is not None
            and req_customer_only["form"] == {
                "customer": "cus_portal_only",
                "return_url": RETURN_URL,
            },
            "owner portal succeeds for stored customer without a subscription",
        )
        mock.clear()
        status, _, raw = post_portal(client, "ws_portal_canceled", owner_session)
        req_canceled = mock.last()
        record(
            status == 200 and set(json_obj(raw).keys()) == {"url"}
            and req_canceled is not None
            and req_canceled["form"] == {
                "customer": "cus_portal_canceled",
                "return_url": RETURN_URL,
            },
            "owner portal succeeds for canceled subscription workspace with stored customer",
        )

        # ------------------------------------------------------------------ Stripe failures
        failure_modes = [
            ("http500", "HTTP 500"),
            ("badjson", "malformed JSON"),
            ("missingurl", "missing portal url"),
            ("badurl", "non-HTTPS/non-loopback portal url"),
            ("badscheme", "javascript portal url"),
            ("huge", "oversized response body"),
        ]
        for mode, label in failure_modes:
            mock.clear()
            mock.set_mode(mode)
            status, headers, raw = post_portal(client, "ws_portal_hosted", owner_session)
            text = raw.decode("utf-8", errors="replace")
            record(
                status == 502 and headers.get("cache-control") == "no-store"
                and json_obj(raw) == {"error": "portal_failed"}
                and STRIPE_SECRET not in text and MOCK_BODY_MARKER not in text
                and MOCK_SECRET_MARKER not in text and MOCK_EMAIL_MARKER not in text
                and MOCK_CUSTOMER_MARKER not in text
                and all(cid not in text for cid in customer_ids)
                and mock.count() == 1,
                f"Stripe portal {label} fails closed 502 portal_failed without leaking key/body/ids",
            )
        mock.set_mode("ok")

        # ------------------------------------------------------------------ network failure
        closed_port = free_port()
        net_port = free_port()
        net_env = main_service_env(url, schema, net_port, f"http://{HOST}:{closed_port}")
        net_proc, net_log_path, net_client = start_service(
            binary, net_env, tmp, "network_failure", net_port, redact,
        )
        procs.append(net_proc)
        status, headers, raw = post_portal(net_client, "ws_portal_hosted", owner_session)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 502 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"error": "portal_failed"}
            and STRIPE_SECRET not in text and MOCK_CUSTOMER_MARKER not in text,
            "Stripe network failure fails closed 502 portal_failed without secret leak",
        )
        status, _, _, _ = net_client.raw("GET", "/healthz")
        record(status == 200, "Stripe network failure leaves health route available")
        stop_service(net_proc)
        procs.remove(net_proc)

        # ------------------------------------------------------------------ config variants
        no_secret_port = free_port()
        no_secret_env = main_service_env(url, schema, no_secret_port, mock.base_url)
        no_secret_env.pop("STRIPE_SECRET_KEY", None)
        no_secret_proc, no_secret_log, no_secret_client = start_service(
            binary, no_secret_env, tmp, "no_secret", no_secret_port, redact,
        )
        procs.append(no_secret_proc)
        mock.clear()
        status, headers, raw = post_portal(no_secret_client, "ws_portal_hosted", owner_session)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 503 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"error": "billing_config"}
            and "store_unavailable" not in text and mock.count() == 0
            and STRIPE_SECRET not in text,
            "missing STRIPE_SECRET_KEY fails portal closed 503 billing_config without call/leak",
        )
        status, _, raw = get_billing(no_secret_client, "ws_portal_hosted", owner_session)
        record(
            status == 200 and json_obj(raw) == hosted_status,
            "missing Stripe config leaves GET billing status working",
        )
        status, _, _, _ = no_secret_client.raw("GET", "/healthz")
        record(status == 200, "missing Stripe config leaves health route available")
        stop_service(no_secret_proc)
        procs.remove(no_secret_proc)

        invalid_secret_value = "invalid portal secret placeholder with spaces"
        hints.append(invalid_secret_value)
        bad_secret_port = free_port()
        bad_secret_env = main_service_env(url, schema, bad_secret_port, mock.base_url)
        bad_secret_env["STRIPE_SECRET_KEY"] = invalid_secret_value
        bad_secret_proc, bad_secret_log, bad_secret_client = start_service(
            binary, bad_secret_env, tmp, "bad_secret", bad_secret_port, redact,
        )
        procs.append(bad_secret_proc)
        mock.clear()
        status, _, raw = post_portal(bad_secret_client, "ws_portal_hosted", owner_session)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 503 and json_obj(raw) == {"error": "billing_config"}
            and invalid_secret_value not in text and mock.count() == 0,
            "invalid STRIPE_SECRET_KEY fails portal closed 503 billing_config without echo",
        )
        status, _, raw = get_billing(bad_secret_client, "ws_portal_hosted", owner_session)
        record(status == 200 and json_obj(raw) == hosted_status, "invalid Stripe config leaves GET billing working")
        stop_service(bad_secret_proc)
        procs.remove(bad_secret_proc)

        no_console_port = free_port()
        no_console_env = main_service_env(url, schema, no_console_port, mock.base_url)
        no_console_env.pop("WEFT_CONSOLE_URL", None)
        no_console_proc, no_console_log, no_console_client = start_service(
            binary, no_console_env, tmp, "no_console", no_console_port, redact,
        )
        procs.append(no_console_proc)
        mock.clear()
        status, _, raw = post_portal(no_console_client, "ws_portal_hosted", owner_session)
        record(
            status == 503 and json_obj(raw) == {"error": "billing_config"} and mock.count() == 0,
            "missing WEFT_CONSOLE_URL fails portal closed 503 billing_config without call",
        )
        status, _, raw = get_billing(no_console_client, "ws_portal_hosted", owner_session)
        record(
            status == 200 and json_obj(raw) == hosted_status,
            "missing console URL config leaves GET billing status working",
        )
        stop_service(no_console_proc)
        procs.remove(no_console_proc)

        # ------------------------------------------------------------------ metadata logs
        stop_rc = stop_service(proc)
        procs.remove(proc)
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        required_lines = [
            "weft-http route=12 status=200",
            "weft-http route=12 status=401",
            "weft-http route=12 status=404",
            "weft-http route=13 status=200",
            "weft-http route=13 status=401",
            "weft-http route=13 status=403",
            "weft-http route=13 status=404",
            "weft-http route=13 status=409",
            "weft-http route=13 status=415",
            "weft-http route=13 status=502",
        ]
        log_ok = (
            stop_rc in (0, 143, -15)
            and "weft-http listening" in log_text
            and all(line in log_text for line in required_lines)
            and "postgres://" not in log_text
            and "Authorization" not in log_text
            and "Bearer" not in log_text
            and "Cookie" not in log_text
            and "Set-Cookie" not in log_text
            and "Origin" not in log_text
            and "return_url" not in log_text
            and "/v1/billing_portal" not in log_text
            and "billing.stripe.com" not in log_text
            and "bps_test_" not in log_text
            and STRIPE_SECRET not in log_text
            and CLIENT_SECRET not in log_text
            and SESSION_SECRET not in log_text
            and MOCK_EMAIL_MARKER not in log_text
            and MOCK_SECRET_MARKER not in log_text
            and MOCK_CARD_MARKER not in log_text
            and MOCK_BODY_MARKER not in log_text
            and MOCK_CUSTOMER_MARKER not in log_text
            and MOCK_SUB_MARKER not in log_text
            and all(cid not in log_text for cid in customer_ids)
        )
        for label, token in sessions.items():
            if token and token in log_text:
                log_ok = False
                break
        record(
            log_ok,
            "service logs are metadata-only (route/status only; no secret, session token, customer id, header, body or Stripe URL)",
        )

        variant_log_ok = True
        for variant_log in (no_secret_log, bad_secret_log, no_console_log, net_log_path):
            text = read_log(variant_log)
            if (
                STRIPE_SECRET in text
                or invalid_secret_value in text
                or SESSION_SECRET in text
                or CLIENT_SECRET in text
                or "postgres://" in text
                or "Authorization" in text
                or "Bearer" in text
                or MOCK_CUSTOMER_MARKER in text
            ):
                variant_log_ok = False
            if any(cid in text for cid in customer_ids):
                variant_log_ok = False
        record(variant_log_ok, "config/network-failure variant logs do not leak secrets, DB URLs or customer ids")

        # ------------------------------------------------------------------ read-only DB scan
        assert psql is not None
        db_ok = (
            billing_count() == billing_before
            and billing_fingerprint() == billing_fp_before
            and psql.scalar("SELECT count(*) FROM stripe_webhook_event;") == webhook_events_before
            and psql.scalar("SELECT count(*) FROM workspace_billing WHERE workspace_id = 'ws_portal_norow';") == "0"
        )
        sentinels = [
            STRIPE_SECRET,
            invalid_secret_value,
            CLIENT_SECRET,
            SESSION_SECRET,
            MOCK_EMAIL_MARKER,
            MOCK_SECRET_MARKER,
            MOCK_CARD_MARKER,
            MOCK_BODY_MARKER,
            MOCK_CUSTOMER_MARKER,
            MOCK_SUB_MARKER,
            "bps_test_",
        ] + list(sessions.values())
        db_columns = [
            ("console_user", "login"),
            ("console_login_session", "session_digest"),
            ("workspace_member", "role"),
            ("workspace", "id"),
            ("workspace", "name"),
            ("workspace_billing", "stripe_customer_id"),
            ("workspace_billing", "stripe_subscription_id"),
            ("workspace_billing", "plan"),
            ("workspace_billing", "status"),
            ("stripe_webhook_event", "event_id"),
            ("stripe_webhook_event", "type"),
            ("stripe_webhook_event", "object_id"),
        ]
        leak_found = False
        for needle in sentinels:
            if not needle:
                continue
            lit = sql_literal(needle)
            parts = [
                f"(SELECT count(*) FROM {table} WHERE coalesce({column}, '') LIKE '%' || {lit} || '%')"
                for table, column in db_columns
            ]
            if psql.scalar("SELECT " + " + ".join(parts) + ";") != "0":
                leak_found = True
                break
        raw_token_in_db = False
        for token in sessions.values():
            if not token:
                continue
            lit = sql_literal(token)
            if psql.scalar(
                "SELECT (SELECT count(*) FROM console_login_session WHERE session_digest = "
                f"{lit}) + (SELECT count(*) FROM workspace_member WHERE role = {lit}) + "
                f"(SELECT count(*) FROM workspace WHERE id = {lit} OR name LIKE '%' || {lit} || '%');"
            ) != "0":
                raw_token_in_db = True
                break
        record(
            db_ok and not leak_found and not raw_token_in_db,
            "billing portal/status are read-only metadata-only: billing/auth rows unchanged and no secret/portal id stored",
        )

        print(f"INTEGRATION: {passed} passed, {failed} failed")
        code = 0 if failed == 0 else 1
    except Exception as exc:  # noqa: BLE001 - fail with a redacted message
        message = str(exc)
        if psql is not None:
            message = redact_secrets(psql.redact(message), hints)
        else:
            message = redact_secrets(message, hints)
        print(f"FAIL: {message}")
        code = 1
    finally:
        for child in procs:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
        if mock is not None:
            try:
                mock.stop()
            except Exception:  # noqa: BLE001
                pass
        if tmp_dir is not None:
            tmp_dir.cleanup()
        if created and psql is not None:
            try:
                cleanup = psql.run(
                    f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;',
                    use_schema=False, check=False, timeout=30,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"FAIL cleanup temporary schema: {redact_secrets(psql.redact(str(exc)), hints)}")
                code = 1
            else:
                if cleanup.returncode == 0:
                    print("PASS cleanup temporary schema")
                else:
                    detail = psql.redact((cleanup.stderr or cleanup.stdout or "").strip())
                    print(f"FAIL cleanup temporary schema: {redact_secrets(detail, hints)}")
                    code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
