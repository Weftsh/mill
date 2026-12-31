#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for hosted GitHub OAuth console auth.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies all db/migrations, starts a local mock GitHub OAuth server on
loopback HTTP (Python stdlib only, test-only), builds `mill.http_service.main`, starts the
service against the temporary schema with dummy auth configuration in the child env, drives
the full GitHub OAuth login/session/workspace flow over real HTTP and verifies CSRF/replay,
rotation/logout, tenant isolation, failure handling, config fail-closed behavior, metadata-only
storage/logs and cleanup. No real GitHub credentials or secrets are used; output redacts the
database URL and all test-only credential/token values.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_auth.py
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
CONSOLE_URL = "/console-home"
STATE_COOKIE = "weft_oauth_state"
SESSION_COOKIE = "weft_session"
FORBIDDEN_AUTH_COLUMN_PARTS = (
    "email", "avatar", "access_token", "raw_token", "cookie", "secret", "password",
    "authorization", "bearer", "oauth",
)

SEED_SQL = """
INSERT INTO workspace (id, name) VALUES ('ws_hook', 'Hook Workspace');
INSERT INTO project (id, workspace_id, name) VALUES ('proj_hook', 'ws_hook', 'Hook Project');
INSERT INTO repository (id, workspace_id, full_name) VALUES ('repo_hook', 'ws_hook', 'Weftsh/mill');
INSERT INTO project_repo (workspace_id, project_id, repo_id)
VALUES ('ws_hook', 'proj_hook', 'repo_hook');
"""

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


class MockGitHub:
    """Loopback test-only GitHub OAuth token/user server. Never logs request data."""

    def __init__(self, redirect_uri: str) -> None:
        self.redirect_uri = redirect_uri
        self.lock = threading.Lock()
        self.token_attempts = 0
        self.user_attempts = 0
        self.user_auth_ok = 0
        self.tokens: dict[str, tuple[int, str, str]] = {}
        self.token_seq = 0
        self.issued_access_tokens: list[str] = []
        self.observed: list[str] = []
        self.server = ThreadingHTTPServer((HOST, 0), self._handler())
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def url(self, path: str) -> str:
        return f"http://{HOST}:{self.port}{path}"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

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
                if self.path != "/login/oauth/access_token":
                    self._send(404, b'{"error":"not_found"}')
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length < 0 or length > 8192:
                    self._send(413, b'{"error":"too_large"}')
                    return
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                fields = urllib.parse.parse_qs(raw, keep_blank_values=True)
                code = (fields.get("code") or [""])[0]
                client_id = (fields.get("client_id") or [""])[0]
                client_secret = (fields.get("client_secret") or [""])[0]
                redirect_uri = (fields.get("redirect_uri") or [""])[0]
                with mock.lock:
                    mock.token_attempts += 1
                    mock.observed.append(f"token:{code}")
                    valid = (
                        client_id == CLIENT_ID
                        and client_secret == CLIENT_SECRET
                        and redirect_uri == mock.redirect_uri
                    )
                if not valid:
                    self._send(401, b'{"error":"invalid_client"}')
                    return
                if code == "code-token-500":
                    self._send(500, b"upstream failure", "text/plain")
                    return
                if code == "code-token-badjson":
                    self._send(200, b"not-json")
                    return
                if code == "code-token-error":
                    self._send(200, b'{"error":"bad_verification_code"}')
                    return
                user_modes = {
                    "code-user-a": (1001, "alice", "normal"),
                    "code-user-a-renamed": (1001, "alice-renamed", "normal"),
                    "code-user-b": (1002, "bob", "normal"),
                    "code-user-500": (2001, "fail500", "500"),
                    "code-user-badjson": (2002, "failbadjson", "badjson"),
                    "code-user-badlogin": (2003, "bad login", "normal"),
                    "code-user-missing-id": (2004, "missingid", "missing-id"),
                }
                if code not in user_modes:
                    self._send(200, b'{"error":"bad_verification_code"}')
                    return
                uid, login, mode = user_modes[code]
                with mock.lock:
                    mock.token_seq += 1
                    access = f"mock-oauth-access-token-{mock.token_seq}"
                    mock.tokens[access] = (uid, login, mode)
                    mock.issued_access_tokens.append(access)
                payload = json.dumps({"access_token": access, "token_type": "bearer", "scope": "read:user"}).encode()
                self._send(200, payload)

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
                if self.path != "/user":
                    self._send(404, b'{"error":"not_found"}')
                    return
                auth = self.headers.get("Authorization", "")
                token = auth[7:] if auth.startswith("Bearer ") else ""
                with mock.lock:
                    mock.user_attempts += 1
                    entry = mock.tokens.get(token)
                    if entry is not None:
                        mock.user_auth_ok += 1
                        mock.observed.append("user-bearer-ok")
                    else:
                        mock.observed.append("user-bearer-missing")
                if entry is None:
                    self._send(401, b'{"message":"Bad credentials"}')
                    return
                uid, login, mode = entry
                if mode == "500":
                    self._send(500, b"upstream failure", "text/plain")
                    return
                if mode == "badjson":
                    self._send(200, b"not-json")
                    return
                body_obj: dict[str, Any] = {
                    "login": login,
                    "email": "ignored-person@example.invalid",
                    "avatar_url": "https://example.invalid/avatar.png",
                    "name": "Ignored Person",
                }
                if mode != "missing-id":
                    body_obj["id"] = uid
                self._send(200, json.dumps(body_obj).encode())

        return Handler


