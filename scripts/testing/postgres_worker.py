#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Worker runtime WebSocket gateway + Postgres integration test.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres database. The script
creates a unique temporary schema, applies every sorted migration (0001-0006 plus 0008;
0007 is reserved by the GitHub App onboarding branch), seeds workspaces,
projects, repos, servers with test-only placeholder connect digests and jobs, builds and starts
`mill.worker_gateway.main` on a loopback port, and drives both a raw RFC 6455 WebSocket test
client and `mill.worker_shim.main` against it. It verifies handshake/auth, hello/epoch/capacity/
capabilities, heartbeat, claim priority/slot weights/capability filters/two-worker concurrency,
ack/start/renew/complete outcomes/errors/idempotence, stale epoch and wrong server/worker
fencing, expiry requeue-once/timed-out/slot release, reconnect resume/lost, malformed/oversized
close policy, connection cap, missing auth secret fail-closed, runtime-supported gating and a
lease-bound v2 job payload + atomic budget admission (exact metadata payload/reservation/lease
link, fail-closed blocks with zero mutation, completion/expiry exactly-once close/settle,
concurrent budget serialization, rollback and secret-ref sentinel non-leak), the
`POST /worker/lease-grant` metadata gate and replay ledger (ADR-0027), and injected one-shot Postgres faults (store_unavailable during
lease_ack/lease_start/lease_complete/lease_renew with real shim reconnect/reconcile), then drops
only the temporary schema.

No real credential is used: placeholder values and a test-only HMAC digest computed with the
Python standard library live only in test code/child env and are redacted from output.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_worker.py
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import select
import shutil
import socket
import struct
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
    REQUIRED_TABLES,
    CheckFailure,
    Psql,
    redact_secrets,
    url_redaction_hints,
)

HOST = "127.0.0.1"
AUTH_SECRET = "local-worker-test-auth-secret-placeholder-0123456789"
CRED_A1 = "local-worker-cred-a1-placeholder"
CRED_A2 = "local-worker-cred-a2-placeholder"
CRED_A3 = "local-worker-cred-a3-placeholder"
CRED_B = "local-worker-cred-b-placeholder"
CRED_REV = "local-worker-cred-revoked-placeholder"
CRED_EDGE = "local-worker-cred-edge-placeholder"
CRED_C1 = "local-worker-cred-c1-placeholder"
CRED_C2 = "local-worker-cred-c2-placeholder"
CRED_SHIM = "local-worker-cred-shim-placeholder"
CRED_RESUME = "local-worker-cred-resume-placeholder"
CRED_DL = "local-worker-cred-dl-placeholder"
CRED_MAL = "local-worker-cred-mal-placeholder"
CRED_OTHER = "local-worker-cred-other-placeholder"
CRED_BGT1 = "local-worker-cred-bgt1-placeholder"
CRED_BGT2 = "local-worker-cred-bgt2-placeholder"
CRED_G1 = "local-worker-cred-grant1-placeholder"
CRED_G2 = "local-worker-cred-grant2-placeholder"
CRED_GX = "local-worker-cred-grant-other-tenant-placeholder"
CRED_IN = "local-worker-cred-intake-placeholder"
HOOK_TOKEN = "local-worker-hook-token-placeholder"
RAW_REF_SENTINEL = "worker:" + "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
RAW_REF_SENTINEL_SECRETREF = "secret-ref://" + "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
ALL_SECRETS = [
    AUTH_SECRET, CRED_A1, CRED_A2, CRED_A3, CRED_B, CRED_REV, CRED_EDGE,
    CRED_C1, CRED_C2, CRED_SHIM, CRED_RESUME, CRED_DL, CRED_MAL, CRED_OTHER,
    CRED_BGT1, CRED_BGT2, CRED_G1, CRED_G2, CRED_GX, CRED_IN, HOOK_TOKEN, RAW_REF_SENTINEL, RAW_REF_SENTINEL_SECRETREF,
]
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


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
    which = shutil.which("blood")
    if which:
        return which
    raise CheckFailure("blood was not found; put it on PATH or set BLOOD")


def digest_for(server_id: str, credential: str) -> str:
    message = f"weft-worker-connect-v1:{server_id}:{credential}".encode()
    return hmac.new(AUTH_SECRET.encode(), message, hashlib.sha256).hexdigest()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def secret_digest() -> str:
    return "[" + "digest" + "]"


