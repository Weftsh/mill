#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for authenticated Stripe Checkout Session creation.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies all db/migrations, seeds console users/sessions/workspaces/
memberships/billing metadata, starts a loopback stdlib mock Stripe HTTPS-API stand-in on plain
HTTP under WEFT_DEV_LOCAL=1, builds `mill.http_service.main`, and drives the checkout route
over real HTTP. It verifies session auth and owner-only tenant boundaries, CSRF/Origin policy,
hosted-plan and duplicate-subscription gates, server-quantity validation and line items, exact
Stripe request fields/metadata/customer reuse, response metadata-only shape, config fail-closed
behavior, upstream failure handling, preserved non-checkout routes, metadata-only DB/log scans
and temporary-schema cleanup. No real Stripe keys, card data or live secrets are used; output
redacts the database URL and all test-only credential/token values.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_checkout.py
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
    url_redaction_hints,
)

HOST = "127.0.0.1"
CLIENT_ID = "local-oauth-client-id"
CLIENT_SECRET = "local-oauth-client-secret-placeholder"
SESSION_SECRET = "local-test-session-secret-placeholder-0123456789"
HOOK_TOKEN = "local-test-hook-credential"
CONSOLE_URL = "https://console.example.test"
STRIPE_SECRET = "local-stripe-secret-placeholder-0123456789"
BASE_PRICE = "price_test_hosted_base"
EXTRA_PRICE = "price_test_hosted_extra"
SESSION_COOKIE = "__Host-weft_session"
STRIPE_API_VERSION = "2025-03-31.basil"
SESSION_DOMAIN = "weft-console-session-v1"
MOCK_EMAIL_MARKER = "buyer@example.invalid"
MOCK_SECRET_MARKER = "cs_secret_marker_should_not_leak"
MOCK_CARD_MARKER = "card_fixture_4242"
MOCK_BODY_MARKER = "STRIPE_BODY_MARKER_should_not_leak"
STRIPE_URL_FRAGMENT = "fidkdWxOYHwnPyd1blpxYHZxWjA0"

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

OWNED_WORKSPACES = (
    "ws_checkout_hosted",
    "ws_checkout_self",
    "ws_checkout_ent",
    "ws_checkout_active",
    "ws_checkout_pastdue",
    "ws_checkout_canceled",
    "ws_checkout_incomplete",
    "ws_checkout_customer",
    "ws_checkout_active_nosub",
)

