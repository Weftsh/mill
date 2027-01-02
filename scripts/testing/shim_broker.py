#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Live end-to-end test: worker shim + per-attempt broker + repository checkout + OpenCode (ADR-0034).

Runs a real job through Postgres, the worker gateway, `mill.worker_shim.main` and the Docker
runtime:

- the job's repository is fetched by a hardened fetch container from a local HTTPS git fixture
  and materialized into the empty sandbox before the stage starts;
- a per-attempt broker starts on its own egress network, joins the internal job network as
  `weft-broker` and registers the job's grant;
- the shim fetches the stage prompt from a local HTTP issue fixture (validated bearer token, no
  dev prompt override), renders it worker-side and never logs it;
- OpenCode in the sandbox is driven through the broker to the hosted OpenCode Go free model
  `iceman-contributor-free` over HTTPS, using a short-lived API key from the key file (read on
  the host, passed only as the broker's upstream key env, never printed or logged). The model
  is instructed to read a checked-out repository file with a shell tool, so a missing checkout,
  broker route or tool call fails the job;
- the builder's changed file is streamed to a hardened push container on the fixture network,
  pushed as a new branch and opened as a pull request through the fixture GitHub API;
- the sandbox, broker, push container, fetch container and networks are all removed with the lease;
- a shim killed mid-stage leaves its objects behind and a restarted shim sweeps them.

The fixture server accepts only a random sentinel that exists only in this test's environment.
The hosted model key is read from `$WEFT_TEST_OPENCODE_KEY_FILE` (default
`~/.config/weft/opencode-e2e.key`, 0600) and is never printed, logged or placed in argv.
Only objects carrying a random run id are created and removed. Not part of `scripts/gates.sh` or CI.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/shim_broker.py [--keep-images]
"""

from __future__ import annotations

import http.server
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from postgres_schema import MIGRATIONS_DIR, Psql, redact_secrets  # noqa: E402
from postgres_worker import AUTH_SECRET, HOST, Gateways, digest_for, find_blood  # noqa: E402

OWNER = "sh.weft.mill.owner"
MODEL_PROVIDER = "opencode-go"
MODEL_ID = "iceman-contributor-free"
MODEL_BASE_URL = "https://opencode.ai/inference/go/v1"
MODEL_KEY_ENV = "WEFT_UPSTREAM_KEY_OPENCODE_GO"
PROMPT = ("Use the shell tool exactly once to run: cat versions/v1/f > /workspace/proof.txt "
          "&& id -u >> /workspace/proof.txt\nAfter the command has run, answer with the single "
          "word done.")
LEASE_SECS = 8
WAIT_SECS = 1200

FIXTURE_DOCKERFILE = """\
ARG BASE
FROM $BASE AS ca
USER root
RUN apt-get update && apt-get install -y --no-install-recommends openssl python3 && rm -rf /var/lib/apt/lists/*
RUN mkdir /certs && cd /certs \\
    && openssl req -x509 -newkey rsa:2048 -nodes -days 2 -keyout ca.key -out ca.crt -subj /CN=weft-fixture-ca \\
    && openssl req -newkey rsa:2048 -nodes -keyout server.key -out server.csr -subj /CN=git.fixture.test \\
    && printf 'subjectAltName=DNS:git.fixture.test,DNS:other.fixture.test\\n' > ext \\
    && openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 -extfile ext -out server.crt

FROM ca AS server
COPY git_fixture_server.py /server.py

FROM $BASE AS fetch
USER root
COPY --from=ca /certs/ca.crt /usr/local/share/ca-certificates/weft-fixture.crt
RUN update-ca-certificates
USER 10001:10001
"""


class Failure(Exception):
    pass


def start_prompt_fixture(sentinel: str, body: str):
    """Local HTTP fixture: issue JSON (GET) and pull request create (POST), both bearer-checked."""
    requests: list[tuple[str, bool]] = []
    pulls: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _auth(self) -> bool:
            return self.headers.get("Authorization", "") == f"Bearer {sentinel}"

        def do_GET(self) -> None:
            auth_ok = self._auth()
            requests.append((self.path, auth_ok))
            if self.path == "/repos/acme/chainok/issues/1" and auth_ok:
                payload = json.dumps({"title": "Add multiply function", "body": body}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            auth_ok = self._auth()
            if self.path == "/repos/acme/chainok/pulls" and auth_ok:
                try:
                    doc = json.loads(raw)
                except Exception:  # noqa: BLE001
                    doc = {}
                pulls.append(doc)
                payload = json.dumps({"number": 7, "head": {"ref": doc.get("head", "")}}).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, requests, pulls
def check(ok: bool, label: str, detail: str = "") -> None:
    if not ok:
        raise Failure(f"{label}\n{detail[-8000:]}")
    print(f"ok: {label}", flush=True)


def wait_for(what, timeout: float, step: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if what():
            return True
        time.sleep(step)
    return False


def run(args: list[str], *, env: dict | None = None, timeout: int = 600,
        cwd: Path | str = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, env=env, timeout=timeout, cwd=cwd)


def docker(*args: str, must: bool = True, timeout: int = 1800,
           env: dict | None = None) -> str:
    done = run(["docker", *args], timeout=timeout, env=env)
    if must and done.returncode != 0:
        raise Failure(f"docker {args[0]} failed: {done.stderr.strip()[-2000:]}")
    return done.stdout.strip()


def docker_cmd(*args: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return run(["docker", *args], timeout=timeout)


def container_names(filter_args: list[str]) -> list[str]:
    return [n for n in docker("ps", "--all", "--format", "{{.Names}}", *filter_args).splitlines() if n]


def network_names(filter_args: list[str]) -> list[str]:
    return [n for n in docker("network", "ls", "--format", "{{.Name}}", *filter_args).splitlines() if n]


def owned_containers(owner: str) -> list[str]:
    return container_names(["--filter", f"label={OWNER}={owner}"])


def owned_networks(owner: str) -> list[str]:
    return network_names(["--filter", f"label={OWNER}={owner}"])


class Shim:
    """One `mill.worker_shim.main` process with its log in a file, so it never blocks on a pipe."""

    def __init__(self, binary: Path, env: dict[str, str], log: Path):
        self.log_path = log
        self.file = log.open("w")
        self.proc = subprocess.Popen([str(binary)], cwd=ROOT, env=env, text=True,
                                     stdout=self.file, stderr=subprocess.STDOUT)

    def log(self) -> str:
        return self.log_path.read_text()

    def wait_log(self, text: str, timeout: float = 30) -> bool:
        return wait_for(lambda: text in self.log() or self.proc.poll() is not None, timeout) \
            and text in self.log()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        self.file.close()

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(timeout=10)
        self.file.close()


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print("WEFT_TEST_DATABASE_URL is not set", file=sys.stderr)
        return 1
    key_file = Path(os.environ.get("WEFT_TEST_OPENCODE_KEY_FILE",
                                   str(Path.home() / ".config" / "weft" / "opencode-e2e.key")))
    try:
        model_key = key_file.read_text().strip()
    except OSError as exc:
        print(f"openCode Go key file is not readable: {exc}", file=sys.stderr)
        return 1
    if len(model_key) < 20 or not model_key.startswith("oc_sk_"):
        print("openCode Go key file does not contain a personal API key", file=sys.stderr)
        return 1

    run_id = secrets.token_hex(4)
    schema = f"weft_test_shim_broker_{run_id}"
    credential = "local-shim-broker-credential-placeholder"
    sentinel = "sentinel_" + secrets.token_hex(16)
    server = f"srv_sb_{run_id}"
    worker = f"w-brk-{run_id}"
    crash_worker = f"w-crash-{run_id}"
    owner = f"{len(server)}.{server}.{worker}"
    crash_owner = f"{len(server)}.{server}.{crash_worker}"
    net = f"weft-sb-net-{run_id}"
    git_server = f"weft-sb-git-{run_id}"
    tags = {
        "sandbox": f"weft-mill-sandbox:shim-broker-{run_id}",
        "broker": f"weft-mill-broker:shim-broker-{run_id}",
        "server": f"weft-mill-checkout:shim-broker-server-{run_id}",
        "fetch": f"weft-mill-checkout:shim-broker-fetch-{run_id}",
    }
    prompt_server, prompt_requests, prompt_pulls = start_prompt_fixture(sentinel, PROMPT)
    prompt_port = prompt_server.server_address[1]
    hidden = [sentinel, AUTH_SECRET, credential, url, model_key]

    def redact(text: str) -> str:
        return redact_secrets(text, hidden)

    psql = Psql(url)
    shims: list[Shim] = []
    gateways = None
    created_schema = False
    jobs: list[str] = []
    images: dict[str, str] = {}
    failed = False
    models = [{
        "provider": MODEL_PROVIDER, "model": MODEL_ID, "base_url": MODEL_BASE_URL,
        "key_env": MODEL_KEY_ENV,
        "input_rate": 0, "cached_rate": 0, "output_rate": 0,
        "max_output_tokens": 2048, "input_overhead_tokens": 512, "reasoning_effort": "",
    }]
    try:
        with tempfile.TemporaryDirectory(prefix="weft-shim-broker-") as tmp_name:
            tmp = Path(tmp_name)
            blood = find_blood()
            binaries: dict[str, Path] = {}
            for module in ("worker_gateway", "worker_shim"):
                binaries[module] = tmp / module
                built = run([blood, "build", f"mill.{module}.main", "-o", str(binaries[module])],
                            env=os.environ.copy(), timeout=600)
                check(built.returncode == 0, f"{module} builds", built.stdout[-4000:] + built.stderr[-4000:])

            built = run(["docker", "build", "--quiet", "--tag", tags["sandbox"], "sandbox"])
            check(built.returncode == 0, "sandbox image builds", built.stderr[-4000:])
            sandbox_id = docker("image", "inspect", tags["sandbox"], "--format", "{{.Id}}")
            built = run(["docker", "build", "--quiet", "--file", "broker/Dockerfile", "--tag",
                         tags["broker"], "."])
            check(built.returncode == 0, "broker image builds", built.stderr[-4000:])
            broker_id = docker("image", "inspect", tags["broker"], "--format", "{{.Id}}")
            context = tmp / "fixture"
            context.mkdir()
            (context / "Dockerfile").write_text(FIXTURE_DOCKERFILE)
            shutil.copy(HERE / "git_fixture_server.py", context)
            for target in ("server", "fetch"):
                built = run(["docker", "build", "--quiet", "--build-arg", f"BASE={tags['sandbox']}",
                             "--target", target, "--tag", tags[target], str(context)])
                check(built.returncode == 0, f"fixture {target} image builds", built.stderr[-4000:])
            images = {
                "sandbox": sandbox_id, "broker": broker_id,
                "server": docker("image", "inspect", tags["server"], "--format", "{{.Id}}"),
                "fetch": docker("image", "inspect", tags["fetch"], "--format", "{{.Id}}"),
            }

            psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
            created_schema = True
            psql.schema = schema
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                psql.run(path.read_text(encoding="utf-8"))
            psql.run(f"""
INSERT INTO workspace (id, name) VALUES ('ws_a', 'Workspace A');
INSERT INTO project (id, workspace_id, name, daily_soft_micro_usd, daily_hard_micro_usd,
    monthly_soft_micro_usd, monthly_hard_micro_usd, hard_cap_backstop_mode, hard_cap_backstop_ref,
    model_credential_refs)
VALUES ('proj_a', 'ws_a', 'A', 100000000, 200000000, 500000000, 1000000000,
    'provider_cap', 'placeholder-provider-cap-ref', '{{}}');
INSERT INTO repository (id, workspace_id, full_name, default_branch)
    VALUES ('repo_a', 'ws_a', 'acme/chainok', 'main');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('ws_a', 'proj_a', 'repo_a');
INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, runtime_supported)
VALUES ('{server}', 'ws_a', '{server}', 'offline', '{digest_for(server, credential)}', now(), false);
""")
            gateways = Gateways(binaries["worker_gateway"], url, schema, redact)
            _name, port, _gateway_proc = gateways.start()

            docker("network", "create", net)
            docker("run", "--detach", "--name", git_server, "--network", net,
                   "--network-alias", "git.fixture.test", "--network-alias", "other.fixture.test",
                   "--env", f"SENTINEL={sentinel}", tags["server"], "python3", "/server.py")
            serving = False
            for _ in range(120):
                got = docker_cmd("exec", git_server, "cat", "/tmp/refs.json")
                if got.returncode == 0 and got.stdout:
                    serving = True
                    break
                time.sleep(0.5)
            check(serving, "git fixture server is serving", docker_cmd("logs", git_server).stderr)

            def seed(job: str) -> None:
                jobs.append(job)
                psql.run(
                    "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, "
                    "provider, model, max_tokens, max_time_seconds, budget_reserve_micro_usd, release_version) "
                    f"VALUES ('{job}', 'ws_a', 'proj_a', 'repo_a', 'key:{job}', 'issue', 1, 'builder', "
                    f"'{MODEL_PROVIDER}', '{MODEL_ID}', 2000000, 1200, 5000000, '2027.1.0'); "
                    "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                    f"VALUES ('ws_a', 'proj_a', '{job}', 0, '{MODEL_PROVIDER}', '{MODEL_ID}');"
                )

            def state(job: str) -> str:
                return psql.scalar(f"SELECT state FROM job WHERE id = '{job}';")

            def slots() -> str:
                return psql.scalar(f"SELECT leased_slots FROM server WHERE id = '{server}';")

            def sandbox(job: str) -> str:
                return f"weft-job-{job}-a1"

            def broker(job: str) -> str:
                return f"weft-bkr-{job}-a1"

            def fetch(job: str) -> str:
                return f"weft-fetch-{job}-a1"

            def job_net(job: str) -> str:
                return f"weft-net-{job}-a1"

            def egress_net(job: str) -> str:
                return f"weft-egr-{job}-a1"

            def shim_env(who: str, **extra: str) -> dict[str, str]:
                env = {k: v for k, v in os.environ.items() if not k.startswith("WEFT_")}
                env.update({
                    "WEFT_WORKER_URL": f"ws://{HOST}:{port}/worker/ws",
                    "WEFT_WORKER_SERVER_ID": server,
                    "WEFT_WORKER_CREDENTIAL": credential,
                    "WEFT_WORKER_ID": who,
                    "WEFT_WORKER_VERSION": "0.1.0",
                    "WEFT_WORKER_OPENCODE_IMAGE": images["sandbox"],
                    "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                    "WEFT_DEV_LOCAL": "1",
                    "WEFT_WORKER_RUNTIME": "docker",
                    "WEFT_WORKER_SANDBOX_ROOTFUL": "1",
                    "WEFT_WORKER_PROMPT_API_BASE": f"http://127.0.0.1:{prompt_port}",
                    "WEFT_WORKER_PUBLISH_NETWORK": net,
                    "WEFT_WORKER_BROKER_IMAGE": images["broker"],
                    "WEFT_WORKER_BROKER_MODELS": json.dumps(models),
                    "WEFT_UPSTREAM_KEY_OPENCODE_GO": model_key,
                    "WEFT_WORKER_CHECKOUT_IMAGE": images["fetch"],
                    "WEFT_WORKER_CHECKOUT_NETWORK": net,
                    "WEFT_WORKER_CHECKOUT_REMOTE_BASE": "https://git.fixture.test/",
                    "WEFT_DEV_ALLOW_ENV_TOKEN": "1",
                    "WEFT_DEV_CHECKOUT_TOKEN": sentinel,
                    "WEFT_WORKER_HEARTBEAT_SECS": "1",
                    "WEFT_WORKER_RENEW_SECS": "2",
                    "WEFT_WORKER_LEASE_SECS": str(LEASE_SECS),
                })
                env.update(extra)
                return env

            def start(who: str, **extra: str) -> Shim:
                shim = Shim(binaries["worker_shim"], shim_env(who, **extra),
                            tmp / f"{who}-{len(shims)}.log")
                shims.append(shim)
                return shim

            # --- configuration guards ------------------------------------------------
            def refused(extra: str, remove: str, reason: str) -> None:
                env = shim_env(f"w-ref-{run_id}", WEFT_WORKER_URL="wss://gateway.invalid/worker/ws")
                if remove == "checkout":
                    for key in ("WEFT_WORKER_CHECKOUT_IMAGE", "WEFT_WORKER_CHECKOUT_NETWORK",
                                "WEFT_WORKER_CHECKOUT_REMOTE_BASE"):
                        env.pop(key)
                done = run([str(binaries["worker_shim"])], env=env, timeout=30)
                text = done.stdout + done.stderr
                check(done.returncode == 1 and reason in text and sentinel not in text,
                      f"shim refuses broker/checkout configuration missing {extra}", text)

            refused("checkout", "checkout", "broker_needs_checkout")
            env_no_docker = shim_env(f"w-ref-{run_id}",
                                     WEFT_WORKER_URL="wss://gateway.invalid/worker/ws",
                                     WEFT_WORKER_RUNTIME="spy")
            for key in ("WEFT_WORKER_BROKER_IMAGE", "WEFT_WORKER_BROKER_MODELS"):
                env_no_docker.pop(key)
            done = run([str(binaries["worker_shim"])], env=env_no_docker, timeout=30)
            text = done.stdout + done.stderr
            check(done.returncode == 1 and "checkout_requires_docker" in text
                  and sentinel not in text,
                  "shim refuses checkout configuration without the Docker runtime", text)

            # --- broker + checkout + OpenCode against the hosted free model ------------
            job = f"main-{run_id}"
            seed(job)
            shim = start(worker)
            deadline = time.monotonic() + WAIT_SECS
            inspected = False
            proof: list[str] | None = None
            ticks = 0
            while time.monotonic() < deadline:
                if shim.proc.poll() is not None:
                    raise Failure("shim exited before the job completed\n" + shim.log())
                log = shim.log()
                if not inspected and f"event=stage job={job} result=running" in log \
                        and f"event=checkout job={job} result=ok files=" in log:
                    names = set(container_names([]))
                    check(sandbox(job) in names and broker(job) in names,
                          "sandbox and broker are running during the stage",
                          "\n".join(sorted(names)))
                    check(fetch(job) not in names, "the fetch container is removed after checkout")
                    net_info = json.loads(docker("network", "inspect", job_net(job)))[0]
                    members = sorted(c["Name"] for c in (net_info.get("Containers") or {}).values())
                    check(net_info["Internal"] and members == sorted([sandbox(job), broker(job)]),
                          "the job network is internal and holds only sandbox and broker",
                          json.dumps(net_info))
                    egress_info = json.loads(docker("network", "inspect", egress_net(job)))[0]
                    check(sorted(c["Name"] for c in (egress_info.get("Containers") or {}).values())
                          == [broker(job)], "the broker alone is on the egress network",
                          json.dumps(egress_info))
                    b_info = json.loads(docker("inspect", broker(job)))[0]
                    hc = b_info["HostConfig"]
                    check(hc["ReadonlyRootfs"] is True and "ALL" in hc["CapDrop"]
                          and any("no-new-privileges" in s for s in hc["SecurityOpt"])
                          and hc["Memory"] == 512 * 1024 * 1024 and hc["NetworkMode"] == egress_net(job)
                          and any(m["Destination"] == "/var/lib/weft-broker" for m in b_info["Mounts"]),
                          "the broker runs hardened on its egress network", json.dumps(hc))
                    content = docker_cmd("exec", sandbox(job), "cat", "versions/v1/f")
                    check(content.returncode == 0 and content.stdout == "one\n",
                          "the checked-out repository is materialized in the sandbox",
                          content.stdout + content.stderr)
                    health = docker_cmd("exec", sandbox(job), "curl", "-fsS", "--max-time", "5",
                                        "http://weft-broker:8080/healthz")
                    check(health.returncode == 0 and health.stdout == "ok",
                          "the sandbox reaches the broker's model port by name",
                          health.stdout + health.stderr)
                    blocked = docker_cmd("exec", sandbox(job), "curl", "-sS", "--max-time", "5",
                                         "-o", "/dev/null", "https://example.com")
                    check(blocked.returncode in (6, 7, 28),
                          "the sandbox has no direct egress", blocked.stderr)
                    inspect_env = docker("inspect", sandbox(job))
                    broker_logs = docker_cmd("logs", broker(job))
                    check(sentinel not in inspect_env and model_key not in inspect_env
                          and "WEFT_UPSTREAM_KEY" not in inspect_env
                          and "WEFT_BROKER_ADMIN_TOKEN" not in inspect_env,
                          "the sandbox container carries neither the checkout credential nor broker keys")
                    check(model_key not in broker_logs.stdout + broker_logs.stderr
                          and PROMPT not in broker_logs.stdout + broker_logs.stderr,
                          "broker logs carry neither the model key nor prompt content")
                    proc_env = docker_cmd("exec", sandbox(job), "sh", "-c",
                                          "for p in /proc/[0-9]*; do tr '\\0' '\\n' <$p/environ 2>/dev/null; done")
                    check(sentinel not in proc_env.stdout and model_key not in proc_env.stdout
                          and "WEFT_BROKER_ADMIN_TOKEN" not in proc_env.stdout
                          and "WEFT_UPSTREAM_KEY" not in proc_env.stdout,
                          "no sandbox process holds the checkout credential or broker keys",
                          proc_env.stdout[-2000:])
                    inspected = True
                if inspected and proof is None:
                    got = docker_cmd("exec", sandbox(job), "cat", "/workspace/proof.txt")
                    if got.returncode == 0 and got.stdout:
                        proof = got.stdout.split()
                ticks += 1
                if ticks % 5 == 0 and state(job) in ("succeeded", "failed", "timed_out",
                                                     "cancelled"):
                    break
                time.sleep(0.1)
            check(state(job) == "succeeded", "the job completes through shim -> broker -> OpenCode -> hosted free model",
                  shim.log()[-5000:])
            log = shim.log()
            check(f"event=broker job={job} result=started" in log
                  and f"event=checkout job={job} result=ok files=" in log
                  and f"event=prompt job={job} result=ok" in log
                  and f"event=stage job={job} result=running" in log
                  and f"event=stage job={job} result=succeeded" in log
                  and f"event=publish job={job} result=ok pr=7" in log
                  and f"event=sandbox_cleanup job={job} result=ok" in log,
                  "the shim logs the broker, checkout, prompt, stage, publish and cleanup milestones", log)
            branch = "weft-builder-1-a1"
            shown = docker_cmd("exec", git_server, "git", "--git-dir", "/tmp/repos/acme/chainok.git",
                               "rev-parse", f"refs/heads/{branch}")
            check(shown.returncode == 0 and len(shown.stdout.strip()) == 40,
                  "the builder branch was pushed to the git fixture", shown.stdout + shown.stderr)
            content_in_branch = docker_cmd("exec", git_server, "git", "--git-dir",
                                           "/tmp/repos/acme/chainok.git", "show", f"refs/heads/{branch}:proof.txt")
            check(content_in_branch.returncode == 0 and content_in_branch.stdout == "one\n10001\n",
                  "the pushed branch carries the file the model wrote", content_in_branch.stdout + content_in_branch.stderr)
            check(len(prompt_pulls) == 1 and prompt_pulls[0].get("head") == branch
                  and prompt_pulls[0].get("base") == "main"
                  and "issue #1" in str(prompt_pulls[0].get("title", "")),
                  "a pull request was opened against the base branch through the host API", str(prompt_pulls))
            check(len(prompt_requests) >= 1 and all(
                path == "/repos/acme/chainok/issues/1" and ok for path, ok in prompt_requests),
                "the prompt fixture received an authenticated issue request", str(prompt_requests))
            check(proof == ["one", "10001"],
                  "the model's shell tool read the checked-out file inside the sandbox", str(proof) + "\n" + log)
            attempt = psql.scalar(
                f"SELECT state || ':' || coalesce(error_class, '') FROM job_attempt "
                f"WHERE job_id = '{job}' AND attempt = 1;")
            check(attempt == "succeeded:", "the attempt is recorded as succeeded", attempt)
            check(wait_for(lambda: owned_containers(owner) == [] and owned_networks(owner) == []
                           and slots() == "0", 30),
                  "the sandbox, broker, fetch object and networks are removed",
                  str(owned_containers(owner)) + str(owned_networks(owner)) + slots() + log)
            for name in (sandbox(job), broker(job), fetch(job), "weft-push-" + job + "-a1", job_net(job), egress_net(job)):
                check(docker_cmd("inspect", name).returncode != 0, f"{name} is gone")
            shim.stop()

            # --- a killed shim leaves objects; restart sweeps them ---------------------
            crash = f"crash-{run_id}"
            seed(crash)
            shim = start(crash_worker)
            check(shim.wait_log(f"event=stage job={crash} result=running", 300),
                  "a second job reaches its stage", shim.log())
            names = set(container_names([]))
            check({sandbox(crash), broker(crash)} <= names,
                  "the crashed job's objects exist before the kill", "\n".join(sorted(names)))
            shim.kill()
            psql.run(f"UPDATE job SET hold = true WHERE id = '{crash}';")
            check(owned_containers(crash_owner) != [],
                  "a killed shim leaves its sandbox and broker behind")
            shim = start(crash_worker)
            check(shim.wait_log("event=sandbox_sweep result=removed", 30)
                  and shim.wait_log("event=sandbox_probe result=ok", 30),
                  "the restarted shim sweeps the broker, sandbox and networks",
                  shim.log())
            check(owned_containers(crash_owner) == [] and owned_networks(crash_owner) == [],
                  "no owned object remains after the sweep",
                  str(owned_containers(crash_owner)) + str(owned_networks(crash_owner)))
            shim.stop()

            gateway_logs = gateways.stop_all()
            all_logs = "\n".join([s.log() if not s.file.closed else s.log_path.read_text() for s in shims])\
                + "\n" + gateway_logs
            check(all(sentinel not in text and AUTH_SECRET not in text and credential not in text
                      and url not in text and model_key not in text for text in (all_logs,)),
                  "shim and gateway logs carry no checkout credential, model key, auth secret or database URL")
            check(PROMPT not in all_logs and "gateway.invalid" not in "".join(
                s.log_path.read_text() for s in shims),
                "shim logs carry no prompt content")
        print("PASS: shim broker + checkout + OpenCode live wiring")
    except Exception as exc:  # noqa: BLE001
        failed = True
        print(f"FAIL: {redact(str(exc))}")
    finally:
        prompt_server.shutdown()
        prompt_server.server_close()
        for shim in shims:
            if not shim.file.closed:
                shim.stop()
        if gateways is not None:
            gateways.stop_all()
        for who, own in ((worker, owner), (crash_worker, crash_owner)):
            for name in owned_containers(own):
                docker("rm", "--force", "--volumes", name, must=False)
            for name in owned_networks(own):
                docker("network", "rm", "--force", name, must=False)
        for job in jobs:
            for name in (sandbox(job), fetch(job), broker(job)):
                docker("rm", "--force", "--volumes", name, must=False)
            for name in (job_net(job), egress_net(job)):
                docker("network", "rm", "--force", name, must=False)
        docker("rm", "--force", "--volumes", git_server, must=False)
        docker("network", "rm", "--force", net, must=False)
        if "--keep-images" not in sys.argv:
            for tag in tags.values():
                docker("rmi", tag, must=False)
        if created_schema:
            psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