class RawWS:
    def __init__(self, sock: socket.socket, initial: bytes):
        self.sock = sock
        self.buf = bytearray(initial)
        self.closed_code: int | None = None

    def _read_exact(self, n: int, deadline: float) -> bytes:
        while len(self.buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("ws read timed out")
            self.sock.settimeout(max(0.05, remaining))
            try:
                chunk = self.sock.recv(max(4096, n - len(self.buf)))
            except socket.timeout as exc:
                raise TimeoutError("ws read timed out") from exc
            if not chunk:
                raise EOFError("ws closed")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def send_frame(self, opcode: int, payload: bytes, fin: bool = True, mask: bool = True) -> None:
        b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
        n = len(payload)
        masked_bit = 0x80 if mask else 0x00
        head = bytearray([b0])
        if n < 126:
            head.append(masked_bit | n)
        elif n <= 0xFFFF:
            head.append(masked_bit | 126)
            head.extend(struct.pack("!H", n))
        else:
            head.append(masked_bit | 127)
            head.extend(struct.pack("!Q", n))
        if mask:
            key = os.urandom(4)
            head.extend(key)
            body = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        else:
            body = payload
        self.sock.sendall(bytes(head) + body)

    def send_json(self, obj: dict[str, Any]) -> None:
        self.send_frame(0x1, json.dumps(obj, separators=(",", ":")).encode())

    def send_text(self, text: str) -> None:
        self.send_frame(0x1, text.encode())

    def recv_frame(self, timeout: float = 3.0) -> tuple[int, bytes] | None:
        deadline = time.monotonic() + timeout
        try:
            head = self._read_exact(2, deadline)
        except (TimeoutError, EOFError, OSError):
            return None
        b0, b1 = head[0], head[1]
        opcode = b0 & 0x0F
        fin = bool(b0 & 0x80)
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2, deadline))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
        if masked:
            mask = self._read_exact(4, deadline)
        else:
            mask = b""
        payload = self._read_exact(length, deadline) if length else b""
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if opcode == 0x8:
            self.closed_code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
        return opcode, payload

    def recv_json(self, timeout: float = 3.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            fr = self.recv_frame(max(0.05, deadline - time.monotonic()))
            if fr is None:
                return None
            opcode, payload = fr
            if opcode == 0x1:
                try:
                    value = json.loads(payload.decode())
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(value, dict):
                    return value
            elif opcode == 0x8:
                return None
            elif opcode == 0x9:
                self.send_frame(0xA, payload)
        return None

    def recv_until_close(self, timeout: float = 3.0) -> int | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            fr = self.recv_frame(max(0.05, deadline - time.monotonic()))
            if fr is None:
                return self.closed_code
            if fr[0] == 0x8:
                return self.closed_code
        return self.closed_code

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def attempt_handshake(
    port: int,
    server_id: str | None = None,
    credential: str | None = None,
    *,
    path: str = "/worker/ws",
    include_auth: bool = True,
    include_sid: bool = True,
    auth_header: str | None = None,
    sid_header: str | None = None,
    ws_key: bool = True,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes, RawWS | None, str]:
    sock = socket.create_connection((HOST, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {HOST}:{port}",
        "Connection: Upgrade",
        "Upgrade: websocket",
        "Sec-WebSocket-Version: 13",
    ]
    if ws_key:
        lines.append(f"Sec-WebSocket-Key: {key}")
    if include_auth:
        header = auth_header if auth_header is not None else f"Bearer {credential}"
        lines.append(f"Authorization: {header}")
    if include_sid:
        sid = sid_header if sid_header is not None else server_id
        if sid is not None:
            lines.append(f"X-Weft-Server-Id: {sid}")
    request = ("\r\n".join(lines) + "\r\n\r\n").encode()
    sock.sendall(request)
    data = bytearray()
    sock.settimeout(timeout)
    while b"\r\n\r\n" not in data:
        try:
            chunk = sock.recv(4096)
        except socket.timeout as exc:
            sock.close()
            raise CheckFailure("handshake timed out") from exc
        if not chunk:
            break
        data.extend(chunk)
    if b"\r\n\r\n" not in data:
        sock.close()
        return 0, {}, b"", None, key
    head, rest = bytes(data).split(b"\r\n\r\n", 1)
    head_lines = head.decode("latin1").split("\r\n")
    status_parts = head_lines[0].split(" ")
    status = int(status_parts[1]) if len(status_parts) > 1 and status_parts[1].isdigit() else 0
    headers: dict[str, str] = {}
    for line in head_lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    if status == 101:
        return status, headers, rest, RawWS(sock, rest), key
    length = int(headers.get("content-length", "0") or "0")
    body = bytearray(rest)
    sock.settimeout(min(timeout, 2.0))
    try:
        while len(body) < length:
            chunk = sock.recv(4096)
            if not chunk:
                break
            body.extend(chunk)
        while length == 0 and len(body) == 0:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            body.extend(chunk)
            break
    except OSError:
        pass
    sock.close()
    return status, headers, bytes(body), None, key


def default_caps(provider: str = "stub-provider", model: str = "stub-model") -> list[dict[str, str]]:
    return [
        {"kind": "provider", "name": provider, "status": "ready"},
        {"kind": "model", "name": model, "status": "ready"},
    ]


def hello_payload(
    worker_id: str,
    *,
    runtime_supported: bool = True,
    caps: list[dict[str, str]] | None = None,
    active_leases: list[dict[str, Any]] | None = None,
    cores: int = 8,
    mem_gb: int = 16,
    disk_gb: int = 40,
) -> dict[str, Any]:
    return {
        "v": 4,
        "type": "hello",
        "worker_id": worker_id,
        "worker_version": "0.1.0",
        "opencode_image": "ghcr.io/example/opencode@sha256:abc",
        "runtime_supported": runtime_supported,
        "cores": cores,
        "mem_gb": mem_gb,
        "disk_gb": disk_gb,
        "capabilities": default_caps() if caps is None else caps,
        "active_leases": [] if active_leases is None else active_leases,
    }


class Gateways:
    def __init__(self, binary: Path, url: str, schema: str, redact):
        self.binary = binary
        self.url = url
        self.schema = schema
        self.redact = redact
        self.procs: list[tuple[str, subprocess.Popen[str]]] = []

    def start(
        self,
        *,
        auth_secret: str | None = AUTH_SECRET,
        max_conns: int = 8,
        database_url: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> tuple[str, int, subprocess.Popen[str]]:
        name = f"gw{len(self.procs)}"
        port = free_port()
        env = os.environ.copy()
        for key in list(env):
            if key.startswith("WEFT_"):
                env.pop(key, None)
        env["WEFT_DATABASE_URL"] = self.url if database_url is None else database_url
        env["WEFT_DATABASE_SCHEMA"] = self.schema
        env["WEFT_WORKER_WS_PORT"] = str(port)
        env["WEFT_WORKER_MAX_CONNS"] = str(max_conns)
        if auth_secret is not None:
            env["WEFT_WORKER_AUTH_SECRET"] = auth_secret
        env["WEFT_WORKER_HELLO_TIMEOUT_MS"] = "300000"
        env["WEFT_WORKER_IDLE_TIMEOUT_MS"] = "300000"
        # The periodic expiry sweep is off by default in tests that drive the sweep
        # explicitly; the periodic-sweep check opts in with WEFT_WORKER_SWEEP_SECS.
        env.setdefault("WEFT_WORKER_SWEEP_SECS", "0")
        if extra:
            env.update(extra)
        proc = subprocess.Popen(
            [str(self.binary)], cwd=str(ROOT), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.procs.append((name, proc))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise CheckFailure(f"gateway exited early rc={proc.returncode}: {self.redact((proc.stderr or '').read() if proc.stderr else '')}")
            try:
                conn = http.client.HTTPConnection(HOST, port, timeout=0.5)
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                resp.read()
                conn.close()
                if resp.status == 200:
                    return name, port, proc
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise CheckFailure("gateway did not become ready")

    def stop_all(self) -> str:
        logs: list[str] = []
        for name, proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            logs.append(f"[{name}]\n{out or ''}{err or ''}")
        self.procs.clear()
        return "\n".join(logs)


class TcpDropProxy:
    """Loopback TCP proxy that can drop all active connections (simulating link loss)."""

    def __init__(self, target_port: int):
        self.target_port = target_port
        self.listener: socket.socket | None = None
        self.port = 0
        self.lock = threading.Lock()
        self.conns: list[tuple[socket.socket, socket.socket]] = []
        self.running = False
        self.accept_thread: threading.Thread | None = None
        self.swallow_target: str | None = None
        self.swallows = 0

    def start(self) -> int:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, 0))
        listener.listen(16)
        listener.settimeout(0.2)
        self.listener = listener
        self.port = int(listener.getsockname()[1])
        self.running = True
        self.accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.accept_thread.start()
        return self.port

    def _accept_loop(self) -> None:
        assert self.listener is not None
        while self.running:
            try:
                client, _addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                upstream = socket.create_connection((HOST, self.target_port), timeout=2.0)
            except OSError:
                client.close()
                continue
            client.settimeout(None)
            upstream.settimeout(None)
            with self.lock:
                self.conns.append((client, upstream))
            threading.Thread(target=self._pump, args=(client, upstream, False), daemon=True).start()
            threading.Thread(target=self._pump, args=(upstream, client, True), daemon=True).start()

    def arm_swallow(self, marker: str) -> None:
        with self.lock:
            self.swallow_target = marker

    def swallow_count(self) -> int:
        with self.lock:
            return self.swallows

    def _pump(self, src: socket.socket, dst: socket.socket, intercept: bool = False) -> None:
        drop = False
        try:
            while self.running:
                data = src.recv(16384)
                if not data:
                    break
                drop = False
                if intercept:
                    marker = None
                    with self.lock:
                        if self.swallow_target is not None and self.swallow_target.encode() in data:
                            marker = self.swallow_target
                            self.swallow_target = None
                            self.swallows += 1
                            drop = True
                    if drop and marker is not None:
                        self.drop_all()
                        break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            if not drop:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

    def drop_all(self) -> None:
        with self.lock:
            conns = list(self.conns)
            self.conns.clear()
        for a, b in conns:
            for sock in (a, b):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass

    def close(self) -> None:
        self.running = False
        if self.listener is not None:
            try:
                self.listener.close()
            except OSError:
                pass
        self.drop_all()
        if self.accept_thread is not None:
            self.accept_thread.join(timeout=2.0)


def read_stderr_marker(proc: subprocess.Popen[str], marker: str, timeout: float = 10.0) -> str:
    assert proc.stderr is not None
    deadline = time.monotonic() + timeout
    buffer = ""
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        ready, _, _ = select.select([proc.stderr], [], [], remaining)
        if ready:
            chunk = os.read(proc.stderr.fileno(), 4096)
            if not chunk:
                break
            buffer += chunk.decode("utf-8", "replace")
            if marker in buffer:
                return buffer
        if proc.poll() is not None:
            break
    raise CheckFailure(f"marker {marker} not seen; output={buffer[-400:]!r}")


def run_checked(command: list[str], *, env: dict[str, str], step: str, timeout: int, redact) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(command, cwd=str(ROOT), env=env, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CheckFailure(f"{step} timed out after {timeout}s") from None
    except OSError as exc:
        raise CheckFailure(f"{step} could not start: {redact(str(exc))}") from None
    if proc.returncode != 0:
        detail = redact((proc.stderr or proc.stdout or "").strip())
        raise CheckFailure(f"{step} exited {proc.returncode}: {detail}")
    return proc


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL to its connection URL;\n"
            "never commit the URL or its password. Then rerun: python3 scripts/testing/postgres_worker.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_test_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_test_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    secret_values = list(ALL_SECRETS) + url_redaction_hints(url)
    psql: Psql | None = None
    created = False
    gateways: Gateways | None = None
    child_logs: list[str] = []
    checks_passed = 0
    checks_failed = 0

    def redact(text: str) -> str:
        base = psql.redact(text) if psql else redact_secrets(text, url_redaction_hints(url))
        return redact_secrets(base, secret_values)

    def record(ok: bool, name: str, detail: str = "") -> None:
        nonlocal checks_passed, checks_failed
        if ok:
            checks_passed += 1
            suffix = f" ({detail})" if detail else ""
            print(f"PASS {name}{suffix}")
        else:
            checks_failed += 1
            suffix = f": {redact(detail)}" if detail else ""
            print(f"FAIL {name}{suffix}")

    def scalar(sql: str) -> str:
        assert psql is not None
        return psql.scalar(sql)

    def run_sql(sql: str) -> None:
        assert psql is not None
        psql.run(sql)

    def rows(sql: str) -> list[str]:
        assert psql is not None
        return psql.rows(sql)

    def seed_job(
        job_id: str,
        *,
        workspace: str = "ws_a",
        project: str = "proj_a",
        repo: str = "repo_a",
        priority: str = "normal",
        hold: bool = False,
        weight: int = 1,
        provider: str | None = None,
        model: str | None = None,
        queued_offset: int = 0,
        stage: str = "builder",
        state: str = "queued",
        kind: str = "issue",
        number: int | None = 1,
        head_sha: str | None = None,
        release_version: str | None = "2027.1.0",
        max_tokens: int | None = 10000,
        max_time_seconds: int | None = 600,
        budget_reserve_micro_usd: int | None = 100,
        environment_name: str | None = None,
        chain: list[tuple[str, str]] | None = None,
        insert_chain: bool = True,
        from_fork: bool | None = None,
        from_fork_head_sha: str | None = None,
    ) -> None:
        provider_sql = "NULL" if provider is None else f"'{provider}'"
        model_sql = "NULL" if model is None else f"'{model}'"
        number_sql = "NULL" if number is None else f"{number}"
        head_sql = "NULL" if head_sha is None else f"'{head_sha}'"
        release_sql = "NULL" if release_version is None else f"'{release_version}'"
        max_tokens_sql = "NULL" if max_tokens is None else f"{max_tokens}"
        max_time_sql = "NULL" if max_time_seconds is None else f"{max_time_seconds}"
        budget_sql = "NULL" if budget_reserve_micro_usd is None else f"{budget_reserve_micro_usd}"
        env_sql = "NULL" if environment_name is None else f"'{environment_name}'"
        fork_sql = "NULL" if from_fork is None else ("true" if from_fork else "false")
        fork_head_sql = "NULL" if from_fork is None else f"'{from_fork_head_sha or head_sha}'"
        run_sql(
            "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, "
            "state, priority, hold, provider, model, slot_weight, queued_at, head_sha, release_version, "
            "max_tokens, max_time_seconds, budget_reserve_micro_usd, environment_name, "
            "pr_from_fork, pr_from_fork_head_sha) VALUES "
            f"('{job_id}', '{workspace}', '{project}', '{repo}', 'key:{job_id}', '{kind}', {number_sql}, '{stage}', "
            f"'{state}', '{priority}', {'true' if hold else 'false'}, {provider_sql}, {model_sql}, "
            f"{weight}, now() - make_interval(secs => {queued_offset}), {head_sql}, {release_sql}, "
            f"{max_tokens_sql}, {max_time_sql}, {budget_sql}, {env_sql}, {fork_sql}, {fork_head_sql})"
        )
        if insert_chain:
            entries = chain
            if entries is None:
                entries = [(provider or "stub-provider", model or "stub-model")]
            for position, (chain_provider, chain_model) in enumerate(entries):
                run_sql(
                    "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                    f"VALUES ('{workspace}', '{project}', '{job_id}', {position}, "
                    f"'{chain_provider.replace(chr(39), chr(39)*2)}', '{chain_model.replace(chr(39), chr(39)*2)}')"
                )

    def hello_session(
        port: int,
        server_id: str,
        cred: str,
        worker_id: str,
        *,
        runtime_supported: bool = True,
        caps: list[dict[str, str]] | None = None,
        active_leases: list[dict[str, Any]] | None = None,
        cores: int = 8,
        mem_gb: int = 16,
        disk_gb: int = 40,
    ) -> tuple[RawWS, dict[str, Any]]:
        status, headers, body, ws, _key = attempt_handshake(port, server_id, cred)
        if status != 101 or ws is None:
            raise CheckFailure(f"hello handshake failed status={status} body={body[:200]!r}")
        hello = hello_payload(worker_id, runtime_supported=runtime_supported, caps=caps,
                              active_leases=active_leases, cores=cores, mem_gb=mem_gb, disk_gb=disk_gb)
        ws.send_json(hello)
        ack = ws.recv_json(4.0)
        if ack is None or ack.get("type") != "hello_ack":
            ws.close()
            raise CheckFailure(f"hello_ack missing: {ack}")
        return ws, ack

    def run_shim_drop_case(case_label: str, shim_path: Path, gateway_port: int,
                           primary_job: str, next_job: str, worker_id: str,
                           arm_target: str, arm_when: str,
                           expected_prepares: int, expected_starts: int) -> None:
        proxy = TcpDropProxy(gateway_port)
        proc: subprocess.Popen[str] | None = None
        try:
            proxy_port = proxy.start()
            epoch_before = int(scalar("SELECT connection_epoch FROM server WHERE id = 'srv_resume';") or "0")
            seed_job(primary_job, queued_offset=10, provider="stub-provider", model="stub-model")
            seed_job(next_job, queued_offset=1, provider="stub-provider", model="stub-model")
            env = os.environ.copy()
            for key in list(env):
                if key.startswith("WEFT_"):
                    env.pop(key, None)
            env.update({
                "WEFT_WORKER_URL": f"ws://{HOST}:{proxy_port}/worker/ws",
                "WEFT_WORKER_SERVER_ID": "srv_resume",
                "WEFT_WORKER_CREDENTIAL": CRED_RESUME,
                "WEFT_WORKER_ID": worker_id,
                "WEFT_WORKER_VERSION": "0.1.0",
                "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                "WEFT_DEV_LOCAL": "1",
                "WEFT_WORKER_HEARTBEAT_SECS": "1",
                "WEFT_WORKER_RENEW_SECS": "1",
                "WEFT_WORKER_STUB_COMPLETE_AFTER_SECS": "3",
            })
            if arm_when == "before":
                proxy.arm_swallow(arm_target)
            proc = subprocess.Popen([str(shim_path)], cwd=str(ROOT), env=env, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            running_seen = False
            armed = False
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if scalar(f"SELECT state FROM job WHERE id = '{primary_job}';") == "running":
                    running_seen = True
                if arm_when == "after_running" and running_seen and not armed:
                    proxy.arm_swallow(arm_target)
                    proxy.drop_all()
                    armed = True
                if proxy.swallow_count() >= 1:
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            swallowed = proxy.swallow_count()
            completed_primary = False
            completed_next = False
            deadline = time.monotonic() + 18.0
            while time.monotonic() < deadline:
                if scalar(f"SELECT state FROM job WHERE id = '{primary_job}';") == "succeeded":
                    completed_primary = True
                if scalar(f"SELECT state FROM job WHERE id = '{next_job}';") == "succeeded":
                    completed_next = True
                if completed_primary and completed_next:
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            proc.kill()
            out, err = proc.communicate(timeout=5)
            log = (out or "") + (err or "")
            child_logs.append(f"[shim-{case_label}]\n" + log)
            epoch_after = int(scalar("SELECT connection_epoch FROM server WHERE id = 'srv_resume';") or "0")
            primary_state = scalar(f"SELECT state FROM job WHERE id = '{primary_job}';")
            next_state = scalar(f"SELECT state FROM job WHERE id = '{next_job}';")
            record(
                running_seen and swallowed >= 1 and completed_primary
                and primary_state == "succeeded"
                and epoch_after > epoch_before
                and scalar(f"SELECT state FROM lease WHERE job_id = '{primary_job}' AND attempt = 1;") == "released"
                and scalar(f"SELECT count(*) FROM lease WHERE job_id = '{primary_job}';") == "1"
                and scalar(f"SELECT state || ':' || attempt FROM job_attempt WHERE job_id = '{primary_job}';") == "succeeded:1"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "0",
                f"shim {case_label}: resume completes primary job without slot leak",
                f"running={running_seen} swallowed={swallowed} epoch={epoch_before}->{epoch_after} state={primary_state}",
            )
            record(
                completed_next and next_state == "succeeded"
                and scalar(f"SELECT count(*) FROM lease WHERE job_id = '{next_job}';") == "1"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "0",
                f"shim {case_label}: after resume claims and completes next queued job",
                f"next={completed_next} state={next_state}",
            )
            prep_count = log.count(f"event=runtime_prepare job={primary_job} result=ok")
            start_count = log.count(f"event=runtime_start job={primary_job} result=ok")
            record(
                prep_count == expected_prepares and start_count == expected_starts
                and "event=disconnect" in log and "event=connect result=ok" in log,
                f"shim {case_label}: expected prepare/start counts, no duplicate work",
                f"prepare={prep_count}/{expected_prepares} start={start_count}/{expected_starts}",
            )
        except Exception as exc:  # noqa: BLE001
            record(False, f"shim {case_label}: resume regression", str(exc))
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    out_tail, err_tail = proc.communicate(timeout=3)
                    child_logs.append(f"[shim-{case_label}-tail]\n" + (out_tail or "") + (err_tail or ""))
                except Exception:  # noqa: BLE001
                    pass
            proxy.close()

    def install_once_fault(label: str, table: str, condition: str) -> str:
        seq = f"fault_seq_{label}"
        fn = f"fault_fn_{label}"
        trg = f"fault_trg_{label}"
        run_sql(
            f"CREATE SEQUENCE {seq};\n"
            f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$\n"
            f"BEGIN\n"
            f"  IF nextval('\"{schema}\".{seq}'::regclass) = 1 THEN\n"
            f"    RAISE EXCEPTION 'injected store fault {label}';\n"
            f"  END IF;\n"
            f"  RETURN NEW;\n"
            f"END\n$$;\n"
            f"CREATE TRIGGER {trg} BEFORE UPDATE ON {table} FOR EACH ROW "
            f"WHEN ({condition}) EXECUTE FUNCTION {fn}();"
        )
        return seq

    def run_shim_store_fault_case(case_label: str, shim_path: Path, gateway_port: int,
                                  primary_job: str, next_job: str, worker_id: str,
                                  fault_label: str, fault_table: str, fault_condition: str,
                                  expected_prepares: int, expected_starts: int,
                                  complete_after_secs: int = 1) -> None:
        proc: subprocess.Popen[str] | None = None
        fault_seq = install_once_fault(fault_label, fault_table, fault_condition)
        try:
            epoch_before = int(scalar("SELECT connection_epoch FROM server WHERE id = 'srv_resume';") or "0")
            seed_job(primary_job, queued_offset=10, provider="stub-provider", model="stub-model")
            seed_job(next_job, queued_offset=1, provider="stub-provider", model="stub-model")
            env = os.environ.copy()
            for key in list(env):
                if key.startswith("WEFT_"):
                    env.pop(key, None)
            env.update({
                "WEFT_WORKER_URL": f"ws://{HOST}:{gateway_port}/worker/ws",
                "WEFT_WORKER_SERVER_ID": "srv_resume",
                "WEFT_WORKER_CREDENTIAL": CRED_RESUME,
                "WEFT_WORKER_ID": worker_id,
                "WEFT_WORKER_VERSION": "0.1.0",
                "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                "WEFT_DEV_LOCAL": "1",
                "WEFT_WORKER_HEARTBEAT_SECS": "1",
                "WEFT_WORKER_RENEW_SECS": "1",
                "WEFT_WORKER_STUB_COMPLETE_AFTER_SECS": str(complete_after_secs),
            })
            proc = subprocess.Popen([str(shim_path)], cwd=str(ROOT), env=env, text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            completed_primary = False
            completed_next = False
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if scalar(f"SELECT state FROM job WHERE id = '{primary_job}';") == "succeeded":
                    completed_primary = True
                if scalar(f"SELECT state FROM job WHERE id = '{next_job}';") == "succeeded":
                    completed_next = True
                if completed_primary and completed_next:
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            time.sleep(0.2)
            proc.kill()
            out, err = proc.communicate(timeout=5)
            log = (out or "") + (err or "")
            child_logs.append(f"[shim-{case_label}]\n" + log)
            epoch_after = int(scalar("SELECT connection_epoch FROM server WHERE id = 'srv_resume';") or "0")
            primary_state = scalar(f"SELECT state FROM job WHERE id = '{primary_job}';")
            next_state = scalar(f"SELECT state FROM job WHERE id = '{next_job}';")
            fault_state = scalar(
                f'SELECT is_called::text || \':\' || last_value::text FROM "{schema}".{fault_seq};')
            fault_called = fault_state.startswith("true:")
            fault_last = int(fault_state.split(":", 1)[1]) if ":" in fault_state else 0
            record(
                completed_primary and primary_state == "succeeded"
                and scalar(f"SELECT state FROM lease WHERE job_id = '{primary_job}' AND attempt = 1;") == "released"
                and scalar(f"SELECT count(*) FROM lease WHERE job_id = '{primary_job}';") == "1"
                and scalar(f"SELECT state || ':' || attempt FROM job_attempt WHERE job_id = '{primary_job}';") == "succeeded:1"
                and scalar(f"SELECT count(*) FROM outbox WHERE aggregate_id = '{primary_job}' AND event_type = 'job.succeeded';") == "1"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "0"
                and fault_called and fault_last >= 2,
                f"shim {case_label}: store_unavailable reconciled, primary completes without slot leak",
                f"primary={completed_primary}/{primary_state} fault={fault_state}",
            )
            record(
                completed_next and next_state == "succeeded"
                and scalar(f"SELECT state FROM lease WHERE job_id = '{next_job}' AND attempt = 1;") == "released"
                and scalar(f"SELECT count(*) FROM lease WHERE job_id = '{next_job}';") == "1"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "0"
                and epoch_after > epoch_before,
                f"shim {case_label}: after store_unavailable retry claims/completes next queued job",
                f"next={completed_next}/{next_state} epoch={epoch_before}->{epoch_after}",
            )
            prep_count = log.count(f"event=runtime_prepare job={primary_job} result=ok")
            start_count = log.count(f"event=runtime_start job={primary_job} result=ok")
            record(
                prep_count == expected_prepares and start_count == expected_starts
                and "event=server_error result=store_unavailable" in log
                and "event=disconnect" in log and "event=connect result=ok" in log,
                f"shim {case_label}: reconnect retries step and expected prepare/start counts",
                f"prepare={prep_count}/{expected_prepares} start={start_count}/{expected_starts}",
            )
        except Exception as exc:  # noqa: BLE001
            record(False, f"shim {case_label}: store_unavailable regression", str(exc))
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    out_tail, err_tail = proc.communicate(timeout=3)
                    child_logs.append(f"[shim-{case_label}-tail]\n" + (out_tail or "") + (err_tail or ""))
                except Exception:  # noqa: BLE001
                    pass

    try:
        psql = Psql(url)
        psql.schema = schema
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
        for path in migrations:
            psql.run(path.read_text(encoding="utf-8"))
        print(f"PASS setup: applied {len(migrations)} migration(s) in temporary schema")

        digest_rows = []
        for sid, cred in [
            ("srv_a1", CRED_A1), ("srv_a2", CRED_A2), ("srv_a3", CRED_A3), ("srv_b", CRED_B),
            ("srv_rev", CRED_REV), ("srv_edge", CRED_EDGE), ("srv_c1", CRED_C1),
            ("srv_c2", CRED_C2), ("srv_shim", CRED_SHIM), ("srv_resume", CRED_RESUME),
            ("srv_dl", CRED_DL), ("srv_mal", CRED_MAL), ("srv_other", CRED_OTHER),
            ("srv_bgt1", CRED_BGT1), ("srv_bgt2", CRED_BGT2),
        ]:
            digest_rows.append((sid, digest_for(sid, cred)))
        base_sql = """
INSERT INTO workspace (id, name, review_token_configured, review_token_ref, qa_token_configured, qa_token_ref)
VALUES ('ws_a', 'Workspace A', true, 'secret-ref://workspace/review', true, 'secret-ref://workspace/qa'),
       ('ws_b', 'Workspace B', true, 'secret-ref://workspace/review', true, 'secret-ref://workspace/qa'),
       ('ws_dl', 'Workspace DL', false, NULL, false, NULL);
INSERT INTO project (id, workspace_id, name, daily_soft_micro_usd, daily_hard_micro_usd,
                     monthly_soft_micro_usd, monthly_hard_micro_usd,
                     hard_cap_backstop_mode, hard_cap_backstop_ref, model_credential_refs)
VALUES
    ('proj_a', 'ws_a', 'Project A', 100000000, 200000000, 500000000, 1000000000,
     'provider_cap', 'placeholder-provider-cap-ref', '{"gateway":"worker:workspace/internal/vercel-ai-gateway"}'),
    ('proj_b', 'ws_b', 'Project B', 100000000, 200000000, 500000000, 1000000000,
     'provider_cap', 'placeholder-provider-cap-ref', '{}'),
    ('proj_dl', 'ws_dl', 'Project DL', 100000000, 200000000, 500000000, 1000000000,
     'provider_cap', 'placeholder-provider-cap-ref', '{}');
INSERT INTO repository (id, workspace_id, full_name) VALUES
    ('repo_a', 'ws_a', 'Weftsh/mill'), ('repo_b', 'ws_b', 'Weftsh/other'), ('repo_dl', 'ws_dl', 'Weftsh/dl');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_a', 'proj_a', 'repo_a'), ('ws_b', 'proj_b', 'repo_b'), ('ws_dl', 'proj_dl', 'repo_dl');
"""
        for sid, digest in digest_rows:
            if sid in ("srv_b", "srv_other", "srv_bgt1", "srv_bgt2"):
                workspace = "ws_b"
            elif sid == "srv_dl":
                workspace = "ws_dl"
            else:
                workspace = "ws_a"
            base_sql += (
                f"INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, runtime_supported) "
                f"VALUES ('{sid}', '{workspace}', '{sid}', 'offline', '{digest}', now(), false);\n"
            )
        base_sql += "UPDATE server SET connect_revoked_at = now() WHERE id = 'srv_rev';\n"
        run_sql(base_sql)
        print("PASS setup: seeded workspaces/projects/repos/servers with placeholder digests")

        blood = find_blood()
        with tempfile.TemporaryDirectory(prefix="weft-worker-") as tmp:
            tmpdir = Path(tmp)
            gateway_bin = tmpdir / "worker_gateway"
            shim_bin = tmpdir / "worker_shim"
            driver_bin = tmpdir / "worker_it"
            run_checked([blood, "pkg", "fetch", "--offline"], env=os.environ.copy(),
                        step="blood pkg fetch --offline", timeout=180, redact=redact)
            run_checked([blood, "build", "mill.worker_gateway.main", "-o", str(gateway_bin)],
                        env=os.environ.copy(), step="blood build mill.worker_gateway.main", timeout=300, redact=redact)
            run_checked([blood, "build", "mill.worker_shim.main", "-o", str(shim_bin)],
                        env=os.environ.copy(), step="blood build mill.worker_shim.main", timeout=300, redact=redact)
            run_checked([blood, "build", "mill.worker_it.main", "-o", str(driver_bin)],
                        env=os.environ.copy(), step="blood build mill.worker_it.main", timeout=300, redact=redact)
            print("PASS setup: built worker gateway, shim and sweep driver")

            gateways = Gateways(gateway_bin, url, schema, redact)
            _gw_name, port, _proc = gateways.start(max_conns=8)

            # --- HTTP health and handshake authentication ------------------------
            try:
                conn = http.client.HTTPConnection(HOST, port, timeout=5)
                conn.request("GET", "/healthz")
                health_resp = conn.getresponse()
                health_body = json.loads(health_resp.read().decode())
                conn.close()
                record(
                    health_resp.status == 200
                    and health_body == {"status": "ok", "service": "weft-worker-gateway", "metadata_only": True}
                    and "no-store" in (health_resp.getheader("Cache-Control") or ""),
                    "healthz metadata-only response",
                    "status=200",
                )
            except Exception as exc:  # noqa: BLE001
                record(False, "healthz metadata-only response", str(exc))

            status, _headers, body, ws, _key = attempt_handshake(port, "srv_a1", CRED_A1, include_auth=False)
            record(status == 401 and b"unauthorized" in body, "handshake missing authorization -> 401")
            status, _headers, body, ws, _key = attempt_handshake(port, "srv_a1", CRED_A1, auth_header="Basic abc")
            record(status == 401, "handshake malformed bearer -> 401")
            status, _headers, body_wrong, ws, _key = attempt_handshake(port, "srv_a1", "wrong-credential-placeholder")
            record(status == 403 and b"forbidden" in body_wrong, "handshake wrong credential -> generic 403")
            status, _headers, body_unknown, ws, _key = attempt_handshake(port, "srv_missing", "wrong-credential-placeholder")
            record(status == 403 and body_unknown == body_wrong, "handshake unknown server has same generic 403 body")
            status, _headers, body_rev, ws, _key = attempt_handshake(port, "srv_rev", CRED_REV)
            record(status == 403 and body_rev == body_wrong, "handshake revoked server has same generic 403 body")
            status, _headers, body, ws, _key = attempt_handshake(port, "srv_a1", CRED_A1, ws_key=False)
            record(status == 400 and b"bad_request" in body, "handshake missing Sec-WebSocket-Key -> 400")
            status, headers, body, ws, key = attempt_handshake(port, "srv_a1", CRED_A1)
            expected_accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
            record(
                status == 101 and headers.get("upgrade", "").lower() == "websocket"
                and headers.get("sec-websocket-accept") == expected_accept and ws is not None,
                "handshake valid auth/upgrade -> 101 with correct Sec-WebSocket-Accept",
            )
            if ws is not None:
                ws.close()

            # --- Hello, capacity, capability replacement, unsupported runtime ---
            ws_a1, ack1 = hello_session(
                port, "srv_a1", CRED_A1, "worker-a1", runtime_supported=False,
                caps=[{"kind": "provider", "name": "p1", "status": "ready"},
                      {"kind": "model", "name": "m1", "status": "ready"}],
                cores=4, mem_gb=8, disk_gb=40,
            )
            row = scalar(
                "SELECT status || ':' || total_slots || ':' || reported_cores || ':' || reported_mem_gb || ':' || "
                "reported_disk_gb || ':' || runtime_supported || ':' || connection_epoch || ':' || worker_version || ':' || "
                "opencode_image FROM server WHERE id = 'srv_a1';"
            )
            caps_a1 = scalar("SELECT string_agg(kind || '=' || name || ':' || status, ',' ORDER BY kind, name) FROM server_capability WHERE server_id = 'srv_a1';")
            record(
                ack1.get("connection_epoch") == 1 and ack1.get("server_status") == "ready"
                and row == "ready:3:4:8:40:false:1:0.1.0:ghcr.io/example/opencode@sha256:abc"
                and caps_a1 == "model=m1:ready,provider=p1:ready",
                "hello offline->ready, capacity slots, reported hardware, version and capabilities",
                redact(row),
            )
            # Unsupported runtime leases nothing.
            seed_job("job_unsupported")
            ws_a1.send_json({"v": 4, "type": "lease_claim", "worker_id": "worker-a1", "connection_epoch": 1, "lease_seconds": 90})
            claim_resp = ws_a1.recv_json()
            record(
                claim_resp is not None and claim_resp.get("type") == "lease_none"
                and scalar("SELECT state FROM job WHERE id = 'job_unsupported'") == "queued"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_unsupported'") == "0",
                "claim rejected when runtime_supported=false (leases nothing)",
            )
            ws_a1.close()
            run_sql("UPDATE job SET hold = true WHERE id = 'job_unsupported';")
            # Reconnect increments epoch and replaces capabilities transactionally.
            ws_a1b, ack1b = hello_session(
                port, "srv_a1", CRED_A1, "worker-a1", runtime_supported=False,
                caps=[{"kind": "provider", "name": "p1", "status": "unsupported"}],
                cores=4, mem_gb=8, disk_gb=40,
            )
            caps_a1b = scalar("SELECT coalesce(string_agg(kind || '=' || name || ':' || status, ',' ORDER BY kind, name), '') FROM server_capability WHERE server_id = 'srv_a1';")
            record(
                ack1b.get("connection_epoch") == 2
                and caps_a1b == "provider=p1:unsupported",
                "reconnect hello increments connection_epoch and replaces capability rows",
                f"epoch={ack1b.get('connection_epoch')} caps={caps_a1b}",
            )
            # Old epoch is fenced.
            ws_a1b.send_json({"v": 4, "type": "heartbeat", "worker_id": "worker-a1", "connection_epoch": 1,
                              "runtime_supported": False, "cores": 4, "mem_gb": 8, "disk_gb": 40, "capabilities": None})
            stale_resp = ws_a1b.recv_json()
            stale_close = ws_a1b.recv_until_close()
            record(
                stale_resp is not None and stale_resp.get("type") == "error" and stale_resp.get("code") == "stale_epoch"
                and stale_close == 1008
                and scalar("SELECT connection_epoch FROM server WHERE id = 'srv_a1'") == "2",
                "stale connection epoch heartbeat -> error stale_epoch + close 1008 without mutation",
            )
            ws_a1b.close()
            # Heartbeat accepted and revoked mid-session fails closed.
            ws_a3neg, ack3neg = hello_session(port, "srv_a3", CRED_A3, "worker-a3", runtime_supported=True)
            before_hb = scalar("SELECT last_heartbeat_at::text FROM server WHERE id = 'srv_a3';")
            time.sleep(0.05)
            ws_a3neg.send_json({"v": 4, "type": "heartbeat", "worker_id": "worker-a3", "connection_epoch": ack3neg["connection_epoch"],
                                "runtime_supported": True, "cores": 8, "mem_gb": 16, "disk_gb": 40, "capabilities": None})
            hb_resp = ws_a3neg.recv_json()
            after_hb = scalar("SELECT last_heartbeat_at::text FROM server WHERE id = 'srv_a3';")
            record(
                hb_resp is not None and hb_resp.get("type") == "heartbeat_ack"
                and after_hb != before_hb,
                "heartbeat accepted updates last_heartbeat_at without touching leased_slots",
            )
            run_sql("UPDATE server SET connect_revoked_at = now() WHERE id = 'srv_a3';")
            ws_a3neg.send_json({"v": 4, "type": "heartbeat", "worker_id": "worker-a3", "connection_epoch": ack3neg["connection_epoch"],
                                "runtime_supported": True, "cores": 8, "mem_gb": 16, "disk_gb": 40, "capabilities": None})
            rev_resp = ws_a3neg.recv_json()
            rev_close = ws_a3neg.recv_until_close()
            ws_a3neg.close()
            record(
                rev_resp is not None and rev_resp.get("type") == "error" and rev_resp.get("code") == "revoked"
                and rev_close == 1008,
                "heartbeat after revocation -> error revoked + close 1008",
            )

            # --- Claim priority, hold skip, slot weight, capability filters ----
            ws_a2, ack_a2 = hello_session(port, "srv_a2", CRED_A2, "worker-a2", runtime_supported=True)
            epoch_a2 = int(ack_a2["connection_epoch"])
            record(
                scalar("SELECT total_slots || ':' || runtime_supported FROM server WHERE id = 'srv_a2';") == "6:true",
                "runtime-supported worker hello reports 6-slot capacity",
            )
            seed_job("job_norm1", queued_offset=20, provider="stub-provider", model="stub-model")
            seed_job("job_weight2", queued_offset=18, weight=2, provider="stub-provider", model="stub-model")
            seed_job("job_held", queued_offset=30, hold=True, provider="stub-provider", model="stub-model")
            seed_job("job_big", queued_offset=25, weight=7, provider="stub-provider", model="stub-model")
            seed_job("job_bad_provider", queued_offset=26, provider="other-provider", model="stub-model")
            seed_job("job_bad_model", queued_offset=27, provider="stub-provider", model="other-model")
            seed_job("job_urgent", queued_offset=5, priority="urgent", provider="stub-provider", model="stub-model")

            def claim(ws: RawWS, worker: str, epoch: int) -> dict[str, Any] | None:
                ws.send_json({"v": 4, "type": "lease_claim", "worker_id": worker, "connection_epoch": epoch, "lease_seconds": 90})
                return ws.recv_json()

            r1 = claim(ws_a2, "worker-a2", epoch_a2)
            record(
                r1 is not None and r1.get("type") == "lease_granted" and r1.get("job_id") == "job_urgent"
                and r1.get("attempt") == 1 and r1.get("slot_weight") == 1
                and r1.get("provider") == "stub-provider" and r1.get("model") == "stub-model",
                "claim picks urgent job first and returns metadata-only lease grant",
            )
            r2 = claim(ws_a2, "worker-a2", epoch_a2)
            record(
                r2 is not None and r2.get("type") == "lease_granted" and r2.get("job_id") == "job_norm1",
                "claim skips held/oversized/incompatible jobs and picks oldest normal job",
            )
            r3 = claim(ws_a2, "worker-a2", epoch_a2)
            record(
                r3 is not None and r3.get("type") == "lease_granted" and r3.get("job_id") == "job_weight2"
                and r3.get("slot_weight") == 2,
                "claim grants weighted job with slot_weight=2",
            )
            r4 = claim(ws_a2, "worker-a2", epoch_a2)
            record(
                r4 is not None and r4.get("type") == "lease_none"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "4"
                and scalar("SELECT string_agg(id || '=' || state, ',' ORDER BY id) FROM job WHERE id IN ('job_held','job_big','job_bad_provider','job_bad_model');")
                == "job_bad_model=queued,job_bad_provider=queued,job_big=queued,job_held=queued",
                "claim exhausts free slots while hold/oversize/capability-mismatch jobs stay queued",
            )
            record(
                scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") ==
                scalar("SELECT sum(slot_weight) FROM lease WHERE server_id = 'srv_a2' AND state = 'active';")
                and scalar("SELECT count(*) FROM lease WHERE server_id = 'srv_a2' AND state = 'active';") == "3",
                "slot accounting matches active lease weight sum",
            )
            record(
                scalar("SELECT state || ':' || slot_weight FROM job WHERE id = 'job_urgent';") == "leased:1"
                and scalar("SELECT count(*) FROM job_attempt WHERE job_id = 'job_urgent' AND attempt = 1 AND state = 'leased';") == "1"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_urgent' AND event_type = 'job.leased';") == "1",
                "claim records lease, job_attempt metadata and job.leased outbox atomically",
            )

            # --- Ack/start/renew/complete flow, fencing and idempotence --------
            ws_a2.send_json({"v": 4, "type": "lease_start", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_urgent", "attempt": 1})
            start_before_ack = ws_a2.recv_json()
            record(
                start_before_ack is not None and start_before_ack.get("type") == "error"
                and start_before_ack.get("code") == "invalid_state"
                and scalar("SELECT state FROM job WHERE id = 'job_urgent';") == "leased"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_urgent' AND acked_at IS NULL;") == "1",
                "start before ack refused without mutating lease/job",
            )
            ws_a2.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_urgent", "attempt": 1})
            ack_resp = ws_a2.recv_json()
            record(
                ack_resp is not None and ack_resp.get("type") == "lease_acked"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_urgent' AND acked_at IS NOT NULL;") == "1",
                "ack sets acked_at and returns lease_acked",
            )
            # Wrong attempt/owner cannot mutate another lease.
            ws_a2.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_norm1", "attempt": 99})
            wrong_ack = ws_a2.recv_json()
            record(
                wrong_ack is not None and wrong_ack.get("type") == "lease_lost"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_norm1' AND acked_at IS NULL;") == "1",
                "wrong attempt cannot ack another lease",
            )
            ws_a2.send_json({"v": 4, "type": "lease_start", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_urgent", "attempt": 1})
            start_resp = ws_a2.recv_json()
            record(
                start_resp is not None and start_resp.get("type") == "lease_started"
                and scalar("SELECT state FROM job WHERE id = 'job_urgent';") == "running"
                and scalar("SELECT state || ':' || (started_at IS NOT NULL) FROM job_attempt WHERE job_id = 'job_urgent' AND attempt = 1;") == "running:true"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_urgent' AND event_type = 'job.running';") == "1",
                "start after ack moves job/attempt to running and emits job.running",
            )
            # Idempotent duplicate ack/start for the same active owner/attempt return ok
            # without extra mutation/outbox/slot changes.
            ws_a2.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_urgent", "attempt": 1})
            ack_dup_resp = ws_a2.recv_json()
            slots_before_dup = scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';")
            ws_a2.send_json({"v": 4, "type": "lease_start", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_urgent", "attempt": 1})
            start_dup_resp = ws_a2.recv_json()
            record(
                ack_dup_resp is not None and ack_dup_resp.get("type") == "lease_acked"
                and start_dup_resp is not None and start_dup_resp.get("type") == "lease_started"
                and scalar("SELECT state FROM job WHERE id = 'job_urgent';") == "running"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_urgent' AND event_type = 'job.running';") == "1"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == slots_before_dup,
                "duplicate lease_ack/lease_start for running owner are idempotent with no extra mutation",
                f"ack={ack_dup_resp} start={start_dup_resp} slots={slots_before_dup}",
            )
            expires_before = scalar("SELECT extract(epoch FROM expires_at)::text FROM lease WHERE job_id = 'job_urgent' AND state = 'active';")
            time.sleep(0.05)
            ws_a2.send_json({"v": 4, "type": "lease_renew", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "leases": [{"job_id": "job_urgent", "attempt": 1}], "lease_seconds": 90})
            renew_resp = ws_a2.recv_json()
            expires_after = scalar("SELECT extract(epoch FROM expires_at)::text FROM lease WHERE job_id = 'job_urgent' AND state = 'active';")
            record(
                renew_resp is not None and renew_resp.get("type") == "lease_renewed"
                and len(renew_resp.get("leases", [])) == 1 and len(renew_resp.get("lost", [])) == 0
                and float(expires_after) > float(expires_before),
                "renew refreshes unexpired owned lease and refuses elapsed ones",
                f"resp={renew_resp} before={expires_before} after={expires_after}",
            )
            # Elapsed lease renew is reported lost, not renewed.
            run_sql("UPDATE lease SET acquired_at = now() - interval '10 seconds', expires_at = now() - interval '1 second' "
                    "WHERE job_id = 'job_norm1' AND state = 'active';")
            ws_a2.send_json({"v": 4, "type": "lease_renew", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "leases": [{"job_id": "job_norm1", "attempt": 1}], "lease_seconds": 90})
            renew_lost_resp = ws_a2.recv_json()
            lost_frame = ws_a2.recv_json()
            record(
                renew_lost_resp is not None and renew_lost_resp.get("type") == "lease_renewed"
                and len(renew_lost_resp.get("leases", [])) == 0
                and any(x.get("job_id") == "job_norm1" for x in renew_lost_resp.get("lost", []))
                and lost_frame is not None and lost_frame.get("type") == "lease_lost"
                and scalar("SELECT state FROM job WHERE id = 'job_norm1';") == "leased",
                "renew of elapsed lease returns lost + lease_lost frame without marking released",
            )
            # Complete of an elapsed (unswept) lease is refused as lost too, without mutation.
            ws_a2.send_json({"v": 4, "type": "lease_complete", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_norm1", "attempt": 1, "outcome": "failed", "error_class": ""})
            expired_complete_resp = ws_a2.recv_json()
            record(
                expired_complete_resp is not None and expired_complete_resp.get("type") == "lease_lost"
                and scalar("SELECT state FROM job WHERE id = 'job_norm1';") == "leased"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_norm1' AND attempt = 1;") == "active"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "4",
                "complete of elapsed unswept lease is refused as lost without mutation",
                f"resp={expired_complete_resp}",
            )
            # Ack job_weight2 then attempt succeeded while only leased (refused), start, complete failed.
            ws_a2.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_weight2", "attempt": 1})
            _ack_w2 = ws_a2.recv_json()
            ws_a2.send_json({"v": 4, "type": "lease_complete", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_weight2", "attempt": 1, "outcome": "succeeded", "error_class": ""})
            comp_premature = ws_a2.recv_json()
            record(
                comp_premature is not None and comp_premature.get("type") == "error"
                and comp_premature.get("code") == "invalid_state"
                and scalar("SELECT state FROM job WHERE id = 'job_weight2';") == "leased",
                "complete succeeded before start refused",
            )
            ws_a2.send_json({"v": 4, "type": "lease_start", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_weight2", "attempt": 1})
            _start_w2 = ws_a2.recv_json()
            ws_a2.send_json({"v": 4, "type": "lease_complete", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_weight2", "attempt": 1, "outcome": "failed", "error_class": "sandbox_failed"})
            comp_resp = ws_a2.recv_json()
            record(
                comp_resp is not None and comp_resp.get("type") == "lease_completed"
                and comp_resp.get("idempotent") is False
                and scalar("SELECT state || ':' || error_class FROM job WHERE id = 'job_weight2';") == "failed:sandbox_failed"
                and scalar("SELECT state || ':' || error_class FROM job_attempt WHERE job_id = 'job_weight2' AND attempt = 1;") == "failed:sandbox_failed"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_weight2' AND attempt = 1;") == "released"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "2",
                "complete failed maps outcome/error_class and releases weight exactly once",
            )
            ws_a2.send_json({"v": 4, "type": "lease_complete", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_weight2", "attempt": 1, "outcome": "failed", "error_class": "sandbox_failed"})
            comp_again = ws_a2.recv_json()
            record(
                comp_again is not None and comp_again.get("type") == "lease_completed"
                and comp_again.get("idempotent") is True
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "2",
                "repeat complete is idempotent and does not decrement slots again",
            )
            ws_a2.send_json({"v": 4, "type": "lease_start", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_weight2", "attempt": 1})
            closed_start_resp = ws_a2.recv_json()
            record(
                closed_start_resp is not None and closed_start_resp.get("type") == "lease_lost"
                and scalar("SELECT state FROM job WHERE id = 'job_weight2';") == "failed"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "2",
                "lease_start on closed/released lease returns lease_lost with no mutation",
                f"resp={closed_start_resp}",
            )
            # Complete urgent succeeded (requires running; error class cleared).
            ws_a2.send_json({"v": 4, "type": "lease_complete", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_urgent", "attempt": 1, "outcome": "succeeded", "error_class": ""})
            comp_ok = ws_a2.recv_json()
            record(
                comp_ok is not None and comp_ok.get("type") == "lease_completed"
                and comp_ok.get("idempotent") is False
                and scalar("SELECT state || ':' || coalesce(error_class, '') FROM job WHERE id = 'job_urgent';") == "succeeded:"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "1",
                "complete succeeded releases job and clears error_class",
            )
            record(
                scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_weight2' AND event_type = 'job.failed';") == "1"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_urgent' AND event_type = 'job.succeeded';") == "1",
                "complete writes metadata-only job outbox events",
            )

            # --- Due expiry sweep: requeue once, timed_out, slot release ------
            def sweep(workspace: str = "ws_a") -> int:
                env = os.environ.copy()
                env["WEFT_TEST_DATABASE_URL"] = url
                env["WEFT_TEST_SCHEMA"] = schema
                env["WEFT_WORKER_SWEEP_WORKSPACE"] = workspace
                proc = run_checked([str(driver_bin)], env=env, step="worker sweep driver", timeout=60, redact=redact)
                match = re.search(r"WORKER_SWEEP applied=(\d+)", (proc.stdout or "") + (proc.stderr or ""))
                if not match:
                    raise CheckFailure("sweep driver did not print applied count")
                return int(match.group(1))

            applied1 = sweep()
            record(
                applied1 >= 1
                and scalar("SELECT state || ':' || requeue_count FROM job WHERE id = 'job_norm1';") == "queued:1"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_norm1' AND attempt = 1;") == "expired"
                and scalar("SELECT state || ':' || error_class FROM job_attempt WHERE job_id = 'job_norm1' AND attempt = 1;") == "timed_out:timeout"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "0"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_norm1' AND event_type = 'job.requeued';") == "1",
                "due expiry sweep requeues once, updates attempt and releases slot weight",
                f"applied={applied1}",
            )
            applied2 = sweep()
            record(
                applied2 == 0 and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "0",
                "repeat expiry sweep is a no-op without double slot decrement",
            )
            # Re-claim job_norm1 attempt 2, expire again -> timed_out.
            r5 = claim(ws_a2, "worker-a2", epoch_a2)
            record(
                r5 is not None and r5.get("type") == "lease_granted" and r5.get("job_id") == "job_norm1"
                and r5.get("attempt") == 2
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "1",
                "requeued job can be re-leased with a new attempt epoch",
            )
            run_sql("UPDATE lease SET acquired_at = now() - interval '10 seconds', expires_at = now() - interval '1 second' "
                    "WHERE job_id = 'job_norm1' AND state = 'active' AND attempt = 2;")
            applied3 = sweep()
            record(
                applied3 >= 1
                and scalar("SELECT state || ':' || requeue_count FROM job WHERE id = 'job_norm1';") == "timed_out:1"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_norm1' AND attempt = 2;") == "expired"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "0"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_norm1' AND event_type = 'job.timed_out';") == "1",
                "second expiry moves job to timed_out and releases weight",
            )
            applied4 = sweep()
            record(applied4 == 0 and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "0",
                   "repeat timed_out sweep does not double-decrement slots")
            # An expired lease attempt whose job state matches the outcome is not idempotent.
            ws_a2.send_json({"v": 4, "type": "lease_complete", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_norm1", "attempt": 2, "outcome": "timed_out", "error_class": "timeout"})
            expired_idem = ws_a2.recv_json()
            record(
                expired_idem is not None and expired_idem.get("type") == "lease_lost"
                and scalar("SELECT state FROM job WHERE id = 'job_norm1';") == "timed_out"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_norm1' AND attempt = 2;") == "expired"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_a2';") == "0",
                "complete on expired lease is refused even when job state matches outcome",
                f"resp={expired_idem}",
            )

            # --- Periodic gateway expiry sweep (no manual driver) --------------
            run_sql(
                "INSERT INTO workspace (id, name) VALUES ('ws_sweep', 'Workspace Sweep'); "
                "INSERT INTO project (id, workspace_id, name, daily_soft_micro_usd, daily_hard_micro_usd, "
                "monthly_soft_micro_usd, monthly_hard_micro_usd, hard_cap_backstop_mode, hard_cap_backstop_ref, "
                "model_credential_refs) VALUES ('proj_sweep', 'ws_sweep', 'Sweep', 100000000, 200000000, "
                "500000000, 1000000000, 'provider_cap', 'placeholder-provider-cap-ref', '{}'); "
                "INSERT INTO repository (id, workspace_id, full_name) VALUES ('repo_sweep', 'ws_sweep', 'Weftsh/sweep'); "
                "INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('ws_sweep', 'proj_sweep', 'repo_sweep');"
            )
            sweep_cred = "sweep-credential-placeholder"
            run_sql(
                "INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, "
                "runtime_supported, total_slots) VALUES ('srv_sweep', 'ws_sweep', 'srv_sweep', 'offline', "
                f"'{digest_for('srv_sweep', sweep_cred)}', now(), false, 2);"
            )
            _sweep_name, sweep_port, _sweep_proc = gateways.start(
                max_conns=2, extra={"WEFT_WORKER_SWEEP_SECS": "1"})
            ws_sweep, ack_sweep = hello_session(
                sweep_port, "srv_sweep", sweep_cred, "worker-sweep", runtime_supported=True,
                caps=[{"kind": "provider", "name": "stub-provider", "status": "ready"},
                      {"kind": "model", "name": "stub-model", "status": "ready"}])
            seed_job("job_periodic", workspace="ws_sweep", project="proj_sweep", repo="repo_sweep",
                     provider="stub-provider", model="stub-model")
            ws_sweep.send_json({"v": 4, "type": "lease_claim", "worker_id": "worker-sweep",
                                "connection_epoch": int(ack_sweep["connection_epoch"]),
                                "lease_seconds": 90})
            sweep_grant = ws_sweep.recv_json()
            granted = (sweep_grant is not None and sweep_grant.get("type") == "lease_granted"
                       and sweep_grant.get("job_id") == "job_periodic")
            run_sql("UPDATE lease SET acquired_at = now() - interval '10 seconds', "
                    "expires_at = now() - interval '1 second' "
                    "WHERE job_id = 'job_periodic' AND state = 'active' AND attempt = 1;")
            swept = False
            sweep_deadline = time.monotonic() + 8
            while time.monotonic() < sweep_deadline:
                if scalar("SELECT state FROM lease WHERE job_id = 'job_periodic' AND attempt = 1;") == "expired":
                    swept = True
                    break
                time.sleep(0.2)
            record(
                granted and swept
                and scalar("SELECT state || ':' || requeue_count FROM job WHERE id = 'job_periodic';") == "queued:1"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_sweep';") == "0",
                "gateway periodic sweep expires a due lease across workspaces without a manual driver",
                f"grant={sweep_grant} swept={swept}",
            )
            ws_sweep.close()

            # --- Reconnect resume/lost, stale epoch and wrong owner fencing ----
            ws_edge, ack_edge = hello_session(port, "srv_edge", CRED_EDGE, "worker-edge", runtime_supported=True)
            epoch_edge = int(ack_edge["connection_epoch"])
            seed_job("job_reconn1", queued_offset=1, provider="stub-provider", model="stub-model")
            seed_job("job_reconn2", queued_offset=0, provider="stub-provider", model="stub-model")
            r_edge = claim(ws_edge, "worker-edge", epoch_edge)
            record(
                r_edge is not None and r_edge.get("type") == "lease_granted" and r_edge.get("job_id") == "job_reconn1",
                "edge worker claims reconnect fixture job",
            )
            ws_edge.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-edge", "connection_epoch": epoch_edge,
                               "job_id": "job_reconn1", "attempt": 1})
            _ = ws_edge.recv_json()
            ws_edge.send_json({"v": 4, "type": "lease_start", "worker_id": "worker-edge", "connection_epoch": epoch_edge,
                               "job_id": "job_reconn1", "attempt": 1})
            _ = ws_edge.recv_json()
            # New connection with same worker/server resuming active lease.
            ws_edge2, ack_edge2 = hello_session(
                port, "srv_edge", CRED_EDGE, "worker-edge", runtime_supported=True,
                active_leases=[{"job_id": "job_reconn1", "attempt": 1}],
            )
            epoch_edge2 = int(ack_edge2["connection_epoch"])
            record(
                epoch_edge2 == epoch_edge + 1
                and any(x.get("job_id") == "job_reconn1" and x.get("attempt") == 1
                        and x.get("job_state") == "running" and x.get("acked") is True
                        for x in ack_edge2.get("resumed", []))
                and len(ack_edge2.get("lost", [])) == 0
                and scalar("SELECT state FROM job WHERE id = 'job_reconn1';") == "running"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_reconn1' AND attempt = 1;") == "active",
                "reconnect hello resumes active same-server/worker/epoch unexpired lease",
            )
            # The superseded old connection is closed promptly with 1008 and cannot mutate.
            old_close = ws_edge.recv_until_close(3.0)
            record(
                old_close == 1008
                and scalar("SELECT connection_epoch FROM server WHERE id = 'srv_edge';") == str(epoch_edge2)
                and scalar("SELECT state FROM job WHERE id = 'job_reconn1';") == "running"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_reconn1' AND attempt = 1;") == "active",
                "old epoch connection is superseded and closed 1008",
                f"close={old_close}",
            )
            ws_edge.close()
            # Reconnect without reporting active lease expires it as lost.
            ws_edge3, ack_edge3 = hello_session(port, "srv_edge", CRED_EDGE, "worker-edge", runtime_supported=True,
                                                active_leases=[])
            epoch_edge3 = int(ack_edge3["connection_epoch"])
            record(
                any(x.get("job_id") == "job_reconn1" for x in ack_edge3.get("lost", []))
                and scalar("SELECT state || ':' || requeue_count FROM job WHERE id = 'job_reconn1';") == "queued:1"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_reconn1' AND attempt = 1;") == "expired"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_edge';") == "0",
                "reconnect hello without a lease expires/requeues it and reports lost",
            )
            ws_edge2.close()
            # Wrong server cannot ack/complete edge lease; first re-claim job_reconn2 on edge.
            r_edge2 = claim(ws_edge3, "worker-edge", epoch_edge3)
            record(
                r_edge2 is not None and r_edge2.get("type") == "lease_granted" and r_edge2.get("job_id") == "job_reconn2",
                "edge worker claims second job for wrong-owner fencing test",
            )
            ws_a2.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-a2", "connection_epoch": epoch_a2,
                             "job_id": "job_reconn2", "attempt": 1})
            wrong_srv_ack = ws_a2.recv_json()
            record(
                wrong_srv_ack is not None and wrong_srv_ack.get("type") == "lease_lost"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_reconn2' AND acked_at IS NULL;") == "1",
                "wrong server cannot ack another server's lease",
            )
            ws_edge3.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-other",
                                "connection_epoch": epoch_edge3, "job_id": "job_reconn2", "attempt": 1})
            wrong_worker_resp = ws_edge3.recv_json()
            wrong_worker_close = ws_edge3.recv_until_close()
            record(
                (wrong_worker_resp is None or wrong_worker_resp.get("type") == "error")
                and wrong_worker_close == 1008
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_reconn2' AND acked_at IS NULL;") == "1",
                "wrong worker id cannot mutate lease and closes policy 1008",
            )
            ws_edge3.close()
            ws_a2.close()

            # --- Two-worker concurrent claim (SKIP LOCKED / no duplicates) ------
            run_sql("UPDATE job SET hold = true WHERE id = 'job_reconn1';")
            ws_c1, ack_c1 = hello_session(port, "srv_c1", CRED_C1, "worker-c1", runtime_supported=True)
            ws_c2, ack_c2 = hello_session(port, "srv_c2", CRED_C2, "worker-c2", runtime_supported=True)
            seed_job("job_conc1", queued_offset=2, provider="stub-provider", model="stub-model")
            seed_job("job_conc2", queued_offset=1, provider="stub-provider", model="stub-model")
            results: list[dict[str, Any] | None] = [None, None]

            def claim_thread(idx: int, ws: RawWS, worker: str, epoch: int) -> None:
                try:
                    results[idx] = claim(ws, worker, epoch)
                except Exception:  # noqa: BLE001
                    results[idx] = None

            t1 = threading.Thread(target=claim_thread, args=(0, ws_c1, "worker-c1", int(ack_c1["connection_epoch"])))
            t2 = threading.Thread(target=claim_thread, args=(1, ws_c2, "worker-c2", int(ack_c2["connection_epoch"])))
            t1.start(); t2.start(); t1.join(4); t2.join(4)
            granted_ids = sorted(r.get("job_id") for r in results if r and r.get("type") == "lease_granted")
            record(
                granted_ids == ["job_conc1", "job_conc2"]
                and scalar("SELECT count(*) FROM lease WHERE job_id IN ('job_conc1','job_conc2') AND state = 'active';") == "2"
                and scalar("SELECT count(DISTINCT job_id) FROM lease WHERE job_id IN ('job_conc1','job_conc2') AND state = 'active';") == "2",
                "two workers concurrently claim distinct jobs without duplicate leases",
                ",".join(granted_ids),
            )
            seed_job("job_conc3", queued_offset=0, provider="stub-provider", model="stub-model")
            results = [None, None]
            t1 = threading.Thread(target=claim_thread, args=(0, ws_c1, "worker-c1", int(ack_c1["connection_epoch"])))
            t2 = threading.Thread(target=claim_thread, args=(1, ws_c2, "worker-c2", int(ack_c2["connection_epoch"])))
            t1.start(); t2.start(); t1.join(4); t2.join(4)
            grant_count = sum(1 for r in results if r and r.get("type") == "lease_granted")
            none_count = sum(1 for r in results if r and r.get("type") == "lease_none")
            record(
                grant_count == 1 and none_count == 1
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_conc3' AND state = 'active';") == "1",
                "two workers racing one queued job: exactly one grant, one lease_none",
                f"results={results}",
            )
            record(
                scalar("SELECT leased_slots FROM server WHERE id = 'srv_c1';") ==
                scalar("SELECT coalesce(sum(slot_weight),0) FROM lease WHERE server_id = 'srv_c1' AND state = 'active';")
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_c2';") ==
                scalar("SELECT coalesce(sum(slot_weight),0) FROM lease WHERE server_id = 'srv_c2' AND state = 'active';"),
                "per-server leased_slots stays exact under concurrent claims",
            )
            ws_c1.close(); ws_c2.close()
            # Workspace isolation: ws_b server sees only ws_b jobs.
            ws_other, ack_other = hello_session(port, "srv_other", CRED_OTHER, "worker-other", runtime_supported=True)
            r_other_none = claim(ws_other, "worker-other", int(ack_other["connection_epoch"]))
            record(
                r_other_none is not None and r_other_none.get("type") == "lease_none"
                and scalar("SELECT count(*) FROM lease WHERE server_id = 'srv_other';") == "0",
                "cross-workspace server cannot claim another workspace's queued jobs",
            )
            ws_other.close()

            # --- Malformed/oversized protocol close policy ----------------------
            for label, action, expected_code in [
                ("malformed JSON closes 1002", lambda ws: ws.send_text("{bad"), 1002),
                ("unknown top-level field closes 1002", lambda ws: ws.send_json({**hello_payload("worker-mal"), "extra": 1}), 1002),
                ("binary frame closes 1003", lambda ws: ws.send_frame(0x2, b"\x01\x02"), 1003),
                ("oversized frame closes 1009", lambda ws: ws.send_frame(0x1, b"a" * 65537), 1009),
            ]:
                status, _headers, _body, ws, _key = attempt_handshake(port, "srv_mal", CRED_MAL)
                if status != 101 or ws is None:
                    record(False, label, f"handshake status={status}")
                    continue
                action(ws)
                code = ws.recv_until_close(3.0)
                record(code == expected_code, label, f"close={code}")
                ws.close()
            # Policy close 1008 for stale epoch after hello.
            ws_mal, ack_mal = hello_session(port, "srv_mal", CRED_MAL, "worker-mal", runtime_supported=True)
            ws_mal.send_json({"v": 4, "type": "heartbeat", "worker_id": "worker-mal", "connection_epoch": 999,
                              "runtime_supported": True, "cores": 8, "mem_gb": 16, "disk_gb": 40, "capabilities": None})
            err_mal = ws_mal.recv_json()
            code_mal = ws_mal.recv_until_close()
            record(
                err_mal is not None and err_mal.get("type") == "error" and err_mal.get("code") == "stale_epoch"
                and code_mal == 1008,
                "stale epoch message closes policy 1008",
            )
            ws_mal.close()
            # Too many capabilities -> close 1009.
            ws_mal2 = None
            status, _headers, _body, ws_mal2, _key = attempt_handshake(port, "srv_mal", CRED_MAL)
            if status == 101 and ws_mal2 is not None:
                many = [{"kind": "provider", "name": f"p{i}", "status": "ready"} for i in range(257)]
                ws_mal2.send_json(hello_payload("worker-mal2", caps=many))
                code_caps = ws_mal2.recv_until_close(3.0)
                record(code_caps == 1009, "capability array over 256 closes 1009", f"close={code_caps}")
                ws_mal2.close()
            else:
                record(False, "capability array over 256 closes 1009", f"handshake status={status}")
            # Duplicate capability entries are rejected by pure validation before SQL (1002).
            dup_ws = None
            status, _headers, _body, dup_ws, _key = attempt_handshake(port, "srv_mal", CRED_MAL)
            if status == 101 and dup_ws is not None:
                dup_ws.send_json(hello_payload("worker-mal-dup", caps=[
                    {"kind": "provider", "name": "dup-provider", "status": "ready"},
                    {"kind": "provider", "name": "dup-provider", "status": "ready"},
                ]))
                dup_code = dup_ws.recv_until_close(3.0)
                record(dup_code == 1002, "duplicate capability entries close 1002 before SQL", f"close={dup_code}")
                dup_ws.close()
            else:
                record(False, "duplicate capability entries close 1002 before SQL", f"handshake status={status}")

            # --- Connection cap, idle/hello timeout, and supersede ------------
            cap_port = None
            cap_proc = None
            try:
                _cap_name, cap_port, cap_proc = gateways.start(max_conns=1)
                ws_cap1, ack_cap1 = hello_session(cap_port, "srv_b", CRED_B, "worker-b", runtime_supported=True)
                status, _headers, body_cap, ws_cap_fail, _key = attempt_handshake(cap_port, "srv_other", CRED_OTHER)
                record(
                    status == 503 and b"too_many_connections" in body_cap and ws_cap_fail is None,
                    "connection cap returns 503 for excess connection from another server",
                    f"status={status}",
                )
                # Same-server reconnect supersedes the old connection even at the cap and the
                # old connection closes promptly instead of holding the slot until idle.
                status2, _headers2, _body2, ws_cap_new, _key2 = attempt_handshake(cap_port, "srv_b", CRED_B)
                old_close = ws_cap1.recv_until_close(3.0)
                new_epoch_ok = False
                if status2 == 101 and ws_cap_new is not None:
                    ws_cap_new.send_json(hello_payload("worker-b", runtime_supported=True))
                    ack_cap2 = ws_cap_new.recv_json(4.0)
                    new_epoch_ok = (
                        ack_cap2 is not None and ack_cap2.get("type") == "hello_ack"
                        and int(ack_cap2.get("connection_epoch", 0)) > int(ack_cap1["connection_epoch"])
                    )
                    ws_cap_new.close()
                record(
                    status2 == 101 and new_epoch_ok and old_close == 1008,
                    "same-server reconnect supersedes old connection and closes it 1008",
                    f"status={status2} old_close={old_close}",
                )
                ok_after = False
                for _ in range(30):
                    time.sleep(0.05)
                    st2, _h2, _b2, ws_cap_after, _k2 = attempt_handshake(cap_port, "srv_other", CRED_OTHER)
                    if st2 == 101 and ws_cap_after is not None:
                        ok_after = True
                        ws_cap_after.close()
                        break
                record(ok_after, "connection cap releases slot after disconnect")
            finally:
                if cap_proc is not None:
                    cap_proc.kill()

            timeout_port = None
            timeout_proc = None
            try:
                _tname, timeout_port, timeout_proc = gateways.start(max_conns=2, extra={
                    "WEFT_WORKER_HELLO_TIMEOUT_MS": "800",
                    "WEFT_WORKER_IDLE_TIMEOUT_MS": "800",
                })
                st_s1, _h_s1, _b_s1, ws_s1, _k_s1 = attempt_handshake(timeout_port, "srv_c1", CRED_C1)
                st_s2, _h_s2, _b_s2, ws_s2, _k_s2 = attempt_handshake(timeout_port, "srv_c2", CRED_C2)
                st_s3, _h_s3, b_s3, ws_s3, _k_s3 = attempt_handshake(timeout_port, "srv_b", CRED_B)
                record(
                    st_s1 == 101 and st_s2 == 101 and ws_s1 is not None and ws_s2 is not None
                    and st_s3 == 503 and b"too_many_connections" in b_s3 and ws_s3 is None,
                    "cap 2 with 2 silent connections returns 503 for a third server",
                    f"silent={st_s1},{st_s2} third={st_s3}",
                )
                closed1 = ws_s1.recv_until_close(3.5) if ws_s1 is not None else None
                closed2 = ws_s2.recv_until_close(3.5) if ws_s2 is not None else None
                retry_ok = False
                if ws_s1 is not None:
                    ws_s1.close()
                if ws_s2 is not None:
                    ws_s2.close()
                for _ in range(30):
                    time.sleep(0.05)
                    st_r, _hr, _br, ws_r, _kr = attempt_handshake(timeout_port, "srv_b", CRED_B)
                    if st_r == 101 and ws_r is not None:
                        ws_r.send_json(hello_payload("worker-b", runtime_supported=True))
                        ack_r = ws_r.recv_json(4.0)
                        retry_ok = ack_r is not None and ack_r.get("type") == "hello_ack"
                        ws_r.close()
                        break
                record(
                    closed1 == 1008 and closed2 == 1008 and retry_ok,
                    "hello timeout closes silent connections and frees cap slots",
                    f"closed={closed1},{closed2} retry={retry_ok}",
                )
                ws_idle, _ack_idle = hello_session(timeout_port, "srv_c1", CRED_C1, "worker-idle", runtime_supported=True)
                idle_close = ws_idle.recv_until_close(3.5)
                ws_idle.close()
                record(idle_close == 1008, "idle connection without heartbeat/activity closes 1008", f"close={idle_close}")
            finally:
                if timeout_proc is not None:
                    timeout_proc.kill()

            # --- Aborted pre-101 upgrade must not leak a connection slot -------------
            abort_port = None
            abort_proc = None
            try:
                _aname, abort_port, abort_proc = gateways.start(max_conns=1, extra={
                    "WEFT_WORKER_HELLO_TIMEOUT_MS": "800",
                    "WEFT_WORKER_IDLE_TIMEOUT_MS": "800",
                })
                # Send a complete authenticated upgrade request for srv_c1 then reset (RST)
                # before reading the 101 so the framework may never invoke on_upgrade.
                raw_sock = socket.create_connection((HOST, abort_port), timeout=3.0)
                abort_key = base64.b64encode(os.urandom(16)).decode()
                abort_req = (
                    "GET /worker/ws HTTP/1.1\r\n"
                    f"Host: {HOST}:{abort_port}\r\n"
                    "Connection: Upgrade\r\n"
                    "Upgrade: websocket\r\n"
                    "Sec-WebSocket-Version: 13\r\n"
                    f"Sec-WebSocket-Key: {abort_key}\r\n"
                    f"Authorization: Bearer {CRED_C1}\r\n"
                    "X-Weft-Server-Id: srv_c1\r\n\r\n"
                ).encode()
                raw_sock.sendall(abort_req)
                raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                raw_sock.close()
                # A different server must not be blocked by the aborted handshake reservation.
                start_abort = time.monotonic()
                abort_ok = False
                for _ in range(80):
                    time.sleep(0.05)
                    st_ab, _h_ab, _b_ab, ws_ab, _k_ab = attempt_handshake(abort_port, "srv_b", CRED_B)
                    if st_ab == 101 and ws_ab is not None:
                        ws_ab.send_json(hello_payload("worker-b", runtime_supported=True))
                        ack_ab = ws_ab.recv_json(4.0)
                        abort_ok = ack_ab is not None and ack_ab.get("type") == "hello_ack"
                        ws_ab.close()
                        break
                abort_elapsed = time.monotonic() - start_abort
                record(
                    abort_ok and abort_elapsed <= 4.0,
                    "aborted pre-101 upgrade reservation is reclaimed for another server promptly",
                    f"ok={abort_ok} elapsed={abort_elapsed:.2f}s",
                )
                # Pre-upgrade auth failure also never consumes a reservation.
                st_unauth, _hu, _bu, _wu, _ku = attempt_handshake(abort_port, "srv_c1", "wrong-credential-placeholder")
                st_after_unauth, _ha, _ba, ws_after_unauth, _ka = attempt_handshake(abort_port, "srv_b", CRED_B)
                record(
                    st_unauth == 403 and st_after_unauth == 101 and ws_after_unauth is not None,
                    "pre-upgrade auth rejection does not consume a connection slot",
                    f"unauth={st_unauth} after={st_after_unauth}",
                )
                if ws_after_unauth is not None:
                    ws_after_unauth.close()
            finally:
                if abort_proc is not None:
                    abort_proc.kill()

            # --- Shim e2e: unsupported host leases nothing; supported completes -
            ws_shim_env = os.environ.copy()
            for key in list(ws_shim_env):
                if key.startswith("WEFT_"):
                    ws_shim_env.pop(key, None)
            ws_shim_env.update({
                "WEFT_WORKER_URL": f"ws://{HOST}:{port}/worker/ws",
                "WEFT_WORKER_SERVER_ID": "srv_shim",
                "WEFT_WORKER_CREDENTIAL": CRED_SHIM,
                "WEFT_WORKER_ID": "worker-shim",
                "WEFT_WORKER_VERSION": "0.1.0",
                "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                "WEFT_DEV_LOCAL": "1",
            })
            seed_job("job_shim_unsupported", provider="stub-provider", model="stub-model")
            shim_proc = subprocess.Popen([str(shim_bin)], cwd=str(ROOT), env=ws_shim_env, text=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(1.2)
            shim_proc.kill()
            shim_out, shim_err = shim_proc.communicate(timeout=5)
            child_logs.append("[shim-unsupported]\n" + (shim_out or "") + (shim_err or ""))
            record(
                scalar("SELECT state FROM job WHERE id = 'job_shim_unsupported';") == "queued"
                and scalar("SELECT count(*) FROM lease WHERE server_id = 'srv_shim';") == "0",
                "shim runtime_supported=false advertises supported=false and leases nothing",
            )
            run_sql("UPDATE job SET hold = true WHERE id = 'job_shim_unsupported';")
            # Supported shim with credential file reads restricted file and completes job.
            cred_file = tmpdir / "worker_credential"
            cred_file.write_text(CRED_SHIM + "\n", encoding="utf-8")
            os.chmod(cred_file, 0o600)
            ws_shim_env2 = os.environ.copy()
            for key in list(ws_shim_env2):
                if key.startswith("WEFT_"):
                    ws_shim_env2.pop(key, None)
            ws_shim_env2.update({
                "WEFT_WORKER_URL": f"ws://{HOST}:{port}/worker/ws",
                "WEFT_WORKER_SERVER_ID": "srv_shim",
                "WEFT_WORKER_CREDENTIAL_FILE": str(cred_file),
                "WEFT_WORKER_ID": "worker-shim",
                "WEFT_WORKER_VERSION": "0.1.0",
                "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                "WEFT_DEV_LOCAL": "1",
                "WEFT_WORKER_HEARTBEAT_SECS": "1",
                "WEFT_WORKER_RENEW_SECS": "5",
            })
            seed_job("job_shim_run", provider="stub-provider", model="stub-model")
            shim_ok = subprocess.Popen([str(shim_bin)], cwd=str(ROOT), env=ws_shim_env2, text=True,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            deadline = time.monotonic() + 8
            done = False
            while time.monotonic() < deadline:
                if scalar("SELECT state FROM job WHERE id = 'job_shim_run';") == "succeeded":
                    done = True
                    break
                if shim_ok.poll() is not None:
                    break
                time.sleep(0.1)
            time.sleep(0.2)
            shim_ok.kill()
            shim_out2, shim_err2 = shim_ok.communicate(timeout=5)
            child_logs.append("[shim-supported]\n" + (shim_out2 or "") + (shim_err2 or ""))
            shim_job_state = scalar("SELECT state FROM job WHERE id = 'job_shim_run';")
            shim_lease_state = scalar("SELECT coalesce(max(state), 'none') FROM lease WHERE job_id = 'job_shim_run' AND attempt = 1;")
            record(
                done
                and scalar("SELECT state FROM lease WHERE job_id = 'job_shim_run' AND attempt = 1;") == "released"
                and scalar("SELECT state || ':' || coalesce(error_class, '') FROM job_attempt WHERE job_id = 'job_shim_run' AND attempt = 1;") == "succeeded:"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_shim';") == "0",
                "shim e2e (credential file): hello/claim/ack/start/complete succeeds",
                f"state={shim_job_state} lease={shim_lease_state} log={(shim_out2 or '') + (shim_err2 or '')}",
            )
            shim_run_log = (shim_out2 or "") + (shim_err2 or "")
            record(
                any(marker in shim_run_log for marker in ("weft-worker-shim",))
                and "Bearer" not in shim_run_log
                and "Authorization" not in shim_run_log,
                "shim logs are metadata-only without credential/headers/frame bodies",
            )
            idx_prep = shim_run_log.find("event=runtime_prepare job=job_shim_run result=ok")
            idx_env = shim_run_log.find("event=env_prepare job=job_shim_run result=ok")
            idx_start = shim_run_log.find("event=runtime_start job=job_shim_run result=ok")
            idx_cleanup = shim_run_log.find("event=env_cleanup job=job_shim_run result=ok")
            record(
                idx_prep >= 0 and idx_env > idx_prep and idx_start > idx_env and idx_cleanup > idx_start
                and shim_run_log.count("event=env_cleanup job=job_shim_run result=ok") == 1
                and "secret-ref://" not in shim_run_log and "worker:workspace/" not in shim_run_log,
                "shim orders workspace prepare before env runner before lease_start/runtime start and cleans ready env once",
                f"prepare={idx_prep} env={idx_env} start={idx_start} cleanup={idx_cleanup}",
            )

            # --- Live shim reconnect/resume: TCP drop mid-lease, reconnect, complete, claim next
            resume_proxy = TcpDropProxy(port)
            resume_proc: subprocess.Popen[str] | None = None
            try:
                proxy_port = resume_proxy.start()
                seed_job("job_shim_resume", queued_offset=10, provider="stub-provider", model="stub-model")
                seed_job("job_shim_next", queued_offset=1, provider="stub-provider", model="stub-model")
                resume_env = os.environ.copy()
                for key in list(resume_env):
                    if key.startswith("WEFT_"):
                        resume_env.pop(key, None)
                resume_env.update({
                    "WEFT_WORKER_URL": f"ws://{HOST}:{proxy_port}/worker/ws",
                    "WEFT_WORKER_SERVER_ID": "srv_resume",
                    "WEFT_WORKER_CREDENTIAL": CRED_RESUME,
                    "WEFT_WORKER_ID": "worker-resume",
                    "WEFT_WORKER_VERSION": "0.1.0",
                    "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                    "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                    "WEFT_DEV_LOCAL": "1",
                    "WEFT_WORKER_HEARTBEAT_SECS": "1",
                    "WEFT_WORKER_RENEW_SECS": "1",
                    "WEFT_WORKER_STUB_COMPLETE_AFTER_SECS": "3",
                })
                resume_proc = subprocess.Popen([str(shim_bin)], cwd=str(ROOT), env=resume_env, text=True,
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                running_seen = False
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if (scalar("SELECT state FROM job WHERE id = 'job_shim_resume';") == "running"
                            and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_shim_resume' AND state = 'active';") == "1"
                            and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "1"):
                        running_seen = True
                        break
                    if resume_proc.poll() is not None:
                        break
                    time.sleep(0.05)
                epoch_before_drop = int(scalar("SELECT connection_epoch FROM server WHERE id = 'srv_resume';") or "0")
                if running_seen:
                    resume_proxy.drop_all()
                resumed_epoch = False
                deadline = time.monotonic() + 8.0
                while running_seen and time.monotonic() < deadline:
                    epoch_now = int(scalar("SELECT connection_epoch FROM server WHERE id = 'srv_resume';") or "0")
                    if epoch_now > epoch_before_drop:
                        resumed_epoch = True
                        break
                    if resume_proc.poll() is not None:
                        break
                    time.sleep(0.05)
                completed_resume = False
                completed_next = False
                deadline = time.monotonic() + 14.0
                while time.monotonic() < deadline:
                    if scalar("SELECT state FROM job WHERE id = 'job_shim_resume';") == "succeeded":
                        completed_resume = True
                    if scalar("SELECT state FROM job WHERE id = 'job_shim_next';") == "succeeded":
                        completed_next = True
                    if completed_resume and completed_next:
                        break
                    if resume_proc.poll() is not None:
                        break
                    time.sleep(0.1)
                resume_proc.kill()
                resume_out, resume_err = resume_proc.communicate(timeout=5)
                resume_log = (resume_out or "") + (resume_err or "")
                child_logs.append("[shim-resume]\n" + resume_log)
                epoch_after_drop = int(scalar("SELECT connection_epoch FROM server WHERE id = 'srv_resume';") or "0")
                resume_state = scalar("SELECT state FROM job WHERE id = 'job_shim_resume';")
                next_state = scalar("SELECT state FROM job WHERE id = 'job_shim_next';")
                record(
                    running_seen and resumed_epoch and completed_resume
                    and resume_state == "succeeded"
                    and scalar("SELECT state FROM lease WHERE job_id = 'job_shim_resume' AND attempt = 1;") == "released"
                    and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_shim_resume';") == "1"
                    and scalar("SELECT state || ':' || attempt FROM job_attempt WHERE job_id = 'job_shim_resume';") == "succeeded:1"
                    and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "0",
                    "shim live reconnect resumes running lease after TCP drop and completes job",
                    f"running={running_seen} epoch={epoch_before_drop}->{epoch_after_drop} resume={completed_resume} state={resume_state}",
                )
                record(
                    completed_next and next_state == "succeeded"
                    and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_shim_next';") == "1"
                    and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "0",
                    "shim after resume claims and completes another queued job without slot leak",
                    f"next={completed_next} state={next_state}",
                )
                prep_count = resume_log.count("event=runtime_prepare job=job_shim_resume result=ok")
                start_count = resume_log.count("event=runtime_start job=job_shim_resume result=ok")
                env_prep_count = resume_log.count("event=env_prepare job=job_shim_resume result=ok")
                env_cleanup_count = resume_log.count("event=env_cleanup job=job_shim_resume result=ok")
                idx_drop = resume_log.find("event=disconnect")
                idx_prep2 = resume_log.find("event=runtime_prepare job=job_shim_resume result=ok", idx_drop + 1)
                idx_env2 = resume_log.find("event=env_prepare job=job_shim_resume result=ok", idx_prep2 + 1)
                idx_start2 = resume_log.find("event=runtime_start job=job_shim_resume result=ok", idx_env2 + 1)
                idx_cleanup_first = resume_log.find("event=env_cleanup job=job_shim_resume result=ok")
                record(
                    prep_count == 2 and start_count == 2 and env_prep_count == 2
                    and env_cleanup_count == 2
                    and "event=disconnect" in resume_log and "event=connect result=ok" in resume_log,
                    "shim resumed running lease rebuilds workspace/env and restarts runtime once",
                    f"prepare={prep_count} env={env_prep_count} start={start_count} cleanup={env_cleanup_count}",
                )
                record(
                    idx_drop > 0 and idx_cleanup_first >= 0 and idx_cleanup_first < idx_drop
                    and idx_prep2 > idx_drop and idx_env2 > idx_prep2 and idx_start2 > idx_env2,
                    "reconnect order is disconnect cleanup -> workspace prepare -> env prepare/healthcheck -> runtime start",
                    f"drop={idx_drop} prep2={idx_prep2} env2={idx_env2} start2={idx_start2}",
                )
            except Exception as exc:  # noqa: BLE001
                record(False, "shim live reconnect resumes running lease after TCP drop", str(exc))
            finally:
                if resume_proc is not None and resume_proc.poll() is None:
                    resume_proc.kill()
                    try:
                        out_tail, err_tail = resume_proc.communicate(timeout=3)
                        child_logs.append("[shim-resume-tail]\n" + (out_tail or "") + (err_tail or ""))
                    except Exception:  # noqa: BLE001
                        pass
                resume_proxy.close()

            # Failure on reconnect rebuild: initial env prepare succeeds and server starts the
            # job, TCP drop cleans up and reconnects, second prepare fails -> environment_failed
            # completion with no runtime_start after reconnect and slot/reservation cleanup.
            rebuild_proxy = TcpDropProxy(port)
            rebuild_proc: subprocess.Popen[str] | None = None
            try:
                proxy_port = rebuild_proxy.start()
                seed_job("job_shim_envrebuild", queued_offset=15, provider="stub-provider", model="stub-model",
                         budget_reserve_micro_usd=175)
                rebuild_env = os.environ.copy()
                for key in list(rebuild_env):
                    if key.startswith("WEFT_"):
                        rebuild_env.pop(key, None)
                rebuild_env.update({
                    "WEFT_WORKER_URL": f"ws://{HOST}:{proxy_port}/worker/ws",
                    "WEFT_WORKER_SERVER_ID": "srv_resume",
                    "WEFT_WORKER_CREDENTIAL": CRED_RESUME,
                    "WEFT_WORKER_ID": "worker-env-rebuild",
                    "WEFT_WORKER_VERSION": "0.1.0",
                    "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                    "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                    "WEFT_DEV_LOCAL": "1",
                    "WEFT_WORKER_HEARTBEAT_SECS": "1",
                    "WEFT_WORKER_RENEW_SECS": "1",
                    "WEFT_WORKER_STUB_COMPLETE_AFTER_SECS": "6",
                    "WEFT_WORKER_STUB_ENV_FAIL": "prepare",
                    "WEFT_WORKER_STUB_ENV_FAIL_PREPARE_CALL": "2",
                })
                rebuild_proc = subprocess.Popen([str(shim_bin)], cwd=str(ROOT), env=rebuild_env, text=True,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                rebuild_running = False
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if (scalar("SELECT state FROM job WHERE id = 'job_shim_envrebuild';") == "running"
                            and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_shim_envrebuild' AND state = 'active';") == "1"
                            and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "1"):
                        rebuild_running = True
                        break
                    if rebuild_proc.poll() is not None:
                        break
                    time.sleep(0.05)
                if rebuild_running:
                    rebuild_proxy.drop_all()
                failed_seen = False
                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline:
                    if scalar("SELECT state FROM job WHERE id = 'job_shim_envrebuild';") == "environment_failed":
                        failed_seen = True
                        break
                    if rebuild_proc.poll() is not None:
                        break
                    time.sleep(0.1)
                time.sleep(0.2)
                if rebuild_proc.poll() is None:
                    rebuild_proc.kill()
                rebuild_out, rebuild_err = rebuild_proc.communicate(timeout=5)
                rebuild_log = (rebuild_out or "") + (rebuild_err or "")
                child_logs.append("[shim-env-rebuild]\n" + rebuild_log)
                rebuild_proc = None
                rb_state = scalar(
                    "SELECT state || ':' || coalesce(error_class, '') FROM job WHERE id = 'job_shim_envrebuild';"
                )
                rb_attempt = scalar(
                    "SELECT state || ':' || coalesce(error_class, '') FROM job_attempt "
                    "WHERE job_id = 'job_shim_envrebuild' AND attempt = 1;"
                )
                rb_res = scalar(
                    "SELECT state || ':' || remaining_micro_usd FROM budget_reservation "
                    "WHERE workspace_id = 'ws_a' AND job_id = 'job_shim_envrebuild' ORDER BY id DESC LIMIT 1;"
                )
                record(
                    rebuild_running and failed_seen
                    and rb_state == "environment_failed:environment_failed"
                    and rb_attempt == "environment_failed:environment_failed"
                    and scalar("SELECT state FROM lease WHERE job_id = 'job_shim_envrebuild' AND attempt = 1;") == "released"
                    and scalar("SELECT leased_slots FROM server WHERE id = 'srv_resume';") == "0"
                    and rb_res == "closed:0",
                    "environment failure on reconnect rebuild completes environment_failed and cleans slot/reservation",
                    f"running={rebuild_running} failed={failed_seen} state={rb_state} attempt={rb_attempt} res={rb_res}",
                )
                rb_drop = rebuild_log.find("event=disconnect")
                rb_prep2 = rebuild_log.find("event=runtime_prepare job=job_shim_envrebuild result=ok", rb_drop + 1)
                rb_env_fail = rebuild_log.find("event=env_prepare job=job_shim_envrebuild result=failed", rb_prep2 + 1)
                rb_start1 = rebuild_log.find("event=runtime_start job=job_shim_envrebuild result=ok")
                rb_start2 = rebuild_log.find("event=runtime_start job=job_shim_envrebuild result=ok", rb_start1 + 1)
                record(
                    rb_drop > 0 and rb_start1 >= 0 and rb_start1 < rb_drop
                    and rb_prep2 > rb_drop and rb_env_fail > rb_prep2
                    and rb_start2 < 0
                    and rebuild_log.count("event=runtime_start job=job_shim_envrebuild result=ok") == 1
                    and rebuild_log.count("event=env_prepare job=job_shim_envrebuild result=failed") == 1,
                    "failed rebuild prepares workspace then fails env before runtime start after disconnect",
                    f"drop={rb_drop} prep2={rb_prep2} env_fail={rb_env_fail} start1={rb_start1} start2={rb_start2}",
                )
            except Exception as exc:  # noqa: BLE001
                record(False, "environment failure on reconnect rebuild completes environment_failed", str(exc))
            finally:
                if rebuild_proc is not None and rebuild_proc.poll() is None:
                    rebuild_proc.kill()
                    try:
                        rebuild_proc.communicate(timeout=3)
                    except Exception:  # noqa: BLE001
                        pass
                rebuild_proxy.close()

            # Window A: server applied lease_start (job running) but lease_started reply is
            # swallowed and the link drops; resume must locally start without resending start.
            run_shim_drop_case(
                "drop_lost_lease_started", shim_bin, port,
                "job_shim_drop_started", "job_shim_drop_started_next", "worker-resume-a",
                '"lease_started"', "before", 2, 1,
            )
            # Window B: first drop while running, then swallow the resume lease_acked reply and
            # drop again; resume must still complete with one prepare/start per connection segment.
            run_shim_drop_case(
                "second_drop_before_lease_acked", shim_bin, port,
                "job_shim_drop_acked", "job_shim_drop_acked_next", "worker-resume-b",
                '"lease_acked"', "after_running", 2, 2,
            )

            # --- Injected store_unavailable (one failed DB transaction) ---
            # A single transient store failure at lease_ack, lease_start, lease_complete or
            # lease_renew must NOT wedge the shim: it drops and reconciles via hello_ack.resumed,
            # retries the failed step (completion uses the stored pending outcome without
            # re-running the job), completes the job, releases the slot and claims next work.
            run_shim_store_fault_case(
                "store_unavailable_ack", shim_bin, port,
                "job_shim_fault_ack", "job_shim_fault_ack_next", "worker-fault-ack",
                "ack", "lease",
                "NEW.job_id = 'job_shim_fault_ack' AND NEW.attempt = 1 "
                "AND OLD.acked_at IS NULL AND NEW.acked_at IS NOT NULL",
                1, 1,
            )
            run_shim_store_fault_case(
                "store_unavailable_start", shim_bin, port,
                "job_shim_fault_start", "job_shim_fault_start_next", "worker-fault-start",
                "start", "job",
                "NEW.id = 'job_shim_fault_start' AND OLD.state = 'leased' AND NEW.state = 'running'",
                2, 1,
            )
            run_shim_store_fault_case(
                "store_unavailable_complete", shim_bin, port,
                "job_shim_fault_complete", "job_shim_fault_complete_next", "worker-fault-complete",
                "complete", "job",
                "NEW.id = 'job_shim_fault_complete' AND OLD.state = 'running' AND NEW.state = 'succeeded'",
                1, 1,
            )
            run_shim_store_fault_case(
                "store_unavailable_renew", shim_bin, port,
                "job_shim_fault_renew", "job_shim_fault_renew_next", "worker-fault-renew",
                "renew", "lease",
                "NEW.job_id = 'job_shim_fault_renew' AND NEW.attempt = 1 "
                "AND NEW.expires_at IS DISTINCT FROM OLD.expires_at",
                2, 2, complete_after_secs=3,
            )

            # --- Expiry vs lease_complete concurrency (server->job->lease; no deadlock) ---
            dl_ws: RawWS | None = None
            holder_proc: subprocess.Popen[str] | None = None
            sweep_proc: subprocess.Popen[str] | None = None
            try:
                seed_job("job_dl", workspace="ws_dl", project="proj_dl", repo="repo_dl",
                         provider="stub-provider", model="stub-model")
                dl_ws, ack_dl = hello_session(port, "srv_dl", CRED_DL, "worker-dl", runtime_supported=True)
                epoch_dl = int(ack_dl["connection_epoch"])
                dl_grant = claim(dl_ws, "worker-dl", epoch_dl)
                if not (dl_grant and dl_grant.get("type") == "lease_granted" and dl_grant.get("job_id") == "job_dl"):
                    raise CheckFailure(f"deadlock fixture claim failed: {dl_grant}")
                dl_ws.send_json({"v": 4, "type": "lease_ack", "worker_id": "worker-dl",
                                 "connection_epoch": epoch_dl, "job_id": "job_dl", "attempt": 1})
                _ = dl_ws.recv_json()
                dl_ws.send_json({"v": 4, "type": "lease_start", "worker_id": "worker-dl",
                                 "connection_epoch": epoch_dl, "job_id": "job_dl", "attempt": 1})
                _ = dl_ws.recv_json()
                run_sql("UPDATE lease SET acquired_at = now() - interval '10 seconds', "
                        "expires_at = now() - interval '1 second' "
                        "WHERE workspace_id = 'ws_dl' AND job_id = 'job_dl' AND attempt = 1 AND state = 'active';")
                holder_env = os.environ.copy()
                for key in list(holder_env):
                    if key.startswith("WEFT_"):
                        holder_env.pop(key, None)
                holder_env.update({
                    "WEFT_TEST_DATABASE_URL": url,
                    "WEFT_TEST_SCHEMA": schema,
                    "WEFT_WORKER_SWEEP_WORKSPACE": "ws_dl",
                    "WEFT_WORKER_SCENARIO": "hold_lease",
                    "WEFT_WORKER_LOCK_JOB": "job_dl",
                    "WEFT_WORKER_LOCK_ATTEMPT": "1",
                })
                holder_proc = subprocess.Popen([str(driver_bin)], cwd=str(ROOT), env=holder_env, text=True,
                                               bufsize=1, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE)
                read_stderr_marker(holder_proc, "WORKER_LOCK_READY", 8.0)
                sweep_env = os.environ.copy()
                for key in list(sweep_env):
                    if key.startswith("WEFT_"):
                        sweep_env.pop(key, None)
                sweep_env.update({
                    "WEFT_TEST_DATABASE_URL": url,
                    "WEFT_TEST_SCHEMA": schema,
                    "WEFT_WORKER_SWEEP_WORKSPACE": "ws_dl",
                    "WEFT_WORKER_SCENARIO": "sweep",
                })
                sweep_proc = subprocess.Popen([str(driver_bin)], cwd=str(ROOT), env=sweep_env, text=True,
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                time.sleep(0.5)
                dl_ws.send_json({"v": 4, "type": "lease_complete", "worker_id": "worker-dl",
                                 "connection_epoch": epoch_dl, "job_id": "job_dl", "attempt": 1,
                                 "outcome": "succeeded", "error_class": ""})
                time.sleep(0.3)
                assert holder_proc.stdin is not None
                holder_proc.stdin.write("\n")
                holder_proc.stdin.flush()
                holder_out, holder_err = holder_proc.communicate(timeout=8)
                dl_resp = dl_ws.recv_json(6.0)
                sweep_out, sweep_err = sweep_proc.communicate(timeout=10)
                sweep_rc = sweep_proc.returncode
                sweep_log = (sweep_out or "") + (sweep_err or "")
                record(
                    sweep_rc == 0 and "WORKER_SWEEP applied=1" in sweep_log
                    and scalar("SELECT state || ':' || requeue_count FROM job WHERE id = 'job_dl';") == "queued:1"
                    and scalar("SELECT state FROM lease WHERE job_id = 'job_dl' AND attempt = 1;") == "expired"
                    and scalar("SELECT state || ':' || coalesce(error_class, '') FROM job_attempt WHERE job_id = 'job_dl' AND attempt = 1;") == "timed_out:timeout"
                    and scalar("SELECT leased_slots FROM server WHERE id = 'srv_dl';") == "0",
                    "expiry sweep vs concurrent lease_complete completes without deadlock and releases slot",
                    f"rc={sweep_rc} holder_rc={holder_proc.returncode} log={sweep_log.strip()[-200:]}",
                )
                record(
                    dl_resp is not None and dl_resp.get("type") == "lease_lost"
                    and scalar("SELECT leased_slots FROM server WHERE id = 'srv_dl';") == "0",
                    "concurrent lease_complete after expiry returns lease_lost (no double release)",
                    f"resp={dl_resp} holder={holder_err.strip()[-120:]}",
                )
            except Exception as exc:  # noqa: BLE001
                record(False, "expiry sweep vs concurrent lease_complete completes without deadlock", str(exc))
            finally:
                if dl_ws is not None:
                    dl_ws.close()
                for proc in (holder_proc, sweep_proc):
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                    if proc is not None and proc.stdin is not None:
                        try:
                            proc.stdin.close()
                        except Exception:  # noqa: BLE001
                            pass

            # --- Lease-bound job payload + atomic budget admission (v3) --------
            bgt_caps = default_caps() + [
                {"kind": "provider", "name": "alt-provider", "status": "ready"},
                {"kind": "model", "name": "alt-model", "status": "ready"},
                {"kind": "environment", "name": "node-22", "status": "ready"},
            ]
            ws_b1, ack_b1 = hello_session(port, "srv_bgt1", CRED_BGT1, "worker-bgt1",
                                          runtime_supported=True, caps=bgt_caps)
            epoch_b1 = int(ack_b1["connection_epoch"])

            def create_fixture(tag: str, *, daily_soft=None, daily_hard=None,
                               monthly_soft=None, monthly_hard=None, backstop: bool = True,
                               refs: str = "'{}'::jsonb") -> tuple[str, str, str]:
                proj = f"proj_bgt_{tag}"
                repo = f"repo_bgt_{tag}"
                def n(v):
                    return "NULL" if v is None else str(v)
                caps = f"{n(daily_soft)}, {n(daily_hard)}, {n(monthly_soft)}, {n(monthly_hard)}"
                bs = "'provider_cap', 'placeholder-provider-cap-ref'" if backstop else "NULL, NULL"
                run_sql(
                    f"INSERT INTO repository (id, workspace_id, full_name) VALUES ('{repo}', 'ws_b', 'Weftsh/{tag}'); "
                    f"INSERT INTO project (id, workspace_id, name, daily_soft_micro_usd, daily_hard_micro_usd, "
                    f"monthly_soft_micro_usd, monthly_hard_micro_usd, hard_cap_backstop_mode, hard_cap_backstop_ref, "
                    f"model_credential_refs) VALUES ('{proj}', 'ws_b', 'BGT {tag}', {caps}, {bs}, {refs}); "
                    f"INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('ws_b', '{proj}', '{repo}');"
                )
                return "ws_b", proj, repo

            def send_op(ws: RawWS, worker: str, epoch: int, kind: str, job_id: str, attempt: int,
                        outcome: str = "succeeded", error_class: str = "") -> dict[str, Any] | None:
                frame: dict[str, Any] = {"v": 4, "type": kind, "worker_id": worker,
                                         "connection_epoch": epoch, "job_id": job_id, "attempt": attempt}
                if kind == "lease_complete":
                    frame["outcome"] = outcome
                    frame["error_class"] = error_class
                ws.send_json(frame)
                return ws.recv_json()

            def complete_granted(ws: RawWS, worker: str, epoch: int, job_id: str, attempt: int = 1) -> None:
                send_op(ws, worker, epoch, "lease_ack", job_id, attempt)
                send_op(ws, worker, epoch, "lease_start", job_id, attempt)
                send_op(ws, worker, epoch, "lease_complete", job_id, attempt)

            period_sig_sql = (
                "SELECT coalesce(string_agg(window_kind || ':' || period_start::text || ':' || "
                "reserved_micro_usd || ':' || spent_micro_usd || ':' || has_estimated || ':' || "
                "hard_stop || ':' || gate, ',' ORDER BY window_kind), '') FROM budget_period "
                "WHERE workspace_id = 'ws_b' AND project_id = '{proj}';"
            )

            def blocked_claim_case(name: str, tag: str, *, job_kwargs: dict[str, Any] | None = None,
                                   project_kwargs: dict[str, Any] | None = None, setup_sql: str = "",
                                   expected_reason: str = "budget_blocked") -> None:
                pkw = project_kwargs or {}
                jkw = job_kwargs or {}
                w, proj, repo = create_fixture(tag, **pkw)
                job_id = f"job_{tag}"
                seed_job(job_id, workspace=w, project=proj, repo=repo,
                         provider="stub-provider", model="stub-model", **jkw)
                if setup_sql:
                    run_sql(setup_sql.replace("{proj}", proj))
                before_slots = scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';")
                before_period = scalar(period_sig_sql.format(proj=proj))
                before_job = scalar(f"SELECT state FROM job WHERE id = '{job_id}';")
                resp = claim(ws_b1, "worker-bgt1", epoch_b1)
                after_slots = scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';")
                after_period = scalar(period_sig_sql.format(proj=proj))
                ok = (
                    resp is not None and resp.get("type") == "lease_none"
                    and resp.get("reason") == expected_reason
                    and before_job == "queued"
                    and scalar(f"SELECT state FROM job WHERE id = '{job_id}';") == "queued"
                    and scalar(f"SELECT count(*) FROM lease WHERE job_id = '{job_id}';") == "0"
                    and scalar(f"SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' AND project_id = '{proj}';") == "0"
                    and before_period == after_period and before_slots == after_slots
                    and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = '" + job_id + "';") == "0"
                )
                record(ok, name, f"resp={resp} period={after_period!r} slots={before_slots}->{after_slots}")
                run_sql(f"UPDATE job SET hold = true WHERE id = '{job_id}';")

            # 1-2. Exact v2 lease_granted payload and reservation/lease/period linkage.
            payload_sha = "0123456789abcdef0123456789abcdef01234567"
            payload_hash = "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
            w_payload, proj_payload, repo_payload = create_fixture(
                "payload", daily_hard=1000000, monthly_hard=10000000,
                refs="'{\"gateway\":\"worker:workspace/internal/vercel-ai-gateway\",\"secondary\":\"secret-ref://project/secondary\",\"kms\":\"kms://weft/vercel-key\"}'::jsonb",
            )
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, profile_version, profile_hash, "
                "profile_source, source_commit, trusted, approval_sha, cache_key) "
                f"VALUES ('ws_b', '{proj_payload}', '{repo_payload}', 'node-ts', 'v7', '{payload_hash}', "
                f"'default_branch', '{payload_sha}', true, NULL, '{payload_hash}'); "
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                f"('ws_b', '{proj_payload}', '{repo_payload}', 0, 'kms://weft/env-db'), "
                f"('ws_b', '{proj_payload}', '{repo_payload}', 1, 'secret-ref://repo/build');"
            )
            seed_job(
                "job_payload", workspace="ws_b", project=proj_payload, repo=repo_payload,
                kind="pr", number=7, head_sha=payload_sha, stage="reviewer", from_fork=False,
                release_version="2027.1.0", max_tokens=12345, max_time_seconds=900,
                budget_reserve_micro_usd=777, environment_name="node-22",
                provider="stub-provider", model="stub-model",
                chain=[("stub-provider", "stub-model"), ("alt-provider", "alt-model")],
            )
            payload_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            expected_keys = {
                "v", "type", "job_id", "attempt", "slot_weight", "lease_seconds", "stage",
                "repo_id", "kind", "number", "model", "provider", "head_sha", "from_fork", "release_version",
                "repo_full_name", "default_branch", "model_chain", "budget_reservation_id",
                "budget_amount_micro_usd", "max_tokens", "max_time_seconds", "environment_name",
                "environment_profile_version", "environment_profile_hash",
                "environment_profile_source", "environment_profile_trusted",
                "environment_approval_sha", "environment_secret_refs", "secret_refs",
                "review_token_configured", "qa_token_configured",
            }
            expected_refs = [
                "kms://weft/vercel-key",
                "secret-ref://project/secondary",
                "secret-ref://workspace/qa",
                "secret-ref://workspace/review",
                "worker:workspace/internal/vercel-ai-gateway",
            ]
            payload_ok = (
                isinstance(payload_resp, dict) and set(payload_resp.keys()) == expected_keys
                and payload_resp.get("type") == "lease_granted" and payload_resp.get("v") == 4
                and payload_resp.get("job_id") == "job_payload" and payload_resp.get("attempt") == 1
                and payload_resp.get("slot_weight") == 1 and payload_resp.get("lease_seconds") == 90
                and payload_resp.get("stage") == "reviewer" and payload_resp.get("repo_id") == repo_payload
                and payload_resp.get("kind") == "pr" and payload_resp.get("number") == 7
                and payload_resp.get("model") == "stub-model" and payload_resp.get("provider") == "stub-provider"
                and payload_resp.get("head_sha") == payload_sha
                and payload_resp.get("from_fork") is False
                and payload_resp.get("release_version") == "2027.1.0"
                and payload_resp.get("repo_full_name") == "Weftsh/payload"
                and payload_resp.get("default_branch") == "main"
                and payload_resp.get("model_chain") == [
                    {"provider": "stub-provider", "model": "stub-model"},
                    {"provider": "alt-provider", "model": "alt-model"},
                ]
                and isinstance(payload_resp.get("budget_reservation_id"), int)
                and payload_resp.get("budget_reservation_id") > 0
                and payload_resp.get("budget_amount_micro_usd") == 777
                and payload_resp.get("max_tokens") == 12345
                and payload_resp.get("max_time_seconds") == 900
                and payload_resp.get("environment_name") == "node-22"
                and payload_resp.get("environment_profile_version") == "v7"
                and payload_resp.get("environment_profile_hash") == payload_hash
                and payload_resp.get("environment_profile_source") == "default_branch"
                and payload_resp.get("environment_profile_trusted") is True
                and payload_resp.get("environment_approval_sha") is None
                and payload_resp.get("environment_secret_refs") == [
                    "kms://weft/env-db", "secret-ref://repo/build",
                ]
                and payload_resp.get("secret_refs") == expected_refs
                and payload_resp.get("review_token_configured") is True
                and payload_resp.get("qa_token_configured") is True
            )
            record(payload_ok, "lease_granted v4 carries exact metadata-only job payload",
                   f"resp={payload_resp}")
            payload_res_id = payload_resp.get("budget_reservation_id") if isinstance(payload_resp, dict) else 0
            res_row = scalar(
                "SELECT workspace_id || '|' || project_id || '|' || job_id || '|' || amount_micro_usd || '|' || "
                "remaining_micro_usd || '|' || recorded_micro_usd || '|' || state || '|' || estimated "
                f"FROM budget_reservation WHERE id = {int(payload_res_id or 0)};"
            )
            periods = scalar(
                "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd, ',' ORDER BY window_kind) "
                f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_payload}';"
            )
            lease_link = scalar(
                "SELECT coalesce(budget_reservation_id::text, '') || ':' || state "
                "FROM lease WHERE job_id = 'job_payload';"
            )
            record(
                payload_ok
                and res_row == f"ws_b|{proj_payload}|job_payload|777|777|0|open|false"
                and periods == "daily:777:0,monthly:777:0"
                and lease_link == f"{payload_res_id}:active"
                and scalar("SELECT state FROM job WHERE id = 'job_payload';") == "leased"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';") == "1",
                "claim reserves exact amount atomically and links reservation to lease",
                f"res={res_row} periods={periods} lease={lease_link}",
            )
            complete_granted(ws_b1, "worker-bgt1", epoch_b1, "job_payload")

            # 3. PR head_sha is required at schema level.
            proj_head = "proj_bgt_head"
            run_sql(
                "INSERT INTO repository (id, workspace_id, full_name) VALUES ('repo_bgt_head', 'ws_b', 'Weftsh/head'); "
                "INSERT INTO project (id, workspace_id, name) VALUES ('proj_bgt_head', 'ws_b', 'BGT head'); "
                "INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('ws_b', 'proj_bgt_head', 'repo_bgt_head');"
            )
            head_err = psql.run(
                "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, head_sha) "
                "VALUES ('job_pr_no_sha', 'ws_b', 'proj_bgt_head', 'repo_bgt_head', 'key:pr_no_sha', 'pr', 1, 'reviewer', NULL);",
                check=False,
            )
            record(
                head_err.returncode != 0
                and scalar("SELECT count(*) FROM job WHERE id = 'job_pr_no_sha';") == "0",
                "PR job without head_sha is rejected by schema",
                (head_err.stderr or "").strip()[:120],
            )

            # 4. Old protocol v3, v2 and v1 are rejected as unsupported_version (close 1002) before SQL.
            for old_v in (3, 2, 1):
                epoch_mal_before = scalar("SELECT connection_epoch FROM server WHERE id = 'srv_mal';")
                st_old, _h_old, _b_old, ws_old, _k_old = attempt_handshake(port, "srv_mal", CRED_MAL)
                old_code = None
                old_err = None
                if st_old == 101 and ws_old is not None:
                    ws_old.send_json({**hello_payload(f"worker-v{old_v}"), "v": old_v})
                    old_err = ws_old.recv_json(2.0)
                    old_code = ws_old.recv_until_close(2.0)
                    ws_old.close()
                record(
                    st_old == 101 and old_code == 1002 and old_err is None
                    and scalar("SELECT connection_epoch FROM server WHERE id = 'srv_mal';") == epoch_mal_before,
                    f"old protocol v{old_v} hello rejected with unsupported_version close 1002 without mutation",
                    f"status={st_old} code={old_code} err={old_err} epoch={epoch_mal_before}",
                )

            # 5. lease_none carries bounded reason empty when no job is queued.
            empty_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            record(
                empty_resp is not None and empty_resp.get("type") == "lease_none"
                and empty_resp.get("reason") == "empty",
                "lease_none carries reason empty when nothing is claimable",
                f"resp={empty_resp}",
            )

            # 6. Script stage with empty chain is allowed; model stage empty chain fails closed.
            w_script, proj_script, repo_script = create_fixture("script", daily_hard=100000, monthly_hard=1000000)
            seed_job("job_script", workspace=w_script, project=proj_script, repo=repo_script,
                     stage="merger", chain=[], provider="stub-provider", model="stub-model")
            script_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            record(
                isinstance(script_resp, dict) and script_resp.get("type") == "lease_granted"
                and script_resp.get("job_id") == "job_script" and script_resp.get("stage") == "merger"
                and script_resp.get("model_chain") == [] and script_resp.get("from_fork") is None
                and scalar("SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                           f"AND project_id = '{proj_script}' AND state = 'open';") == "1",
                "script stage job claims with empty model chain",
                f"resp={script_resp}",
            )
            complete_granted(ws_b1, "worker-bgt1", epoch_b1, "job_script")

            # 6b. lease_granted carries head-bound PR fork status; non-PR and unclassified are null.
            w_fork, proj_fork, repo_fork = create_fixture("fork", daily_hard=100000, monthly_hard=1000000)
            pr_sha = "a" * 40
            seed_job("job_pr_fork", workspace=w_fork, project=proj_fork, repo=repo_fork,
                     kind="pr", number=2, head_sha=pr_sha, from_fork=True,
                     provider="stub-provider", model="stub-model")
            fork_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            record(
                isinstance(fork_resp, dict) and fork_resp.get("type") == "lease_granted"
                and fork_resp.get("job_id") == "job_pr_fork" and fork_resp.get("from_fork") is True
                and fork_resp.get("head_sha") == pr_sha,
                "lease_granted carries fork status true for a PR job",
                f"resp={fork_resp}",
            )
            complete_granted(ws_b1, "worker-bgt1", epoch_b1, "job_pr_fork")
            seed_job("job_pr_same", workspace=w_fork, project=proj_fork, repo=repo_fork,
                     kind="pr", number=3, head_sha=pr_sha, from_fork=False,
                     provider="stub-provider", model="stub-model")
            same_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            record(
                isinstance(same_resp, dict) and same_resp.get("type") == "lease_granted"
                and same_resp.get("job_id") == "job_pr_same" and same_resp.get("from_fork") is False,
                "lease_granted carries fork status false for a same-repo PR job",
                f"resp={same_resp}",
            )
            complete_granted(ws_b1, "worker-bgt1", epoch_b1, "job_pr_same")
            seed_job("job_pr_unclassified", workspace=w_fork, project=proj_fork, repo=repo_fork,
                     kind="pr", number=4, head_sha=pr_sha, from_fork=None,
                     provider="stub-provider", model="stub-model")
            unclassified_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            record(
                isinstance(unclassified_resp, dict)
                and unclassified_resp.get("type") == "lease_granted"
                and unclassified_resp.get("job_id") == "job_pr_unclassified"
                and unclassified_resp.get("from_fork") is None,
                "lease_granted leaves fork status null for an unclassified PR job",
                f"resp={unclassified_resp}",
            )
            complete_granted(ws_b1, "worker-bgt1", epoch_b1, "job_pr_unclassified")

            blocked_claim_case(
                "model stage with empty chain blocks claim without lease/slot/budget mutation",
                "nochain", job_kwargs={"chain": []}, project_kwargs={"daily_hard": 100000, "monthly_hard": 1000000},
                expected_reason="empty",
            )

            # 7. Invalid project model credential ref fails closed and never reaches wire.
            w_refbad, proj_refbad, repo_refbad = create_fixture(
                "refbad", daily_hard=100000, monthly_hard=1000000,
                refs=("'{\"gateway\":\"" + RAW_REF_SENTINEL + "\",\"secondary\":\"" + RAW_REF_SENTINEL_SECRETREF + "\"}'::jsonb"),
            )
            seed_job("job_refbad", workspace=w_refbad, project=proj_refbad, repo=repo_refbad,
                     provider="stub-provider", model="stub-model")
            refbad_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            record(
                refbad_resp is not None and refbad_resp.get("type") == "lease_none"
                and refbad_resp.get("reason") == "empty"
                and RAW_REF_SENTINEL not in json.dumps(refbad_resp)
                and RAW_REF_SENTINEL_SECRETREF not in json.dumps(refbad_resp)
                and scalar("SELECT state FROM job WHERE id = 'job_refbad';") == "queued"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_refbad';") == "0"
                and scalar("SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                           f"AND project_id = '{proj_refbad}';") == "0",
                "invalid/raw project model reference fails closed without wire leak",
                f"resp={refbad_resp}",
            )
            run_sql(f"UPDATE job SET hold = true WHERE id = 'job_refbad'; "
                    f"UPDATE project SET model_credential_refs = '{{}}'::jsonb WHERE id = '{proj_refbad}';")

            # 8. Invalid workspace token ref sentinel fails closed; no boolean changes.
            run_sql(
                "UPDATE workspace SET review_token_ref = '" + RAW_REF_SENTINEL + "', "
                "qa_token_ref = '" + RAW_REF_SENTINEL_SECRETREF + "' WHERE id = 'ws_b';"
            )
            w_wref, proj_wref, repo_wref = create_fixture("wref", daily_hard=100000, monthly_hard=1000000)
            seed_job("job_wref", workspace=w_wref, project=proj_wref, repo=repo_wref,
                     provider="stub-provider", model="stub-model")
            wref_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            record(
                wref_resp is not None and wref_resp.get("type") == "lease_none"
                and wref_resp.get("reason") == "empty"
                and RAW_REF_SENTINEL not in json.dumps(wref_resp)
                and RAW_REF_SENTINEL_SECRETREF not in json.dumps(wref_resp)
                and scalar("SELECT state FROM job WHERE id = 'job_wref';") == "queued"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_wref';") == "0",
                "raw workspace token reference sentinel fails closed and is not echoed",
                f"resp={wref_resp}",
            )
            run_sql(
                "UPDATE workspace SET review_token_ref = 'secret-ref://workspace/review', "
                "qa_token_ref = 'secret-ref://workspace/qa' WHERE id = 'ws_b'; "
                "UPDATE job SET hold = true WHERE id = 'job_wref';"
            )

            # 9-14. Budget admission blocks: soft pause, hard stop, missing backstop,
            # missing token/time caps, missing estimate.
            paused_periods = (
                "INSERT INTO budget_period (workspace_id, project_id, window_kind, period_start, "
                "soft_cap_micro_usd, hard_cap_micro_usd, reserved_micro_usd, spent_micro_usd, overrun_micro_usd, "
                "has_estimated, hard_stop, gate) VALUES "
                "('ws_b', '{proj}', 'daily', current_date, 500, 1000, 0, 0, 0, false, false, 'paused'), "
                "('ws_b', '{proj}', 'monthly', date_trunc('month', current_date)::date, 10000, 20000, 0, 0, 0, false, false, 'clear');"
            )
            hard_periods = (
                "INSERT INTO budget_period (workspace_id, project_id, window_kind, period_start, "
                "soft_cap_micro_usd, hard_cap_micro_usd, reserved_micro_usd, spent_micro_usd, overrun_micro_usd, "
                "has_estimated, hard_stop, gate) VALUES "
                "('ws_b', '{proj}', 'daily', current_date, 500, 1000, 0, 0, 0, false, true, 'clear'), "
                "('ws_b', '{proj}', 'monthly', date_trunc('month', current_date)::date, 10000, 20000, 0, 0, 0, false, false, 'clear');"
            )
            blocked_claim_case(
                "soft-paused project blocks claim with zero lease/slot/budget mutation",
                "soft", project_kwargs={"daily_soft": 500, "daily_hard": 1000, "monthly_soft": 10000, "monthly_hard": 20000},
                setup_sql=paused_periods,
            )
            blocked_claim_case(
                "hard-stopped project blocks claim with zero lease/slot/budget mutation",
                "hard", project_kwargs={"daily_soft": 500, "daily_hard": 1000, "monthly_soft": 10000, "monthly_hard": 20000},
                setup_sql=hard_periods,
            )
            blocked_claim_case(
                "hard-cap project without backstop blocks claim with zero budget mutation",
                "noback", job_kwargs={}, project_kwargs={"daily_hard": 1000, "monthly_hard": 2000, "backstop": False},
            )
            blocked_claim_case(
                "job missing max_tokens blocks claim with zero budget mutation",
                "notok", job_kwargs={"max_tokens": None}, project_kwargs={"daily_hard": 100000, "monthly_hard": 1000000},
            )
            blocked_claim_case(
                "job missing max_time_seconds blocks claim with zero budget mutation",
                "notime", job_kwargs={"max_time_seconds": None}, project_kwargs={"daily_hard": 100000, "monthly_hard": 1000000},
            )
            blocked_claim_case(
                "job missing budget estimate blocks claim with zero budget mutation",
                "noest", job_kwargs={"budget_reserve_micro_usd": None},
                project_kwargs={"daily_hard": 100000, "monthly_hard": 1000000},
            )
            overcap_periods = (
                "INSERT INTO budget_period (workspace_id, project_id, window_kind, period_start, "
                "soft_cap_micro_usd, hard_cap_micro_usd, reserved_micro_usd, spent_micro_usd, overrun_micro_usd, "
                "has_estimated, hard_stop, gate) VALUES "
                "('ws_b', '{proj}', 'daily', current_date, NULL, 500, 0, 500, 0, false, false, 'clear'), "
                "('ws_b', '{proj}', 'monthly', date_trunc('month', current_date)::date, NULL, 1000, 0, 0, 0, false, false, 'clear');"
            )
            blocked_claim_case(
                "daily hard cap would be exceeded: claim blocks with zero budget mutation",
                "overcap", project_kwargs={"daily_hard": 500, "monthly_hard": 1000},
                setup_sql=overcap_periods,
            )
            blocked_claim_case(
                "duplicate model chain entries fail closed without lease/slot/budget mutation",
                "dupchain",
                job_kwargs={"chain": [("stub-provider", "stub-model"), ("stub-provider", "stub-model")]},
                project_kwargs={"daily_hard": 100000, "monthly_hard": 1000000},
                expected_reason="empty",
            )
            blocked_claim_case(
                "model chain with no entry ready on both provider and model blocks claim",
                "chaincap",
                job_kwargs={"chain": [("stub-provider", "missing-model"), ("missing-provider", "stub-model")]},
                project_kwargs={"daily_hard": 100000, "monthly_hard": 1000000},
                expected_reason="empty",
            )

            # 15-16. Environment capability gating and env metadata in grant.
            w_env, proj_env, repo_env = create_fixture("env", daily_hard=100000, monthly_hard=1000000)
            env_hash = "1111111111111111111111111111111111111111111111111111111111111111"
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, profile_version, profile_hash, "
                "profile_source, trusted) "
                f"VALUES ('ws_b', '{proj_env}', '{repo_env}', 'node-env', 'env-v2', '{env_hash}', 'default_branch', true);"
            )
            seed_job("job_env", workspace=w_env, project=proj_env, repo=repo_env,
                     provider="stub-provider", model="stub-model", environment_name="env-node")
            ws_b2, ack_b2 = hello_session(port, "srv_bgt2", CRED_BGT2, "worker-bgt2", runtime_supported=True)
            epoch_b2 = int(ack_b2["connection_epoch"])
            env_blocked = claim(ws_b2, "worker-bgt2", epoch_b2)
            record(
                env_blocked is not None and env_blocked.get("type") == "lease_none"
                and env_blocked.get("reason") == "empty"
                and scalar("SELECT state FROM job WHERE id = 'job_env';") == "queued"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_env';") == "0",
                "job environment capability missing on server blocks claim",
                f"resp={env_blocked}",
            )
            ws_b2.close()
            not_ready_caps = default_caps() + [{"kind": "environment", "name": "env-node", "status": "rate_limited"}]
            ws_b2, ack_b2 = hello_session(port, "srv_bgt2", CRED_BGT2, "worker-bgt2",
                                          runtime_supported=True, caps=not_ready_caps)
            epoch_b2 = int(ack_b2["connection_epoch"])
            env_not_ready = claim(ws_b2, "worker-bgt2", epoch_b2)
            record(
                env_not_ready is not None and env_not_ready.get("type") == "lease_none"
                and env_not_ready.get("reason") == "empty"
                and scalar("SELECT state FROM job WHERE id = 'job_env';") == "queued"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_env';") == "0",
                "non-ready environment capability blocks claim",
                f"resp={env_not_ready}",
            )
            ws_b2.close()
            env_caps = default_caps() + [{"kind": "environment", "name": "env-node", "status": "ready"}]
            ws_b2, ack_b2 = hello_session(port, "srv_bgt2", CRED_BGT2, "worker-bgt2",
                                          runtime_supported=True, caps=env_caps)
            epoch_b2 = int(ack_b2["connection_epoch"])
            env_grant = claim(ws_b2, "worker-bgt2", epoch_b2)
            record(
                isinstance(env_grant, dict) and env_grant.get("type") == "lease_granted"
                and env_grant.get("job_id") == "job_env"
                and env_grant.get("environment_name") == "env-node"
                and env_grant.get("environment_profile_version") == "env-v2"
                and env_grant.get("environment_profile_hash") == env_hash
                and env_grant.get("environment_profile_source") == "default_branch"
                and env_grant.get("environment_profile_trusted") is True
                and env_grant.get("environment_approval_sha") is None
                and env_grant.get("environment_secret_refs") == [],
                "environment capability ready grants env name/profile metadata",
                f"resp={env_grant}",
            )
            complete_granted(ws_b2, "worker-bgt2", epoch_b2, "job_env")

            # 17-18. Completion closes/releases remainder exactly once; replay idempotent.
            w_comp, proj_comp, repo_comp = create_fixture("comp", daily_hard=100000, monthly_hard=1000000)
            seed_job("job_comp", workspace=w_comp, project=proj_comp, repo=repo_comp,
                     provider="stub-provider", model="stub-model", budget_reserve_micro_usd=500)
            comp_grant = claim(ws_b1, "worker-bgt1", epoch_b1)
            comp_res = comp_grant.get("budget_reservation_id") if isinstance(comp_grant, dict) else 0
            complete_granted(ws_b1, "worker-bgt1", epoch_b1, "job_comp")
            comp_res_row = scalar(
                "SELECT amount_micro_usd || ':' || remaining_micro_usd || ':' || recorded_micro_usd || ':' || "
                "state || ':' || estimated FROM budget_reservation "
                f"WHERE workspace_id = 'ws_b' AND project_id = '{proj_comp}' AND id = {int(comp_res or 0)};"
            )
            comp_periods = scalar(
                "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd || ':' || has_estimated, ',' ORDER BY window_kind) "
                f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_comp}';"
            )
            record(
                isinstance(comp_grant, dict) and comp_grant.get("type") == "lease_granted"
                and comp_res_row == "500:0:0:closed:false"
                and comp_periods == "daily:0:0:false,monthly:0:0:false"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_comp' AND attempt = 1;") == "released"
                and scalar("SELECT budget_reservation_id FROM lease WHERE job_id = 'job_comp' AND attempt = 1;") == str(comp_res)
                and scalar("SELECT state FROM job WHERE id = 'job_comp';") == "succeeded"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';") == "0",
                "lease completion closes reservation and releases remainder once",
                f"res={comp_res_row} periods={comp_periods}",
            )
            comp_closed_at = scalar(
                f"SELECT closed_at::text FROM budget_reservation WHERE workspace_id = 'ws_b' AND id = {int(comp_res or 0)};"
            )
            replay = send_op(ws_b1, "worker-bgt1", epoch_b1, "lease_complete", "job_comp", 1, "succeeded")
            record(
                replay is not None and replay.get("type") == "lease_completed"
                and replay.get("idempotent") is True
                and scalar(
                    "SELECT amount_micro_usd || ':' || remaining_micro_usd || ':' || state || ':' || "
                    "closed_at::text FROM budget_reservation "
                    f"WHERE workspace_id = 'ws_b' AND id = {int(comp_res or 0)};"
                ) == f"500:0:closed:{comp_closed_at}"
                and scalar(
                    "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd, ',' ORDER BY window_kind) "
                    f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_comp}';"
                ) == "daily:0:0,monthly:0:0",
                "idempotent completion replay does not close/release reservation twice",
                f"resp={replay}",
            )
            w_cf, proj_cf, repo_cf = create_fixture("compfail", daily_hard=100000, monthly_hard=1000000)
            seed_job("job_compfail", workspace=w_cf, project=proj_cf, repo=repo_cf,
                     provider="stub-provider", model="stub-model", budget_reserve_micro_usd=350)
            cf_grant = claim(ws_b1, "worker-bgt1", epoch_b1)
            send_op(ws_b1, "worker-bgt1", epoch_b1, "lease_ack", "job_compfail", 1)
            send_op(ws_b1, "worker-bgt1", epoch_b1, "lease_start", "job_compfail", 1)
            cf_resp = send_op(ws_b1, "worker-bgt1", epoch_b1, "lease_complete", "job_compfail", 1, "failed")
            record(
                isinstance(cf_grant, dict) and cf_grant.get("type") == "lease_granted"
                and cf_resp is not None and cf_resp.get("type") == "lease_completed"
                and scalar(
                    "SELECT state || ':' || remaining_micro_usd FROM budget_reservation "
                    f"WHERE workspace_id = 'ws_b' AND project_id = '{proj_cf}' AND job_id = 'job_compfail';"
                ) == "closed:0"
                and scalar(
                    "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd, ',' ORDER BY window_kind) "
                    f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_cf}';"
                ) == "daily:0:0,monthly:0:0"
                and scalar("SELECT state FROM job WHERE id = 'job_compfail';") == "failed",
                "failed completion also closes reservation and releases remainder",
                f"resp={cf_resp}",
            )

            # 19-22. Expiry: unstarted releases; requeue creates a new reservation (no
            # duplicate open); expired running settles estimated exactly once.
            w_exp, proj_exp, repo_exp = create_fixture("exp", daily_hard=100000, monthly_hard=1000000)
            seed_job("job_exp", workspace=w_exp, project=proj_exp, repo=repo_exp,
                     provider="stub-provider", model="stub-model", budget_reserve_micro_usd=400)
            exp_grant = claim(ws_b1, "worker-bgt1", epoch_b1)
            exp_res = exp_grant.get("budget_reservation_id") if isinstance(exp_grant, dict) else 0
            run_sql("UPDATE lease SET acquired_at = now() - interval '10 seconds', expires_at = now() - interval '1 second' "
                    "WHERE job_id = 'job_exp' AND state = 'active';")
            exp_sweep1 = sweep("ws_b")
            exp_closed = scalar(
                "SELECT amount_micro_usd || ':' || remaining_micro_usd || ':' || recorded_micro_usd || ':' || "
                "state || ':' || estimated FROM budget_reservation "
                f"WHERE workspace_id = 'ws_b' AND id = {int(exp_res or 0)};"
            )
            exp_periods = scalar(
                "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd || ':' || has_estimated, ',' ORDER BY window_kind) "
                f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_exp}';"
            )
            record(
                exp_sweep1 >= 1
                and scalar("SELECT state || ':' || requeue_count FROM job WHERE id = 'job_exp';") == "queued:1"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_exp' AND attempt = 1;") == "expired"
                and exp_closed == "400:0:0:closed:false"
                and exp_periods == "daily:0:0:false,monthly:0:0:false"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';") == "0",
                "expired unstarted lease releases reservation without estimated spend",
                f"res={exp_closed} periods={exp_periods}",
            )
            exp_grant2 = claim(ws_b1, "worker-bgt1", epoch_b1)
            exp_res2 = exp_grant2.get("budget_reservation_id") if isinstance(exp_grant2, dict) else 0
            open_for_job = scalar(
                "SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                f"AND project_id = '{proj_exp}' AND job_id = 'job_exp' AND state = 'open';"
            )
            record(
                isinstance(exp_grant2, dict) and exp_grant2.get("type") == "lease_granted"
                and exp_grant2.get("job_id") == "job_exp" and exp_grant2.get("attempt") == 2
                and exp_res2 != exp_res and int(exp_res2 or 0) > 0
                and open_for_job == "1"
                and scalar("SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                           f"AND project_id = '{proj_exp}' AND job_id = 'job_exp' AND state = 'closed';") == "1"
                and scalar("SELECT string_agg(window_kind || ':' || reserved_micro_usd, ',' ORDER BY window_kind) "
                           f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_exp}';") == "daily:400,monthly:400",
                "requeued claim creates new reservation with no duplicate open reservation",
                f"first={exp_res} second={exp_res2} open={open_for_job}",
            )
            send_op(ws_b1, "worker-bgt1", epoch_b1, "lease_ack", "job_exp", 2)
            send_op(ws_b1, "worker-bgt1", epoch_b1, "lease_start", "job_exp", 2)
            run_sql("UPDATE lease SET acquired_at = now() - interval '10 seconds', expires_at = now() - interval '1 second' "
                    "WHERE job_id = 'job_exp' AND state = 'active' AND attempt = 2;")
            exp_sweep2 = sweep("ws_b")
            exp_settled = scalar(
                "SELECT amount_micro_usd || ':' || remaining_micro_usd || ':' || recorded_micro_usd || ':' || "
                "state || ':' || estimated FROM budget_reservation "
                f"WHERE workspace_id = 'ws_b' AND id = {int(exp_res2 or 0)};"
            )
            exp_periods2 = scalar(
                "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd || ':' || has_estimated, ',' ORDER BY window_kind) "
                f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_exp}';"
            )
            record(
                exp_sweep2 >= 1
                and scalar("SELECT state || ':' || requeue_count FROM job WHERE id = 'job_exp';") == "timed_out:1"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_exp' AND attempt = 2;") == "expired"
                and exp_settled == "400:0:400:settled:true"
                and exp_periods2 == "daily:0:400:true,monthly:0:400:true"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';") == "0",
                "expired running lease settles remainder as estimated exactly once",
                f"res={exp_settled} periods={exp_periods2}",
            )
            exp_sweep3 = sweep("ws_b")
            record(
                exp_sweep3 == 0
                and scalar(
                    "SELECT remaining_micro_usd || ':' || recorded_micro_usd || ':' || state || ':' || estimated "
                    f"FROM budget_reservation WHERE workspace_id = 'ws_b' AND id = {int(exp_res2 or 0)};"
                ) == "0:400:settled:true"
                and scalar(
                    "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd || ':' || has_estimated, ',' ORDER BY window_kind) "
                    f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_exp}';"
                ) == "daily:0:400:true,monthly:0:400:true",
                "repeat expiry sweep does not settle or release again",
                f"applied={exp_sweep3}",
            )

            # 23. Rollback on failed lease insert leaves no orphan reservation/period mutation.
            w_rb, proj_rb, repo_rb = create_fixture("rb", daily_hard=100000, monthly_hard=1000000)
            seed_job("job_rb", workspace=w_rb, project=proj_rb, repo=repo_rb,
                     provider="stub-provider", model="stub-model", budget_reserve_micro_usd=300)
            rb_seq = "fault_seq_rb_lease"
            rb_fn = "fault_fn_rb_lease"
            rb_trg = "fault_trg_rb_lease"
            run_sql(
                f"CREATE SEQUENCE {rb_seq}; "
                f"CREATE FUNCTION {rb_fn}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN IF nextval('\"{schema}\".{rb_seq}'::regclass) = 1 THEN "
                f"RAISE EXCEPTION 'injected lease insert fault'; END IF; RETURN NEW; END $$; "
                f"CREATE TRIGGER {rb_trg} BEFORE INSERT ON lease FOR EACH ROW "
                f"WHEN (NEW.job_id = 'job_rb') EXECUTE FUNCTION {rb_fn}();"
            )
            rb_before_slots = scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';")
            rb_resp = claim(ws_b1, "worker-bgt1", epoch_b1)
            rb_fault_state = scalar(f'SELECT is_called::text || \':\' || last_value::text FROM "{schema}".{rb_seq};')
            record(
                rb_resp is not None and rb_resp.get("type") == "error"
                and rb_resp.get("code") == "store_unavailable"
                and rb_fault_state.startswith("true:")
                and scalar("SELECT state FROM job WHERE id = 'job_rb';") == "queued"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_rb';") == "0"
                and scalar("SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                           f"AND project_id = '{proj_rb}';") == "0"
                and scalar(period_sig_sql.format(proj=proj_rb)) == ""
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt1';") == rb_before_slots,
                "failed lease insert rolls back budget reservation and period mutation",
                f"resp={rb_resp} fault={rb_fault_state}",
            )
            run_sql(f"DROP TRIGGER {rb_trg} ON lease; DROP FUNCTION {rb_fn}(); DROP SEQUENCE {rb_seq}; "
                    "UPDATE job SET hold = true WHERE id = 'job_rb';")

            # 24-25. Concurrent claims serialize budget admission on the project row.
            w_conc, proj_conc, repo_conc = create_fixture("conc", daily_hard=1000, monthly_hard=10000)
            seed_job("job_conc_a", workspace=w_conc, project=proj_conc, repo=repo_conc,
                     queued_offset=1, budget_reserve_micro_usd=600,
                     provider="stub-provider", model="stub-model")
            seed_job("job_conc_b", workspace=w_conc, project=proj_conc, repo=repo_conc,
                     queued_offset=2, budget_reserve_micro_usd=600,
                     provider="stub-provider", model="stub-model")
            ws_conc1, ack_conc1 = hello_session(port, "srv_bgt1", CRED_BGT1, "worker-conc1", runtime_supported=True)
            ws_conc2, ack_conc2 = hello_session(port, "srv_bgt2", CRED_BGT2, "worker-conc2", runtime_supported=True)
            conc_results: list[dict[str, Any] | None] = [None, None]
            def conc_claim(idx: int, ws: RawWS, worker: str, epoch: int) -> None:
                try:
                    conc_results[idx] = claim(ws, worker, epoch)
                except Exception:  # noqa: BLE001
                    conc_results[idx] = None
            ct1 = threading.Thread(target=conc_claim, args=(0, ws_conc1, "worker-conc1", int(ack_conc1["connection_epoch"])))
            ct2 = threading.Thread(target=conc_claim, args=(1, ws_conc2, "worker-conc2", int(ack_conc2["connection_epoch"])))
            ct1.start(); ct2.start(); ct1.join(5); ct2.join(5)
            granted = [r for r in conc_results if r and r.get("type") == "lease_granted"]
            blocked = [r for r in conc_results if r and r.get("type") == "lease_none" and r.get("reason") == "budget_blocked"]
            record(
                len(granted) == 1 and len(blocked) == 1
                and scalar(f"SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                           f"AND project_id = '{proj_conc}' AND state = 'open';") == "1"
                and scalar(f"SELECT sum(amount_micro_usd) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                           f"AND project_id = '{proj_conc}' AND state = 'open';") == "600"
                and scalar(f"SELECT string_agg(window_kind || ':' || reserved_micro_usd, ',' ORDER BY window_kind) "
                           f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_conc}';") == "daily:600,monthly:600"
                and scalar(f"SELECT count(*) FROM job WHERE workspace_id = 'ws_b' AND project_id = '{proj_conc}' AND state = 'queued';") == "1",
                "concurrent claims serialize budget reservation to exactly one grant",
                f"results={conc_results}",
            )
            granted_job = granted[0].get("job_id") if granted else ""
            granted_res = granted[0].get("budget_reservation_id") if granted else 0
            record(
                len(granted) == 1
                and scalar(
                    "SELECT coalesce(sum(leased_slots),0) FROM server WHERE id IN ('srv_bgt1','srv_bgt2');"
                ) == "1"
                and scalar(
                    "SELECT state || ':' || budget_reservation_id FROM lease "
                    f"WHERE workspace_id = 'ws_b' AND job_id = '{granted_job}' AND state = 'active';"
                ) == f"active:{granted_res}"
                and scalar(
                    f"SELECT count(*) FROM lease WHERE workspace_id = 'ws_b' AND job_id IN ('job_conc_a','job_conc_b') AND state = 'active';"
                ) == "1",
                "budget-blocked concurrent claim leaves no lease/slot and links winning lease",
                f"granted={granted_job} res={granted_res}",
            )
            ws_conc1.close(); ws_conc2.close()

            # --- Skip over-budget candidates; any ready chain entry (ADR-0029) ---
            ws_sk, ack_sk = hello_session(port, "srv_bgt1", CRED_BGT1, "worker-skip",
                                          runtime_supported=True, caps=bgt_caps)
            epoch_sk = int(ack_sk["connection_epoch"])
            # After hello: it expires the previous section's lease, which requeues that job.
            run_sql("UPDATE job SET hold = true WHERE workspace_id = 'ws_b';")

            def sk_job(job_id: str, proj: str, repo: str, *, age: int, amount: int | None = 100,
                       **kwargs: Any) -> None:
                seed_job(job_id, workspace="ws_b", project=proj, repo=repo, queued_offset=age,
                         budget_reserve_micro_usd=amount, **kwargs)

            def untouched(*projects: str) -> bool:
                names = ",".join(f"'{p}'" for p in projects)
                return all(scalar(sql) == "0" for sql in (
                    f"SELECT count(*) FROM lease WHERE project_id IN ({names});",
                    f"SELECT count(*) FROM budget_reservation WHERE project_id IN ({names});",
                    f"SELECT count(*) FROM budget_period WHERE project_id IN ({names});",
                    f"SELECT count(*) FROM job_attempt WHERE project_id IN ({names});",
                    f"SELECT count(*) FROM job WHERE project_id IN ({names}) AND state <> 'queued';",
                ))

            def slots_of(server_id: str) -> int:
                return int(scalar(f"SELECT leased_slots FROM server WHERE id = '{server_id}';"))

            def hold_ws_b() -> None:
                run_sql("UPDATE job SET hold = true WHERE workspace_id = 'ws_b' AND state = 'queued';")

            _w, proj_hb, repo_hb = create_fixture("skiphead", daily_hard=50, monthly_hard=1000000)
            _w, proj_ok, repo_ok = create_fixture("skipok", daily_hard=1000000, monthly_hard=10000000)
            sk_job("job_skip_head", proj_hb, repo_hb, age=50, priority="urgent")
            sk_job("job_skip_ok", proj_ok, repo_ok, age=1)
            before = slots_of("srv_bgt1")
            resp = claim(ws_sk, "worker-skip", epoch_sk) or {}
            record(
                resp.get("type") == "lease_granted" and resp.get("job_id") == "job_skip_ok"
                and untouched(proj_hb) and slots_of("srv_bgt1") == before + 1,
                "over-budget head job is skipped and does not block another project",
                f"resp={resp}",
            )
            complete_granted(ws_sk, "worker-skip", epoch_sk, "job_skip_ok")

            _w, proj_nc, repo_nc = create_fixture("skipnocap", daily_hard=1000000, monthly_hard=10000000)
            sk_job("job_skip_nocap", proj_nc, repo_nc, age=40, amount=None, stage="merger",
                   provider="stub-provider", model="stub-model", insert_chain=False)
            before = slots_of("srv_bgt1")
            resp = claim(ws_sk, "worker-skip", epoch_sk) or {}
            record(
                resp.get("type") == "lease_none" and resp.get("reason") == "budget_blocked"
                and untouched(proj_hb, proj_nc) and slots_of("srv_bgt1") == before,
                "claim with only budget-blocked candidates answers budget_blocked with no mutation",
                f"resp={resp}",
            )

            sk_job("job_skip_normal", proj_ok, repo_ok, age=30)
            sk_job("job_skip_urgent", proj_ok, repo_ok, age=2, priority="urgent")
            resp = claim(ws_sk, "worker-skip", epoch_sk) or {}
            record(
                resp.get("job_id") == "job_skip_urgent" and untouched(proj_hb, proj_nc),
                "urgent claimable job still wins over an older normal one behind a blocked head",
                f"resp={resp}",
            )
            complete_granted(ws_sk, "worker-skip", epoch_sk, "job_skip_urgent")
            hold_ws_b()

            # A paused project's backlog (more jobs than the candidate bound) costs one candidate.
            _w, proj_bl, repo_bl = create_fixture("skipbacklog", daily_hard=200, monthly_hard=1000000)
            for i in range(40):
                sk_job(f"job_backlog_{i:02d}", proj_bl, repo_bl, age=500 - i, amount=300)
            sk_job("job_backlog_small", proj_bl, repo_bl, age=20, amount=150)
            resp = claim(ws_sk, "worker-skip", epoch_sk) or {}
            record(
                resp.get("job_id") == "job_backlog_small"
                and scalar(f"SELECT count(*) FROM lease WHERE project_id = '{proj_bl}';") == "1",
                "a blocked backlog does not use up the bound, and a smaller request of that project still fits",
                f"resp={resp}",
            )
            complete_granted(ws_sk, "worker-skip", epoch_sk, "job_backlog_small")
            hold_ws_b()

            # The bound: 32 blocked projects ahead of a claimable job.
            bound_projects = []
            for i in range(32):
                _w, proj_b, repo_b = create_fixture(f"bound{i:02d}", daily_hard=50, monthly_hard=1000000)
                sk_job(f"job_bound_{i:02d}", proj_b, repo_b, age=500 - i)
                bound_projects.append(proj_b)
            sk_job("job_bound_ok", proj_ok, repo_ok, age=1)
            resp = claim(ws_sk, "worker-skip", epoch_sk) or {}
            record(
                resp.get("type") == "lease_none" and resp.get("reason") == "budget_blocked"
                and untouched(*bound_projects)
                and scalar("SELECT state FROM job WHERE id = 'job_bound_ok';") == "queued",
                "claim examines at most 32 candidates",
                f"resp={resp}",
            )
            run_sql("UPDATE job SET hold = true WHERE id = 'job_bound_00';")
            resp = claim(ws_sk, "worker-skip", epoch_sk) or {}
            record(
                resp.get("job_id") == "job_bound_ok",
                "the 32nd candidate is still examined",
                f"resp={resp}",
            )
            complete_granted(ws_sk, "worker-skip", epoch_sk, "job_bound_ok")
            hold_ws_b()

            # Any one chain entry with provider and model ready; the grant carries only those.
            _w, proj_ch, repo_ch = create_fixture("anyentry", daily_hard=1000000, monthly_hard=10000000)
            sk_job("job_anyentry", proj_ch, repo_ch, age=1, chain=[
                ("missing-provider", "missing-model"), ("stub-provider", "stub-model"),
                ("stub-provider", "missing-model"), ("missing-provider", "alt-model"),
                ("alt-provider", "alt-model")])
            resp = claim(ws_sk, "worker-skip", epoch_sk) or {}
            record(
                resp.get("type") == "lease_granted" and resp.get("job_id") == "job_anyentry"
                and resp.get("model_chain") == [
                    {"provider": "stub-provider", "model": "stub-model"},
                    {"provider": "alt-provider", "model": "alt-model"}]
                and scalar("SELECT count(*) FROM job_model_chain WHERE job_id = 'job_anyentry';") == "5",
                "one ready chain entry claims and the grant carries only ready entries in order",
                f"resp={resp}",
            )
            complete_granted(ws_sk, "worker-skip", epoch_sk, "job_anyentry")

            # A skipped candidate's job and project locks are released while the scan goes on.
            _w, proj_lk, repo_lk = create_fixture("locknext", daily_hard=1000000, monthly_hard=10000000)
            sk_job("job_lock_blocked", proj_hb, repo_hb, age=60)
            sk_job("job_lock_next", proj_lk, repo_lk, age=1)
            assert psql is not None
            holder = threading.Thread(target=run_sql, args=(
                f"BEGIN; SELECT 1 FROM project WHERE id = '{proj_lk}' FOR UPDATE; "
                "SELECT pg_sleep(3); COMMIT;",))
            holder.start()
            time.sleep(1.0)
            lock_result: list[dict[str, Any]] = []
            claimer = threading.Thread(
                target=lambda: lock_result.append(claim(ws_sk, "worker-skip", epoch_sk) or {}))
            claimer.start()
            waiting = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not waiting:
                waiting = scalar(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                    "AND query LIKE 'SELECT 1 FROM project WHERE workspace_id%';") != "0"
                time.sleep(0.05)
            probe = psql.run(
                f"BEGIN; SELECT 1 FROM project WHERE id = '{proj_hb}' FOR UPDATE NOWAIT; "
                "SELECT 1 FROM job WHERE id = 'job_lock_blocked' FOR UPDATE NOWAIT; ROLLBACK;",
                check=False)
            holder.join(10)
            claimer.join(10)
            record(
                waiting and probe.returncode == 0
                and bool(lock_result) and lock_result[0].get("job_id") == "job_lock_next",
                "a skipped candidate keeps no job or project lock",
                f"waiting={waiting} probe={probe.returncode} resp={lock_result}",
            )
            complete_granted(ws_sk, "worker-skip", epoch_sk, "job_lock_next")
            hold_ws_b()

            # Two servers whose candidate orders cross two projects: X,Y on one and Y,X on the other.
            _w, proj_x, repo_x = create_fixture("crossx", daily_hard=500, monthly_hard=1000000)
            _w, proj_y, repo_y = create_fixture("crossy", daily_hard=500, monthly_hard=1000000)
            one = [("stub-provider", "stub-model")]
            two = [("alt-provider", "alt-model")]
            sk_job("job_cross_x_big", proj_x, repo_x, age=40, amount=1000, chain=one)
            sk_job("job_cross_y_big", proj_y, repo_y, age=30, amount=1000, chain=two)
            sk_job("job_cross_y_ok", proj_y, repo_y, age=20, chain=one)
            sk_job("job_cross_x_ok", proj_x, repo_x, age=10, chain=two)
            run_sql(
                "CREATE FUNCTION cross_slow() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN PERFORM pg_sleep(0.4); RETURN NEW; END $$; "
                "CREATE TRIGGER cross_slow_trg AFTER INSERT ON budget_period FOR EACH ROW "
                f"WHEN (NEW.project_id IN ('{proj_x}', '{proj_y}')) EXECUTE FUNCTION cross_slow();"
            )
            ws_x1, ack_x1 = hello_session(port, "srv_bgt1", CRED_BGT1, "worker-cross1", caps=default_caps())
            ws_x2, ack_x2 = hello_session(port, "srv_bgt2", CRED_BGT2, "worker-cross2",
                                          caps=default_caps("alt-provider", "alt-model"))
            cross: list[dict[str, Any] | None] = [None, None]

            def cross_claim(idx: int, ws: RawWS, worker: str, epoch: int) -> None:
                ws.send_json({"v": 4, "type": "lease_claim", "worker_id": worker,
                              "connection_epoch": epoch, "lease_seconds": 90})
                cross[idx] = ws.recv_json(10.0)

            threads = [
                threading.Thread(target=cross_claim, args=(0, ws_x1, "worker-cross1", int(ack_x1["connection_epoch"]))),
                threading.Thread(target=cross_claim, args=(1, ws_x2, "worker-cross2", int(ack_x2["connection_epoch"]))),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(15)
            run_sql("DROP TRIGGER cross_slow_trg ON budget_period; DROP FUNCTION cross_slow();")
            record(
                [(r or {}).get("job_id") for r in cross] == ["job_cross_y_ok", "job_cross_x_ok"],
                "crossed candidate orders over two projects grant both without deadlock",
                f"resp={cross}",
            )
            complete_granted(ws_x1, "worker-cross1", int(ack_x1["connection_epoch"]), "job_cross_y_ok")
            complete_granted(ws_x2, "worker-cross2", int(ack_x2["connection_epoch"]), "job_cross_x_ok")
            hold_ws_b()

            # Concurrent claims behind a blocked head lease one job exactly once.
            sk_job("job_race_blocked", proj_hb, repo_hb, age=60)
            sk_job("job_race_ok", proj_ok, repo_ok, age=1)
            race: list[dict[str, Any] | None] = [None, None]
            sessions = []
            for server_id, cred, worker in (("srv_bgt1", CRED_BGT1, "worker-race1"),
                                            ("srv_bgt2", CRED_BGT2, "worker-race2")):
                ws_r, ack_r = hello_session(port, server_id, cred, worker, caps=bgt_caps)
                sessions.append((ws_r, worker, int(ack_r["connection_epoch"])))

            def race_claim(idx: int) -> None:
                race[idx] = claim(*sessions[idx])

            threads = [threading.Thread(target=race_claim, args=(idx,)) for idx in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            record(
                sorted((r or {}).get("type", "") for r in race) == ["lease_granted", "lease_none"]
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_race_ok';") == "1"
                and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_race_blocked';") == "0"
                and all((r or {}).get("reason") == "budget_blocked" for r in race
                        if (r or {}).get("type") == "lease_none"),
                "concurrent claims behind a blocked head lease the next job exactly once",
                f"resp={race}",
            )
            for ws_r, _worker, _epoch in sessions:
                ws_r.close()
            ws_sk.close(); ws_x1.close(); ws_x2.close()
            hold_ws_b()

            # 26. Unexpected reservation state during completion fails closed/rolled back.
            run_sql("UPDATE job SET hold = true WHERE workspace_id = 'ws_b' AND state = 'queued';")
            w_cr, proj_cr, repo_cr = create_fixture("closedres", daily_hard=100000, monthly_hard=1000000)
            seed_job("job_closedres", workspace=w_cr, project=proj_cr, repo=repo_cr,
                     provider="stub-provider", model="stub-model", budget_reserve_micro_usd=250)
            ws_cr, ack_cr = hello_session(port, "srv_bgt1", CRED_BGT1, "worker-closedres",
                                          runtime_supported=True, caps=bgt_caps)
            epoch_cr = int(ack_cr["connection_epoch"])
            cr_grant = claim(ws_cr, "worker-closedres", epoch_cr)
            cr_res = cr_grant.get("budget_reservation_id") if isinstance(cr_grant, dict) else 0
            send_op(ws_cr, "worker-closedres", epoch_cr, "lease_ack", "job_closedres", 1)
            send_op(ws_cr, "worker-closedres", epoch_cr, "lease_start", "job_closedres", 1)
            run_sql(
                "UPDATE budget_reservation SET state = 'closed', closed_at = now(), "
                f"remaining_micro_usd = 0 WHERE id = {int(cr_res or 0)};"
            )
            cr_resp = send_op(ws_cr, "worker-closedres", epoch_cr, "lease_complete",
                              "job_closedres", 1, "succeeded")
            record(
                isinstance(cr_grant, dict) and cr_grant.get("type") == "lease_granted"
                and cr_resp is not None and cr_resp.get("type") == "error"
                and cr_resp.get("code") == "store_unavailable"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_closedres' AND attempt = 1;") == "active"
                and scalar("SELECT state FROM job WHERE id = 'job_closedres';") == "running"
                and scalar("SELECT state FROM budget_reservation WHERE id = " + str(int(cr_res or 0)) + ";") == "closed"
                and scalar(
                    "SELECT reserved_micro_usd FROM budget_period "
                    f"WHERE workspace_id = 'ws_b' AND project_id = '{proj_cr}' AND window_kind = 'daily';"
                ) == "250",
                "unexpected closed reservation fails completion closed and rolls back lease/job",
                f"resp={cr_resp}",
            )
            ws_cr.close()

            # --- Environment profile metadata v3 + worker env runner (ADR-0026) ---
            # Metadata-only claim fields: trusted default-branch profile, ordered/sorted secret
            # names, PR-head approval binding/fallback, untrusted/absent/incoherent fail-closed,
            # invalid profile hash/ref fail-closed, environment_failed completion from an acked
            # not-started lease, and live shim env failure.
            run_sql("UPDATE job SET hold = true WHERE workspace_id = 'ws_b';")
            ws_ev, ack_ev = hello_session(port, "srv_bgt2", CRED_BGT2, "worker-bgt2",
                                          runtime_supported=True, caps=bgt_caps)
            epoch_ev = int(ack_ev["connection_epoch"])
            env_v3_hash = "2222222222222222222222222222222222222222222222222222222222222222"
            env_v3_hash2 = "3333333333333333333333333333333333333333333333333333333333333333"

            # A. Trusted default-branch profile with stored secret refs emitted sorted/deduped.
            w_ev, proj_ev, repo_ev = create_fixture("envv3", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            env_sha_a = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                "profile_version, profile_hash, profile_source, source_commit, trusted, approval_sha, cache_key) "
                f"VALUES ('ws_b', '{proj_ev}', '{repo_ev}', 'node-v3', 'v3', '{env_v3_hash}', "
                f"'default_branch', '{env_sha_a}', true, NULL, '{env_v3_hash}'); "
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                f"('ws_b', '{proj_ev}', '{repo_ev}', 0, 'worker:z/last'), "
                f"('ws_b', '{proj_ev}', '{repo_ev}', 1, 'secret-ref://repo/build'), "
                f"('ws_b', '{proj_ev}', '{repo_ev}', 2, 'kms://weft/env-db');"
            )
            seed_job("job_envv3_default", workspace=w_ev, project=proj_ev, repo=repo_ev,
                     environment_name="node-22", provider="stub-provider", model="stub-model",
                     budget_reserve_micro_usd=120)
            g_ev = claim(ws_ev, "worker-bgt2", epoch_ev)
            record(
                isinstance(g_ev, dict) and g_ev.get("type") == "lease_granted" and g_ev.get("v") == 4
                and g_ev.get("from_fork") is None
                and g_ev.get("environment_name") == "node-22"
                and g_ev.get("environment_profile_version") == "v3"
                and g_ev.get("environment_profile_hash") == env_v3_hash
                and g_ev.get("environment_profile_source") == "default_branch"
                and g_ev.get("environment_profile_trusted") is True
                and g_ev.get("environment_approval_sha") is None
                and g_ev.get("environment_secret_refs") == [
                    "kms://weft/env-db", "secret-ref://repo/build", "worker:z/last"],
                "claim emits trusted default-branch profile metadata and sorted environment secret names",
                f"resp={g_ev}",
            )
            complete_granted(ws_ev, "worker-bgt2", epoch_ev, "job_envv3_default")

            # A2. Fork status is per job and bound to the head: same-repo, fork, unclassified and
            # stale-classification PRs are all queued in ONE repo before the first claim, and no
            # shared row changes between claims. Only the same-repo PR may get profile secrets.
            long_ref = "worker:" + ("b" * 249)
            assert len(long_ref) == 256
            run_sql(
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                f"VALUES ('ws_b', '{proj_ev}', '{repo_ev}', 3, '{long_ref}');"
            )
            head_pr = "abababababababababababababababababababab"
            head_old = "1212121212121212121212121212121212121212"
            all_refs = ["kms://weft/env-db", "secret-ref://repo/build", long_ref, "worker:z/last"]
            pr_cases = [
                ("same", 15, {"from_fork": False},
                 "same-repo PR gets trusted default-branch profile secrets including 256-byte ref name"),
                ("fork", 16, {"from_fork": True},
                 "fork PR in the same repo gets no profile secret names or trust"),
                ("unknown", 17, {},
                 "unclassified PR in the same repo fails closed to no profile secret names or trust"),
                ("stale", 19, {"from_fork": False, "from_fork_head_sha": head_old},
                 "same-repo classification of an older head does not apply to the new head"),
            ]
            for tag, number, fork_kwargs, _label in pr_cases:
                seed_job(f"job_envv3_pr_{tag}", workspace=w_ev, project=proj_ev, repo=repo_ev,
                         kind="pr", number=number, head_sha=head_pr, environment_name="node-22",
                         provider="stub-provider", model="stub-model", budget_reserve_micro_usd=120,
                         **fork_kwargs)
            for tag, _number, _fork_kwargs, label in pr_cases:
                granted = claim(ws_ev, "worker-bgt2", epoch_ev)
                trusted = tag == "same"
                record(
                    isinstance(granted, dict) and granted.get("type") == "lease_granted"
                    and granted.get("job_id") == f"job_envv3_pr_{tag}"
                    and granted.get("environment_profile_source") == "default_branch"
                    and granted.get("environment_profile_trusted") is trusted
                    and granted.get("environment_secret_refs") == (all_refs if trusted else [])
                    and (trusted or not any(ref in json.dumps(granted) for ref in all_refs)),
                    label,
                    f"resp={granted}",
                )
                complete_granted(ws_ev, "worker-bgt2", epoch_ev, f"job_envv3_pr_{tag}")

            # B. Trusted PR-head profile bound to the current head: approval sha present, but
            # PR-head profile secret names are empty (no PR-head repo profile secrets).
            w_eh, proj_eh, repo_eh = create_fixture("envhead", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            head_eh = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                "profile_version, profile_hash, profile_source, source_commit, trusted, approval_sha, cache_key) "
                f"VALUES ('ws_b', '{proj_eh}', '{repo_eh}', 'node-pr', 'vhead', '{env_v3_hash2}', "
                f"'pr_head', '{head_eh}', true, '{head_eh}', '{env_v3_hash2}'); "
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                f"('ws_b', '{proj_eh}', '{repo_eh}', 0, 'kms://weft/pr-secret');"
            )
            head_eh_old = "3434343434343434343434343434343434343434"
            eh_cases = [
                ("same", "pr", 12, {"from_fork": False}, None),
                ("fork", "pr", 18, {"from_fork": True},
                 "fork PR with stored PR-head approval falls back to empty untrusted profile"),
                ("unknown", "pr", 20, {},
                 "unclassified PR with stored PR-head approval falls back to empty untrusted profile"),
                ("stale", "pr", 21, {"from_fork": False, "from_fork_head_sha": head_eh_old},
                 "stale same-repo classification cannot unlock a stored PR-head approval"),
                ("issue", "issue", 22, {},
                 "non-PR job never takes a PR-head profile even at the approved SHA"),
            ]
            for tag, kind, number, fork_kwargs, _label in eh_cases:
                seed_job(f"job_envv3_prhead_{tag}", workspace=w_eh, project=proj_eh, repo=repo_eh,
                         kind=kind, number=number, head_sha=head_eh, environment_name="node-22",
                         provider="stub-provider", model="stub-model", budget_reserve_micro_usd=120,
                         **fork_kwargs)
            for tag, _kind, _number, _fork_kwargs, label in eh_cases:
                g_eh = claim(ws_ev, "worker-bgt2", epoch_ev)
                granted = (isinstance(g_eh, dict) and g_eh.get("type") == "lease_granted"
                           and g_eh.get("job_id") == f"job_envv3_prhead_{tag}"
                           and g_eh.get("environment_secret_refs") == []
                           and "kms://weft/pr-secret" not in json.dumps(g_eh))
                if tag == "same":
                    record(
                        granted and g_eh.get("environment_profile_version") == "vhead"
                        and g_eh.get("environment_profile_hash") == env_v3_hash2
                        and g_eh.get("environment_profile_source") == "pr_head"
                        and g_eh.get("environment_profile_trusted") is True
                        and g_eh.get("environment_approval_sha") == head_eh,
                        "approved PR-head profile is trusted and gets empty profile secret names",
                        f"resp={g_eh}",
                    )
                else:
                    record(
                        granted and g_eh.get("environment_profile_version") is None
                        and g_eh.get("environment_profile_hash") is None
                        and g_eh.get("environment_profile_source") == ""
                        and g_eh.get("environment_profile_trusted") is False
                        and g_eh.get("environment_approval_sha") is None,
                        label,
                        f"resp={g_eh}",
                    )
                complete_granted(ws_ev, "worker-bgt2", epoch_ev, f"job_envv3_prhead_{tag}")

            # C. Untrusted PR-head profile falls back to empty profile/no profile secrets.
            w_eu, proj_eu, repo_eu = create_fixture("envuntrusted", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            head_eu = "cccccccccccccccccccccccccccccccccccccccc"
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                "profile_version, profile_hash, profile_source, source_commit, trusted, approval_sha, cache_key) "
                f"VALUES ('ws_b', '{proj_eu}', '{repo_eu}', 'node-untrusted', 'vbad', '{env_v3_hash}', "
                f"'pr_head', '{head_eu}', false, NULL, '{env_v3_hash}'); "
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                f"('ws_b', '{proj_eu}', '{repo_eu}', 0, 'kms://weft/untrusted-secret');"
            )
            seed_job("job_envv3_untrusted", workspace=w_eu, project=proj_eu, repo=repo_eu,
                     kind="pr", number=13, head_sha=head_eu, environment_name="node-22", from_fork=False,
                     provider="stub-provider", model="stub-model", budget_reserve_micro_usd=120)
            g_eu = claim(ws_ev, "worker-bgt2", epoch_ev)
            record(
                isinstance(g_eu, dict) and g_eu.get("type") == "lease_granted"
                and g_eu.get("environment_profile_version") is None
                and g_eu.get("environment_profile_hash") is None
                and g_eu.get("environment_profile_source") == ""
                and g_eu.get("environment_profile_trusted") is False
                and g_eu.get("environment_approval_sha") is None
                and g_eu.get("environment_secret_refs") == []
                and "kms://weft/untrusted-secret" not in json.dumps(g_eu),
                "untrusted PR-head profile falls back to empty profile and no profile secrets",
                f"resp={g_eu}",
            )
            complete_granted(ws_ev, "worker-bgt2", epoch_ev, "job_envv3_untrusted")

            # D. Stale/mismatched PR-head approval falls back to empty (no secret leakage).
            w_em, proj_em, repo_em = create_fixture("envmismatch", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            head_em = "dddddddddddddddddddddddddddddddddddddddd"
            approval_em = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                "profile_version, profile_hash, profile_source, source_commit, trusted, approval_sha, cache_key) "
                f"VALUES ('ws_b', '{proj_em}', '{repo_em}', 'node-stale', 'vstale', '{env_v3_hash}', "
                f"'pr_head', '{head_em}', true, '{approval_em}', '{env_v3_hash}'); "
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                f"('ws_b', '{proj_em}', '{repo_em}', 0, 'kms://weft/stale-secret');"
            )
            seed_job("job_envv3_mismatch", workspace=w_em, project=proj_em, repo=repo_em,
                     kind="pr", number=14, head_sha=head_em, environment_name="node-22", from_fork=False,
                     provider="stub-provider", model="stub-model", budget_reserve_micro_usd=120)
            g_em = claim(ws_ev, "worker-bgt2", epoch_ev)
            record(
                isinstance(g_em, dict) and g_em.get("type") == "lease_granted"
                and g_em.get("environment_profile_version") is None
                and g_em.get("environment_profile_source") == ""
                and g_em.get("environment_profile_trusted") is False
                and g_em.get("environment_secret_refs") == []
                and "kms://weft/stale-secret" not in json.dumps(g_em),
                "PR-head approval sha mismatch fails closed to empty profile and no profile secrets",
                f"resp={g_em}",
            )
            complete_granted(ws_ev, "worker-bgt2", epoch_ev, "job_envv3_mismatch")

            # E. Untrusted default-branch metadata and absent metadata both yield empty profile.
            w_ed, proj_ed, repo_ed = create_fixture("envdbuntrusted", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                "profile_version, profile_hash, profile_source, trusted) "
                f"VALUES ('ws_b', '{proj_ed}', '{repo_ed}', 'node-db', 'vdb', '{env_v3_hash}', "
                "'default_branch', false); "
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                f"('ws_b', '{proj_ed}', '{repo_ed}', 0, 'kms://weft/db-untrusted');"
            )
            seed_job("job_envv3_dbfalse", workspace=w_ed, project=proj_ed, repo=repo_ed,
                     environment_name="node-22", provider="stub-provider", model="stub-model",
                     budget_reserve_micro_usd=120)
            g_ed = claim(ws_ev, "worker-bgt2", epoch_ev)
            record(
                isinstance(g_ed, dict) and g_ed.get("type") == "lease_granted"
                and g_ed.get("environment_profile_version") is None
                and g_ed.get("environment_profile_source") == ""
                and g_ed.get("environment_profile_trusted") is False
                and g_ed.get("environment_secret_refs") == []
                and "kms://weft/db-untrusted" not in json.dumps(g_ed),
                "untrusted default-branch metadata fails closed to empty profile and no profile secrets",
                f"resp={g_ed}",
            )
            complete_granted(ws_ev, "worker-bgt2", epoch_ev, "job_envv3_dbfalse")
            seed_job("job_envv3_absent", workspace=w_ed, project=proj_ed, repo=repo_ed,
                     environment_name="node-22", provider="stub-provider", model="stub-model",
                     budget_reserve_micro_usd=120)
            g_ea = claim(ws_ev, "worker-bgt2", epoch_ev)
            record(
                isinstance(g_ea, dict) and g_ea.get("type") == "lease_granted"
                and g_ea.get("environment_profile_version") is None
                and g_ea.get("environment_profile_hash") is None
                and g_ea.get("environment_profile_source") == ""
                and g_ea.get("environment_profile_trusted") is False
                and g_ea.get("environment_approval_sha") is None
                and g_ea.get("environment_secret_refs") == [],
                "absent environment metadata emits empty profile metadata fields",
                f"resp={g_ea}",
            )
            complete_granted(ws_ev, "worker-bgt2", epoch_ev, "job_envv3_absent")

            # F. Invalid stored profile hash fails closed to empty metadata (dropped column check
            # temporarily to simulate corrupt legacy metadata) with no secret names leaked.
            w_ei, proj_ei, repo_ei = create_fixture("envinvalidhash", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            hash_con = scalar(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'repo_environment_meta'::regclass "
                "AND contype = 'c' AND conname LIKE '%profile_hash_check%' ORDER BY conname LIMIT 1;"
            )
            hash_def = scalar(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'repo_environment_meta'::regclass "
                f"AND conname = '{hash_con}';"
            )
            run_sql(f"ALTER TABLE repo_environment_meta DROP CONSTRAINT {hash_con};")
            try:
                run_sql(
                    "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                    "profile_version, profile_hash, profile_source, trusted) "
                    f"VALUES ('ws_b', '{proj_ei}', '{repo_ei}', 'node-badhash', 'vbadhash', 'not-a-hex-hash', "
                    "'default_branch', true); "
                    "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                    f"('ws_b', '{proj_ei}', '{repo_ei}', 0, 'kms://weft/badhash-secret');"
                )
                seed_job("job_envv3_badhash", workspace=w_ei, project=proj_ei, repo=repo_ei,
                         environment_name="node-22", provider="stub-provider", model="stub-model",
                         budget_reserve_micro_usd=120)
                g_ei = claim(ws_ev, "worker-bgt2", epoch_ev)
                record(
                    isinstance(g_ei, dict) and g_ei.get("type") == "lease_granted"
                    and g_ei.get("environment_profile_version") is None
                    and g_ei.get("environment_profile_hash") is None
                    and g_ei.get("environment_profile_source") == ""
                    and g_ei.get("environment_profile_trusted") is False
                    and g_ei.get("environment_secret_refs") == []
                    and "kms://weft/badhash-secret" not in json.dumps(g_ei),
                    "invalid stored profile hash fails closed to empty profile without secret leak",
                    f"resp={g_ei}",
                )
                complete_granted(ws_ev, "worker-bgt2", epoch_ev, "job_envv3_badhash")
            finally:
                run_sql(
                    "DELETE FROM repo_environment_secret_ref WHERE workspace_id = 'ws_b' "
                    f"AND project_id = '{proj_ei}' AND repo_id = '{repo_ei}'; "
                    f"DELETE FROM repo_environment_meta WHERE workspace_id = 'ws_b' AND repo_id = '{repo_ei}';"
                )
                if hash_con and hash_def:
                    run_sql(f"ALTER TABLE repo_environment_meta ADD CONSTRAINT {hash_con} {hash_def};")

            # F2. Overlong stored profile version fails closed to empty profile/no secrets.
            w_evv, proj_evv, repo_evv = create_fixture("envbadver", daily_hard=1000000, monthly_hard=10000000,
                                                       refs="'{}'::jsonb")
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                "profile_version, profile_hash, profile_source, trusted) "
                f"VALUES ('ws_b', '{proj_evv}', '{repo_evv}', 'node-badver', repeat('v', 129), '{env_v3_hash}', "
                "'default_branch', true); "
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) VALUES "
                f"('ws_b', '{proj_evv}', '{repo_evv}', 0, 'kms://weft/badver-secret');"
            )
            seed_job("job_envv3_badver", workspace=w_evv, project=proj_evv, repo=repo_evv,
                     environment_name="node-22", provider="stub-provider", model="stub-model",
                     budget_reserve_micro_usd=120)
            g_evv = claim(ws_ev, "worker-bgt2", epoch_ev)
            record(
                isinstance(g_evv, dict) and g_evv.get("type") == "lease_granted"
                and g_evv.get("environment_profile_version") is None
                and g_evv.get("environment_profile_hash") is None
                and g_evv.get("environment_profile_source") == ""
                and g_evv.get("environment_profile_trusted") is False
                and g_evv.get("environment_secret_refs") == []
                and "kms://weft/badver-secret" not in json.dumps(g_evv),
                "overlong stored profile version fails closed to empty profile without secret leak",
                f"resp={g_evv}",
            )
            complete_granted(ws_ev, "worker-bgt2", epoch_ev, "job_envv3_badver")

            # G. Invalid profile secret reference fails closed before any lease/slot/budget write.
            w_er, proj_er, repo_er = create_fixture("envinvalidref", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            run_sql(
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_id, "
                "profile_version, profile_hash, profile_source, trusted) "
                f"VALUES ('ws_b', '{proj_er}', '{repo_er}', 'node-badref', 'vbadref', '{env_v3_hash}', "
                "'default_branch', true);"
            )
            ref_con = scalar(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'repo_environment_secret_ref'::regclass "
                "AND contype = 'c' AND pg_get_constraintdef(oid) LIKE '%ref_name%' ORDER BY conname LIMIT 1;"
            )
            ref_def = scalar(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                f"WHERE conrelid = 'repo_environment_secret_ref'::regclass AND conname = '{ref_con}';"
            )
            run_sql(f"ALTER TABLE repo_environment_secret_ref DROP CONSTRAINT {ref_con};")
            try:
                run_sql(
                    "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                    f"VALUES ('ws_b', '{proj_er}', '{repo_er}', 0, '{RAW_REF_SENTINEL}');"
                )
                seed_job("job_envv3_badref", workspace=w_er, project=proj_er, repo=repo_er,
                         environment_name="node-22", provider="stub-provider", model="stub-model",
                         budget_reserve_micro_usd=120)
                before_slots_er = scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt2';")
                g_er = claim(ws_ev, "worker-bgt2", epoch_ev)
                record(
                    g_er is not None and g_er.get("type") == "lease_none"
                    and g_er.get("reason") == "empty"
                    and RAW_REF_SENTINEL not in json.dumps(g_er)
                    and scalar("SELECT state FROM job WHERE id = 'job_envv3_badref';") == "queued"
                    and scalar("SELECT count(*) FROM lease WHERE job_id = 'job_envv3_badref';") == "0"
                    and scalar("SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_b' "
                               f"AND project_id = '{proj_er}';") == "0"
                    and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt2';") == before_slots_er,
                    "invalid stored profile secret ref fails closed with zero lease/slot/budget mutation and no wire leak",
                    f"resp={g_er}",
                )
            finally:
                run_sql(
                    f"UPDATE job SET hold = true WHERE id = 'job_envv3_badref'; "
                    "DELETE FROM repo_environment_secret_ref WHERE workspace_id = 'ws_b' "
                    f"AND project_id = '{proj_er}' AND repo_id = '{repo_er}'; "
                    f"DELETE FROM repo_environment_meta WHERE workspace_id = 'ws_b' AND repo_id = '{repo_er}';"
                )
                if ref_con and ref_def:
                    run_sql(f"ALTER TABLE repo_environment_secret_ref ADD CONSTRAINT {ref_con} {ref_def};")

            # H. Terminal environment_failed completion from an acked but not-started lease:
            # releases slot and budget reservation once, sets attempt state/error_class with no
            # started_at, writes no job.running outbox and is idempotent on repeat.
            w_ef, proj_ef, repo_ef = create_fixture("envfail", daily_hard=1000000, monthly_hard=10000000,
                                                    refs="'{}'::jsonb")
            seed_job("job_env_failed", workspace=w_ef, project=proj_ef, repo=repo_ef,
                     environment_name="node-22", provider="stub-provider", model="stub-model",
                     budget_reserve_micro_usd=350)
            ef_grant = claim(ws_ev, "worker-bgt2", epoch_ev)
            ef_res = ef_grant.get("budget_reservation_id") if isinstance(ef_grant, dict) else 0
            ack_ef = send_op(ws_ev, "worker-bgt2", epoch_ev, "lease_ack", "job_env_failed", 1)
            ef_resp = send_op(ws_ev, "worker-bgt2", epoch_ev, "lease_complete", "job_env_failed", 1,
                              "environment_failed", "environment_failed")
            ef_row = scalar(
                "SELECT state || ':' || coalesce(error_class, '') FROM job WHERE id = 'job_env_failed';"
            )
            ef_attempt = scalar(
                "SELECT state || ':' || coalesce(error_class, '') || ':' || (started_at IS NOT NULL) || ':' || "
                "(finished_at IS NOT NULL) FROM job_attempt WHERE job_id = 'job_env_failed' AND attempt = 1;"
            )
            ef_res_row = scalar(
                "SELECT amount_micro_usd || ':' || remaining_micro_usd || ':' || recorded_micro_usd || ':' || state "
                f"FROM budget_reservation WHERE id = {int(ef_res or 0)};"
            )
            ef_periods = scalar(
                "SELECT string_agg(window_kind || ':' || reserved_micro_usd || ':' || spent_micro_usd, ',' ORDER BY window_kind) "
                f"FROM budget_period WHERE workspace_id = 'ws_b' AND project_id = '{proj_ef}';"
            )
            record(
                isinstance(ef_grant, dict) and ef_grant.get("type") == "lease_granted"
                and ack_ef is not None and ack_ef.get("type") == "lease_acked"
                and ef_resp is not None and ef_resp.get("type") == "lease_completed"
                and ef_resp.get("outcome") == "environment_failed"
                and ef_resp.get("idempotent") is False
                and ef_row == "environment_failed:environment_failed"
                and ef_attempt == "environment_failed:environment_failed:false:true"
                and scalar("SELECT state FROM lease WHERE job_id = 'job_env_failed' AND attempt = 1;") == "released"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt2';") == "0"
                and ef_res_row == "350:0:0:closed"
                and ef_periods == "daily:0:0,monthly:0:0"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_env_failed' "
                           "AND event_type = 'job.running';") == "0"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_env_failed' "
                           "AND event_type = 'job.environment_failed';") == "1",
                "environment_failed completion from acked-not-started lease releases slot/reservation and sets no started_at",
                f"resp={ef_resp} job={ef_row} attempt={ef_attempt} res={ef_res_row} periods={ef_periods}",
            )
            ef_closed_at = scalar(
                f"SELECT closed_at::text FROM budget_reservation WHERE id = {int(ef_res or 0)};"
            )
            ef_repeat = send_op(ws_ev, "worker-bgt2", epoch_ev, "lease_complete", "job_env_failed", 1,
                                "environment_failed", "environment_failed")
            record(
                ef_repeat is not None and ef_repeat.get("type") == "lease_completed"
                and ef_repeat.get("idempotent") is True
                and scalar(
                    "SELECT amount_micro_usd || ':' || remaining_micro_usd || ':' || state || ':' || closed_at::text "
                    f"FROM budget_reservation WHERE id = {int(ef_res or 0)};"
                ) == f"350:0:closed:{ef_closed_at}"
                and scalar("SELECT leased_slots FROM server WHERE id = 'srv_bgt2';") == "0"
                and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_env_failed' "
                           "AND event_type = 'job.environment_failed';") == "1",
                "idempotent environment_failed completion replay does not release slot/reservation twice",
                f"resp={ef_repeat}",
            )

            # I. Live shim env failure: env prepare fails before lease_start; shim sends
            # environment_failed/environment_failed, cleans up, no started_at/job.running.
            shim_env_fail_log = ""
            shim_env_fail_proc: subprocess.Popen[str] | None = None
            try:
                seed_job("job_shim_envfail", provider="stub-provider", model="stub-model",
                         queued_offset=50, budget_reserve_micro_usd=150)
                envfail_env = os.environ.copy()
                for key in list(envfail_env):
                    if key.startswith("WEFT_"):
                        envfail_env.pop(key, None)
                envfail_env.update({
                    "WEFT_WORKER_URL": f"ws://{HOST}:{port}/worker/ws",
                    "WEFT_WORKER_SERVER_ID": "srv_shim",
                    "WEFT_WORKER_CREDENTIAL": CRED_SHIM,
                    "WEFT_WORKER_ID": "worker-env-fail",
                    "WEFT_WORKER_VERSION": "0.1.0",
                    "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                    "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                    "WEFT_DEV_LOCAL": "1",
                    "WEFT_WORKER_HEARTBEAT_SECS": "1",
                    "WEFT_WORKER_RENEW_SECS": "5",
                    "WEFT_WORKER_STUB_ENV_FAIL": "prepare",
                })
                shim_env_fail_proc = subprocess.Popen([str(shim_bin)], cwd=str(ROOT), env=envfail_env, text=True,
                                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 8
                ef_done = False
                while time.monotonic() < deadline:
                    if scalar("SELECT state FROM job WHERE id = 'job_shim_envfail';") == "environment_failed":
                        ef_done = True
                        break
                    if shim_env_fail_proc.poll() is not None:
                        break
                    time.sleep(0.1)
                time.sleep(0.2)
                if shim_env_fail_proc.poll() is None:
                    shim_env_fail_proc.kill()
                ef_out, ef_err = shim_env_fail_proc.communicate(timeout=5)
                shim_env_fail_log = (ef_out or "") + (ef_err or "")
                child_logs.append("[shim-env-fail]\n" + shim_env_fail_log)
                shim_env_fail_proc = None
                ef_res_id = scalar(
                    "SELECT coalesce(max(id), 0) FROM budget_reservation WHERE workspace_id = 'ws_a' "
                    "AND job_id = 'job_shim_envfail';"
                )
                ef_job_state = scalar(
                    "SELECT state || ':' || coalesce(error_class, '') FROM job WHERE id = 'job_shim_envfail';"
                )
                ef_attempt_state = scalar(
                    "SELECT state || ':' || coalesce(error_class, '') || ':' || (started_at IS NOT NULL) "
                    "FROM job_attempt WHERE job_id = 'job_shim_envfail' AND attempt = 1;"
                )
                record(
                    ef_done
                    and ef_job_state == "environment_failed:environment_failed"
                    and scalar("SELECT state FROM lease WHERE job_id = 'job_shim_envfail' AND attempt = 1;") == "released"
                    and scalar("SELECT leased_slots FROM server WHERE id = 'srv_shim';") == "0"
                    and ef_attempt_state == "environment_failed:environment_failed:false"
                    and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = 'job_shim_envfail' "
                               "AND event_type = 'job.running';") == "0"
                    and scalar("SELECT state || ':' || remaining_micro_usd FROM budget_reservation "
                               f"WHERE id = {int(ef_res_id)};") == "closed:0"
                    and "event=env_prepare job=job_shim_envfail result=failed" in shim_env_fail_log
                    and "event=runtime_start job=job_shim_envfail" not in shim_env_fail_log,
                    "shim env failure completes environment_failed before lease_start and cleans slot/reservation",
                    f"state={ef_job_state} attempt={ef_attempt_state} log={shim_env_fail_log[-300:]}",
                )
                record(
                    "event=runtime_prepare job=job_shim_envfail result=ok" in shim_env_fail_log
                    and shim_env_fail_log.find("event=runtime_prepare job=job_shim_envfail result=ok")
                        < shim_env_fail_log.find("event=env_prepare job=job_shim_envfail result=failed")
                    and "secret-ref://" not in shim_env_fail_log
                    and "kms://" not in shim_env_fail_log
                    and "worker:workspace/" not in shim_env_fail_log,
                    "shim env failure logs workspace prepare before env prepare and leak no secret refs/names",
                    f"log={shim_env_fail_log[-240:]}",
                )
            except Exception as exc:  # noqa: BLE001
                record(False, "shim env failure completes environment_failed before lease_start", str(exc))
            finally:
                if shim_env_fail_proc is not None and shim_env_fail_proc.poll() is None:
                    shim_env_fail_proc.kill()
                    try:
                        shim_env_fail_proc.communicate(timeout=3)
                    except Exception:  # noqa: BLE001
                        pass
            # J. Metadata-only schema contract for the environment profile/secret-ref tables.
            meta_cols = scalar(
                "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'repo_environment_meta';"
            )
            ref_cols = scalar(
                "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'repo_environment_secret_ref';"
            )
            env_meta_expected = (
                "approval_sha,cache_key,error_class,last_test_at,last_test_status,metadata,"
                "profile_hash,profile_id,profile_source,profile_version,project_id,repo_id,"
                "source_commit,trusted,updated_at,workspace_id"
            )
            record(
                meta_cols == env_meta_expected
                and ref_cols == "position,project_id,ref_name,repo_id,workspace_id"
                and scalar("SELECT count(*) FROM repo_environment_secret_ref WHERE ref_name NOT LIKE 'kms://%' "
                           "AND ref_name NOT LIKE 'secret-ref://%' AND ref_name NOT LIKE 'worker:%';") == "0"
                and scalar("SELECT count(*) FROM repo_environment_meta WHERE jsonb_typeof(metadata) <> 'object';") == "0",
                "environment profile tables are metadata-only with script/log/secret-value-free columns",
                f"meta={meta_cols} refs={ref_cols}",
            )

            # K/L. Live shim env timeout/cancel: environment_failed/cancelled, cleanup, no started_at.
            for case_tag, env_var, env_value, job_state_want, error_want, log_result in [
                ("timeout", "WEFT_WORKER_STUB_ENV_TIMEOUT", "prepare",
                 "environment_failed", "environment_failed", "failed"),
                ("cancel", "WEFT_WORKER_STUB_ENV_CANCEL", "start",
                 "cancelled", "cancelled", "cancelled"),
            ]:
                case_job = f"job_shim_env{case_tag}"
                case_log = ""
                case_proc: subprocess.Popen[str] | None = None
                try:
                    run_sql("UPDATE job SET hold = true WHERE workspace_id = 'ws_a' AND state IN ('queued', 'leased');")
                    seed_job(case_job, provider="stub-provider", model="stub-model",
                             queued_offset=60, budget_reserve_micro_usd=140)
                    case_env = os.environ.copy()
                    for key in list(case_env):
                        if key.startswith("WEFT_"):
                            case_env.pop(key, None)
                    case_env.update({
                        "WEFT_WORKER_URL": f"ws://{HOST}:{port}/worker/ws",
                        "WEFT_WORKER_SERVER_ID": "srv_shim",
                        "WEFT_WORKER_CREDENTIAL": CRED_SHIM,
                        "WEFT_WORKER_ID": f"worker-env-{case_tag}",
                        "WEFT_WORKER_VERSION": "0.1.0",
                        "WEFT_WORKER_OPENCODE_IMAGE": "ghcr.io/example/opencode@sha256:abc",
                        "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                        "WEFT_DEV_LOCAL": "1",
                        "WEFT_WORKER_HEARTBEAT_SECS": "1",
                        "WEFT_WORKER_RENEW_SECS": "5",
                        env_var: env_value,
                    })
                    case_proc = subprocess.Popen([str(shim_bin)], cwd=str(ROOT), env=case_env, text=True,
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    deadline = time.monotonic() + 8
                    case_done = False
                    while time.monotonic() < deadline:
                        if scalar(f"SELECT state FROM job WHERE id = '{case_job}';") == job_state_want:
                            case_done = True
                            break
                        if case_proc.poll() is not None:
                            break
                        time.sleep(0.1)
                    time.sleep(0.2)
                    if case_proc.poll() is None:
                        case_proc.kill()
                    case_out, case_err = case_proc.communicate(timeout=5)
                    case_log = (case_out or "") + (case_err or "")
                    child_logs.append(f"[shim-env-{case_tag}]\n" + case_log)
                    case_proc = None
                    case_res_id = scalar(
                        "SELECT coalesce(max(id), 0) FROM budget_reservation WHERE workspace_id = 'ws_a' "
                        f"AND job_id = '{case_job}';"
                    )
                    record(
                        case_done
                        and scalar("SELECT state || ':' || coalesce(error_class, '') FROM job WHERE id = "
                                   f"'{case_job}';") == f"{job_state_want}:{error_want}"
                        and scalar("SELECT state FROM lease WHERE job_id = "
                                   f"'{case_job}' AND attempt = 1;") == "released"
                        and scalar("SELECT leased_slots FROM server WHERE id = 'srv_shim';") == "0"
                        and scalar("SELECT state || ':' || coalesce(error_class, '') || ':' || "
                                   "(started_at IS NOT NULL) FROM job_attempt WHERE job_id = "
                                   f"'{case_job}' AND attempt = 1;") == f"{job_state_want}:{error_want}:false"
                        and scalar("SELECT count(*) FROM outbox WHERE aggregate_id = "
                                   f"'{case_job}' AND event_type = 'job.running';") == "0"
                        and scalar("SELECT state || ':' || remaining_micro_usd FROM budget_reservation "
                                   f"WHERE id = {int(case_res_id)};") == "closed:0"
                        and (f"event=env_prepare job={case_job} result={log_result}" in case_log),
                        f"shim env {case_tag} completes {job_state_want} before lease_start and cleans slot/reservation",
                        f"log={case_log[-260:]}",
                    )
                except Exception as exc:  # noqa: BLE001
                    record(False, f"shim env {case_tag} completes {job_state_want} before lease_start", str(exc))
                finally:
                    if case_proc is not None and case_proc.poll() is None:
                        case_proc.kill()
                        try:
                            case_proc.communicate(timeout=3)
                        except Exception:  # noqa: BLE001
                            pass

            ws_ev.close()

            # --- Lease-bound GitHub App grant metadata (ADR-0027) ----------------
            try:
                _grant_gw, gport, _grant_proc = gateways.start(max_conns=8)
                run_sql(
                    """
INSERT INTO workspace (id, name) VALUES ('ws_g', 'Workspace G'), ('ws_gx', 'Workspace GX');
INSERT INTO project (id, workspace_id, name, daily_soft_micro_usd, daily_hard_micro_usd,
                     monthly_soft_micro_usd, monthly_hard_micro_usd, hard_cap_backstop_mode, hard_cap_backstop_ref)
VALUES ('proj_g', 'ws_g', 'Project G', 100000000, 200000000, 500000000, 1000000000,
        'provider_cap', 'placeholder-provider-cap-ref');
INSERT INTO repository (id, workspace_id, full_name) VALUES ('repo_g', 'ws_g', 'Weftsh/grant');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('ws_g', 'proj_g', 'repo_g');
INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, installation_id,
                             installation_status, signing_key_ref, installed_at)
VALUES ('ws_g', 'build', 'hosted', 101, 'weft-build', 9101, 'installed', 'secret-ref://github/build-signing', now()),
       ('ws_g', 'review', 'hosted', 103, 'weft-review', 9103, 'installed', 'secret-ref://github/review-signing', now());
INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, pending_installation_id,
                             installation_status, signing_key_ref, pending_claimed_at)
VALUES ('ws_g', 'qa', 'hosted', 102, 'weft-qa', 9102, 'pending_verification', 'secret-ref://github/qa-signing', now());
"""
                    + "".join(
                        "INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, "
                        f"runtime_supported) VALUES ('{sid}', '{ws}', '{sid}', 'offline', '{digest_for(sid, cred)}', now(), false);"
                        for sid, ws, cred in (("srv_g1", "ws_g", CRED_G1), ("srv_g2", "ws_g", CRED_G2),
                                              ("srv_gx", "ws_gx", CRED_GX))
                    )
                )

                def grant_http(server_id: str | None, cred: str | None, body: str | bytes,
                               method: str = "POST") -> tuple[int, str, str]:
                    conn = http.client.HTTPConnection(HOST, gport, timeout=10)
                    headers = {"Content-Type": "application/json"}
                    if server_id is not None:
                        headers["X-Weft-Server-Id"] = server_id
                    if cred is not None:
                        headers["Authorization"] = f"Bearer {cred}"
                    try:
                        conn.request(method, "/worker/lease-grant", body=body, headers=headers)
                        resp = conn.getresponse()
                        return resp.status, resp.read().decode(), resp.getheader("Cache-Control") or ""
                    finally:
                        conn.close()

                g_ws, g_ack = hello_session(gport, "srv_g1", CRED_G1, "worker-g1")
                g_epoch = int(g_ack["connection_epoch"])
                g2_ws, g2_ack = hello_session(gport, "srv_g2", CRED_G2, "worker-g2")
                gx_ws, gx_ack = hello_session(gport, "srv_gx", CRED_GX, "worker-gx")

                def body_for(job_id: str, **over: Any) -> str:
                    payload: dict[str, Any] = {
                        "worker_id": "worker-g1", "connection_epoch": g_epoch, "job_id": job_id,
                        "attempt": 1, "repo": "Weftsh/grant",
                    }
                    payload.update(over)
                    return json.dumps(payload)

                def ask(job_id: str, **over: Any) -> tuple[int, str]:
                    status, text, _cache = grant_http("srv_g1", CRED_G1, body_for(job_id, **over))
                    return status, text

                def g_op(kind: str, job_id: str, **extra: Any) -> dict[str, Any]:
                    g_ws.send_json({"v": 4, "type": kind, "worker_id": "worker-g1", "connection_epoch": g_epoch,
                                    "job_id": job_id, "attempt": 1, **extra})
                    return g_ws.recv_json(5.0) or {}

                def g_claim(job_id: str, *, ack: bool = True, **seed: Any) -> None:
                    seed_job(job_id, workspace="ws_g", project="proj_g", repo="repo_g", **seed)
                    g_ws.send_json({"v": 4, "type": "lease_claim", "worker_id": "worker-g1",
                                    "connection_epoch": g_epoch, "lease_seconds": 300})
                    got = g_ws.recv_json(5.0) or {}
                    if got.get("type") != "lease_granted" or got.get("job_id") != job_id:
                        raise CheckFailure(f"grant setup claim failed for {job_id}: {got.get('type')}")
                    if ack and g_op("lease_ack", job_id).get("type") != "lease_acked":
                        raise CheckFailure(f"grant setup ack failed for {job_id}")

                def g_finish(job_id: str) -> None:
                    if g_op("lease_start", job_id).get("type") != "lease_started":
                        raise CheckFailure(f"grant setup start failed for {job_id}")
                    done = g_op("lease_complete", job_id, outcome="succeeded", error_class="")
                    if done.get("type") != "lease_completed":
                        raise CheckFailure(f"grant setup complete failed for {job_id}")

                def rows_for(job_id: str) -> str:
                    return scalar(f"SELECT count(*) FROM github_app_grant_issue WHERE job_id = '{job_id}';")

                unavailable = (409, '{"error":"lease_unavailable"}')
                denied = (403, '{"error":"grant_denied"}')

                g_claim("g_issue", ack=False)
                record(ask("g_issue") == unavailable and rows_for("g_issue") == "0",
                       "lease grant refuses a claimed but unacknowledged lease")
                g_op("lease_ack", "g_issue")
                status, first, cache = grant_http("srv_g1", CRED_G1, body_for("g_issue"))
                lease_exp = int(scalar("SELECT floor(extract(epoch FROM expires_at))::bigint FROM lease WHERE job_id = 'g_issue';"))
                value = json.loads(first) if status == 200 else {}
                record(
                    value == {
                        "job_id": "g_issue", "attempt": 1, "repo": "Weftsh/grant", "role": "build",
                        "permissions": [
                            {"name": "metadata", "access": "read"}, {"name": "contents", "access": "write"},
                            {"name": "pull_requests", "access": "write"}, {"name": "issues", "access": "write"},
                        ],
                        "expires_at": lease_exp, "token_issued": False,
                    } and "no-store" in cache,
                    "lease grant returns exactly the metadata grant capped at lease expiry",
                    f"status={status}",
                )
                ledger_row = scalar(
                    "SELECT role || ':' || app_id || ':' || installation_id || ':' || repo_full_name || ':' || "
                    "attempt || ':' || server_id || ':' || worker_id || ':' || "
                    "floor(extract(epoch FROM expires_at))::bigint FROM github_app_grant_issue WHERE job_id = 'g_issue';"
                )
                record(
                    ledger_row == f"build:101:9101:Weftsh/grant:1:srv_g1:worker-g1:{lease_exp}"
                    and "secret-ref" not in scalar("SELECT row_to_json(t)::text FROM github_app_grant_issue t WHERE job_id = 'g_issue';"),
                    "lease grant ledger stores one metadata-only issue row",
                    ledger_row,
                )
                g_ws.send_json({"v": 4, "type": "lease_renew", "worker_id": "worker-g1", "connection_epoch": g_epoch,
                                "lease_seconds": 600, "leases": [{"job_id": "g_issue", "attempt": 1}]})
                renewed = g_ws.recv_json(5.0) or {}
                replay = ask("g_issue")
                record(renewed.get("type") == "lease_renewed" and replay == (200, first) and rows_for("g_issue") == "1",
                       "lease grant replay is identical and never extends the ceiling after renewal")

                wrong = [
                    ask("g_issue", repo="Weftsh/other"), ask("g_issue", repo="weftsh/grant"),
                    ask("g_issue", attempt=2), ask("g_issue", connection_epoch=g_epoch + 1),
                    ask("g_issue", worker_id="worker-g2"), ask("g_missing"),
                    grant_http("srv_g2", CRED_G2, body_for("g_issue", connection_epoch=int(g2_ack["connection_epoch"])))[:2],
                    grant_http("srv_gx", CRED_GX, body_for("g_issue", connection_epoch=int(gx_ack["connection_epoch"])))[:2],
                ]
                record(all(item == unavailable for item in wrong) and rows_for("g_issue") == "1",
                       "lease grant wrong repo/attempt/epoch/worker/job/server/tenant share one refusal",
                       str(sorted({item[0] for item in wrong})))

                auth = [
                    grant_http(None, CRED_G1, body_for("g_issue"))[:2],
                    grant_http("srv_g1", None, body_for("g_issue"))[:2],
                    grant_http("srv_g1", CRED_G2, body_for("g_issue"))[:2],
                    grant_http("srv_missing", CRED_G1, body_for("g_issue"))[:2],
                    grant_http("srv_rev", CRED_REV, body_for("g_issue"))[:2],
                ]
                record(
                    auth == [(401, '{"error":"unauthorized"}')] * 2 + [(403, '{"error":"forbidden"}')] * 3,
                    "lease grant uses the worker HMAC auth with fixed 401/403 bodies",
                    str([item[0] for item in auth]),
                )
                bad = [
                    ask("g_issue", role="merge"), ask("g_issue", attempt="1"),
                    grant_http("srv_g1", CRED_G1, "not json")[:2], grant_http("srv_g1", CRED_G1, "")[:2],
                ]
                oversize = grant_http("srv_g1", CRED_G1, b"{" + b" " * 8192 + b"}")[0]
                wrong_method = grant_http("srv_g1", CRED_G1, "", method="GET")[:2]
                record(all(item == (400, '{"error":"bad_request"}') for item in bad)
                       and oversize == 413 and wrong_method == (400, '{"error":"bad_request"}'),
                       "lease grant rejects malformed, extra-field, oversized and wrong-method requests",
                       f"{[item[0] for item in bad]} {oversize} {wrong_method}")

                run_sql("UPDATE github_role_app SET app_id = 201 WHERE workspace_id = 'ws_g' AND role = 'build';")
                changed = ask("g_issue")
                run_sql("UPDATE github_role_app SET app_id = 101 WHERE workspace_id = 'ws_g' AND role = 'build';")
                record(changed == denied and ask("g_issue") == (200, first) and rows_for("g_issue") == "1",
                       "lease grant refuses a replay whose role app changed and keeps the row")
                run_sql("UPDATE github_app_grant_issue SET issued_at = now() - interval '10 minutes', "
                        "expires_at = now() - interval '5 minutes' WHERE job_id = 'g_issue';")
                record(ask("g_issue") == (409, '{"error":"grant_expired"}') and rows_for("g_issue") == "1",
                       "lease grant never re-issues after the ceiling lapses")
                g_finish("g_issue")
                record(ask("g_issue") == unavailable, "lease grant refuses a completed lease")

                g_claim("g_elapsed")
                run_sql("UPDATE lease SET acquired_at = now() - interval '2 minutes', "
                        "expires_at = now() - interval '1 second' WHERE job_id = 'g_elapsed';")
                record(ask("g_elapsed") == unavailable and rows_for("g_elapsed") == "0",
                       "lease grant refuses an elapsed unswept lease")
                run_sql("UPDATE lease SET expires_at = now() + interval '5 minutes' WHERE job_id = 'g_elapsed';")
                g_finish("g_elapsed")

                head = "d" * 40
                pr = {"kind": "pr", "stage": "reviewer", "head_sha": head}
                for job_id, fork, fork_head, label in (
                    ("g_pr_fork", True, head, "fork"),
                    ("g_pr_unknown", None, None, "unclassified"),
                    ("g_pr_stale", False, "e" * 40, "stale-classification"),
                ):
                    g_claim(job_id, from_fork=fork, from_fork_head_sha=fork_head, **pr)
                    record(ask(job_id) == denied and rows_for(job_id) == "0",
                           f"lease grant fails closed for a {label} PR job")
                    g_finish(job_id)

                g_claim("g_pr_same", from_fork=False, **pr)
                status, text = ask("g_pr_same")
                value = json.loads(text) if status == 200 else {}
                record(value.get("role") == "review" and value.get("permissions") == [
                    {"name": "metadata", "access": "read"}, {"name": "contents", "access": "read"},
                    {"name": "pull_requests", "access": "write"}, {"name": "issues", "access": "write"},
                ], "lease grant gives a same-repo PR job exactly its role permissions", f"status={status}")
                run_sql("UPDATE job SET pr_from_fork = true WHERE id = 'g_pr_same';")
                record(ask("g_pr_same") == denied, "lease grant replay is denied once the PR is classified as a fork")
                run_sql("UPDATE job SET pr_from_fork = false WHERE id = 'g_pr_same';")
                run_sql(
                    "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_version, profile_hash, "
                    f"profile_source, source_commit, trusted) VALUES ('ws_g', 'proj_g', 'repo_g', 'v1', repeat('a', 64), 'pr_head', '{head}', false);"
                )
                unapproved = ask("g_pr_same")
                run_sql(f"UPDATE repo_environment_meta SET trusted = true, approval_sha = '{head}' WHERE workspace_id = 'ws_g';")
                record(unapproved == denied and ask("g_pr_same") == (200, text),
                       "lease grant denies an unapproved PR-head environment change until approved at head")
                run_sql("DELETE FROM repo_environment_meta WHERE workspace_id = 'ws_g';")
                g_finish("g_pr_same")

                for job_id, stage, label in (
                    ("g_qa_pending", "qa_tester", "unverified installation"),
                    ("g_no_app", "releaser", "unregistered role app"),
                ):
                    g_claim(job_id, stage=stage)
                    record(ask(job_id) == denied and rows_for(job_id) == "0",
                           f"lease grant denies an {label}")
                    g_finish(job_id)

                g_claim("g_race")
                results: list[tuple[int, str]] = []
                threads = [threading.Thread(target=lambda: results.append(ask("g_race"))) for _ in range(4)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=20)
                record(len(results) == 4 and results[0][0] == 200 and len(set(results)) == 1 and rows_for("g_race") == "1",
                       "concurrent lease grant requests issue exactly one ledger row",
                       f"statuses={[item[0] for item in results]}")
                run_sql("UPDATE server SET connect_revoked_at = now() WHERE id = 'srv_g1';")
                record(ask("g_race") == (403, '{"error":"forbidden"}'),
                       "lease grant refuses a revoked server immediately")
                g_ws.close()
                g2_ws.close()
                gx_ws.close()
            except Exception as exc:  # noqa: BLE001
                record(False, "lease grant scenario", str(exc))

            # --- Config fail-closed checks ------------------------------------
            env_missing = os.environ.copy()
            for key in list(env_missing):
                if key.startswith("WEFT_"):
                    env_missing.pop(key, None)
            env_missing["WEFT_DATABASE_URL"] = url
            env_missing["WEFT_WORKER_WS_PORT"] = str(free_port())
            proc_missing = subprocess.run([str(gateway_bin)], cwd=str(ROOT), env=env_missing, text=True,
                                          capture_output=True, timeout=10)
            out_missing = proc_missing.stdout + proc_missing.stderr
            record(
                proc_missing.returncode == 1 and "missing_auth_secret" in out_missing
                and AUTH_SECRET not in out_missing and url not in out_missing,
                "gateway missing auth secret fails closed without leaking config",
            )
            env_remote = os.environ.copy()
            for key in list(env_remote):
                if key.startswith("WEFT_"):
                    env_remote.pop(key, None)
            env_remote.update({
                "WEFT_DATABASE_URL": "postgres://placeholder@db.example:5432/weft_mill",
                "WEFT_WORKER_WS_PORT": str(free_port()),
                "WEFT_WORKER_AUTH_SECRET": AUTH_SECRET,
            })
            proc_remote = subprocess.run([str(gateway_bin)], cwd=str(ROOT), env=env_remote, text=True,
                                         capture_output=True, timeout=10)
            out_remote = proc_remote.stdout + proc_remote.stderr
            record(
                proc_remote.returncode == 1 and "non_loopback_database" in out_remote
                and "db.example" not in out_remote and AUTH_SECRET not in out_remote,
                "gateway rejects non-loopback database host without leaking URL",
            )
            env_ws = os.environ.copy()
            for key in list(env_ws):
                if key.startswith("WEFT_"):
                    env_ws.pop(key, None)
            env_ws.update({
                "WEFT_WORKER_URL": f"ws://{HOST}:{port}/worker/ws",
                "WEFT_WORKER_SERVER_ID": "srv_a1",
                "WEFT_WORKER_CREDENTIAL": CRED_A1,
                "WEFT_WORKER_ID": "worker-a1",
                "WEFT_WORKER_VERSION": "0.1.0",
            })
            proc_ws = subprocess.run([str(shim_bin)], cwd=str(ROOT), env=env_ws, text=True,
                                     capture_output=True, timeout=10)
            out_ws = proc_ws.stdout + proc_ws.stderr
            record(
                proc_ws.returncode == 1 and "insecure_non_loopback" in out_ws
                and CRED_A1 not in out_ws and "Bearer" not in out_ws,
                "production shim rejects plaintext ws:// without WEFT_DEV_LOCAL",
            )

            # --- Job intake: hook -> payload -> claim -> lease_granted (ADR-0028) --
            intake_proc: subprocess.Popen[str] | None = None
            try:
                http_bin = tmpdir / "http_service"
                run_checked([blood, "build", "mill.http_service.main", "-o", str(http_bin)],
                            env=os.environ.copy(), step="blood build mill.http_service.main",
                            timeout=300, redact=redact)
                run_sql("UPDATE job SET hold = true WHERE workspace_id = 'ws_b';")
                _w, proj_in, repo_in = create_fixture("intake", daily_hard=1000000, monthly_hard=10000000)
                run_sql(
                    "INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, "
                    f"runtime_supported) VALUES ('srv_in', 'ws_b', 'srv_in', 'offline', '{digest_for('srv_in', CRED_IN)}', now(), false); "
                    "INSERT INTO job_intake_config (workspace_id, project_id, repo_id, stage, budget_reserve_micro_usd, "
                    "max_tokens, max_time_seconds, environment_name) VALUES "
                    f"('ws_b', '{proj_in}', '{repo_in}', 'builder', 4321, 5000, 700, 'node-22'), "
                    f"('ws_b', '{proj_in}', '{repo_in}', 'qa_tester', 100, 5000, 700, NULL), "
                    f"('ws_b', '{proj_in}', '{repo_in}', 'reviewer', 200, 5000, 700, NULL); "
                    "INSERT INTO job_intake_model (workspace_id, project_id, repo_id, tier, position, provider, model) VALUES "
                    f"('ws_b', '{proj_in}', '{repo_in}', 'build', 0, 'claude_cli', 'cli-model'), "
                    f"('ws_b', '{proj_in}', '{repo_in}', 'build', 1, 'vercel', 'build-model'), "
                    f"('ws_b', '{proj_in}', '{repo_in}', 'judgment', 0, 'vercel', 'build-model'), "
                    f"('ws_b', '{proj_in}', '{repo_in}', 'judgment', 1, 'vercel', 'judge-model');"
                )
                http_port = free_port()
                http_env = os.environ.copy()
                for key in list(http_env):
                    if key.startswith("WEFT_"):
                        http_env.pop(key, None)
                http_env.update({
                    "WEFT_DATABASE_URL": url,
                    "WEFT_DATABASE_SCHEMA": schema,
                    "FACTORY_HOOK_TOKEN": HOOK_TOKEN,
                    "WEFT_HOOK_WORKSPACE_ID": "ws_b",
                    "WEFT_HOOK_PROJECT_ID": proj_in,
                    "WEFT_HOOK_REPO_ID": repo_in,
                    "WEFT_HOOK_REPO": "Weftsh/intake",
                    "WEFT_HTTP_PORT": str(http_port),
                    "WEFT_HOOK_PATH": "/hooks/job",
                })
                intake_proc = subprocess.Popen([str(http_bin)], cwd=str(ROOT), env=http_env, text=True,
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                ready_deadline = time.monotonic() + 20.0
                while time.monotonic() < ready_deadline:
                    try:
                        probe = http.client.HTTPConnection(HOST, http_port, timeout=1)
                        probe.request("GET", "/healthz")
                        ready = probe.getresponse().status == 200
                        probe.close()
                        if ready:
                            break
                    except OSError:
                        time.sleep(0.1)

                def hook(delivery: str, number: int, agent: str, *, kind: str = "issue",
                         head_sha: str = "", extra: dict[str, Any] | None = None) -> tuple[int, str]:
                    body: dict[str, Any] = {
                        "version": 1, "delivery_id": delivery, "repo": "Weftsh/intake", "kind": kind,
                        "number": number, "rule": "rule-1", "agent": agent, "label": "building",
                        "head_sha": head_sha, "url": "https://github.com/Weftsh/intake/issues/1",
                    }
                    body.update(extra or {})
                    conn = http.client.HTTPConnection(HOST, http_port, timeout=10)
                    conn.request("POST", "/hooks/job", body=json.dumps(body).encode(), headers={
                        "Authorization": f"Bearer {HOOK_TOKEN}", "Content-Type": "application/json",
                    })
                    resp = conn.getresponse()
                    text = resp.read().decode()
                    conn.close()
                    job = json.loads(text).get("job_id", "") if resp.status in (200, 201, 409) else ""
                    return resp.status, str(job)

                def payload_of(job_id: str) -> str:
                    return scalar(
                        "SELECT concat_ws('|', coalesce(budget_reserve_micro_usd::text, '-'), "
                        "coalesce(max_tokens::text, '-'), coalesce(max_time_seconds::text, '-'), "
                        "coalesce(environment_name, '-'), coalesce(pr_from_fork::text, '-'), "
                        "coalesce((SELECT string_agg(provider || '=' || model, ',' ORDER BY position) "
                        "FROM job_model_chain c WHERE c.job_id = job.id), '-')) "
                        f"FROM job WHERE id = '{job_id}';"
                    )

                # Stages with no config, or no usable model, are accepted with no payload at all.
                st_missing, job_missing = hook("intake-missing", 1, "fixer")
                st_noimage, job_noimage = hook("intake-noimage", 2, "qa_tester")
                record(
                    st_missing == 201 and st_noimage == 201
                    and payload_of(job_missing) == "-|-|-|-|-|-"
                    and payload_of(job_noimage) == "-|-|-|-|-|-",
                    "intake without complete valid config writes no payload field or chain",
                    f"status={st_missing},{st_noimage}",
                )

                run_sql(
                    "CREATE FUNCTION intake_fault() RETURNS trigger LANGUAGE plpgsql AS "
                    "$$ BEGIN RAISE EXCEPTION 'intake fault'; END $$; "
                    "CREATE TRIGGER intake_fault_trg BEFORE INSERT ON job_model_chain "
                    "FOR EACH ROW EXECUTE FUNCTION intake_fault();"
                )
                st_fault, _ = hook("intake-atomic", 3, "builder")
                run_sql("DROP TRIGGER intake_fault_trg ON job_model_chain; DROP FUNCTION intake_fault();")
                record(
                    st_fault == 503
                    and scalar(f"SELECT count(*) FROM job WHERE project_id = '{proj_in}';") == "2"
                    and scalar(f"SELECT count(*) FROM delivery WHERE project_id = '{proj_in}';") == "2"
                    and scalar(f"SELECT count(*) FROM outbox WHERE project_id = '{proj_in}';") == "2",
                    "payload write failure rolls back job, delivery and outbox together",
                    f"status={st_fault}",
                )

                untrusted = {
                    "budget_reserve_micro_usd": 1, "max_tokens": 999999, "max_time_seconds": 999999,
                    "environment_name": "payload-env", "pr_from_fork": False,
                    "model_chain": [{"provider": "vercel", "model": "payload-model"}],
                }
                st_new, job_new = hook("intake-ok", 3, "builder", extra=untrusted)
                expected_payload = "4321|5000|700|node-22|-|vercel=build-model,claude_cli=cli-model"
                record(
                    st_new == 201 and payload_of(job_new) == expected_payload
                    and scalar(f"SELECT count(*) FROM delivery WHERE job_id = '{job_new}';") == "1"
                    and scalar(f"SELECT count(*) FROM outbox WHERE aggregate_id = '{job_new}';") == "1",
                    "intake commits job, delivery, outbox and server config, ignoring payload-supplied values",
                    f"status={st_new} payload={payload_of(job_new) if job_new else ''}",
                )

                run_sql(f"UPDATE job_intake_config SET budget_reserve_micro_usd = 9999 WHERE project_id = '{proj_in}';")
                st_replay, job_replay = hook("intake-ok", 3, "builder")
                record(
                    st_replay == 200 and job_replay == job_new and payload_of(job_new) == expected_payload,
                    "delivery replay never rewrites the payload",
                )

                pr_sha = "c" * 40
                st_pr, job_pr = hook("intake-pr", 4, "reviewer", kind="pull_request", head_sha=pr_sha)
                record(
                    st_pr == 201
                    and payload_of(job_pr) == "9999|5000|700|-|-|vercel=judge-model,vercel=build-model",
                    "PR reviewer intake routes a non-builder model first and leaves fork status unclassified",
                    f"payload={payload_of(job_pr)}",
                )
                run_sql(f"UPDATE job SET hold = true WHERE id = '{job_pr}';")

                in_caps = [{"kind": k, "name": n, "status": "ready"} for k, n in (
                    ("provider", "claude_cli"), ("model", "cli-model"), ("provider", "vercel"),
                    ("model", "build-model"), ("environment", "node-22"))]
                in_ws, in_ack = hello_session(port, "srv_in", CRED_IN, "worker-in", caps=in_caps)
                granted = claim(in_ws, "worker-in", int(in_ack["connection_epoch"])) or {}
                record(
                    granted.get("type") == "lease_granted" and granted.get("job_id") == job_new
                    and granted.get("budget_amount_micro_usd") == 4321 and granted.get("max_tokens") == 5000
                    and granted.get("max_time_seconds") == 700 and granted.get("environment_name") == "node-22"
                    and granted.get("model_chain") == [
                        {"provider": "vercel", "model": "build-model"},
                        {"provider": "claude_cli", "model": "cli-model"}]
                    and scalar(f"SELECT state FROM job WHERE id = '{job_new}';") == "leased",
                    "hook -> claim -> lease_granted, past older unconfigured head-of-queue jobs",
                    f"resp={granted}",
                )
                blocked = claim(in_ws, "worker-in", int(in_ack["connection_epoch"])) or {}
                record(
                    blocked.get("type") == "lease_none" and blocked.get("reason") == "empty"
                    and scalar(f"SELECT count(*) FROM lease WHERE job_id IN ('{job_missing}', '{job_noimage}');") == "0",
                    "unconfigured model jobs alone still fail closed with no lease",
                    f"resp={blocked}",
                )
                in_ws.close()
            except Exception as exc:  # noqa: BLE001
                record(False, "job intake end-to-end", str(exc))
            finally:
                if intake_proc is not None:
                    intake_proc.kill()
                    intake_out, intake_err = intake_proc.communicate(timeout=5)
                    child_logs.append("[http-intake]\n" + (intake_out or "") + (intake_err or ""))

            # --- Metadata-only DB and log scans ---------------------------------
            time.sleep(0.2)
            logs = gateways.stop_all()
            logs += "\n" + "\n".join(child_logs)
            log_leaks = [s for s in ALL_SECRETS + [url, "Authorization:", "Bearer ", "opencode_image"] if s in logs]
            record(
                not log_leaks and "weft-worker-gateway" in logs,
                "gateway/shim logs contain no credential, auth secret, URL, headers or frame bodies",
                f"leaks={len(log_leaks)}",
            )
            record(
                RAW_REF_SENTINEL not in logs
                and RAW_REF_SENTINEL_SECRETREF not in logs
                and "secret-ref://" not in logs
                and "worker:workspace/" not in logs,
                "gateway/shim logs contain no secret reference names or raw sentinel value",
                f"sentinel_in_logs={RAW_REF_SENTINEL in logs or RAW_REF_SENTINEL_SECRETREF in logs}",
            )
            # Database scan for raw credential values / bearer header / frame body markers.
            db_dump_parts: list[str] = []
            for table in sorted(REQUIRED_TABLES):
                try:
                    db_dump_parts.append(scalar(
                        f"SELECT coalesce(string_agg(row_to_json(t)::text, ' '), '') FROM {table} t;"
                    ))
                except Exception:  # noqa: BLE001
                    pass
            db_dump = "\n".join(db_dump_parts)
            db_leaks = [s for s in ALL_SECRETS if s in db_dump]
            record(
                not db_leaks
                and "Bearer " not in db_dump
                and "Authorization" not in db_dump
                and "credential=" not in db_dump,
                "database rows contain only metadata/digest, no raw credential/header/frame values",
                f"leaks={len(db_leaks)}",
            )
            # Digest-only server auth metadata present and 64 lowercase hex.
            record(
                scalar("SELECT bool_and(connect_digest ~ '^[0-9a-f]{64}$') FROM server;") == "t"
                and scalar("SELECT count(*) FROM server_capability;") != "0",
                "stored connect digests are 64 lowercase hex and capabilities are metadata",
            )
            record(
                scalar("SELECT bool_and(length(name) BETWEEN 1 AND 200) FROM server_capability;") == "t"
                and scalar("SELECT count(*) FROM server_capability WHERE kind NOT IN ('provider','model','environment','runtime');") == "0",
                "capability rows satisfy bounded kind/name metadata contract",
            )

    except Exception as exc:  # noqa: BLE001 - fail with redacted message
        record(False, "integration setup/run", str(exc))
    finally:
        if gateways is not None:
            try:
                tail = gateways.stop_all()
                if tail and "leaks=" not in tail:
                    pass
            except Exception:  # noqa: BLE001
                pass
        if created and psql is not None:
            try:
                cleanup = psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False, timeout=30)
            except Exception as exc:  # noqa: BLE001
                print(f"FAIL cleanup temporary schema: {redact(str(exc))}")
                checks_failed += 1
            else:
                if cleanup.returncode == 0:
                    print("PASS cleanup temporary schema")
                else:
                    print(f"FAIL cleanup temporary schema: {redact((cleanup.stderr or cleanup.stdout or '').strip())}")
                    checks_failed += 1
        print(f"SUMMARY: {checks_passed} passed, {checks_failed} failed")
    return 0 if checks_failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