class Browser:
    def __init__(self, port: int) -> None:
        self.port = port
        self.origin = f"http://{HOST}:{port}"
        self.cookies: dict[str, str] = {}

    def raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        use_cookies: bool = True,
        extra_cookie: str | None = None,
    ) -> tuple[int, list[str], dict[str, str], bytes]:
        req_headers: dict[str, str] = {"Connection": "close"}
        if headers:
            req_headers.update(headers)
        cookies = dict(self.cookies) if use_cookies else {}
        if extra_cookie:
            parts = [p.strip() for p in extra_cookie.split(";") if p.strip()]
            for part in parts:
                if "=" in part:
                    k, v = part.split("=", 1)
                    cookies[k.strip()] = v.strip()
        if cookies:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        if body is not None:
            req_headers["Content-Length"] = str(len(body))
            req_headers.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection(HOST, self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            raw_headers = resp.getheaders()
            status = resp.status
        finally:
            conn.close()
        lower_headers: dict[str, str] = {}
        set_cookies: list[str] = []
        for name, value in raw_headers:
            lname = name.lower()
            if lname == "set-cookie":
                set_cookies.append(value)
                if use_cookies:
                    first = value.split(";", 1)[0]
                    if "=" in first:
                        ck, cv = first.split("=", 1)
                        ck = ck.strip()
                        cv = cv.strip()
                        attrs = value.lower()
                        if "max-age=0" in attrs or cv == "":
                            self.cookies.pop(ck, None)
                        else:
                            self.cookies[ck] = cv
            else:
                lower_headers[lname] = value
        return status, set_cookies, lower_headers, data


def parse_cookie(set_cookie: str, name: str) -> str | None:
    first = set_cookie.split(";", 1)[0]
    if "=" not in first:
        return None
    k, v = first.split("=", 1)
    return v.strip() if k.strip() == name else None


def session_from(set_cookies: list[str]) -> str:
    return next(
        (value for c in set_cookies if (value := parse_cookie(c, SESSION_COOKIE))),
        "",
    ) or ""


def query_param(location: str, key: str) -> str:
    parsed = urllib.parse.urlparse(location)
    values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True).get(key)
    return values[0] if values else ""


def hmac_hex(secret: str, domain: str, token: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        f"{domain}:{token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def scalar(psql: Psql, sql: str) -> str:
    return psql.scalar(sql)


def sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def scrub_hints(psql: Psql, extra: list[str]) -> list[str]:
    hints = list(url_redaction_hints(os.environ.get("WEFT_TEST_DATABASE_URL", "")))
    for value in extra:
        if value:
            hints.append(value)
    return hints


def redact_with(psql: Psql, hints: list[str], text: str) -> str:
    return redact_secrets(psql.redact(text), hints)


def wait_ready(client: Browser, proc: subprocess.Popen[bytes], log_path: Path, redact) -> None:
    deadline = time.monotonic() + 20.0
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            raise CheckFailure(f"service exited early with {proc.returncode}; logs: {redact(text)}")
        try:
            status, _, _, _ = client.raw("GET", "/healthz", use_cookies=False)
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


def service_env(url: str, schema: str, port: int, *, auth_env: dict[str, str] | None) -> dict[str, str]:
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
    })
    if auth_env:
        env.update(auth_env)
    return env


def auth_env_for(service_port: int, mock: MockGitHub, *, dev_local: bool = True) -> dict[str, str]:
    env = {
        "GITHUB_OAUTH_CLIENT_ID": CLIENT_ID,
        "GITHUB_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
        "WEFT_OAUTH_REDIRECT_URI": f"http://{HOST}:{service_port}/auth/github/callback",
        "WEFT_SESSION_SECRET": SESSION_SECRET,
        "WEFT_CONSOLE_URL": CONSOLE_URL,
        "GITHUB_OAUTH_AUTHORIZE_URL": mock.url("/login/oauth/authorize"),
        "GITHUB_OAUTH_TOKEN_URL": mock.url("/login/oauth/access_token"),
        "GITHUB_OAUTH_USER_URL": mock.url("/user"),
    }
    if dev_local:
        env["WEFT_DEV_LOCAL"] = "1"
    return env


def begin_login(browser: Browser) -> tuple[str, str]:
    status, set_cookies, headers, _ = browser.raw("GET", "/auth/github/login", use_cookies=False)
    if status != 302:
        raise CheckFailure(f"login returned {status}, expected 302")
    location = headers.get("location", "")
    state = query_param(location, "state")
    state_cookie = next((parse_cookie(c, STATE_COOKIE) for c in set_cookies if parse_cookie(c, STATE_COOKIE)), None)
    if not state_cookie:
        raise CheckFailure("login did not set state cookie")
    browser.cookies[STATE_COOKIE] = state_cookie
    return state, location


def complete_login(browser: Browser, code: str) -> tuple[int, list[str], dict[str, str], bytes, str]:
    state, _ = begin_login(browser)
    status, set_cookies, headers, data = browser.raw(
        "GET",
        "/auth/github/callback?" + urllib.parse.urlencode({"code": code, "state": state}),
    )
    return status, set_cookies, headers, data, state


