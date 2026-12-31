#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""HTTP + Postgres integration test for the metadata-only GitHub App onboarding registry.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies all db/migrations including 0007_github_apps.sql, seeds
console users/sessions/workspaces/memberships, starts a loopback stdlib mock GitHub App
installation page (test-only; no real GitHub, JWT or RSA signing), builds
`mill.http_service.main`, starts it with placeholder hosted role-app env and WEFT_DEV_LOCAL=1,
and drives the list/manifest/register/install/callback routes over real HTTP. It verifies auth
and owner role boundaries, CSRF Origin/Content-Type/body caps, strict secret-bearing body
rejection, hosted config fail-closed behavior, deterministic per-role manifests, self-host
registration conflicts, digest-only install state and cookie flags, mock GitHub callback
binding, replay/expiry/cross-user/installation-conflict failures, metadata-only logs/DB scans
and temporary-schema cleanup. No real secrets or private keys are used; output redacts the
database URL and all test-only tokens/states/sentinels.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_github_apps.py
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
CLIENT_ID = "github-apps-oauth-client-id"
CLIENT_SECRET = "github-apps-oauth-client-secret-placeholder"
SESSION_SECRET = "github-apps-session-secret-placeholder-0123456789"
HOOK_TOKEN = "github-apps-hook-credential-placeholder"
SESSION_COOKIE = "weft_session"
STATE_COOKIE = "weft_github_app_state"
STATE_DOMAIN = "weft-github-app-install-state-v1"
SESSION_DOMAIN = "weft-console-session-v1"
SENTINEL_PEM = "-----BEGIN " + "PRIVATE" + " KEY-----\nSENTINEL_PRIVATE_KEY_MATERIAL\n-----END " + "PRIVATE" + " KEY-----"
SENTINEL_MARKER = "SENTINEL_PRIVATE_KEY_MATERIAL"
HOSTED_IDS = {
    "build": 101,
    "qa": 102,
    "review": 103,
    "merge": 104,
    "ops": 105,
}
HOSTED_SLUGS = {role: f"weft-factory-{role}" for role in HOSTED_IDS}
HOSTED_REFS = {
    "build": ("kms://weft/build", "secret-ref://weft/webhook"),
    "qa": (None, None),
    "review": ("secret-ref://weft/review", None),
    "merge": (None, None),
    "ops": (None, None),
}
GITHUB_ENV_KEYS = (
    "WEFT_GITHUB_APP_BUILD_ID", "WEFT_GITHUB_APP_QA_ID", "WEFT_GITHUB_APP_REVIEW_ID",
    "WEFT_GITHUB_APP_MERGE_ID", "WEFT_GITHUB_APP_OPS_ID",
    "WEFT_GITHUB_APP_BUILD_SLUG", "WEFT_GITHUB_APP_QA_SLUG", "WEFT_GITHUB_APP_REVIEW_SLUG",
    "WEFT_GITHUB_APP_MERGE_SLUG", "WEFT_GITHUB_APP_OPS_SLUG",
    "WEFT_GITHUB_APP_BUILD_SIGNING_KEY_REF", "WEFT_GITHUB_APP_QA_SIGNING_KEY_REF",
    "WEFT_GITHUB_APP_REVIEW_SIGNING_KEY_REF", "WEFT_GITHUB_APP_MERGE_SIGNING_KEY_REF",
    "WEFT_GITHUB_APP_OPS_SIGNING_KEY_REF",
    "WEFT_GITHUB_APP_BUILD_WEBHOOK_SECRET_REF", "WEFT_GITHUB_APP_QA_WEBHOOK_SECRET_REF",
    "WEFT_GITHUB_APP_REVIEW_WEBHOOK_SECRET_REF", "WEFT_GITHUB_APP_MERGE_WEBHOOK_SECRET_REF",
    "WEFT_GITHUB_APP_OPS_WEBHOOK_SECRET_REF",
    "WEFT_GITHUB_MANIFEST_REDIRECT_URL", "WEFT_GITHUB_WEB_BASE_URL",
)
AUTH_ENV_KEYS = (
    "GITHUB_OAUTH_CLIENT_ID", "GITHUB_OAUTH_CLIENT_SECRET", "WEFT_OAUTH_REDIRECT_URI",
    "WEFT_PUBLIC_URL", "WEFT_SESSION_SECRET", "WEFT_SESSION_TTL_SECS", "WEFT_CONSOLE_URL",
    "WEFT_DEV_LOCAL", "GITHUB_OAUTH_AUTHORIZE_URL", "GITHUB_OAUTH_TOKEN_URL",
    "GITHUB_OAUTH_USER_URL",
)
OWNED_WORKSPACES = ("ws_hosted", "ws_self")

SEED_SQL = """
INSERT INTO console_user (github_user_id, login) VALUES
    (4001, 'owner'),
    (4002, 'admin'),
    (4003, 'member'),
    (4004, 'outsider'),
    (4005, 'owner-two');

INSERT INTO workspace (id, name, plan) VALUES
    ('ws_hosted', 'Hosted Workspace', 'hosted'),
    ('ws_self', 'Self Host Workspace', 'self_host'),
    ('ws_other', 'Other Self Host', 'self_host');

INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_hosted', 4001, 'owner'),
    ('ws_hosted', 4002, 'admin'),
    ('ws_hosted', 4003, 'member'),
    ('ws_self', 4001, 'owner'),
    ('ws_self', 4002, 'admin'),
    ('ws_self', 4003, 'member'),
    ('ws_other', 4005, 'owner');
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


def sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class MockGitHubInstall:
    """Loopback test-only GitHub App install page. Never logs request data."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.callback_base = ""
        self.installation_id = 5001
        self.setup_action = "install"
        self.records: list[tuple[str, str]] = []
        self.redirects: list[str] = []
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

    def set_next(self, installation_id: int, setup_action: str = "install") -> None:
        with self.lock:
            self.installation_id = installation_id
            self.setup_action = setup_action

    def clear(self) -> None:
        with self.lock:
            self.records.clear()
            self.redirects.clear()

    def _handler(self):
        mock = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, status: int, body: bytes, location: str = "") -> None:
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
                parsed = urllib.parse.urlparse(self.path)
                match = re.fullmatch(r"/apps/([a-z0-9-]+)/installations/new", parsed.path)
                if not match:
                    self._send(404, b"not found")
                    return
                fields = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                state = (fields.get("state") or [""])[0]
                slug = match.group(1)
                with mock.lock:
                    mock.records.append((slug, state))
                    installation_id = mock.installation_id
                    setup_action = mock.setup_action
                query = urllib.parse.urlencode({
                    "installation_id": str(installation_id),
                    "setup_action": setup_action,
                    "state": state,
                })
                location = f"{mock.callback_base}/api/github/apps/install/callback?{query}"
                with mock.lock:
                    mock.redirects.append(location)
                self._send(302, b"", location)

        return Handler


class Browser:
    def __init__(self, port: int, session_token: str | None = None, cookie_name: str = SESSION_COOKIE) -> None:
        self.port = port
        self.cookies: dict[str, str] = {}
        if session_token is not None:
            self.cookies[cookie_name] = session_token

    def raw(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        extra_cookies: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], list[str], bytes]:
        req_headers: dict[str, str] = {"Connection": "close"}
        if headers:
            req_headers.update(headers)
        cookies = dict(self.cookies)
        if extra_cookies:
            cookies.update(extra_cookies)
        if cookies:
            req_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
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
                first = value.split(";", 1)[0]
                if "=" in first:
                    ck, cv = first.split("=", 1)
                    attrs = value.lower()
                    if "max-age=0" in attrs or cv.strip() == "":
                        self.cookies.pop(ck.strip(), None)
                    else:
                        self.cookies[ck.strip()] = cv.strip()
            elif lname not in lower:
                lower[lname] = value
        return status, lower, set_cookies, data