SEED_SQL = """
INSERT INTO console_user (github_user_id, login) VALUES
    (3001, 'owner'),
    (3002, 'member'),
    (3003, 'outsider'),
    (3004, 'admin');

INSERT INTO workspace (id, name, plan) VALUES
    ('ws_checkout_hosted', 'Hosted', 'hosted'),
    ('ws_checkout_self', 'Self Hosted', 'self_host'),
    ('ws_checkout_ent', 'Enterprise', 'enterprise'),
    ('ws_checkout_other', 'Other', 'hosted'),
    ('ws_checkout_active', 'Active', 'hosted'),
    ('ws_checkout_pastdue', 'Past Due', 'hosted'),
    ('ws_checkout_canceled', 'Canceled', 'hosted'),
    ('ws_checkout_incomplete', 'Incomplete', 'hosted'),
    ('ws_checkout_customer', 'Customer', 'hosted'),
    ('ws_checkout_active_nosub', 'Active No Sub', 'hosted');

INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_checkout_hosted', 3001, 'owner'),
    ('ws_checkout_hosted', 3002, 'member'),
    ('ws_checkout_hosted', 3004, 'admin'),
    ('ws_checkout_self', 3001, 'owner'),
    ('ws_checkout_ent', 3001, 'owner'),
    ('ws_checkout_active', 3001, 'owner'),
    ('ws_checkout_pastdue', 3001, 'owner'),
    ('ws_checkout_canceled', 3001, 'owner'),
    ('ws_checkout_incomplete', 3001, 'owner'),
    ('ws_checkout_customer', 3001, 'owner'),
    ('ws_checkout_active_nosub', 3001, 'owner'),
    ('ws_checkout_other', 3003, 'owner');

INSERT INTO workspace_billing (
    workspace_id, stripe_customer_id, stripe_subscription_id, plan, server_quantity,
    status, last_event_created
) VALUES
    ('ws_checkout_active', 'cus_active_1', 'sub_active_1', 'hosted', 2, 'active', 1700000000),
    ('ws_checkout_pastdue', 'cus_pastdue_1', 'sub_pastdue_1', 'hosted', 2, 'past_due', 1700000000),
    ('ws_checkout_canceled', 'cus_canceled_reuse', 'sub_canceled_1', 'hosted', 2, 'canceled', 1700000000),
    ('ws_checkout_incomplete', NULL, NULL, 'hosted', 2, 'incomplete', 1700000000),
    ('ws_checkout_customer', 'cus_existing_1', NULL, 'hosted', 2, 'incomplete', 1700000000),
    ('ws_checkout_active_nosub', 'cus_nosub_1', NULL, 'hosted', 2, 'active', 1700000000);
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
    """Loopback test-only Stripe Checkout Sessions stand-in. Never logs request data."""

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
                        "path": self.path,
                        "method": "POST",
                        "headers": headers,
                        "form": form,
                        "pairs": pairs,
                        "duplicate_keys": duplicate_keys,
                        "raw_contains_secret": STRIPE_SECRET.encode("utf-8") in raw,
                        "raw": raw.decode("utf-8", errors="replace") if mode != "ok" else "",
                    })
                if self.path != "/v1/checkout/sessions":
                    self._send(404, b'{"error":"not_found"}')
                    return
                if mode == "http500":
                    self._send(500, json.dumps({"error": {"message": MOCK_BODY_MARKER}}).encode())
                    return
                if mode == "badjson":
                    self._send(200, b"not-json")
                    return
                if mode == "badid":
                    self._send(200, json.dumps({
                        "id": "pi_bad_123",
                        "url": f"https://checkout.stripe.com/c/pay/cs_test_{seq}",
                        "expires_at": 1900000000 + seq,
                    }).encode())
                    return
                if mode == "badurl":
                    self._send(200, json.dumps({
                        "id": f"cs_test_{seq}",
                        "url": "http://checkout.example.test/pay",
                        "expires_at": 1900000000 + seq,
                    }).encode())
                    return
                if mode == "huge":
                    self._send(200, json.dumps({
                        "id": f"cs_test_{seq}",
                        "url": f"https://checkout.stripe.com/c/pay/cs_test_{seq}",
                        "expires_at": 1900000000 + seq,
                        "pad": "a" * 70000,
                    }).encode())
                    return
                payload = {
                    "id": f"cs_test_{seq}",
                    "object": "checkout.session",
                    "url": f"https://checkout.stripe.com/c/pay/cs_test_{seq}#{STRIPE_URL_FRAGMENT}",
                    "expires_at": 1900000000 + seq,
                    "customer_email": MOCK_EMAIL_MARKER,
                    "client_secret": MOCK_SECRET_MARKER,
                    "card": MOCK_CARD_MARKER,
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


def post_checkout(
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
        f"/api/workspaces/{workspace_id}/billing/checkout",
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


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_checkout.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_checkout_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_checkout_[a-z0-9_]{1,64}", schema):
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
        "local-stripe-secret-key-placeholder", "cs_test_", "weft-checkout-",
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
            "owner": 3001,
            "member": 3002,
            "outsider": 3003,
            "admin": 3004,
            "expired": 3001,
            "revoked": 3001,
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
                "coalesce(stripe_subscription_id, '') || ':' || plan || ':' || server_quantity || ':' || status, "
                "'|' ORDER BY workspace_id), '') FROM workspace_billing;"
            )

        billing_before = billing_count()
        billing_fp_before = billing_fingerprint()
        webhook_events_before = "0"
        if psql is not None:
            webhook_events_before = psql.scalar("SELECT count(*) FROM stripe_webhook_event;")

        service_port = free_port()
        mock = MockStripe()
        mock.start()
        hints.append(mock.base_url)
        blood = find_blood()
        tmp_dir = tempfile.TemporaryDirectory(prefix="weft-checkout-")
        tmp = Path(tmp_dir.name)
        binary = tmp / "http_service"
        build_service(blood, binary, redact)

        env_main = main_service_env(url, schema, service_port, mock.base_url)
        proc, log_path, client = start_service(binary, env_main, tmp, "main", service_port, redact)
        procs.append(proc)

        # ------------------------------------------------------------------ health/auth preserved
        status, headers, _, raw = client.raw("GET", "/healthz")
        health_text = raw.decode("utf-8", errors="replace")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and '"metadata_only":true' in health_text and STRIPE_SECRET not in health_text,
            "GET /healthz remains metadata-only without checkout secrets",
        )
        status, headers, _, raw = client.raw(
            "GET", "/api/me", headers={"Cookie": f"{SESSION_COOKIE}={owner_session}"},
        )
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"github_user_id": 3001, "login": "owner"},
            "seeded console session still works on GET /api/me",
        )
        status, _, _, raw = client.raw(
            "GET", "/api/workspaces", headers={"Cookie": f"{SESSION_COOKIE}={owner_session}"},
        )
        listed = json_obj(raw)
        items = listed.get("workspaces") if isinstance(listed, dict) else []
        record(
            status == 200 and isinstance(items, list)
            and any(item.get("id") == "ws_checkout_hosted" and item.get("role") == "owner" for item in items if isinstance(item, dict))
            and STRIPE_SECRET not in raw.decode("utf-8", errors="replace"),
            "GET /api/workspaces still lists member workspaces metadata-only",
        )
        status, _, _, _ = client.raw("GET", "/api/jobs")
        record(status == 401, "existing bearer GET /api/jobs still rejects missing auth with 401")
        status, _, _, _ = client.raw("POST", "/webhooks/stripe", body=b"{}", headers={"Content-Type": "application/json"})
        record(status == 503, "existing Stripe webhook route still fails closed 503 without STRIPE_WEBHOOK_SECRET")

        # ------------------------------------------------------------------ session auth 401s
        mock.clear()
        cases_401 = [
            ("no session cookie", None, None),
            ("invalid short cookie", "bad", None),
            ("unknown hex session", "c" * 64, None),
            ("expired session", expired_session, None),
            ("revoked session", revoked_session, None),
        ]
        for label, token, _ in cases_401:
            status, headers, raw = post_checkout(client, "ws_checkout_hosted", token)
            body = json_obj(raw)
            record(
                status == 401 and headers.get("cache-control") == "no-store"
                and body == {"error": "unauthorized"} and mock.count() == 0,
                f"checkout rejects {label} with 401 and no Stripe call",
            )

        # ------------------------------------------------------------------ CSRF / Origin policy
        status, headers, raw = post_checkout(
            client, "ws_checkout_hosted", owner_session, origin="https://evil.example",
        )
        record(
            status == 403 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
            "checkout rejects mismatched Origin with 403 before Stripe call",
        )
        for bad_origin, label in [
            (None, "missing Origin"),
            ("null", "invalid/null Origin"),
            (f"{CONSOLE_URL}/path", "non-origin Origin"),
        ]:
            status, _, raw = post_checkout(
                client, "ws_checkout_hosted", owner_session, origin=bad_origin,
            )
            record(
                status == 403 and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
                f"checkout rejects {label} with 403 before Stripe call",
            )
        for bad_ct, label in [
            (None, "missing Content-Type"),
            ("application/x-www-form-urlencoded", "form Content-Type"),
            ("text/plain", "text Content-Type"),
        ]:
            status, headers, raw = post_checkout(
                client, "ws_checkout_hosted", owner_session, content_type=bad_ct,
            )
            record(
                status == 415 and headers.get("cache-control") == "no-store"
                and json_obj(raw) == {"error": "unsupported_media_type"} and mock.count() == 0,
                f"checkout rejects {label} with 415 before Stripe call",
            )

        # ------------------------------------------------------------------ authorization / tenant
        status, _, raw = post_checkout(client, "ws_checkout_hosted", member_session)
        record(
            status == 403 and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
            "non-owner member is rejected with 403 and no Stripe call",
        )
        status, _, raw = post_checkout(client, "ws_checkout_hosted", admin_session)
        record(
            status == 403 and json_obj(raw) == {"error": "forbidden"} and mock.count() == 0,
            "non-owner admin is rejected with 403 and no Stripe call",
        )
        status, _, raw = post_checkout(client, "ws_checkout_hosted", outsider_session)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"} and mock.count() == 0,
            "cross-tenant non-member gets non-enumerating 404 and no Stripe call",
        )
        status, _, raw = post_checkout(client, "ws_missing", owner_session)
        record(
            status == 404 and json_obj(raw) == {"error": "not_found"} and mock.count() == 0,
            "unknown workspace gets non-enumerating 404 and no Stripe call",
        )

        # ------------------------------------------------------------------ owner success default
        mock.clear()
        status, headers, raw = post_checkout(
            client, "ws_checkout_hosted", owner_session, body=b"{}", origin=CONSOLE_URL,
        )
        response = json_obj(raw)
        response_text = raw.decode("utf-8", errors="replace")
        expected_id = "cs_test_1"
        expected_url = f"https://checkout.stripe.com/c/pay/cs_test_1#{STRIPE_URL_FRAGMENT}"
        first_request = mock.last()
        first_idem = ""
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and headers.get("content-type", "").startswith("application/json")
            and set(response.keys()) == {"id", "url", "expires_at"}
            and response.get("id") == expected_id and response.get("url") == expected_url
            and isinstance(response.get("expires_at"), int)
            and STRIPE_SECRET not in response_text
            and MOCK_EMAIL_MARKER not in response_text
            and MOCK_SECRET_MARKER not in response_text
            and MOCK_CARD_MARKER not in response_text,
            "owner default checkout returns 200 metadata-only session with no secret/extra fields",
        )
        record(
            status == 200 and response.get("id") == expected_id
            and response.get("url") == expected_url
            and isinstance(response.get("url"), str)
            and response.get("url", "").endswith(f"#{STRIPE_URL_FRAGMENT}"),
            "production Stripe checkout URL fragment is preserved verbatim (not stripped)",
        )
        if first_request is not None:
            first_idem = str(first_request["headers"].get("idempotency-key", ""))
        expected_form = {
            "mode": "subscription",
            "success_url": f"{CONSOLE_URL}/billing/success?session_id={{CHECKOUT_SESSION_ID}}",
            "cancel_url": f"{CONSOLE_URL}/billing/cancel",
            "client_reference_id": "ws_checkout_hosted",
            "metadata[workspace_id]": "ws_checkout_hosted",
            "metadata[plan]": "hosted",
            "metadata[server_quantity]": "2",
            "subscription_data[metadata][workspace_id]": "ws_checkout_hosted",
            "subscription_data[metadata][plan]": "hosted",
            "subscription_data[metadata][server_quantity]": "2",
            "line_items[0][price]": BASE_PRICE,
            "line_items[0][quantity]": "1",
        }
        record(
            mock.count() == 1 and first_request is not None
            and first_request["path"] == "/v1/checkout/sessions"
            and first_request["headers"].get("authorization") == f"Bearer {STRIPE_SECRET}"
            and first_request["headers"].get("stripe-version") == STRIPE_API_VERSION
            and first_request["headers"].get("content-type", "").startswith("application/x-www-form-urlencoded")
            and "application/json" in first_request["headers"].get("accept", "")
            and first_request["headers"].get("user-agent") == "weft-factory"
            and re.fullmatch(r"weft-checkout-[0-9a-f]{32}", first_idem) is not None
            and STRIPE_SECRET not in first_idem
            and first_request["form"] == expected_form
            and first_request["duplicate_keys"] == []
            and len(first_request["pairs"]) == len(expected_form)
            and not first_request["raw_contains_secret"],
            "Stripe request has exact form fields, metadata propagation, repository prices and bearer auth",
        )

        # ------------------------------------------------------------------ quantities >2
        status, _, raw = post_checkout(
            client, "ws_checkout_hosted", owner_session,
            body=json.dumps({"server_quantity": 5}).encode(),
        )
        second_request = mock.last()
        second_idem = str(second_request["headers"].get("idempotency-key", "")) if second_request else ""
        record(
            status == 200 and set(json_obj(raw).keys()) == {"id", "url", "expires_at"}
            and mock.count() == 2 and second_request is not None
            and second_request["form"].get("line_items[1][price]") == EXTRA_PRICE
            and second_request["form"].get("line_items[1][quantity]") == "3"
            and second_request["form"].get("line_items[0][quantity]") == "1"
            and second_request["form"].get("metadata[server_quantity]") == "5"
            and second_request["form"].get("subscription_data[metadata][server_quantity]") == "5"
            and second_idem != "" and second_idem != first_idem,
            "quantity 5 adds extra-server line item quantity 3 and fresh idempotency key",
        )
        status, _, raw = post_checkout(
            client, "ws_checkout_hosted", owner_session,
            body=json.dumps({"server_quantity": 3}).encode(),
        )
        third_request = mock.last()
        record(
            status == 200 and third_request is not None
            and third_request["form"].get("line_items[1][quantity]") == "1"
            and third_request["form"].get("metadata[server_quantity]") == "3",
            "quantity 3 adds one extra server line item",
        )
        status, _, raw = post_checkout(
            client, "ws_checkout_hosted", owner_session,
            body=json.dumps({"server_quantity": 100000}).encode(),
        )
        max_request = mock.last()
        record(
            status == 200 and max_request is not None
            and max_request["form"].get("line_items[1][quantity]") == "99998"
            and max_request["form"].get("metadata[server_quantity]") == "100000",
            "maximum quantity 100000 is accepted with extra quantity 99998",
        )

        # ------------------------------------------------------------------ body validation
        mock.clear()
        bad_body_cases = [
            (json.dumps({"server_quantity": 1}).encode(), 400, "invalid_quantity"),
            (json.dumps({"server_quantity": 0}).encode(), 400, "invalid_quantity"),
            (json.dumps({"server_quantity": 100001}).encode(), 400, "invalid_quantity"),
            (json.dumps({"server_quantity": "2"}).encode(), 400, "bad_request"),
            (json.dumps({"server_quantity": 2.5}).encode(), 400, "bad_request"),
            (b"not json", 400, "bad_request"),
            (b"", 400, "bad_request"),
            (b"[]", 400, "bad_request"),
        ]
        for bad_body, expected_status, expected_error in bad_body_cases:
            status, headers, raw = post_checkout(
                client, "ws_checkout_hosted", owner_session, body=bad_body,
            )
            record(
                status == expected_status and json_obj(raw) == {"error": expected_error}
                and headers.get("cache-control") == "no-store" and mock.count() == 0,
                f"checkout rejects invalid body ({expected_status} {expected_error}) with no Stripe call",
            )
        huge_body = b'{"server_quantity":2,"pad":"' + (b"a" * 9000) + b'"}'
        status, headers, raw = post_checkout(
            client, "ws_checkout_hosted", owner_session, body=huge_body,
        )
        record(
            status == 413 and json_obj(raw) == {"error": "payload_too_large"}
            and headers.get("cache-control") == "no-store" and mock.count() == 0,
            "checkout rejects oversized body with 413 and no Stripe call",
        )

        # ------------------------------------------------------------------ plan and subscription gates
        for ws_id, label in [("ws_checkout_self", "self_host"), ("ws_checkout_ent", "enterprise")]:
            status, _, raw = post_checkout(client, ws_id, owner_session)
            record(
                status == 409 and json_obj(raw) == {"error": "plan_not_hosted"} and mock.count() == 0,
                f"{label} workspace checkout is rejected 409 plan_not_hosted with no Stripe call",
            )
        for ws_id, label in [("ws_checkout_active", "active"), ("ws_checkout_pastdue", "past_due")]:
            status, _, raw = post_checkout(client, ws_id, owner_session)
            record(
                status == 409 and json_obj(raw) == {"error": "already_subscribed"} and mock.count() == 0,
                f"{label} subscription with subscription id is rejected 409 already_subscribed",
            )

        status, _, raw = post_checkout(client, "ws_checkout_canceled", owner_session)
        canceled_request = mock.last()
        record(
            status == 200 and canceled_request is not None
            and canceled_request["form"].get("customer") == "cus_canceled_reuse"
            and canceled_request["form"].get("client_reference_id") == "ws_checkout_canceled",
            "canceled subscription workspace can start checkout and reuses stored customer id",
        )
        mock.clear()
        status, _, raw = post_checkout(client, "ws_checkout_incomplete", owner_session)
        incomplete_request = mock.last()
        record(
            status == 200 and mock.count() == 1 and incomplete_request is not None
            and "customer" not in incomplete_request["form"],
            "incomplete workspace without customer can start checkout without customer field",
        )
        mock.clear()
        status, _, raw = post_checkout(client, "ws_checkout_customer", owner_session)
        customer_request = mock.last()
        record(
            status == 200 and customer_request is not None
            and customer_request["form"].get("customer") == "cus_existing_1",
            "incomplete workspace with stored customer reuses customer id",
        )
        mock.clear()
        status, _, raw = post_checkout(client, "ws_checkout_active_nosub", owner_session)
        nosub_request = mock.last()
        record(
            status == 200 and nosub_request is not None
            and nosub_request["form"].get("customer") == "cus_nosub_1",
            "active status without stored subscription id still allows checkout with customer reuse",
        )

        # ------------------------------------------------------------------ Stripe failures
        failure_modes = [
            ("http500", "HTTP 500"),
            ("badjson", "malformed JSON"),
            ("badid", "non-checkout session id"),
            ("badurl", "non-HTTPS checkout URL"),
            ("huge", "oversized response body"),
        ]
        for mode, label in failure_modes:
            mock.clear()
            mock.set_mode(mode)
            status, headers, raw = post_checkout(client, "ws_checkout_hosted", owner_session)
            text = raw.decode("utf-8", errors="replace")
            record(
                status == 502 and headers.get("cache-control") == "no-store"
                and json_obj(raw) == {"error": "checkout_failed"}
                and STRIPE_SECRET not in text and MOCK_BODY_MARKER not in text
                and MOCK_SECRET_MARKER not in text and MOCK_EMAIL_MARKER not in text
                and mock.count() == 1,
                f"Stripe {label} fails closed 502 checkout_failed without leaking key/body",
            )
        mock.set_mode("ok")

        # ------------------------------------------------------------------ config variants
        # Missing extra server price: default quantity succeeds, >2 fails 503 billing_config.
        no_extra_port = free_port()
        no_extra_env = main_service_env(url, schema, no_extra_port, mock.base_url)
        no_extra_env.pop("STRIPE_PRICE_HOSTED_EXTRA_SERVER", None)
        no_extra_proc, no_extra_log, no_extra_client = start_service(
            binary, no_extra_env, tmp, "no_extra", no_extra_port, redact,
        )
        procs.append(no_extra_proc)
        mock.clear()
        status, _, raw = post_checkout(no_extra_client, "ws_checkout_hosted", owner_session)
        record(
            status == 200 and mock.count() == 1
            and "line_items[1][price]" not in (mock.last() or {}).get("form", {}),
            "missing extra-server price still allows default quantity 2 checkout",
        )
        mock.clear()
        status, _, raw = post_checkout(
            no_extra_client, "ws_checkout_hosted", owner_session,
            body=json.dumps({"server_quantity": 3}).encode(),
        )
        record(
            status == 503 and json_obj(raw) == {"error": "billing_config"} and mock.count() == 0,
            "missing extra-server price fails closed 503 billing_config for quantity >2",
        )
        stop_service(no_extra_proc)
        procs.remove(no_extra_proc)

        # Missing secret key: 503 billing_config (not store_unavailable), no Stripe call/leak.
        no_secret_port = free_port()
        no_secret_env = main_service_env(url, schema, no_secret_port, mock.base_url)
        no_secret_env.pop("STRIPE_SECRET_KEY", None)
        no_secret_proc, no_secret_log, no_secret_client = start_service(
            binary, no_secret_env, tmp, "no_secret", no_secret_port, redact,
        )
        procs.append(no_secret_proc)
        mock.clear()
        status, headers, raw = post_checkout(no_secret_client, "ws_checkout_hosted", owner_session)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 503 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"error": "billing_config"}
            and "store_unavailable" not in text and mock.count() == 0
            and STRIPE_SECRET not in text,
            "missing STRIPE_SECRET_KEY fails closed 503 billing_config without leaking or calling Stripe",
        )
        status, _, _, _ = no_secret_client.raw("GET", "/healthz")
        record(status == 200, "missing checkout config leaves health route available")
        stop_service(no_secret_proc)
        procs.remove(no_secret_proc)

        # Invalid secret key: fail closed 503 billing_config without echoing value.
        invalid_secret_value = "invalid secret placeholder with spaces"
        hints.append(invalid_secret_value)
        bad_secret_port = free_port()
        bad_secret_env = main_service_env(url, schema, bad_secret_port, mock.base_url)
        bad_secret_env["STRIPE_SECRET_KEY"] = invalid_secret_value
        bad_secret_proc, bad_secret_log, bad_secret_client = start_service(
            binary, bad_secret_env, tmp, "bad_secret", bad_secret_port, redact,
        )
        procs.append(bad_secret_proc)
        mock.clear()
        status, _, raw = post_checkout(bad_secret_client, "ws_checkout_hosted", owner_session)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 503 and json_obj(raw) == {"error": "billing_config"}
            and invalid_secret_value not in text and mock.count() == 0,
            "invalid STRIPE_SECRET_KEY fails closed 503 billing_config without echoing value",
        )
        stop_service(bad_secret_proc)
        procs.remove(bad_secret_proc)

        # Network failure variant: Stripe endpoint is a closed loopback port.
        closed_port = free_port()
        net_port = free_port()
        net_env = main_service_env(url, schema, net_port, f"http://{HOST}:{closed_port}")
        net_proc, net_log_path, net_client = start_service(
            binary, net_env, tmp, "network_failure", net_port, redact,
        )
        procs.append(net_proc)
        status, headers, raw = post_checkout(net_client, "ws_checkout_hosted", owner_session)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 502 and headers.get("cache-control") == "no-store"
            and json_obj(raw) == {"error": "checkout_failed"}
            and STRIPE_SECRET not in text,
            "Stripe network failure fails closed 502 checkout_failed without secret leak",
        )
        status, _, _, _ = net_client.raw("GET", "/healthz")
        record(status == 200, "Stripe network failure leaves health route available")
        stop_service(net_proc)
        procs.remove(net_proc)

        # ------------------------------------------------------------------ metadata scans
        stop_rc = stop_service(proc)
        procs.remove(proc)
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        log_ok = (
            stop_rc in (0, 143, -15)
            and "weft-http listening" in log_text
            and "weft-http route=11 status=200" in log_text
            and "weft-http route=11 status=400" in log_text
            and "weft-http route=11 status=401" in log_text
            and "weft-http route=11 status=403" in log_text
            and "weft-http route=11 status=404" in log_text
            and "weft-http route=11 status=409" in log_text
            and "weft-http route=11 status=413" in log_text
            and "weft-http route=11 status=502" in log_text
            and "postgres://" not in log_text
            and "Authorization" not in log_text
            and "Bearer" not in log_text
            and "Cookie" not in log_text
            and "Set-Cookie" not in log_text
            and "Origin" not in log_text
            and "Idempotency" not in log_text
            and STRIPE_SECRET not in log_text
            and CLIENT_SECRET not in log_text
            and SESSION_SECRET not in log_text
            and MOCK_EMAIL_MARKER not in log_text
            and MOCK_SECRET_MARKER not in log_text
            and MOCK_CARD_MARKER not in log_text
            and MOCK_BODY_MARKER not in log_text
            and "checkout.stripe.com" not in log_text
            and "cs_test_" not in log_text
        )
        for label, token in sessions.items():
            if token and token in log_text:
                log_ok = False
                break
        record(
            log_ok,
            "service logs are metadata-only (route/status only; no secret, session token, header, body or Stripe URL)",
        )

        # Additional variant logs: no secret values leaked.
        variant_log_ok = True
        for variant_log in (no_secret_log, bad_secret_log, net_log_path):
            text = read_log(variant_log)
            if (
                STRIPE_SECRET in text
                or invalid_secret_value in text
                or SESSION_SECRET in text
                or CLIENT_SECRET in text
                or "postgres://" in text
                or "Authorization" in text
                or "Bearer" in text
            ):
                variant_log_ok = False
        record(variant_log_ok, "config/network-failure variant logs do not leak secrets or DB URLs")

        assert psql is not None
        db_ok = (
            billing_count() == billing_before
            and billing_fingerprint() == billing_fp_before
            and psql.scalar("SELECT count(*) FROM stripe_webhook_event;") == webhook_events_before
            and psql.scalar("SELECT count(*) FROM workspace_billing WHERE workspace_id = 'ws_checkout_hosted';") == "0"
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
            "cs_test_",
            "weft-checkout-",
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
            "checkout is read-only metadata-only: billing/auth rows unchanged and no secret/token/checkout id stored",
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