def fetch_me(browser: Browser) -> tuple[int, dict[str, str], dict[str, Any]]:
    status, _, headers, data = browser.raw("GET", "/api/me")
    try:
        parsed = json.loads(data.decode("utf-8")) if data else {}
    except Exception:  # noqa: BLE001
        parsed = {}
    return status, headers, parsed if isinstance(parsed, dict) else {}


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_auth.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_auth_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_auth_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    mock: MockGitHub | None = None
    procs: list[subprocess.Popen[bytes]] = []
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    log_paths: dict[str, Path] = {}
    hints: list[str] = [
        CLIENT_ID, CLIENT_SECRET, SESSION_SECRET, HOOK_TOKEN,
        "ignored-person@example.invalid", "avatar.png", "Ignored Person",
        "mock-oauth-access-token-",
    ]
    passed = 0
    failed = 0
    try:
        psql = Psql(url)
        psql.schema = schema
        redact = lambda text: redact_with(psql, hints, text)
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

        service_port = free_port()
        redirect_uri = f"http://{HOST}:{service_port}/auth/github/callback"
        mock = MockGitHub(redirect_uri)
        mock.start()
        blood = find_blood()
        tmp_dir = tempfile.TemporaryDirectory(prefix="weft-auth-")
        tmp = Path(tmp_dir.name)
        binary = tmp / "http_service"
        build_service(blood, binary, redact)

        log_path = tmp / "service.log"
        log_paths["main"] = log_path
        log_file = log_path.open("wb")
        proc = subprocess.Popen(
            [str(binary)], cwd=str(ROOT),
            env=service_env(url, schema, service_port, auth_env=auth_env_for(service_port, mock)),
            stdout=subprocess.DEVNULL, stderr=log_file,
        )
        log_file.close()
        procs.append(proc)
        browser_a = Browser(service_port)
        wait_ready(browser_a, proc, log_path, redact)

        def auth_counts() -> dict[str, str]:
            assert psql is not None
            return {
                "users": scalar(psql, "SELECT count(*) FROM console_user;"),
                "sessions": scalar(psql, "SELECT count(*) FROM console_login_session;"),
                "nonces": scalar(psql, "SELECT count(*) FROM console_login_nonce;"),
                "members": scalar(psql, "SELECT count(*) FROM workspace_member;"),
                "workspaces": scalar(psql, "SELECT count(*) FROM workspace;"),
            }

        # Health and unauthenticated fail-closed behavior.
        status, _, headers, raw = browser_a.raw("GET", "/healthz", use_cookies=False)
        health_text = raw.decode("utf-8", errors="replace")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and '"metadata_only":true' in health_text
            and CLIENT_SECRET not in health_text and SESSION_SECRET not in health_text,
            "GET /healthz returns metadata-only health without auth secrets",
        )
        status, _, headers, raw = browser_a.raw("GET", "/api/me", use_cookies=False)
        record(
            status == 401 and headers.get("cache-control") == "no-store"
            and b'"error":"unauthorized"' in raw,
            "GET /api/me without session returns 401",
        )
        for path in ("/api/workspaces", f"/api/workspaces/ws_missing"):
            status, set_cookies, _, _ = browser_a.raw("GET", path, use_cookies=False)
            record(
                status == 401 and not any(parse_cookie(c, SESSION_COOKIE) for c in set_cookies),
                f"GET {path} without session returns 401 and no session cookie",
            )

        # Login start: 302, state cookie, nonce digest only in DB.
        state_a, location_a = begin_login(browser_a)
        record(
            location_a.startswith(mock.url("/login/oauth/authorize") + "?")
            and query_param(location_a, "client_id") == CLIENT_ID
            and query_param(location_a, "redirect_uri") == redirect_uri
            and query_param(location_a, "scope") == "read:user"
            and query_param(location_a, "state") == state_a
            and re.fullmatch(r"[0-9a-f]{64}", state_a) is not None
            and "email" not in query_param(location_a, "scope"),
            "GET /auth/github/login redirects to GitHub authorize with scope read:user and random state",
        )
        hints.append(state_a)
        # Re-run login to inspect its Set-Cookie flags without losing state_a (start again below).
        browser_a.cookies.pop(STATE_COOKIE, None)
        status_login, set_cookies_login, headers_login, _ = browser_a.raw("GET", "/auth/github/login", use_cookies=False)
        state_login_cookie = next((parse_cookie(c, STATE_COOKIE) for c in set_cookies_login if parse_cookie(c, STATE_COOKIE)), "") or ""
        state_cookie_first = next((c for c in set_cookies_login if parse_cookie(c, STATE_COOKIE)), "")
        state_login = query_param(headers_login.get("location", ""), "state")
        hints.extend([state_login_cookie, state_login])
        record(
            status_login == 302
            and state_login_cookie == state_login
            and "HttpOnly" in state_cookie_first
            and "SameSite=Lax" in state_cookie_first
            and "Path=/" in state_cookie_first
            and "Max-Age=600" in state_cookie_first
            and "Secure" not in state_cookie_first,
            "login sets HttpOnly SameSite=Lax Path=/ state cookie (non-Secure only in loopback dev mode)",
        )
        # First login state nonce is stored only as HMAC digest with 10 minute expiry.
        expected_nonce_digest = hmac_hex(SESSION_SECRET, "weft-console-nonce-v1", state_a)
        nonce_row = scalar(
            psql,
            "SELECT nonce_digest || '|' || (consumed_at IS NULL)::text || '|' || "
            "(expires_at > now() + interval '9 minutes')::text "
            f"FROM console_login_nonce WHERE nonce_digest = {sql_literal(expected_nonce_digest)};",
        )
        record(
            nonce_row == expected_nonce_digest + "|true|true"
            and scalar(psql, f"SELECT count(*) FROM console_login_nonce WHERE nonce_digest = {sql_literal(state_a)};") == "0",
            "login nonce is stored only as keyed HMAC digest with 10 minute expiry",
        )

        # CSRF: missing cookie, mismatched state and malformed query fail closed without mutation.
        browser_csrf = Browser(service_port)
        csrf_state, _ = begin_login(browser_csrf)
        hints.append(csrf_state)
        before_missing = auth_counts()
        status, set_cookies, _, _ = browser_csrf.raw(
            "GET", "/auth/github/callback?" + urllib.parse.urlencode({"code": "code-user-a", "state": csrf_state}),
            use_cookies=False,
        )
        record(
            status == 400 and not set_cookies and auth_counts() == before_missing,
            "callback with missing state cookie returns 400 with no mutation or session",
        )
        wrong_state = "b" * 64
        browser_csrf2 = Browser(service_port)
        csrf_state2, _ = begin_login(browser_csrf2)
        hints.append(csrf_state2)
        before_csrf = auth_counts()
        status, set_cookies, _, _ = browser_csrf2.raw(
            "GET", "/auth/github/callback?" + urllib.parse.urlencode({"code": "code-user-a", "state": csrf_state2}),
            extra_cookie=f"{STATE_COOKIE}={wrong_state}",
            use_cookies=False,
        )
        record(
            status == 400 and not any(parse_cookie(c, SESSION_COOKIE) for c in set_cookies)
            and auth_counts() == before_csrf
            and scalar(
                psql,
                f"SELECT count(*) FROM console_login_nonce WHERE nonce_digest = "
                f"{sql_literal(hmac_hex(SESSION_SECRET, 'weft-console-nonce-v1', csrf_state2))} "
                "AND consumed_at IS NULL;",
            ) == "1",
            "callback with mismatched state cookie returns 400 without consuming nonce or creating session",
        )
        for bad_query in (
            f"code=code-user-a&state={csrf_state2}&error=access_denied",
            f"code=code-user-a&code=code-user-a&state={csrf_state2}",
            "state=not-hex&code=code-user-a",
            "",
        ):
            status, set_cookies, _, _ = browser_csrf2.raw(
                "GET", "/auth/github/callback?" + bad_query,
                extra_cookie=f"{STATE_COOKIE}={csrf_state2}",
                use_cookies=False,
            )
            record(
                status == 400 and not any(parse_cookie(c, SESSION_COOKIE) for c in set_cookies)
                and auth_counts() == before_csrf,
                f"malformed callback query ({bad_query[:24] or 'empty'}) returns 400 without mutation",
            )

        # Full valid login for user A with state_a already obtained.
        browser_a.cookies[STATE_COOKIE] = state_a
        status, set_cookies, headers, data = browser_a.raw(
            "GET", "/auth/github/callback?" + urllib.parse.urlencode({"code": "code-user-a", "state": state_a}),
        )
        session_cookie_header = next((c for c in set_cookies if parse_cookie(c, SESSION_COOKIE)), "")
        session_a = parse_cookie(session_cookie_header, SESSION_COOKIE) or ""
        state_clear_cookie = next((c for c in set_cookies if c.startswith(STATE_COOKIE + "=")), "")
        hints.append(session_a)
        record(
            status == 303
            and headers.get("location") == CONSOLE_URL
            and headers.get("cache-control") == "no-store"
            and session_a != "" and re.fullmatch(r"[0-9a-f]{64}", session_a) is not None
            and "HttpOnly" in session_cookie_header
            and "SameSite=Lax" in session_cookie_header
            and "Path=/" in session_cookie_header
            and "Max-Age=604800" in session_cookie_header
            and "Secure" not in session_cookie_header
            and "Max-Age=0" in state_clear_cookie
            and all(parse_cookie(c, STATE_COOKIE) in (None, "") for c in set_cookies),
            "valid callback creates session, clears state cookie and redirects 303 to console URL",
        )
        expected_session_digest = hmac_hex(SESSION_SECRET, "weft-console-session-v1", session_a)
        row_state = scalar(
            psql,
            "SELECT u.github_user_id::text || '|' || u.login || '|' || "
            "(SELECT count(*) FROM console_login_session s WHERE s.session_digest = "
            f"{sql_literal(expected_session_digest)} AND s.github_user_id = u.github_user_id "
            "AND s.revoked_at IS NULL AND s.expires_at > now() + interval '6 days')::text || '|' || "
            "(SELECT count(*) FROM console_login_nonce n WHERE n.nonce_digest = "
            f"{sql_literal(expected_nonce_digest)} AND n.consumed_at IS NOT NULL)::text "
            "FROM console_user u WHERE u.github_user_id = 1001;",
        )
        ws_a_row = scalar(
            psql,
            "SELECT w.id || '|' || w.name || '|' || w.plan || '|' || wm.role "
            "FROM workspace_member wm JOIN workspace w ON w.id = wm.workspace_id "
            "WHERE wm.github_user_id = 1001;",
        )
        ws_a = ws_a_row.split("|", 1)[0] if ws_a_row else ""
        hints.extend([ws_a])
        record(
            row_state == "1001|alice|1|1"
            and ws_a.startswith("ws_") and len(ws_a) > 8
            and ws_a_row == f"{ws_a}|alice's workspace|hosted|owner"
            and scalar(
                psql,
                f"SELECT count(*) FROM console_login_session WHERE session_digest = {sql_literal(session_a)};",
            ) == "0",
            "callback upserts metadata-only user, creates default hosted workspace with owner membership and digest-only session",
        )
        record(
            mock.token_attempts >= 1 and mock.user_attempts >= 1
            and mock.user_auth_ok >= 1,
            "mock GitHub token exchange and Bearer /user fetch were exercised",
        )

        # /api/me and metadata-only shape.
        status, headers, me = fetch_me(browser_a)
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and me == {"github_user_id": 1001, "login": "alice"}
            and scalar(
                psql,
                f"SELECT (last_seen_at IS NOT NULL)::text FROM console_login_session "
                f"WHERE session_digest = {sql_literal(expected_session_digest)};",
            ) == "true",
            "GET /api/me returns metadata-only identity for a live session",
        )
        for bad_cookie in ("", f"{SESSION_COOKIE}=bad", f"{SESSION_COOKIE}={'c' * 64}"):
            status, _, _, _ = browser_a.raw(
                "GET", "/api/me", use_cookies=False,
                headers={"Cookie": bad_cookie} if bad_cookie else None,
            )
            record(status == 401, f"GET /api/me rejects invalid/missing session cookie ({bad_cookie[:12] or 'empty'})")

        # Workspace listing/detail metadata and create workspace.
        status, _, headers, data = browser_a.raw("GET", "/api/workspaces")
        try:
            listed = json.loads(data.decode("utf-8"))
        except Exception:  # noqa: BLE001
            listed = {}
        workspaces = listed.get("workspaces") if isinstance(listed, dict) else None
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and isinstance(workspaces, list) and len(workspaces) == 1
            and workspaces[0] == {"id": ws_a, "name": "alice's workspace", "plan": "hosted", "role": "owner"}
            and set(workspaces[0].keys()) == {"id", "name", "plan", "role"},
            "GET /api/workspaces lists only member workspaces with metadata fields",
        )
        status, _, _, data = browser_a.raw("GET", f"/api/workspaces/{ws_a}")
        try:
            detail = json.loads(data.decode("utf-8"))
        except Exception:  # noqa: BLE001
            detail = {}
        record(
            status == 200 and detail == {"id": ws_a, "name": "alice's workspace", "plan": "hosted", "role": "owner"},
            "GET /api/workspaces/{id} returns workspace metadata for its owner",
        )
        ws_before = scalar(psql, "SELECT count(*) FROM workspace;")
        csrf_body = json.dumps({"name": "CSRF attempt"}).encode()
        status, set_cookies, _, _ = browser_a.raw("POST", "/api/workspaces", body=csrf_body)
        record(
            status == 403 and not set_cookies,
            "POST /api/workspaces without Origin returns 403",
        )
        status, set_cookies, _, _ = browser_a.raw(
            "POST", "/api/workspaces", body=csrf_body, headers={"Origin": "https://evil.example"},
        )
        record(
            status == 403 and not set_cookies,
            "POST /api/workspaces with mismatched Origin returns 403",
        )
        status, set_cookies, _, _ = browser_a.raw(
            "POST", "/api/workspaces", body=csrf_body,
            headers={"Origin": browser_a.origin, "Content-Type": "text/plain"},
        )
        record(
            status == 415 and not set_cookies,
            "POST /api/workspaces with non-JSON Content-Type returns 415",
        )
        record(
            scalar(psql, "SELECT count(*) FROM workspace;") == ws_before,
            "rejected cross-origin/content-type workspace creates do not mutate workspace rows",
        )
        create_body = json.dumps({"name": "Second workspace", "plan": "enterprise", "role": "member"}).encode()
        status, _, _, data = browser_a.raw(
            "POST", "/api/workspaces", body=create_body,
            headers={"Origin": browser_a.origin},
        )
        try:
            created_ws = json.loads(data.decode("utf-8"))
        except Exception:  # noqa: BLE001
            created_ws = {}
        ws_a2 = str(created_ws.get("id", "")) if isinstance(created_ws, dict) else ""
        hints.append(ws_a2)
        record(
            status == 201 and ws_a2.startswith("ws_") and ws_a2 != ws_a
            and created_ws == {"id": ws_a2, "name": "Second workspace", "plan": "hosted", "role": "owner"}
            and scalar(
                psql,
                f"SELECT w.plan || '|' || wm.role FROM workspace w JOIN workspace_member wm "
                f"ON w.id = wm.workspace_id WHERE w.id = {sql_literal(ws_a2)} AND wm.github_user_id = 1001;",
            ) == "hosted|owner",
            "POST /api/workspaces creates random workspace with fixed hosted plan and owner membership; caller plan ignored",
        )
        for name_body, expected in [
            (b'{"name":""}', 400),
            (json.dumps({"name": "a" * 201}).encode(), 400),
            (b'{"name":123}', 400),
            (b"not json", 400),
            (b'{"name":"' + b"a" * 9000 + b'"}', 413),
        ]:
            status, _, _, _ = browser_a.raw(
                "POST", "/api/workspaces", body=name_body,
                headers={"Origin": browser_a.origin},
            )
            record(status == expected, f"POST /api/workspaces rejects invalid/oversized body with {expected}")
        record(
            scalar(psql, "SELECT count(*) FROM workspace WHERE id = " + sql_literal(ws_a2) + ";") == "1",
            "invalid workspace create requests did not mutate workspace rows",
        )
        # Logout CSRF: cross-origin or missing Origin must not revoke/clear the active session.
        status, set_cookies, _, _ = browser_a.raw(
            "POST", "/auth/logout", headers={"Origin": "https://evil.example"},
        )
        record(
            status == 403 and not set_cookies,
            "POST /auth/logout with mismatched Origin returns 403 and does not clear the cookie",
        )
        status, set_cookies, _, _ = browser_a.raw("POST", "/auth/logout")
        record(
            status == 403 and not set_cookies,
            "POST /auth/logout without Origin returns 403 and does not clear the cookie",
        )
        status_after_csrf_logout, _, me_after_csrf_logout = fetch_me(browser_a)
        record(
            status_after_csrf_logout == 200 and me_after_csrf_logout.get("login") == "alice",
            "cross-origin/missing-Origin logout attempts leave the session active",
        )

        # User B full login and tenant isolation.
        browser_b = Browser(service_port)
        status_b, set_cookies_b, _, _, _ = complete_login(browser_b, "code-user-b")
        session_b = session_from(set_cookies_b)
        hints.append(session_b)
        ws_b = scalar(
            psql,
            "SELECT w.id || '|' || w.name || '|' || w.plan || '|' || wm.role "
            "FROM workspace_member wm JOIN workspace w ON w.id = wm.workspace_id "
            "WHERE wm.github_user_id = 1002;",
        )
        ws_b_id = ws_b.split("|", 1)[0] if ws_b else ""
        hints.append(ws_b_id)
        record(
            status_b == 303 and session_b != "" and ws_b_id != ""
            and ws_b_id != ws_a and ws_b == f"{ws_b_id}|bob's workspace|hosted|owner",
            "user B login creates its own default hosted workspace and owner membership",
        )

        status, _, _, data = browser_b.raw("GET", "/api/workspaces")
        try:
            listed_b = json.loads(data.decode("utf-8"))
        except Exception:  # noqa: BLE001
            listed_b = {}
        items_b = listed_b.get("workspaces") if isinstance(listed_b, dict) else []
        record(
            status == 200 and isinstance(items_b, list) and len(items_b) == 1
            and items_b[0] == {"id": ws_b_id, "name": "bob's workspace", "plan": "hosted", "role": "owner"}
            and ws_a not in json.dumps(listed_b) and ws_a2 not in json.dumps(listed_b),
            "GET /api/workspaces for B lists only B's workspace",
        )
        status, _, _, raw = browser_b.raw("GET", f"/api/workspaces/{ws_a}")
        record(
            status == 404 and raw == b'{"error":"not_found"}',
            "user B GET user A workspace returns non-enumerating 404",
        )
        status, _, _, _ = browser_b.raw("GET", f"/api/workspaces/{ws_a2}")
        record(status == 404, "user B GET user A second workspace returns 404")
        status, _, _, _ = browser_a.raw("GET", "/api/workspaces/ws_missing")
        record(status == 404, "GET missing workspace returns 404")
        status, _, _, _ = browser_a.raw("POST", "/api/workspaces", body=b'{"name":"No auth"}', use_cookies=False)
        record(status == 401, "POST /api/workspaces without session returns 401")
        # Expired session row fails closed even though the cookie is syntactically valid.
        psql.run(
            "UPDATE console_login_session SET created_at = now() - interval '8 days', "
            "expires_at = now() - interval '1 second' WHERE session_digest = "
            f"{sql_literal(hmac_hex(SESSION_SECRET, 'weft-console-session-v1', session_b))};"
        )
        status_expired_session, _, _ = fetch_me(browser_b)
        record(
            status_expired_session == 401,
            "expired session row fails /api/me with 401",
        )

        # Second login rotates session, updates login idempotently without another default workspace.
        old_session_a = session_a
        old_session_browser = Browser(service_port)
        old_session_browser.cookies[SESSION_COOKIE] = old_session_a
        status, set_cookies2, _, _, _ = complete_login(browser_a, "code-user-a-renamed")
        session_a2 = session_from(set_cookies2)
        hints.append(session_a2)
        # browser_a's cookie jar now holds session_a2 from complete_login.
        status_old, _, _ = fetch_me(old_session_browser)
        status_new, _, me_new = fetch_me(browser_a)
        record(
            status == 303 and session_a2 != "" and session_a2 != old_session_a
            and status_old == 401 and status_new == 200
            and me_new == {"github_user_id": 1001, "login": "alice-renamed"}
            and scalar(
                psql,
                f"SELECT (revoked_at IS NOT NULL)::text FROM console_login_session "
                f"WHERE session_digest = {sql_literal(expected_session_digest)};",
            ) == "true"
            and scalar(
                psql,
                "SELECT count(*) FROM workspace_member WHERE github_user_id = 1001;",
            ) == "2",
            "second login rotates session (old session invalid), updates login and does not duplicate workspaces",
        )
        record(
            mock.token_attempts >= 2 and mock.user_auth_ok >= 2,
            "second login performed a fresh OAuth token and /user exchange",
        )

        # Logout revokes current session and is idempotent.
        status, set_cookies_logout, _, _ = browser_a.raw(
            "POST", "/auth/logout", headers={"Origin": browser_a.origin},
        )
        logout_clear = set_cookies_logout[0] if set_cookies_logout else ""
        record(
            status == 204 and logout_clear.startswith(SESSION_COOKIE + "=")
            and "Max-Age=0" in logout_clear and "HttpOnly" in logout_clear,
            "POST /auth/logout returns 204 and clears session cookie",
        )
        status, _, _ = fetch_me(browser_a)
        # browser_a no longer stores session cookie, so explicitly resend the revoked token.
        revoked_browser = Browser(service_port)
        revoked_browser.cookies[SESSION_COOKIE] = session_a2
        status_revoked, _, _ = fetch_me(revoked_browser)
        record(
            status == 401 and status_revoked == 401
            and scalar(
                psql,
                f"SELECT (revoked_at IS NOT NULL)::text FROM console_login_session "
                f"WHERE session_digest = {sql_literal(hmac_hex(SESSION_SECRET, 'weft-console-session-v1', session_a2))};",
            ) == "true",
            "logout revokes session row; revoked session fails /api/me with 401",
        )
        status, set_cookies_repeat, _, _ = revoked_browser.raw(
            "POST", "/auth/logout", extra_cookie=f"{SESSION_COOKIE}={session_a2}", use_cookies=False,
            headers={"Origin": browser_a.origin},
        )
        record(
            status == 204 and len(set_cookies_repeat) == 1 and "Max-Age=0" in set_cookies_repeat[0],
            "POST /auth/logout is idempotent for already-revoked session",
        )
        requester = Browser(service_port)
        status, set_cookies_nocookie, _, _ = requester.raw(
            "POST", "/auth/logout", use_cookies=False, headers={"Origin": requester.origin},
        )
        record(
            status == 204 and len(set_cookies_nocookie) == 1,
            "POST /auth/logout without session cookie returns 204 and clears cookie",
        )

        # CSRF replay of a consumed callback nonce and expired nonce.
        browser_replay = Browser(service_port)
        status_rep, set_cookies_rep, _, _, replay_state = complete_login(browser_replay, "code-user-b")
        replay_session = session_from(set_cookies_rep)
        hints.append(replay_session)
        record(
            status_rep == 303 and replay_session != "",
            "setup: user B second login succeeds for nonce replay test",
        )
        before_replay = auth_counts()
        # Replay the same consumed state/cookie/code; B's old session was rotated, new one counted.
        replay_browser = Browser(service_port)
        status_replay, set_cookies_replay, _, _ = replay_browser.raw(
            "GET",
            "/auth/github/callback?" + urllib.parse.urlencode({"code": "code-user-b", "state": replay_state}),
            extra_cookie=f"{STATE_COOKIE}={replay_state}",
            use_cookies=False,
        )
        record(
            status_replay == 401
            and not any(parse_cookie(c, SESSION_COOKIE) for c in set_cookies_replay)
            and auth_counts() == before_replay,
            "replayed consumed callback nonce returns 401 and creates no session",
        )
        browser_exp = Browser(service_port)
        exp_state, _ = begin_login(browser_exp)
        hints.append(exp_state)
        psql.run(
            "UPDATE console_login_nonce SET created_at = now() - interval '20 minutes', "
            "expires_at = now() - interval '1 second' "
            f"WHERE nonce_digest = {sql_literal(hmac_hex(SESSION_SECRET, 'weft-console-nonce-v1', exp_state))};"
        )
        before_exp = auth_counts()
        status_exp, set_cookies_exp, _, _ = browser_exp.raw(
            "GET",
            "/auth/github/callback?" + urllib.parse.urlencode({"code": "code-user-a", "state": exp_state}),
        )
        record(
            status_exp == 401
            and not any(parse_cookie(c, SESSION_COOKIE) for c in set_cookies_exp)
            and auth_counts() == before_exp,
            "expired callback nonce returns 401 and creates no session/user",
        )

        # GitHub token exchange / user fetch failure and malformed response handling.
        failures = [
            ("code-token-500", 502, None),
            ("code-token-badjson", 502, None),
            ("code-token-error", 502, None),
            ("code-user-500", 502, 2001),
            ("code-user-badjson", 502, 2002),
            ("code-user-badlogin", 502, 2003),
            ("code-user-missing-id", 502, 2004),
        ]
        for code, expected_status, failed_uid in failures:
            browser_fail = Browser(service_port)
            before_fail = auth_counts()
            status_fail, set_cookies_fail, _, _, _ = complete_login(browser_fail, code)
            sessions_before = int(before_fail["sessions"])
            users_before = int(before_fail["users"])
            no_user = True
            if failed_uid is not None:
                no_user = scalar(
                    psql, f"SELECT count(*) FROM console_user WHERE github_user_id = {failed_uid};"
                ) == "0"
            record(
                status_fail == expected_status
                and not any(parse_cookie(c, SESSION_COOKIE) for c in set_cookies_fail)
                and int(auth_counts()["sessions"]) == sessions_before
                and int(auth_counts()["users"]) == users_before
                and no_user,
                f"GitHub failure/malformed response ({code}) returns 502 with no session or user",
            )

        # Metadata-only DB schema/data scan and secret/raw token non-persistence.
        auth_tables = {
            "console_user": ["github_user_id", "login", "created_at", "updated_at"],
            "console_login_nonce": ["nonce_digest", "created_at", "expires_at", "consumed_at"],
            "console_login_session": [
                "session_digest", "github_user_id", "created_at", "expires_at", "revoked_at",
                "last_seen_at",
            ],
            "workspace_member": ["workspace_id", "github_user_id", "role", "created_at"],
        }
        schema_cols = psql.rows(
            "SELECT table_name || '.' || column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name IN "
            "('console_user','console_login_nonce','console_login_session','workspace_member');"
        )
        cols_ok = True
        seen_tables: dict[str, list[str]] = {}
        for ref in schema_cols:
            table, column = ref.split(".", 1)
            seen_tables.setdefault(table, []).append(column)
            for part in FORBIDDEN_AUTH_COLUMN_PARTS:
                if part in column.lower():
                    cols_ok = False
        cols_ok = cols_ok and all(
            sorted(seen_tables.get(table, [])) == sorted(cols)
            for table, cols in auth_tables.items()
        )
        record(cols_ok, "auth tables have only metadata columns (no email/avatar/token/cookie/secret fields)")
        all_schema_cols = psql.rows(
            "SELECT table_name || '.' || column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema();"
        )
        consumer_markers = ("claude", "chatgpt", "openai", "anthropic", "consumer", "oauth")
        consumer_found = [
            ref for ref in all_schema_cols
            if any(marker in ref.lower() for marker in consumer_markers)
        ]
        record(
            not consumer_found,
            "schema has no Claude/ChatGPT consumer OAuth tables or fields",
        )
        needles = [
            session_a, session_a2, session_b, replay_session, state_a, state_login, csrf_state2,
            exp_state, replay_state, "code-user-a", "code-user-a-renamed", "code-user-b",
            CLIENT_SECRET, SESSION_SECRET, "mock-oauth-access-token-",
            "ignored-person@example.invalid", "avatar.png", "Ignored Person",
        ]
        raw_found = False
        for needle in needles:
            if not needle:
                continue
            lit = sql_literal(needle)
            if needle.startswith("mock-oauth-access-token-"):
                sql = (
                    "SELECT (SELECT count(*) FROM console_user WHERE login LIKE '%mock-oauth%') + "
                    "(SELECT count(*) FROM console_login_nonce) + (SELECT count(*) FROM console_login_session);"
                )
                # Issued token values are checked explicitly below.
                continue
            count_sql = (
                "SELECT (SELECT count(*) FROM console_user WHERE login LIKE '%' || " + lit + " || '%') + "
                "(SELECT count(*) FROM console_login_nonce WHERE nonce_digest = " + lit + ") + "
                "(SELECT count(*) FROM console_login_session WHERE session_digest = " + lit + ") + "
                "(SELECT count(*) FROM workspace_member WHERE role = " + lit + ") + "
                "(SELECT count(*) FROM workspace WHERE id = " + lit + " OR name LIKE '%' || " + lit + " || '%');"
            )
            if scalar(psql, count_sql) != "0":
                raw_found = True
        for access in mock.issued_access_tokens:
            hints.append(access)
            count_sql = (
                "SELECT (SELECT count(*) FROM console_user WHERE login LIKE '%' || " + sql_literal(access) + " || '%') + "
                "(SELECT count(*) FROM console_login_nonce WHERE nonce_digest = " + sql_literal(access) + ") + "
                "(SELECT count(*) FROM console_login_session WHERE session_digest = " + sql_literal(access) + ") + "
                "(SELECT count(*) FROM workspace WHERE id = " + sql_literal(access) + " OR name LIKE '%' || " + sql_literal(access) + " || '%');"
            )
            if scalar(psql, count_sql) != "0":
                raw_found = True
        record(
            not raw_found
            and scalar(psql, "SELECT count(*) FROM console_login_session WHERE session_digest !~ '^[0-9a-f]{64}$';") == "0"
            and scalar(psql, "SELECT count(*) FROM console_login_nonce WHERE nonce_digest !~ '^[0-9a-f]{64}$';") == "0",
            "DB contains only digest metadata; raw session/state/code/access-token/secret/email values are absent",
        )

        # Production configuration uses HTTPS GitHub endpoints and __Host- Secure cookies.
        prod_ok_port = free_port()
        prod_ok_log = tmp / "prod_ok.log"
        log_paths["prod_ok"] = prod_ok_log
        prod_ok_file = prod_ok_log.open("wb")
        prod_ok_proc = subprocess.Popen(
            [str(binary)], cwd=str(ROOT),
            env=service_env(url, schema, prod_ok_port, auth_env={
                "GITHUB_OAUTH_CLIENT_ID": CLIENT_ID,
                "GITHUB_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
                "WEFT_OAUTH_REDIRECT_URI": "https://console.example/auth/github/callback",
                "WEFT_SESSION_SECRET": SESSION_SECRET,
                "WEFT_CONSOLE_URL": "/",
            }),
            stdout=subprocess.DEVNULL, stderr=prod_ok_file,
        )
        prod_ok_file.close()
        procs.append(prod_ok_proc)
        prod_ok_client = Browser(prod_ok_port)
        wait_ready(prod_ok_client, prod_ok_proc, prod_ok_log, redact)
        status, set_cookies_prod, headers_prod, raw_prod = prod_ok_client.raw(
            "GET", "/auth/github/login", use_cookies=False,
        )
        prod_state = query_param(headers_prod.get("location", ""), "state")
        prod_cookie_header = next((c for c in set_cookies_prod if c.startswith("__Host-")), "")
        prod_cookie_val = parse_cookie(prod_cookie_header, "__Host-weft_oauth_state") or ""
        hints.extend([prod_state, prod_cookie_val])
        record(
            status == 302
            and headers_prod.get("location", "").startswith("https://github.com/login/oauth/authorize?")
            and query_param(headers_prod.get("location", ""), "client_id") == CLIENT_ID
            and query_param(headers_prod.get("location", ""), "scope") == "read:user"
            and prod_cookie_val == prod_state
            and prod_cookie_header.startswith(f"__Host-weft_oauth_state={prod_state};")
            and "Secure" in prod_cookie_header
            and "HttpOnly" in prod_cookie_header
            and "SameSite=Lax" in prod_cookie_header
            and "Path=/" in prod_cookie_header
            and "Domain" not in prod_cookie_header,
            "production login redirects to default HTTPS GitHub authorize with __Host- Secure cookie",
        )
        prod_ok_proc.terminate()
        prod_ok_proc.wait(timeout=10)
        procs.remove(prod_ok_proc)
        prod_ok_log_text = prod_ok_log.read_text(encoding="utf-8", errors="replace")
        record(
            CLIENT_SECRET not in prod_ok_log_text
            and SESSION_SECRET not in prod_ok_log_text
            and prod_state not in prod_ok_log_text
            and "weft-http route=4 status=302" in prod_ok_log_text,
            "production-style service log is metadata-only and omits secrets/state",
        )

        # Missing/invalid auth config fails closed on auth routes while existing routes still work.
        noauth_port = free_port()
        noauth_log = tmp / "noauth.log"
        log_paths["noauth"] = noauth_log
        noauth_file = noauth_log.open("wb")
        noauth_proc = subprocess.Popen(
            [str(binary)], cwd=str(ROOT),
            env=service_env(url, schema, noauth_port, auth_env=None),
            stdout=subprocess.DEVNULL, stderr=noauth_file,
        )
        noauth_file.close()
        procs.append(noauth_proc)
        noauth_client = Browser(noauth_port)
        wait_ready(noauth_client, noauth_proc, noauth_log, redact)
        status_h, _, _, _ = noauth_client.raw("GET", "/healthz", use_cookies=False)
        status_me, _, _, _ = noauth_client.raw("GET", "/api/me", use_cookies=False)
        status_login, _, _, _ = noauth_client.raw("GET", "/auth/github/login", use_cookies=False)
        status_ws, _, _, _ = noauth_client.raw("GET", "/api/workspaces", use_cookies=False)
        status_jobs, _, _, _ = noauth_client.raw(
            "GET", "/api/jobs", use_cookies=False, headers={"Authorization": f"Bearer {HOOK_TOKEN}"},
        )
        record(
            status_h == 200 and status_me == 503 and status_login == 503
            and status_ws == 503 and status_jobs == 200,
            "missing auth config fails auth routes closed 503 while health and existing bearer jobs route still work",
        )
        noauth_proc.terminate()
        noauth_proc.wait(timeout=10)

        # Production non-default HTTP override is rejected from auth config (503) with health up.
        prod_port = free_port()
        prod_log = tmp / "prod_bad.log"
        log_paths["prod_bad"] = prod_log
        prod_file = prod_log.open("wb")
        prod_auth = auth_env_for(prod_port, mock, dev_local=False)
        prod_proc = subprocess.Popen(
            [str(binary)], cwd=str(ROOT),
            env=service_env(url, schema, prod_port, auth_env=prod_auth),
            stdout=subprocess.DEVNULL, stderr=prod_file,
        )
        prod_file.close()
        procs.append(prod_proc)
        prod_client = Browser(prod_port)
        wait_ready(prod_client, prod_proc, prod_log, redact)
        status_h, _, _, _ = prod_client.raw("GET", "/healthz", use_cookies=False)
        status_login, _, _, _ = prod_client.raw("GET", "/auth/github/login", use_cookies=False)
        record(
            status_h == 200 and status_login == 503,
            "non-dev HTTP loopback OAuth endpoint override is rejected (auth route 503, health 200)",
        )
        prod_proc.terminate()
        prod_proc.wait(timeout=10)

        # Stop main service and scan metadata-only logs.
        proc.terminate()
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            rc = -9
        procs.remove(proc)
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        log_ok = (
            rc in (0, 143, -15)
            and "weft-http listening" in log_text
            and "weft-http route=4 status=302" in log_text
            and "weft-http route=5 status=303" in log_text
            and "weft-http route=5 status=400" in log_text
            and "weft-http route=5 status=401" in log_text
            and "weft-http route=5 status=502" in log_text
            and "weft-http route=6 status=204" in log_text
            and "weft-http route=6 status=403" in log_text
            and "weft-http route=9 status=403" in log_text
            and "weft-http route=9 status=415" in log_text
            and "weft-http route=7 status=200" in log_text
            and "weft-http route=8 status=200" in log_text
            and "weft-http route=9 status=201" in log_text
            and "weft-http route=10 status=200" in log_text
            and "postgres://" not in log_text
            and "Authorization" not in log_text
            and "Bearer" not in log_text
            and "Cookie" not in log_text
            and "Set-Cookie" not in log_text
            and "Origin" not in log_text
            and CLIENT_SECRET not in log_text
            and SESSION_SECRET not in log_text
            and "code-user-" not in log_text
            and "mock-oauth-access-token-" not in log_text
            and "ignored-person@example.invalid" not in log_text
            and "avatar.png" not in log_text
        )
        for value in [session_a, session_a2, session_b, replay_session, state_a, state_login, csrf_state2, exp_state, replay_state]:
            if value and value in log_text:
                log_ok = False
        if not log_ok:
            # redo scan hints to include any newly created tokens before printing failure detail safely
            pass
        record(log_ok, "service logs are metadata-only (route/status only; no cookie/state/code/token/secret/body/DB URL)")
        record(
            mock.observed.count("user-bearer-ok") >= 2
            and "user-bearer-missing" not in mock.observed[-10:],
            "outbound GitHub /user calls used transient Bearer access token only during callback",
        )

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
