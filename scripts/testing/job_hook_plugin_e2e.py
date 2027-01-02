#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""End-to-end test of the pinned opencode-github-triggers plugin in jobHook mode.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies db/migrations, seeds one workspace/project/repo, builds
`mill.http_service.main`, starts it on a loopback port with a generated hook token, serves one
open labeled issue from a loopback GitHub REST stub, and runs the real pinned plugin commit
`ed0ffbdbd35fc5b0fffaa3a46767d14405daa35b` (v0.2.0) in jobHook mode through a small generated
Bun harness modeled on the plugin's upstream setup tests. The harness passes a synthetic ctx with
in-memory storage and traps for agent/session/worktree calls, so jobHook mode must not start a
session or create a worktree.

The plugin must POST its deterministic metadata-only trigger to the real service on
`POST /api/job-hook`; the script waits for the job and a second plugin poll, then checks the
persisted job, delivery and metadata-only outbox row, plugin state, logs and cleanup. Tokens and
the database URL stay in child environments and are never printed.

By default the pinned commit is fetched into a temporary directory and dependencies are
installed with `bun install --frozen-lockfile`. Set WEFT_TEST_GITHUB_TRIGGERS_DIR to a
pre-fetched checkout of the exact pinned commit (it must have no local tracked source changes;
dependencies are installed if missing). Bun is found on PATH or via BUN.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/job_hook_plugin_e2e.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from postgres_http import Client, find_blood, wait_ready  # noqa: E402
from postgres_schema import (  # noqa: E402
    MIGRATIONS_DIR,
    CheckFailure,
    Psql,
    redact_secrets,
    url_redaction_hints,
)

PLUGIN_SOURCE = "https://github.com/Weftsh/opencode-github-triggers.git"
PLUGIN_COMMIT = "ed0ffbdbd35fc5b0fffaa3a46767d14405daa35b"
PLUGIN_VERSION = "0.2.0"
REPO = "Weftsh/mill"
WORKSPACE_ID = "ws_plugin_e2e"
PROJECT_ID = "proj_plugin_e2e"
REPO_ID = "repo_plugin_e2e"
RULE_ID = "weft-builder"
LABEL = "building"
AGENT = "builder"
ISSUE_NUMBER = 7
ISSUE_TITLE = "Plugin e2e issue title sentinel"
ISSUE_BODY = "Plugin e2e issue body sentinel"
HOOK_PATH = "/api/job-hook"
EXPECTED_JOB_KEY = f"{REPO}:issue:{ISSUE_NUMBER}:{AGENT}:{RULE_ID}"
EXPECTED_DELIVERY_ID = hashlib.sha256(
    json.dumps([REPO, RULE_ID, "issue", ISSUE_NUMBER, ""], separators=(",", ":")).encode()
).hexdigest()

SEED_SQL = f"""
INSERT INTO workspace (id, name) VALUES ('{WORKSPACE_ID}', 'Plugin E2E Workspace');
INSERT INTO project (id, workspace_id, name) VALUES ('{PROJECT_ID}', '{WORKSPACE_ID}', 'Plugin E2E Project');
INSERT INTO repository (id, workspace_id, full_name) VALUES ('{REPO_ID}', '{WORKSPACE_ID}', '{REPO}');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('{WORKSPACE_ID}', '{PROJECT_ID}', '{REPO_ID}');
"""