def fetch_no_redirect(url: str) -> tuple[int, dict[str, str], bytes]:
    parsed = urllib.parse.urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    conn = http.client.HTTPConnection(parsed.hostname or HOST, port, timeout=15)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        resp = conn.getresponse()
        data = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
    finally:
        conn.close()
    return status, headers, data


def json_obj(data: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception:  # noqa: BLE001 - test assertion helper
        return {}
    return parsed if isinstance(parsed, dict) else {}


def cookie_attrs(set_cookies: list[str], name: str) -> tuple[str, str] | None:
    for cookie in set_cookies:
        first = cookie.split(";", 1)[0]
        if "=" not in first:
            continue
        k, v = first.split("=", 1)
        if k.strip() == name:
            return v.strip(), cookie
    return None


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


def base_env(url: str, schema: str, port: int, mock_base: str) -> dict[str, str]:
    env = os.environ.copy()
    for key in AUTH_ENV_KEYS + GITHUB_ENV_KEYS:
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
        "WEFT_GITHUB_MANIFEST_REDIRECT_URL": f"http://{HOST}:{port}/github/apps/callback",
        "WEFT_GITHUB_WEB_BASE_URL": mock_base,
    })
    return env


def hosted_env_values(duplicate_ids: bool = False) -> dict[str, str]:
    out: dict[str, str] = {}
    for role, app_id in HOSTED_IDS.items():
        use_id = HOSTED_IDS["build"] if duplicate_ids and role == "qa" else app_id
        out[f"WEFT_GITHUB_APP_{role.upper()}_ID"] = str(use_id)
        out[f"WEFT_GITHUB_APP_{role.upper()}_SLUG"] = HOSTED_SLUGS[role]
        signing, webhook = HOSTED_REFS[role]
        if signing is not None:
            out[f"WEFT_GITHUB_APP_{role.upper()}_SIGNING_KEY_REF"] = signing
        if webhook is not None:
            out[f"WEFT_GITHUB_APP_{role.upper()}_WEBHOOK_SECRET_REF"] = webhook
    return out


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
            "never commit the URL. Then rerun: python3 scripts/testing/postgres_github_apps.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_github_apps_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_github_apps_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    mock: MockGitHubInstall | None = None
    procs: list[subprocess.Popen[bytes]] = []
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    log_paths: list[Path] = []
    hints: list[str] = [
        CLIENT_ID, CLIENT_SECRET, SESSION_SECRET, HOOK_TOKEN, SENTINEL_MARKER, SENTINEL_PEM,
        "weft_github_app_state", "kms://", "secret-ref://",
    ]
    tokens: dict[str, str] = {}
    raw_states: list[str] = []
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

        user_ids = {
            "owner": 4001,
            "admin": 4002,
            "member": 4003,
            "outsider": 4004,
            "owner2": 4005,
        }
        sessions: dict[str, str] = {}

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
                f"VALUES ({sql_literal(digest)}, {user_ids[label]}, {created_sql}, {expires_sql}, {revoked_sql});"
            )
            return token

        owner_token = new_session("owner")
        admin_token = new_session("admin")
        member_token = new_session("member")
        outsider_token = new_session("outsider")
        owner2_token = new_session("owner2")
        expired_token = new_session(
            "owner",
            created_sql="now() - interval '2 minutes'",
            expires_sql="now() - interval '1 second'",
        )
        revoked_token = new_session("owner", revoked=True)

        service_port = free_port()
        service_origin = f"http://{HOST}:{service_port}"
        console_url = f"{service_origin}/console-home"
        mock = MockGitHubInstall()
        mock.callback_base = service_origin
        mock.start()
        hints.append(mock.base_url)
        blood = find_blood()
        tmp_dir = tempfile.TemporaryDirectory(prefix="weft-github-apps-")
        tmp = Path(tmp_dir.name)
        binary = tmp / "http_service"
        build_service(blood, binary, redact)

        env_main = base_env(url, schema, service_port, mock.base_url)
        env_main.update(hosted_env_values())
        proc, log_path, _ = start_service(binary, env_main, tmp, "main", service_port, redact)
        procs.append(proc)
        log_paths.append(log_path)
        owner = Browser(service_port, owner_token)
        admin = Browser(service_port, admin_token)
        member = Browser(service_port, member_token)
        outsider = Browser(service_port, outsider_token)
        owner2 = Browser(service_port, owner2_token)

        def post_json(
            browser: Browser,
            path: str,
            body: bytes = b"{}",
            *,
            origin: str | None = service_origin,
            content_type: str | None = "application/json",
            extra_headers: dict[str, str] | None = None,
        ) -> tuple[int, dict[str, str], list[str], bytes]:
            headers: dict[str, str] = {}
            if origin is not None:
                headers["Origin"] = origin
            if content_type is not None:
                headers["Content-Type"] = content_type
            if extra_headers:
                headers.update(extra_headers)
            return browser.raw("POST", path, body=body, headers=headers)

        def put_json(
            browser: Browser,
            ws: str,
            role: str,
            payload: dict[str, Any],
            *,
            origin: str | None = service_origin,
            content_type: str | None = "application/json",
        ) -> tuple[int, dict[str, str], list[str], bytes]:
            headers: dict[str, str] = {}
            if origin is not None:
                headers["Origin"] = origin
            if content_type is not None:
                headers["Content-Type"] = content_type
            return browser.raw(
                "PUT", f"/api/workspaces/{ws}/github/apps/{role}",
                body=json.dumps(payload).encode(), headers=headers,
            )

        def start_install(
            browser: Browser,
            ws: str,
            role: str,
            *,
            body: bytes = b"{}",
            origin: str | None = service_origin,
            content_type: str | None = "application/json",
        ) -> tuple[int, dict[str, str], list[str], bytes]:
            headers: dict[str, str] = {}
            if origin is not None:
                headers["Origin"] = origin
            if content_type is not None:
                headers["Content-Type"] = content_type
            return browser.raw(
                "POST", f"/api/workspaces/{ws}/github/apps/{role}/install",
                body=body, headers=headers,
            )

        def callback(
            browser: Browser,
            query: str,
            *,
            extra_cookies: dict[str, str] | None = None,
        ) -> tuple[int, dict[str, str], list[str], bytes]:
            return browser.raw(
                "GET", f"/api/github/apps/install/callback?{query}",
                extra_cookies=extra_cookies,
            )

        def state_digest(state: str) -> str:
            return hmac_hex(SESSION_SECRET, STATE_DOMAIN, state)

        def insert_state_row(
            digest: str,
            ws: str,
            user_id: int,
            role: str,
            source: str,
            *,
            created_sql: str = "now()",
            expires_sql: str = "now() + interval '10 minutes'",
        ) -> None:
            assert psql is not None
            psql.run(
                "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, created_at, expires_at) "
                f"VALUES ({sql_literal(digest)}, {sql_literal(ws)}, {user_id}, {sql_literal(role)}, {sql_literal(source)}, {created_sql}, {expires_sql});"
            )

        def role_row_count(ws: str, role: str) -> int:
            assert psql is not None
            return int(psql.scalar(
                "SELECT count(*) FROM github_role_app "
                f"WHERE workspace_id = {sql_literal(ws)} AND role = {sql_literal(role)};"
            ))

        def list_response(browser: Browser, ws: str = "ws_self") -> tuple[int, dict[str, str], bytes, dict[str, Any]]:
            status, headers, _, data = browser.raw("GET", f"/api/workspaces/{ws}/github/apps")
            return status, headers, data, json_obj(data)

        # ------------------------------------------------------------- health / preserved / list auth
        status, headers, _, raw = owner.raw("GET", "/healthz")
        health_text = raw.decode("utf-8", errors="replace")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and '"metadata_only":true' in health_text and SESSION_SECRET not in health_text,
            "GET /healthz remains metadata-only without GitHub App config secrets",
        )
        status, _, _, _ = owner.raw("GET", "/api/jobs")
        record(status == 401, "existing bearer GET /api/jobs still rejects missing auth with 401")

        missing_bad_ok = True
        for browser in [Browser(service_port), Browser(service_port, "bad")]:
            status, headers, _, data = browser.raw("GET", "/api/workspaces/ws_self/github/apps")
            missing_bad_ok = missing_bad_ok and status == 401 and headers.get("cache-control") == "no-store" and json_obj(data) == {"error": "unauthorized"}
        record(missing_bad_ok, "list rejects missing/invalid session with 401 metadata error")
        expired_revoked_ok = True
        for browser in [Browser(service_port, expired_token), Browser(service_port, revoked_token)]:
            status, headers, _, data = browser.raw("GET", "/api/workspaces/ws_self/github/apps")
            expired_revoked_ok = expired_revoked_ok and status == 401 and headers.get("cache-control") == "no-store" and json_obj(data) == {"error": "unauthorized"}
        record(expired_revoked_ok, "list rejects expired/revoked session with 401 metadata error")

        expected_keys = {
            "role", "configured", "source", "app_id", "app_slug", "installation_id",
            "installation_status", "signing_key_configured", "webhook_secret_configured",
        }
        status, headers, data, body = list_response(owner)
        apps = body.get("apps") if isinstance(body.get("apps"), list) else []
        text = data.decode("utf-8", errors="replace")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and body.get("workspace_id") == "ws_self"
            and [item.get("role") for item in apps] == ["build", "qa", "review", "merge", "ops"]
            and all(isinstance(item, dict) and set(item.keys()) == expected_keys for item in apps)
            and all(item.get("configured") is False and item.get("source") == "none" for item in apps)
            and "kms://" not in text and "secret-ref://" not in text and "ref" not in text,
            "list returns fixed five-role metadata-only view without refs",
        )
        status_admin, _, _, _ = admin.raw("GET", "/api/workspaces/ws_self/github/apps")
        status_member, _, _, _ = member.raw("GET", "/api/workspaces/ws_self/github/apps")
        record(status_admin == 200 and status_member == 200, "admin and member can read workspace GitHub app metadata list")
        status, _, _, raw = outsider.raw("GET", "/api/workspaces/ws_self/github/apps")
        record(status == 404 and json_obj(raw) == {"error": "not_found"}, "non-member list returns non-enumerating 404")
        status, _, _, raw = owner.raw("GET", "/api/workspaces/ws_missing/github/apps")
        record(status == 404 and json_obj(raw) == {"error": "not_found"}, "unknown workspace list returns 404")
        status, _, _, raw = owner.raw("GET", "/api/workspaces/ws_self/github/apps?extra=1")
        record(status == 400 and json_obj(raw) == {"error": "bad_request"}, "list rejects unknown query parameter with 400")

        # ------------------------------------------------------------- manifest auth/CSRF/body
        status, _, _, _ = Browser(service_port).raw("POST", "/api/workspaces/ws_self/github/apps/manifest", body=b'{"role":"build"}', headers={"Origin": service_origin, "Content-Type": "application/json"})
        record(status == 401, "manifest rejects missing session with 401")
        status, _, _, raw = outsider.raw("POST", "/api/workspaces/ws_self/github/apps/manifest", body=b'{"role":"build"}', headers={"Origin": service_origin, "Content-Type": "application/json"})
        record(status == 404 and json_obj(raw) == {"error": "not_found"}, "manifest rejects non-member with 404")
        non_owner_manifest_ok = True
        for browser in [admin, member]:
            status, _, _, raw = browser.raw("POST", "/api/workspaces/ws_self/github/apps/manifest", body=b'{"role":"build"}', headers={"Origin": service_origin, "Content-Type": "application/json"})
            non_owner_manifest_ok = non_owner_manifest_ok and status == 403 and json_obj(raw) == {"error": "forbidden"}
        record(non_owner_manifest_ok, "manifest rejects admin/member non-owner with 403")
        manifest_origin_ok = True
        for bad_origin in [None, "https://evil.example"]:
            status, _, _, raw = post_json(owner, "/api/workspaces/ws_self/github/apps/manifest", b'{"role":"build"}', origin=bad_origin)
            manifest_origin_ok = manifest_origin_ok and status == 403 and json_obj(raw) == {"error": "forbidden"}
        record(manifest_origin_ok, "manifest requires same-origin Origin (missing/mismatched 403)")
        status, _, _, raw = post_json(owner, "/api/workspaces/ws_self/github/apps/manifest", b'{"role":"build"}', content_type="text/plain")
        record(status == 415 and json_obj(raw) == {"error": "unsupported_media_type"}, "manifest rejects non-JSON Content-Type with 415")
        status, _, _, raw = post_json(owner, "/api/workspaces/ws_self/github/apps/manifest", b'{"role":"build","pad":"' + (b"a" * 9000) + b'"}')
        record(status == 413 and json_obj(raw) == {"error": "payload_too_large"}, "manifest rejects oversized body with 413")
        bad_manifest_bodies = [b"{}", b'{"role":"bogus"}', b'{"role":"build","extra":1}', b'{"role":"build","role":"qa"}', b"not json"]
        manifest_bad_ok = True
        for bad_body in bad_manifest_bodies:
            status, _, _, raw = post_json(owner, "/api/workspaces/ws_self/github/apps/manifest", bad_body)
            manifest_bad_ok = manifest_bad_ok and status == 400 and json_obj(raw) == {"error": "bad_request"}
        record(manifest_bad_ok, "manifest rejects malformed/unknown/duplicate role bodies with 400")
        status, _, _, raw = post_json(owner, "/api/workspaces/ws_hosted/github/apps/manifest", b'{"role":"build"}')
        record(status == 409 and json_obj(raw) == {"error": "hosted_apps_only"}, "manifest on hosted workspace returns 409 hosted_apps_only")

        # ------------------------------------------------------------- deterministic per-role manifest
        manifest_ok = True
        before_rows = psql.scalar("SELECT count(*) FROM github_role_app;")
        expected_manifest_permissions = {
            "build": {"metadata": "read", "contents": "write", "pull_requests": "write", "issues": "write"},
            "qa": {"metadata": "read", "contents": "read", "pull_requests": "read", "issues": "write"},
            "review": {"metadata": "read", "contents": "read", "pull_requests": "write", "issues": "write"},
            "merge": {"metadata": "read", "contents": "write", "pull_requests": "write", "issues": "write"},
            "ops": {"metadata": "read", "contents": "write", "pull_requests": "read", "issues": "write", "deployments": "write"},
        }
        for role in ["build", "qa", "review", "merge", "ops"]:
            status, headers, _, raw = post_json(owner, "/api/workspaces/ws_self/github/apps/manifest", json.dumps({"role": role}).encode())
            try:
                manifest = json.loads(raw.decode("utf-8"))
            except Exception:  # noqa: BLE001
                manifest = {}
            text = raw.decode("utf-8", errors="replace").lower()
            manifest_ok = manifest_ok and status == 200 and headers.get("cache-control") == "no-store"
            manifest_ok = manifest_ok and manifest == {
                "name": f"weft-factory-{role}",
                "url": service_origin,
                "redirect_url": f"{service_origin}/github/apps/callback",
                "setup_url": f"{service_origin}/api/github/apps/install/callback",
                "public": False,
                "default_permissions": expected_manifest_permissions[role],
            }
            manifest_ok = manifest_ok and all(
                forbidden not in text for forbidden in ["webhook", "secret", "private_key", "pem", "hook_attributes"]
            )
        after_rows = psql.scalar("SELECT count(*) FROM github_role_app;")
        record(manifest_ok and before_rows == after_rows, "manifest returns deterministic exact per-role JSON with no DB write or secret fields")

        # ------------------------------------------------------------- register auth/CSRF/body
        status, _, _, _ = Browser(service_port).raw("PUT", "/api/workspaces/ws_self/github/apps/build", body=b"{}", headers={"Origin": service_origin, "Content-Type": "application/json"})
        record(status == 401, "register rejects missing session with 401")
        status, _, _, raw = admin.raw("PUT", "/api/workspaces/ws_self/github/apps/build", body=b"{}", headers={"Origin": service_origin, "Content-Type": "application/json"})
        record(status == 403 and json_obj(raw) == {"error": "forbidden"}, "register rejects admin non-owner with 403")
        status, _, _, raw = outsider.raw("PUT", "/api/workspaces/ws_self/github/apps/build", body=b"{}", headers={"Origin": service_origin, "Content-Type": "application/json"})
        record(status == 404 and json_obj(raw) == {"error": "not_found"}, "register rejects non-member with 404")
        valid_build = {"app_id": 201, "app_slug": "self-host-build", "signing_key_ref": "secret-ref://self/build"}
        status, _, _, raw = put_json(owner, "ws_self", "build", valid_build, origin=None)
        record(status == 403 and json_obj(raw) == {"error": "forbidden"}, "register requires same-origin Origin (missing 403)")
        status, _, _, raw = put_json(owner, "ws_self", "build", valid_build, content_type="text/plain")
        record(status == 415 and json_obj(raw) == {"error": "unsupported_media_type"}, "register rejects non-JSON Content-Type with 415")
        status, _, _, raw = put_json(owner, "ws_self", "build", {**valid_build, "pad": "a" * 9000})
        record(status == 413 and json_obj(raw) == {"error": "payload_too_large"}, "register rejects oversized body with 413")
        status, _, _, raw = put_json(owner, "ws_hosted", "build", valid_build)
        record(status == 409 and json_obj(raw) == {"error": "hosted_apps_only"}, "register on hosted workspace returns 409 hosted_apps_only")
        secret_bodies = [
            {**valid_build, "private_key": SENTINEL_PEM},
            {**valid_build, "pem": SENTINEL_PEM},
            {**valid_build, "client_secret": SENTINEL_MARKER},
            {**valid_build, "webhook_secret": SENTINEL_MARKER},
            {**valid_build, "token": SENTINEL_MARKER},
        ]
        secret_rejected = True
        for payload in secret_bodies:
            status, _, _, raw = put_json(owner, "ws_self", "review", payload)
            secret_rejected = secret_rejected and status == 400 and json_obj(raw) == {"error": "bad_request"}
        record(secret_rejected and role_row_count("ws_self", "review") == 0, "register rejects secret-bearing/unknown/PEM fields before DB write")
        status, _, _, raw = put_json(owner, "ws_self", "review", {"app_id": 0, "app_slug": "bad slug", "signing_key_ref": SENTINEL_PEM})
        record(status == 400 and json_obj(raw) == {"error": "bad_request"}, "register rejects invalid app id/slug/PEM ref with 400")
        secret_ref_shapes = [
            "secret-ref://ghp_placeholder",
            "kms://eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
            "kms://-----BEGINPRIVATEKEY-----",
            "kms://arn:aws:kms:us-east-1:123456789012:key/abc",
            "kms://weft/../build",
            SENTINEL_PEM,
        ]
        secret_ref_rejected = True
        for bad_ref in secret_ref_shapes:
            for field in ("signing_key_ref", "webhook_secret_ref"):
                payload = {
                    "app_id": 299,
                    "app_slug": "self-host-review",
                    "signing_key_ref": "kms://self/review",
                }
                payload[field] = bad_ref
                status, _, _, raw = put_json(owner, "ws_self", "review", payload)
                secret_ref_rejected = secret_ref_rejected and status == 400 and json_obj(raw) == {"error": "bad_request"}
        record(secret_ref_rejected and role_row_count("ws_self", "review") == 0, "register rejects secret-shaped/PEM/JWT/GitHub-token/traversal refs before DB write")
        status, _, _, raw = put_json(owner, "ws_self", "bogus", valid_build)
        record(status == 400 and json_obj(raw) == {"error": "bad_request"}, "register rejects invalid role path with 400")

        # ------------------------------------------------------------- self-host register/idempotence/conflicts
        status, headers, _, raw = put_json(owner, "ws_self", "build", valid_build)
        body = json_obj(raw)
        text = raw.decode("utf-8", errors="replace")
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and body == {
                "role": "build", "configured": True, "source": "self_host", "app_id": 201,
                "app_slug": "self-host-build", "installation_id": None,
                "installation_status": "not_installed",
                "signing_key_configured": True, "webhook_secret_configured": False,
            }
            and "secret-ref://" not in text and "kms://" not in text,
            "owner registers self-host role app metadata-only without refs",
        )
        status, _, _, raw = put_json(owner, "ws_self", "build", {
            "app_id": 201, "app_slug": "self-host-build-v2",
            "signing_key_ref": "kms://self/build",
            "webhook_secret_ref": "secret-ref://self/webhook",
        })
        body = json_obj(raw)
        record(
            status == 200 and body.get("app_slug") == "self-host-build-v2"
            and body.get("signing_key_configured") is True and body.get("webhook_secret_configured") is True
            and psql.scalar("SELECT app_slug || ':' || signing_key_ref || ':' || webhook_secret_ref FROM github_role_app WHERE workspace_id='ws_self' AND role='build';")
            == "self-host-build-v2:kms://self/build:secret-ref://self/webhook",
            "register idempotently updates self-host slug/ref names while keeping one row",
        )
        status, _, _, raw = put_json(owner, "ws_self", "qa", {**valid_build, "app_slug": "self-host-qa", "signing_key_ref": "kms://self/qa"})
        record(status == 409 and json_obj(raw) == {"error": "app_not_distinct"}, "register rejects duplicate app_id in same workspace with 409 app_not_distinct")

        # ------------------------------------------------------------- hosted install start
        status, _, _, _ = Browser(service_port).raw("POST", "/api/workspaces/ws_hosted/github/apps/build/install", body=b"{}", headers={"Origin": service_origin, "Content-Type": "application/json"})
        record(status == 401, "install start rejects missing session with 401")
        status_admin_install, _, _, raw_admin_install = admin.raw("POST", "/api/workspaces/ws_hosted/github/apps/build/install", body=b"{}", headers={"Origin": service_origin, "Content-Type": "application/json"})
        status_out_install, _, _, raw_out_install = outsider.raw("POST", "/api/workspaces/ws_hosted/github/apps/build/install", body=b"{}", headers={"Origin": service_origin, "Content-Type": "application/json"})
        record(
            status_admin_install == 403 and json_obj(raw_admin_install) == {"error": "forbidden"}
            and status_out_install == 404 and json_obj(raw_out_install) == {"error": "not_found"},
            "install start rejects admin non-owner 403 and non-member 404",
        )
        status, _, _, raw = start_install(owner, "ws_hosted", "build", origin=None)
        record(status == 403 and json_obj(raw) == {"error": "forbidden"}, "install start requires same-origin Origin (missing 403)")
        status, _, _, raw = start_install(owner, "ws_hosted", "build", content_type="text/plain")
        record(status == 415 and json_obj(raw) == {"error": "unsupported_media_type"}, "install start rejects non-JSON Content-Type with 415")
        status, _, _, raw = start_install(owner, "ws_hosted", "build", body=b"not json")
        record(status == 400 and json_obj(raw) == {"error": "bad_request"}, "install start rejects malformed body with 400")
        status, _, _, raw = start_install(owner, "ws_hosted", "bogus")
        record(status == 400 and json_obj(raw) == {"error": "bad_request"}, "install start rejects invalid role path with 400")

        mock.clear()
        hosted_state = ""
        hosted_url = ""
        status, headers, set_cookies, raw = start_install(owner, "ws_hosted", "build")
        body = json_obj(raw)
        text = raw.decode("utf-8", errors="replace")
        install_url = str(body.get("install_url", ""))
        expires_at = body.get("expires_at")
        state_match = re.search(r"[?&]state=([0-9a-f]{64})$", install_url)
        if state_match:
            hosted_state = state_match.group(1)
            raw_states.append(hosted_state)
            hosted_url = install_url
        state_cookie = cookie_attrs(set_cookies, STATE_COOKIE)
        record(
            status == 200 and headers.get("cache-control") == "no-store"
            and headers.get("x-content-type-options") == "nosniff"
            and set(body.keys()) == {"install_url", "expires_at"}
            and install_url.startswith(f"{mock.base_url}/apps/weft-factory-build/installations/new?state=")
            and isinstance(expires_at, int) and int(time.time()) + 500 <= expires_at <= int(time.time()) + 700,
            "hosted install start returns 200 install URL and expiry",
        )
        record(
            state_cookie is not None and state_cookie[0] == hosted_state
            and all(part in state_cookie[1] for part in ["HttpOnly", "SameSite=Lax", "Path=/", "Max-Age=600"])
            and "Secure" not in state_cookie[1]
            and SESSION_SECRET not in text,
            "install start sets dev state cookie flags and canonical non-Secure loopback cookie",
        )
        record(
            bool(hosted_state) and psql.scalar(
                f"SELECT workspace_id || ':' || github_user_id || ':' || role || ':' || source || ':' || (consumed_at IS NULL) || ':' || "
                f"(extract(epoch from expires_at)::bigint - extract(epoch from created_at)::bigint) "
                f"FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(hosted_state))};"
            ) == "ws_hosted:4001:build:hosted:true:600"
            and psql.scalar(f"SELECT count(*) FROM github_app_install_state WHERE state_digest = {sql_literal(hosted_state)};") == "0",
            "hosted install start stores only HMAC state digest with workspace/user/role/source and 600s expiry",
        )

        # ------------------------------------------------------------- self-host install start
        status, _, _, raw = start_install(owner, "ws_self", "qa")
        record(status == 409 and json_obj(raw) == {"error": "app_not_registered"}, "self-host install for unregistered role returns 409 app_not_registered")
        self_state = ""
        status, headers, set_cookies, raw = start_install(owner, "ws_self", "build")
        body = json_obj(raw)
        self_state_match = re.search(r"[?&]state=([0-9a-f]{64})$", str(body.get("install_url", "")))
        if self_state_match:
            self_state = self_state_match.group(1)
            raw_states.append(self_state)
        state_cookie = cookie_attrs(set_cookies, STATE_COOKIE)
        record(
            status == 200 and set(body.keys()) == {"install_url", "expires_at"}
            and str(body.get("install_url", "")).startswith(f"{mock.base_url}/apps/self-host-build-v2/installations/new?state=")
            and state_cookie is not None and state_cookie[0] == self_state
            and psql.scalar(f"SELECT source FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(self_state))};") == "self_host"
            if self_state else False,
            "self-host install start uses registered slug and self_host state source",
        )

        # ------------------------------------------------------------- mock GitHub callback success
        mock.set_next(5001, "install")
        # Browser needs the hosted state cookie; it was set on owner's cookie jar by earlier start_install.
        owner.cookies[STATE_COOKIE] = hosted_state
        mock_status, mock_headers, _ = fetch_no_redirect(hosted_url)
        mock_location = mock_headers.get("location", "")
        record(
            mock_status == 302 and mock.records == [("weft-factory-build", hosted_state)]
            and mock_location.startswith(f"{service_origin}/api/github/apps/install/callback?"),
            "mock GitHub install page receives role slug/state and redirects to callback",
        )
        cb_path = urllib.parse.urlparse(mock_location)
        cb_path_full = cb_path.path + ("?" + cb_path.query if cb_path.query else "")
        status, headers, set_cookies, raw = owner.raw("GET", cb_path_full)
        clear_cookie = cookie_attrs(set_cookies, STATE_COOKIE)
        role_text = psql.scalar(
            "SELECT source || ':' || app_id || ':' || app_slug || ':' || COALESCE(installation_id::text, '') || ':' || "
            "installation_status || ':' || COALESCE(signing_key_ref, '') || ':' || COALESCE(webhook_secret_ref, '') || ':' || "
            "COALESCE(pending_installation_id::text, '') || ':' || (installed_at IS NOT NULL) "
            "FROM github_role_app WHERE workspace_id = 'ws_hosted' AND role = 'build';"
        )
        consumed = psql.scalar(
            f"SELECT consumed_at IS NOT NULL FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(hosted_state))};"
        )
        record(
            status == 303 and headers.get("location") == console_url
            and headers.get("cache-control") == "no-store"
            and clear_cookie is not None and clear_cookie[0] == "" and "Max-Age=0" in clear_cookie[1]
            and role_text == "hosted:101:weft-factory-build::pending_verification:kms://weft/build:secret-ref://weft/webhook:5001:false"
            and consumed == "t",
            "callback consumes state once, records unverified pending hosted claim and clears cookie with 303",
        )
        status, _, _, raw = callback(owner, f"installation_id=5001&setup_action=install&state={hosted_state}", extra_cookies={STATE_COOKIE: hosted_state})
        record(status == 401 and json_obj(raw) == {"error": "unauthorized"}, "callback replay of consumed state returns 401")
        # list now reflects installed metadata only, no refs
        status, _, data, body = list_response(owner, "ws_hosted")
        text = data.decode("utf-8", errors="replace")
        app_build = next((a for a in body.get("apps", []) if a.get("role") == "build"), {})
        record(
            status == 200 and app_build.get("configured") is True and app_build.get("source") == "hosted"
            and app_build.get("app_id") == 101 and app_build.get("installation_id") is None
            and app_build.get("installation_status") == "pending_verification"
            and app_build.get("signing_key_configured") is True
            and app_build.get("webhook_secret_configured") is True
            and "kms://" not in text and "secret-ref://" not in text,
            "list reflects pending hosted metadata as booleans without refs or active installation id",
        )

        # ------------------------------------------------------------- pending claims do not lock out other workspaces
        other_reg = {"app_id": 301, "app_slug": "other-build", "signing_key_ref": "kms://other/build"}
        status, _, _, raw = put_json(owner2, "ws_other", "build", other_reg)
        status_start, _, set_cookies, raw_start = start_install(owner2, "ws_other", "build")
        body = json_obj(raw_start)
        m = re.search(r"[?&]state=([0-9a-f]{64})$", str(body.get("install_url", "")))
        other_pending_state = m.group(1) if m else ""
        if other_pending_state:
            raw_states.append(other_pending_state)
        status_cb, _, _, raw_cb = owner2.raw(
            "GET",
            f"/api/github/apps/install/callback?installation_id=424242&setup_action=install&state={other_pending_state}",
            extra_cookies={STATE_COOKIE: other_pending_state},
        )
        other_row = psql.scalar(
            "SELECT COALESCE(installation_id::text, '') || ':' || installation_status || ':' || COALESCE(pending_installation_id::text, '') "
            "FROM github_role_app WHERE workspace_id='ws_other' AND role='build';"
        )
        record(
            status == 200 and status_start == 200 and status_cb == 303
            and other_row == ":pending_verification:424242",
            "cross-workspace unverified callback records pending claim without active installation id",
        )
        # Hosted workspace can record the same pending installation_id without being locked out.
        status_start, _, set_cookies, raw_start = start_install(owner, "ws_hosted", "qa")
        body = json_obj(raw_start)
        m = re.search(r"[?&]state=([0-9a-f]{64})$", str(body.get("install_url", "")))
        hosted_qa_state = m.group(1) if m else ""
        if hosted_qa_state:
            raw_states.append(hosted_qa_state)
        status_cb, _, _, raw_cb = owner.raw(
            "GET",
            f"/api/github/apps/install/callback?installation_id=424242&setup_action=install&state={hosted_qa_state}",
            extra_cookies={STATE_COOKIE: hosted_qa_state},
        )
        qa_row = psql.scalar(
            "SELECT COALESCE(installation_id::text, '') || ':' || installation_status || ':' || COALESCE(pending_installation_id::text, '') "
            "FROM github_role_app WHERE workspace_id='ws_hosted' AND role='qa';"
        )
        record(
            status_start == 200 and status_cb == 303 and qa_row == ":pending_verification:424242",
            "pending installation_id does not hold global unique claim or lock out another workspace",
        )
        # Simulate future verified activation for ws_hosted build, then verify active conflict/no overwrite.
        psql.run(
            "UPDATE github_role_app SET installation_id = 5001, pending_installation_id = NULL, pending_claimed_at = NULL, "
            "installation_status = 'installed', installed_at = now(), updated_at = now() "
            "WHERE workspace_id = 'ws_hosted' AND role = 'build';"
        )
        status_start, _, set_cookies, raw_start = start_install(owner, "ws_hosted", "build")
        body = json_obj(raw_start)
        m = re.search(r"[?&]state=([0-9a-f]{64})$", str(body.get("install_url", "")))
        appinstalled_state = m.group(1) if m else ""
        if appinstalled_state:
            raw_states.append(appinstalled_state)
        status_cb, _, _, raw_cb = owner.raw(
            "GET",
            f"/api/github/apps/install/callback?installation_id=9999&setup_action=install&state={appinstalled_state}",
            extra_cookies={STATE_COOKIE: appinstalled_state},
        )
        active_row = psql.scalar(
            "SELECT COALESCE(installation_id::text, '') || ':' || installation_status "
            "FROM github_role_app WHERE workspace_id='ws_hosted' AND role='build';"
        )
        unconsumed = psql.scalar(f"SELECT consumed_at IS NULL FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(appinstalled_state))};")
        record(
            status_cb == 409 and json_obj(raw_cb) == {"error": "app_installed"}
            and active_row == "5001:installed" and unconsumed == "t",
            "callback never overwrites an active installed binding in same workspace (409 app_installed)",
        )

        # ------------------------------------------------------------- callback failures
        # Missing / mismatched cookie and strict query failures.
        live_state_token = secrets.token_hex(32)
        raw_states.append(live_state_token)
        insert_state_row(state_digest(live_state_token), "ws_hosted", 4001, "qa", "hosted")
        status, _, _, raw = owner.raw("GET", f"/api/github/apps/install/callback?installation_id=5002&setup_action=install&state={live_state_token}", extra_cookies={STATE_COOKIE: "b" * 64})
        status_missing, _, _, raw_missing = owner.raw("GET", f"/api/github/apps/install/callback?installation_id=5002&setup_action=install&state={live_state_token}")
        record(
            status == 400 and json_obj(raw) == {"error": "bad_request"}
            and status_missing == 400 and json_obj(raw_missing) == {"error": "bad_request"},
            "callback rejects missing/mismatched state cookie with 400",
        )
        bad_queries = [
            "installation_id=5002&setup_action=install",
            f"state={live_state_token}&setup_action=install",
            f"state={live_state_token}&installation_id=5002",
            f"state={live_state_token}&installation_id=0&setup_action=install",
            f"state={live_state_token}&installation_id=abc&setup_action=install",
            f"state={live_state_token}&installation_id=5002&setup_action=delete",
            f"state={live_state_token}&installation_id=5002&setup_action=install&extra=1",
            f"state={live_state_token}&state={live_state_token}&installation_id=5002&setup_action=install",
        ]
        bad_query_ok = True
        for bad_q in bad_queries:
            status, _, _, raw = callback(owner, bad_q, extra_cookies={STATE_COOKIE: live_state_token})
            bad_query_ok = bad_query_ok and status == 400 and json_obj(raw) == {"error": "bad_request"}
        record(bad_query_ok, "callback rejects missing/duplicate/unknown/malformed query parameters with 400")
        # Unknown/tampered state digest (valid hex not in DB).
        unknown_state = secrets.token_hex(32)
        raw_states.append(unknown_state)
        status, _, _, raw = callback(owner, f"installation_id=5002&setup_action=install&state={unknown_state}", extra_cookies={STATE_COOKIE: unknown_state})
        record(status == 401 and json_obj(raw) == {"error": "unauthorized"}, "callback rejects unknown/tampered state with 401")
        # Expired state.
        expired_state = secrets.token_hex(32)
        raw_states.append(expired_state)
        insert_state_row(
            state_digest(expired_state), "ws_hosted", 4001, "qa", "hosted",
            created_sql="now() - interval '2 minutes'", expires_sql="now() - interval '1 second'",
        )
        status, _, _, raw = callback(owner, f"installation_id=5002&setup_action=install&state={expired_state}", extra_cookies={STATE_COOKIE: expired_state})
        record(status == 401 and json_obj(raw) == {"error": "unauthorized"}, "callback rejects expired state with 401")
        # Cross-user state (state bound to owner, callback with admin session).
        status, _, _, raw = admin.raw("GET", f"/api/github/apps/install/callback?installation_id=5002&setup_action=install&state={live_state_token}", extra_cookies={STATE_COOKIE: live_state_token})
        unconsumed = psql.scalar(f"SELECT consumed_at IS NULL FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(live_state_token))};")
        record(status == 403 and json_obj(raw) == {"error": "forbidden"} and unconsumed == "t", "callback rejects state bound to another user with 403 and no mutation")
        # Non-owner state user (insert state bound to admin; admin session matches, membership is admin not owner).
        nonowner_state = secrets.token_hex(32)
        raw_states.append(nonowner_state)
        insert_state_row(state_digest(nonowner_state), "ws_self", 4002, "qa", "self_host")
        status, _, _, raw = admin.raw("GET", f"/api/github/apps/install/callback?installation_id=5003&setup_action=install&state={nonowner_state}", extra_cookies={STATE_COOKIE: nonowner_state})
        unconsumed = psql.scalar(f"SELECT consumed_at IS NULL FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(nonowner_state))};")
        record(status == 403 and json_obj(raw) == {"error": "forbidden"} and unconsumed == "t", "callback rejects non-owner workspace state user with 403 and no mutation")
        # Missing hosted config callback 503 (use state on hosted workspace, call missing_hosted service).
        missing_port = free_port()
        missing_env = base_env(url, schema, missing_port, mock.base_url)
        missing_proc, missing_log, _ = start_service(binary, missing_env, tmp, "missing_hosted", missing_port, redact)
        procs.append(missing_proc)
        log_paths.append(missing_log)
        missing_browser = Browser(missing_port, owner_token)
        status, _, _, raw = missing_browser.raw("POST", "/api/workspaces/ws_hosted/github/apps/build/install", body=b"{}", headers={"Origin": f"http://{HOST}:{missing_port}", "Content-Type": "application/json"})
        record(status == 503 and json_obj(raw) == {"error": "github_apps_config"}, "hosted install with missing hosted config fails closed 503 github_apps_config")
        status, _, _, _ = missing_browser.raw("GET", "/api/workspaces/ws_self/github/apps")
        status_manifest, _, _, raw_manifest = missing_browser.raw("POST", "/api/workspaces/ws_self/github/apps/manifest", body=b'{"role":"build"}', headers={"Origin": f"http://{HOST}:{missing_port}", "Content-Type": "application/json"})
        record(status == 200 and status_manifest == 200, "missing hosted config leaves list and self-host manifest routes working")
        # ------------------------------------------------------------- concurrent register conflict
        results: list[tuple[str, int, dict[str, Any]]] = []
        barrier = threading.Barrier(2)

        def concurrent_register(browser: Browser, role: str, origin: str) -> None:
            barrier.wait()
            status_r, _, _, raw_r = put_json(
                browser, "ws_self", role,
                {"app_id": 401, "app_slug": f"race-{role}", "signing_key_ref": "kms://race/app"},
                origin=origin,
            )
            results.append((role, status_r, json_obj(raw_r)))

        t1 = threading.Thread(target=concurrent_register, args=(owner, "review", service_origin))
        t2 = threading.Thread(target=concurrent_register, args=(missing_browser, "merge", f"http://{HOST}:{missing_port}"))
        t1.start(); t2.start(); t1.join(timeout=20); t2.join(timeout=20)
        statuses = sorted(r[1] for r in results)
        race_rows = psql.scalar("SELECT count(*) FROM github_role_app WHERE workspace_id='ws_self' AND app_id=401;")
        record(
            len(results) == 2 and statuses == [200, 409]
            and any(r[1] == 409 and r[2] == {"error": "app_not_distinct"} for r in results)
            and race_rows == "1",
            "concurrent role registrations serialize and map duplicate app_id to 409 app_not_distinct",
        )
        status, _, _, raw = missing_browser.raw("GET", f"/api/github/apps/install/callback?installation_id=5002&setup_action=install&state={live_state_token}", extra_cookies={STATE_COOKIE: live_state_token})
        unconsumed = psql.scalar(f"SELECT consumed_at IS NULL FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(live_state_token))};")
        record(status == 503 and json_obj(raw) == {"error": "github_apps_config"} and unconsumed == "t", "hosted callback with missing config fails closed 503 without consuming state")
        # Invalid hosted config (duplicate app IDs) service.
        bad_hosted_port = free_port()
        bad_hosted_env = base_env(url, schema, bad_hosted_port, mock.base_url)
        bad_hosted_env.update(hosted_env_values(duplicate_ids=True))
        bad_hosted_proc, bad_hosted_log, bad_hosted_browser = start_service(binary, bad_hosted_env, tmp, "bad_hosted", bad_hosted_port, redact)
        procs.append(bad_hosted_proc)
        log_paths.append(bad_hosted_log)
        bad_hosted_browser.cookies[SESSION_COOKIE] = owner_token
        status, _, _, raw = bad_hosted_browser.raw("POST", "/api/workspaces/ws_hosted/github/apps/build/install", body=b"{}", headers={"Origin": f"http://{HOST}:{bad_hosted_port}", "Content-Type": "application/json"})
        record(status == 503 and json_obj(raw) == {"error": "github_apps_config"}, "hosted install with invalid/duplicate hosted config fails closed 503 github_apps_config")
        # Non-dev non-default web base override rejected.
        prod_port = free_port()
        prod_env = os.environ.copy()
        for key in AUTH_ENV_KEYS + GITHUB_ENV_KEYS:
            prod_env.pop(key, None)
        prod_env.update({
            "WEFT_DATABASE_URL": url,
            "WEFT_DATABASE_SCHEMA": schema,
            "FACTORY_HOOK_TOKEN": HOOK_TOKEN,
            "WEFT_HOOK_WORKSPACE_ID": "ws_hook",
            "WEFT_HOOK_PROJECT_ID": "proj_hook",
            "WEFT_HOOK_REPO_ID": "repo_hook",
            "WEFT_HOOK_REPO": "Weftsh/mill",
            "WEFT_HTTP_PORT": str(prod_port),
            "GITHUB_OAUTH_CLIENT_ID": CLIENT_ID,
            "GITHUB_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
            "WEFT_OAUTH_REDIRECT_URI": "https://console.example/auth/github/callback",
            "WEFT_SESSION_SECRET": SESSION_SECRET,
            "WEFT_CONSOLE_URL": "https://console.example/console",
            "WEFT_GITHUB_MANIFEST_REDIRECT_URL": "https://console.example/github/apps/callback",
            "WEFT_GITHUB_WEB_BASE_URL": "https://github.example.test",
        })
        prod_env.update(hosted_env_values())
        prod_proc, prod_log, _ = start_service(binary, prod_env, tmp, "prod_bad_base", prod_port, redact)
        procs.append(prod_proc)
        log_paths.append(prod_log)
        prod_browser = Browser(prod_port, owner_token, cookie_name="__Host-weft_session")
        # Wrong origin is rejected before config, expected production origin reaches fail-closed config.
        status_origin, _, _, _ = prod_browser.raw("POST", "/api/workspaces/ws_hosted/github/apps/build/install", body=b"{}", headers={"Origin": "http://127.0.0.1", "Content-Type": "application/json"})
        status, _, _, raw = prod_browser.raw("POST", "/api/workspaces/ws_hosted/github/apps/build/install", body=b"{}", headers={"Origin": "https://console.example", "Content-Type": "application/json"})
        record(
            status_origin == 403 and status == 503 and json_obj(raw) == {"error": "github_apps_config"},
            "non-dev non-default web base override rejected fail-closed 503 github_apps_config",
        )

        # ------------------------------------------------------------- installation conflict no partial write
        status, _, _, _ = put_json(owner2, "ws_other", "qa", {"app_id": 302, "app_slug": "other-qa", "signing_key_ref": "kms://other/qa"})
        record(status == 200, "owner of separate self-host workspace registers own role app")
        status, headers, set_cookies, raw = start_install(owner2, "ws_other", "qa")
        body = json_obj(raw)
        other_state_match = re.search(r"[?&]state=([0-9a-f]{64})$", str(body.get("install_url", "")))
        other_state = other_state_match.group(1) if other_state_match else ""
        if other_state:
            raw_states.append(other_state)
        status, _, _, raw = owner2.raw("GET", f"/api/github/apps/install/callback?installation_id=5001&setup_action=install&state={other_state}", extra_cookies={STATE_COOKIE: other_state})
        row = psql.scalar("SELECT COALESCE(installation_id::text, '') || ':' || installation_status || ':' || COALESCE(pending_installation_id::text, '') FROM github_role_app WHERE workspace_id='ws_other' AND role='qa';")
        active_owner_row = psql.scalar("SELECT COALESCE(installation_id::text, '') || ':' || installation_status FROM github_role_app WHERE workspace_id='ws_hosted' AND role='build';")
        unconsumed = psql.scalar(f"SELECT consumed_at IS NULL FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(other_state))};")
        record(
            status == 409 and json_obj(raw) == {"error": "installation_in_use"}
            and row == ":not_installed:" and active_owner_row == "5001:installed" and unconsumed == "t",
            "active installation_id conflict in second workspace returns 409 installation_in_use with no overwrite/partial write",
        )

        # ------------------------------------------------------------- self-host callback success update
        mock.set_next(5002, "update")
        owner.cookies[STATE_COOKIE] = self_state
        mock_status, mock_headers, _ = fetch_no_redirect(f"{mock.base_url}/apps/self-host-build-v2/installations/new?state={self_state}")
        cb_location = mock_headers.get("location", "")
        cb_parsed = urllib.parse.urlparse(cb_location)
        cb_full = cb_parsed.path + ("?" + cb_parsed.query if cb_parsed.query else "")
        status, headers, set_cookies, raw = owner.raw("GET", cb_full)
        row = psql.scalar(
            "SELECT source || ':' || app_id || ':' || COALESCE(installation_id::text, '') || ':' || installation_status || ':' || COALESCE(pending_installation_id::text, '') "
            "FROM github_role_app WHERE workspace_id='ws_self' AND role='build';"
        )
        record(
            status == 303 and headers.get("location") == console_url
            and row == "self_host:201::pending_verification:5002",
            "self-host callback with setup_action update records pending claim and returns 303",
        )
        status, _, _, raw = put_json(owner, "ws_self", "build", {
            "app_id": 201, "app_slug": "self-host-build-v3",
            "signing_key_ref": "kms://self/build",
            "webhook_secret_ref": "secret-ref://self/webhook",
        })
        row = psql.scalar("SELECT app_slug || ':' || COALESCE(installation_id::text, '') || ':' || installation_status || ':' || COALESCE(pending_installation_id::text, '') FROM github_role_app WHERE workspace_id='ws_self' AND role='build';")
        record(status == 200 and row == "self-host-build-v3::pending_verification:5002", "idempotent metadata update with same app_id preserves pending claim")
        psql.run(
            "UPDATE github_role_app SET installation_id = 5002, pending_installation_id = NULL, pending_claimed_at = NULL, "
            "installation_status = 'installed', installed_at = now(), updated_at = now() "
            "WHERE workspace_id = 'ws_self' AND role = 'build';"
        )
        status, _, _, raw = put_json(owner, "ws_self", "build", {
            "app_id": 202, "app_slug": "self-host-build-v3",
            "signing_key_ref": "kms://self/build",
            "webhook_secret_ref": "secret-ref://self/webhook",
        })
        record(status == 409 and json_obj(raw) == {"error": "app_installed"}, "changing app_id while installed returns 409 app_installed")
        status, _, _, raw = put_json(owner, "ws_self", "build", {
            "app_id": 201, "app_slug": "self-host-build-v4",
            "signing_key_ref": "kms://self/build",
            "webhook_secret_ref": "secret-ref://self/webhook",
        })
        row = psql.scalar("SELECT app_slug || ':' || COALESCE(installation_id::text, '') || ':' || installation_status FROM github_role_app WHERE workspace_id='ws_self' AND role='build';")
        record(status == 200 and row == "self-host-build-v4:5002:installed", "idempotent metadata update with same app_id preserves active installation")

        # ------------------------------------------------------------- self-host missing registration callback
        missing_reg_state = secrets.token_hex(32)
        raw_states.append(missing_reg_state)
        insert_state_row(state_digest(missing_reg_state), "ws_self", 4001, "ops", "self_host")
        status, _, _, raw = owner.raw("GET", f"/api/github/apps/install/callback?installation_id=5003&setup_action=install&state={missing_reg_state}", extra_cookies={STATE_COOKIE: missing_reg_state})
        unconsumed = psql.scalar(f"SELECT consumed_at IS NULL FROM github_app_install_state WHERE state_digest = {sql_literal(state_digest(missing_reg_state))};")
        record(status == 409 and json_obj(raw) == {"error": "app_not_registered"} and unconsumed == "t", "callback for unregistered self-host role returns 409 app_not_registered without consuming state")

        # ------------------------------------------------------------- logs / DB scan / cleanup
        log_texts = [read_log(path) for path in log_paths]
        all_logs = "\n".join(log_texts)
        log_lines_ok = True
        for text in log_texts:
            for line in text.splitlines():
                if not line.strip():
                    continue
                if not (line.startswith("weft-http listening on ") or re.fullmatch(r"weft-http route=\d+ status=\d{3}", line)):
                    log_lines_ok = False
        secret_in_logs = any(
            marker in all_logs
            for marker in [SENTINEL_MARKER, SESSION_SECRET, CLIENT_SECRET, *raw_states, *sessions.values()]
        )
        record(log_lines_ok and not secret_in_logs and "kms://" not in all_logs and "secret-ref://" not in all_logs, "service logs contain only route/status metadata with no state/PEM/refs/cookies")
        sentinel_hits = int(psql.scalar(
            "SELECT (SELECT count(*) FROM github_role_app WHERE row_to_json(github_role_app)::text LIKE '%' || " + sql_literal(SENTINEL_MARKER) + " || '%') + "
            "(SELECT count(*) FROM github_app_install_state WHERE row_to_json(github_app_install_state)::text LIKE '%' || " + sql_literal(SENTINEL_MARKER) + " || '%');"
        ))
        raw_state_hits = 0
        for state in raw_states:
            raw_state_hits += int(psql.scalar(
                f"SELECT count(*) FROM github_app_install_state WHERE state_digest = {sql_literal(state)};"
            ))
        record(sentinel_hits == 0 and raw_state_hits == 0, "DB scan finds no raw state or PEM/secret sentinel values in registry/state tables")

    except Exception as exc:  # noqa: BLE001 - report every failure clearly
        safe = redact(str(exc)) if psql is not None else str(exc)
        print(f"ERROR {safe}", file=sys.stderr)
        failed += 1
    finally:
        for proc in procs:
            stop_service(proc)
        if mock is not None:
            mock.stop()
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


if __name__ == "__main__":
    raise SystemExit(main())