HARNESS_JS = r"""
import { mkdirSync, writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

async function main() {
  const pluginEntry = process.env.WEFT_PLUGIN_ENTRY;
  const dir = process.env.WEFT_PLUGIN_DIR;
  const hookUrl = process.env.WEFT_PLUGIN_HOOK_URL;
  const apiBase = process.env.WEFT_PLUGIN_GITHUB_API_BASE;
  const stateFile = process.env.WEFT_PLUGIN_STATE_FILE;
  if (!pluginEntry || !dir || !hookUrl || !apiBase || !stateFile) {
    console.error("WEFT_HARNESS_ERROR missing harness environment");
    process.exit(3);
  }
  const { default: plugin } = await import(pathToFileURL(pluginEntry).href);

  mkdirSync(dir, { recursive: true });
  const forbidden = [];
  const trap = (name) => {
    forbidden.push(name);
    throw new Error(`${name} must not be called in jobHook mode`);
  };
  const storage = new Map();
  const dumpState = () => {
    writeFileSync(stateFile, JSON.stringify(Object.fromEntries(storage)));
  };
  const ctx = {
    location: { directory: dir, project: { id: "proj_plugin_e2e", canonical: dir } },
    options: {
      repo: "Weftsh/mill",
      rules: [
        {
          id: "weft-builder",
          on: "issue",
          label: "building",
          agent: "builder",
          worktree: true,
        },
      ],
      worktree: true,
      poll: 5,
      existing: "trigger",
      tokenEnv: "GITHUB_TOKEN",
      apiBase,
      jobHook: { url: hookUrl, tokenEnv: "FACTORY_HOOK_TOKEN", timeoutMs: 5000 },
    },
    storage: {
      async get(key) {
        const value = storage.get(key);
        return value === undefined ? undefined : structuredClone(value);
      },
      async set(key, value) {
        storage.set(key, structuredClone(value));
        dumpState();
      },
      async remove(key) {
        storage.delete(key);
        dumpState();
      },
    },
    event: {
      subscribe: async () => trap("event.subscribe"),
    },
    agent: {
      list: async () => trap("agent.list"),
    },
    session: {
      get: async () => trap("session.get"),
      create: async () => trap("session.create"),
      prompt: async () => trap("session.prompt"),
      remove: async () => trap("session.remove"),
    },
    worktree: {
      list: async () => trap("worktree.list"),
      create: async () => trap("worktree.create"),
    },
  };

  const cleanup = await plugin.setup(ctx);
  if (typeof cleanup !== "function") {
    console.error("WEFT_HARNESS_ERROR setup returned no cleanup");
    process.exit(3);
  }
  console.log("WEFT_HARNESS_READY");

  let stopping = false;
  const stop = async () => {
    if (stopping) return;
    stopping = true;
    try {
      await cleanup();
      clearInterval(keepAlive);
      if (forbidden.length > 0) {
        console.error("WEFT_HARNESS_FORBIDDEN " + forbidden.join(","));
        process.exitCode = 4;
        return;
      }
      console.log("WEFT_HARNESS_STOPPED");
      process.exitCode = 0;
    } catch (error) {
      clearInterval(keepAlive);
      console.error("WEFT_HARNESS_STOP_ERROR " + (error instanceof Error ? error.message : String(error)));
      process.exitCode = 5;
    }
  };
  const keepAlive = setInterval(() => {}, 60000);
  process.on("SIGTERM", () => {
    void stop();
  });
  process.on("SIGINT", () => {
    void stop();
  });
}

main().catch((error) => {
  console.error("WEFT_HARNESS_ERROR " + (error instanceof Error ? error.message : String(error)));
  process.exit(3);
});
"""


def find_bun() -> str:
    override = os.environ.get("BUN")
    if override:
        return override
    which = shutil.which("bun")
    if which:
        return which
    fallback = Path.home() / ".bun" / "bin" / "bun"
    if fallback.exists():
        return str(fallback)
    raise CheckFailure("bun was not found; put it on PATH or set BUN")


def git(path: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def prepare_plugin_checkout(tmp: Path, bun: str, redact) -> Path:
    override = os.environ.get("WEFT_TEST_GITHUB_TRIGGERS_DIR")
    if override:
        checkout = Path(override).expanduser().resolve()
        if not checkout.is_dir():
            raise CheckFailure("WEFT_TEST_GITHUB_TRIGGERS_DIR is not a directory")
    else:
        checkout = tmp / "opencode-github-triggers"
        checkout.mkdir()
        init = subprocess.run(
            ["git", "init", "-q", str(checkout)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if init.returncode != 0:
            raise CheckFailure(f"could not initialize plugin checkout: {redact((init.stderr or init.stdout).strip())}")
        add = git(checkout, "remote", "add", "origin", PLUGIN_SOURCE)
        if add.returncode != 0:
            raise CheckFailure(f"could not configure plugin remote: {redact((add.stderr or add.stdout).strip())}")
        fetch = git(checkout, "fetch", "--quiet", "--depth", "1", "origin", PLUGIN_COMMIT, timeout=120)
        if fetch.returncode != 0:
            raise CheckFailure(
                "could not fetch pinned plugin commit; set WEFT_TEST_GITHUB_TRIGGERS_DIR to a "
                f"pre-fetched checkout: {redact((fetch.stderr or fetch.stdout).strip()[-800:])}"
            )
        co = git(checkout, "checkout", "--quiet", "--detach", "FETCH_HEAD")
        if co.returncode != 0:
            raise CheckFailure(f"could not check out pinned plugin commit: {redact((co.stderr or co.stdout).strip())}")

    head = git(checkout, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise CheckFailure("plugin checkout is not a git checkout")
    if head.stdout.strip() != PLUGIN_COMMIT:
        raise CheckFailure(
            f"plugin checkout is at {head.stdout.strip()[:12]}, expected pinned commit {PLUGIN_COMMIT[:12]}"
        )
    dirty = git(checkout, "status", "--porcelain", "--", "src", "package.json")
    if dirty.returncode != 0 or dirty.stdout.strip():
        raise CheckFailure("plugin checkout has local source changes")
    package = json.loads((checkout / "package.json").read_text(encoding="utf-8"))
    if package.get("version") != PLUGIN_VERSION:
        raise CheckFailure(f"plugin checkout version is not {PLUGIN_VERSION}")
    entry = checkout / "src" / "index.ts"
    if not entry.is_file():
        raise CheckFailure("plugin checkout is missing src/index.ts")
    if not (checkout / "node_modules" / "@opencode" / "plugin").exists():
        installed = subprocess.run(
            [bun, "install", "--frozen-lockfile"],
            cwd=str(checkout),
            capture_output=True,
            text=True,
            timeout=180,
        )
        if installed.returncode != 0:
            raise CheckFailure(
                f"bun install --frozen-lockfile failed: {redact((installed.stderr or installed.stdout).strip()[-800:])}"
            )
    if not (checkout / "node_modules" / "@opencode" / "plugin").exists():
        raise CheckFailure("plugin dependencies are missing after bun install")
    return checkout


class GitHubStub:
    def __init__(
        self,
        port: int,
        thread: threading.Thread,
        server: ThreadingHTTPServer,
        lock: threading.Lock,
        state: dict[str, Any],
    ):
        self.port = port
        self.thread = thread
        self.server = server
        self.lock = lock
        self.state = state

    def counts(self) -> tuple[int, int]:
        with self.lock:
            return int(self.state["issues"]), int(self.state["pulls"])

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def start_github_stub(github_token: str) -> GitHubStub:
    lock = threading.Lock()
    state: dict[str, Any] = {"issues": 0, "pulls": 0, "bad_auth": 0, "unexpected": []}
    issue = {
        "number": ISSUE_NUMBER,
        "title": ISSUE_TITLE,
        "body": ISSUE_BODY,
        "html_url": f"https://github.com/{REPO}/issues/{ISSUE_NUMBER}",
        "state": "open",
        "labels": [{"name": LABEL}],
        "user": {"login": "plugin-e2e"},
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            pass

        def respond(self, status: int, value: Any) -> None:
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
            path = self.path.split("?", 1)[0]
            if self.headers.get("Authorization") != f"Bearer {github_token}":
                with lock:
                    state["bad_auth"] += 1
                self.respond(401, {"message": "bad credentials"})
                return
            if path == f"/repos/{REPO}/issues":
                with lock:
                    state["issues"] += 1
                self.respond(200, [issue])
                return
            if path == f"/repos/{REPO}/pulls":
                with lock:
                    state["pulls"] += 1
                self.respond(200, [])
                return
            with lock:
                state["unexpected"].append(path)
            self.respond(404, {"message": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return GitHubStub(port, thread, server, lock, state)


def stop_process(proc: subprocess.Popen[bytes] | None, timeout: int = 10) -> int | None:
    if proc is None:
        return None
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    return proc.returncode


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL;\n"
            "never commit the URL. Then rerun: python3 scripts/testing/job_hook_plugin_e2e.py",
            file=sys.stderr,
        )
        return 1

    hook_token = secrets.token_hex(16)
    github_token = secrets.token_hex(16)
    hidden = [hook_token, github_token, "Bearer " + hook_token, "Bearer " + github_token]
    hints = url_redaction_hints(url) + hidden
    psql: Psql | None = None

    def redact(text: str) -> str:
        if not text:
            return ""
        out = psql.redact(text) if psql is not None else text
        return redact_secrets(out, hints)

    schema = f"weft_plugin_e2e_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_plugin_e2e_[a-z0-9_]{1,64}", schema):
        print("FAIL: internal error: unsafe schema name")
        return 1

    passed = 0
    failed = 0
    created_schema = False
    service_proc: subprocess.Popen[bytes] | None = None
    plugin_proc: subprocess.Popen[bytes] | None = None
    stub: GitHubStub | None = None
    tmp_ctx = tempfile.TemporaryDirectory(prefix="weft-plugin-e2e-")
    tmp = Path(tmp_ctx.name)

    def check(ok: bool, name: str, detail: str = "") -> None:
        nonlocal passed
        if not ok:
            raise CheckFailure(name + ((": " + detail) if detail else ""))
        passed += 1
        print(f"ok: {name}", flush=True)

    try:
        psql = Psql(url)
        psql.schema = schema
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created_schema = True
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            psql.run(path.read_text(encoding="utf-8"))
        psql.run(SEED_SQL)

        bun = find_bun()
        checkout = prepare_plugin_checkout(tmp, bun, redact)
        check(True, f"pinned plugin checkout verified at {PLUGIN_COMMIT[:12]} (v{PLUGIN_VERSION})")

        service_port = 0
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            service_port = int(sock.getsockname()[1])
        blood = find_blood()
        binary = tmp / "http_service"
        build = subprocess.run(
            [blood, "build", "mill.http_service.main", "-o", str(binary)],
            cwd=str(ROOT),
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=300,
        )
        if build.returncode != 0:
            raise CheckFailure(f"blood build failed: {redact((build.stderr or build.stdout).strip()[-1200:])}")

        service_log_path = tmp / "service.log"
        service_env = os.environ.copy()
        service_env.update({
            "WEFT_DATABASE_URL": url,
            "WEFT_DATABASE_SCHEMA": schema,
            "FACTORY_HOOK_TOKEN": hook_token,
            "WEFT_HOOK_WORKSPACE_ID": WORKSPACE_ID,
            "WEFT_HOOK_PROJECT_ID": PROJECT_ID,
            "WEFT_HOOK_REPO_ID": REPO_ID,
            "WEFT_HOOK_REPO": REPO,
            "WEFT_HTTP_PORT": str(service_port),
            "WEFT_HOOK_PATH": HOOK_PATH,
        })
        with service_log_path.open("wb") as log_file:
            service_proc = subprocess.Popen(
                [str(binary)],
                cwd=str(ROOT),
                env=service_env,
                stdout=subprocess.DEVNULL,
                stderr=log_file,
            )
        client = Client(service_port, hook_token)
        wait_ready(client, service_proc, redact)
        check(True, "control-plane HTTP service ready on loopback")

        stub = start_github_stub(github_token)
        canonical_dir = tmp / "canonical"
        canonical_dir.mkdir()
        harness_path = tmp / "harness.mjs"
        harness_path.write_text(HARNESS_JS, encoding="utf-8")
        plugin_env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(tmp / "home"),
            "TMPDIR": str(tmp / "plugin-tmp"),
            "LC_ALL": "C",
            "GITHUB_TOKEN": github_token,
            "FACTORY_HOOK_TOKEN": hook_token,
            "WEFT_PLUGIN_ENTRY": str(checkout / "src" / "index.ts"),
            "WEFT_PLUGIN_DIR": str(canonical_dir),
            "WEFT_PLUGIN_HOOK_URL": f"http://127.0.0.1:{service_port}{HOOK_PATH}",
            "WEFT_PLUGIN_GITHUB_API_BASE": f"http://127.0.0.1:{stub.port}",
            "WEFT_PLUGIN_STATE_FILE": str(tmp / "plugin-state.json"),
        }
        Path(plugin_env["HOME"]).mkdir()
        Path(plugin_env["TMPDIR"]).mkdir()
        plugin_log_path = tmp / "plugin.log"
        with plugin_log_path.open("wb") as log_file:
            plugin_proc = subprocess.Popen(
                [bun, "run", str(harness_path)],
                cwd=str(tmp),
                env=plugin_env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )

        def plugin_log() -> str:
            return plugin_log_path.read_text(encoding="utf-8", errors="replace") if plugin_log_path.exists() else ""

        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            if plugin_proc.poll() is not None:
                raise CheckFailure(
                    f"plugin harness exited early ({plugin_proc.returncode}): {redact(plugin_log()[-1200:])}"
                )
            if service_proc.poll() is not None:
                raise CheckFailure(
                    f"service exited early ({service_proc.returncode}): "
                    f"{redact(service_log_path.read_text(encoding='utf-8', errors='replace')[-1200:])}"
                )
            if psql.scalar(f"SELECT count(*) FROM job WHERE workspace_id = '{WORKSPACE_ID}';") == "1":
                break
            time.sleep(0.1)
        else:
            raise CheckFailure(
                f"timed out waiting for plugin job-hook delivery: {redact(plugin_log()[-1200:])}"
            )
        check(True, "real pinned plugin posted to POST /api/job-hook and created a job")

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if plugin_proc.poll() is not None:
                raise CheckFailure(
                    f"plugin harness exited before re-poll ({plugin_proc.returncode}): {redact(plugin_log()[-1200:])}"
                )
            issues, pulls = stub.counts()
            if issues >= 2 and pulls >= 2:
                time.sleep(0.5)
                break
            time.sleep(0.1)
        else:
            issues, pulls = stub.counts()
            raise CheckFailure(f"plugin did not complete a second poll (issues={issues}, pulls={pulls})")
        check(True, "plugin completed a second poll through the GitHub REST stub")

        counts = psql.scalar(
            "SELECT (SELECT count(*) FROM job) || '|' || (SELECT count(*) FROM delivery) || '|' "
            "|| (SELECT count(*) FROM outbox);"
        )
        check(counts == "1|1|1", "re-poll left exactly one job, one delivery and one outbox row", counts)

        job_rows = psql.rows(
            "SELECT json_build_object('id', id, 'workspace_id', workspace_id, 'project_id', project_id, "
            "'repo_id', repo_id, 'job_key', job_key, 'kind', kind, 'number', number, 'stage', stage, "
            "'state', state, 'head_sha', head_sha, 'delivery_id', delivery_id)::text FROM job;"
        )
        job = json.loads(job_rows[0]) if len(job_rows) == 1 else {}
        check(
            len(job_rows) == 1
            and re.fullmatch(r"job_[0-9a-f]{41}", str(job.get("id"))) is not None
            and job.get("workspace_id") == WORKSPACE_ID
            and job.get("project_id") == PROJECT_ID
            and job.get("repo_id") == REPO_ID
            and job.get("job_key") == EXPECTED_JOB_KEY
            and job.get("kind") == "issue"
            and job.get("number") == ISSUE_NUMBER
            and job.get("stage") == AGENT
            and job.get("state") == "queued"
            and job.get("head_sha") is None,
            "job row has expected scoped job_key, kind, number, stage and queued state",
            json.dumps(job),
        )
        check(
            job.get("delivery_id") == EXPECTED_DELIVERY_ID,
            "job carries the plugin deterministic delivery_id",
            str(job.get("delivery_id")),
        )

        job_id = str(job.get("id", ""))
        delivery_rows = psql.rows(
            "SELECT json_build_object('delivery_id', delivery_id, 'workspace_id', workspace_id, "
            "'project_id', project_id, 'repository_id', repository_id, 'source', source, "
            "'event_kind', event_kind, 'event_key', event_key, 'status', status, 'job_id', job_id)::text "
            "FROM delivery;"
        )
        delivery = json.loads(delivery_rows[0]) if len(delivery_rows) == 1 else {}
        check(
            len(delivery_rows) == 1
            and delivery.get("delivery_id") == EXPECTED_DELIVERY_ID
            and delivery.get("workspace_id") == WORKSPACE_ID
            and delivery.get("project_id") == PROJECT_ID
            and delivery.get("repository_id") == REPO_ID
            and delivery.get("source") == "github"
            and delivery.get("event_kind") == "issue"
            and delivery.get("event_key") == EXPECTED_JOB_KEY
            and delivery.get("status") == "processed"
            and delivery.get("job_id") == job_id,
            "delivery row is linked to the created job with the plugin delivery id",
            json.dumps(delivery),
        )

        outbox_rows = psql.rows(
            "SELECT json_build_object('workspace_id', workspace_id, 'project_id', project_id, "
            "'aggregate_type', aggregate_type, 'aggregate_id', aggregate_id, 'event_type', event_type, "
            "'event_key', event_key, 'ordering_key', ordering_key, 'payload', payload)::text FROM outbox;"
        )
        outbox = json.loads(outbox_rows[0]) if len(outbox_rows) == 1 else {}
        payload = outbox.get("payload") if isinstance(outbox.get("payload"), dict) else {}
        check(
            len(outbox_rows) == 1
            and outbox.get("workspace_id") == WORKSPACE_ID
            and outbox.get("project_id") == PROJECT_ID
            and outbox.get("aggregate_type") == "job"
            and outbox.get("aggregate_id") == job_id
            and outbox.get("event_type") == "job.queued"
            and outbox.get("event_key") == f"{job_id}:job.queued:0"
            and outbox.get("ordering_key") == f"{REPO_ID}:issue:{ISSUE_NUMBER}"
            and set(payload.keys()) == {"state", "attempt"}
            and payload.get("state") == "queued"
            and payload.get("attempt") == 0,
            "outbox row is job.queued with a metadata-only payload",
            json.dumps(outbox),
        )

        db_text = psql.rows(
            "SELECT row_to_json(j)::text FROM job j UNION ALL "
            "SELECT row_to_json(d)::text FROM delivery d UNION ALL "
            "SELECT row_to_json(o)::text FROM outbox o;"
        )
        db_joined = "\n".join(db_text)
        check(
            all(token not in db_joined for token in (hook_token, github_token))
            and ISSUE_TITLE not in db_joined
            and ISSUE_BODY not in db_joined,
            "job, delivery and outbox rows contain no tokens, issue title or issue body",
        )

        state_path = tmp / "plugin-state.json"
        state_raw = state_path.read_text(encoding="utf-8") if state_path.exists() else "{}"
        state_doc = json.loads(state_raw)
        state = state_doc.get(f"state:proj_plugin_e2e:{REPO.lower()}", {})
        run = state.get("runs", {}).get(f"{RULE_ID}/issue/{ISSUE_NUMBER}", {}) if isinstance(state, dict) else {}
        expected_run_keys = {"rule", "kind", "number", "agent", "sha", "deliveryId", "status", "hookStatus", "at"}
        check(
            state.get("version") == 1
            and state.get("initialized") is True
            and isinstance(run, dict)
            and set(run.keys()) == expected_run_keys
            and run.get("rule") == RULE_ID
            and run.get("kind") == "issue"
            and run.get("number") == ISSUE_NUMBER
            and run.get("agent") == AGENT
            and run.get("sha") == ""
            and run.get("deliveryId") == EXPECTED_DELIVERY_ID
            and run.get("status") == "queued"
            and run.get("hookStatus") == 201
            and isinstance(run.get("at"), int)
            and "sessionID" not in run
            and "directory" not in run,
            "plugin state records one queued hook run without session or worktree fields",
            state_raw[:800],
        )
        check(
            all(token not in state_raw for token in (hook_token, github_token))
            and ISSUE_TITLE not in state_raw
            and ISSUE_BODY not in state_raw,
            "plugin state contains no tokens, issue title or issue body",
        )

        with stub.lock:
            stub_counts = (stub.state["issues"], stub.state["pulls"])
            bad_auth = stub.state["bad_auth"]
            unexpected = list(stub.state["unexpected"])
        check(
            stub_counts[0] >= 2
            and stub_counts[1] >= 2
            and bad_auth == 0
            and not unexpected,
            "GitHub stub served repeated authenticated issue/pull polls",
            f"issues={stub_counts[0]} pulls={stub_counts[1]} bad_auth={bad_auth} unexpected={unexpected}",
        )

        plugin_rc = stop_process(plugin_proc)
        plugin_proc = None
        service_rc = stop_process(service_proc)
        service_proc = None

        plugin_log_text = plugin_log()
        service_log_text = service_log_path.read_text(encoding="utf-8", errors="replace")
        check(
            service_log_text.count("weft-http route=1 ") == 1
            and "weft-http route=1 status=201" in service_log_text,
            "service handled exactly one job-hook request with 201",
            redact(service_log_text[-1000:]),
        )
        check(
            "weft-http listening on http://127.0.0.1:" in service_log_text
            and all(
                value not in service_log_text
                for value in (
                    hook_token,
                    github_token,
                    url,
                    "postgres://",
                    "Authorization",
                    "Bearer",
                    ISSUE_TITLE,
                    ISSUE_BODY,
                    "Plugin e2e",
                )
            ),
            "service logs are metadata-only with no token, URL or issue content",
            redact(service_log_text[-1000:]),
        )
        check(
            "job hook mode" in plugin_log_text
            and "queued builder for issue #7 via job hook" in plugin_log_text
            and EXPECTED_DELIVERY_ID in plugin_log_text
            and "HTTP 201" in plugin_log_text
            and all(
                value not in plugin_log_text
                for value in (
                    hook_token,
                    github_token,
                    url,
                    "Authorization",
                    "Bearer",
                    ISSUE_TITLE,
                    ISSUE_BODY,
                    "Plugin e2e",
                )
            ),
            "plugin logs show jobHook mode and queued delivery without secrets or issue content",
            redact(plugin_log_text[-1000:]),
        )
        check(
            plugin_rc == 0
            and "WEFT_HARNESS_READY" in plugin_log_text
            and "WEFT_HARNESS_STOPPED" in plugin_log_text
            and "WEFT_HARNESS_FORBIDDEN" not in plugin_log_text
            and "WEFT_HARNESS_ERROR" not in plugin_log_text
            and "WEFT_HARNESS_STOP_ERROR" not in plugin_log_text,
            "synthetic ctx traps were never called and plugin cleanup stopped cleanly",
            f"rc={plugin_rc} log={redact(plugin_log_text[-1000:])}",
        )
        check(service_rc in (0, 143, -15), "control-plane HTTP service stopped cleanly on SIGTERM", str(service_rc))

        if stub is not None:
            stub.close()
            stub = None
    except Exception as exc:  # noqa: BLE001 - fail with a redacted message
        failed = 1
        print(f"FAIL: {redact(str(exc))}", flush=True)
    finally:
        plugin_rc = stop_process(plugin_proc)
        if plugin_proc is not None and plugin_rc not in (0, 143, -15, None):
            failed = 1
            print(f"FAIL: plugin harness cleanup exit {plugin_rc}", flush=True)
        service_rc = stop_process(service_proc)
        if service_proc is not None and service_rc not in (0, 143, -15, None):
            failed = 1
            print(f"FAIL: service cleanup exit {service_rc}", flush=True)
        if stub is not None:
            try:
                stub.close()
            except Exception:
                pass
        if created_schema and psql is not None:
            try:
                cleanup = psql.run(
                    f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;',
                    use_schema=False,
                    check=False,
                    timeout=30,
                )
            except Exception as exc:  # noqa: BLE001 - never traceback with unredacted output
                failed = 1
                print(f"FAIL: cleanup temporary schema: {redact(str(exc))}", flush=True)
            else:
                if cleanup.returncode == 0:
                    if failed == 0:
                        passed += 1
                        print("ok: cleanup temporary schema", flush=True)
                else:
                    failed = 1
                    detail = redact((cleanup.stderr or cleanup.stdout or "").strip())
                    print(f"FAIL: cleanup temporary schema: {detail}", flush=True)
        try:
            tmp_ctx.cleanup()
        except Exception as exc:  # noqa: BLE001 - never traceback with unredacted output
            failed = 1
            print(f"FAIL: cleanup temporary directory: {redact(str(exc))}", flush=True)

    if failed == 0:
        print(f"ok: job-hook plugin e2e ({passed} checks passed)", flush=True)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
