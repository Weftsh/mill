#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Live end-to-end test: worker gateway + Postgres + shim + Docker sandbox (ADR-0031).

Builds `sandbox/Dockerfile`, the gateway, the shim and the expiry sweep driver, then drives
real jobs from claim to completion against the local Docker daemon: a job longer than its lease
period, stage failure, exit 124, deadline and container wall clock, a lost lease, a dropped
connection, a killed and restarted shim, and hosts that must lease nothing. Through a TCP proxy it
also covers a resumed short and long lease, eight jobs over slow round trips, and a failed
removal while disconnected. The stage is the dev stage command; no model,
broker or credential is used. Not part of `scripts/gates.sh` or CI.

It creates a temporary schema and Docker objects carrying a random run id, and removes only
those.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/shim_sandbox.py [--keep-image]
"""

from __future__ import annotations

import json
import os
import queue
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from postgres_schema import MIGRATIONS_DIR, CheckFailure, Psql, redact_secrets, url_redaction_hints  # noqa: E402
from postgres_worker import AUTH_SECRET, HOST, Gateways, digest_for, find_blood, run_checked  # noqa: E402

OWNER = "sh.weft.mill.owner"
LEASE_SECS = 8

passed = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global passed
    if not ok:
        raise CheckFailure(f"{label}\n{detail}")
    passed += 1
    print(f"ok {passed}: {label}", flush=True)


def docker(*args: str, must: bool = True, timeout: int = 1800) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, cwd=ROOT)
    if must and done.returncode != 0:
        raise CheckFailure(f"docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def wait_for(what, timeout: float, step: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if what():
            return True
        time.sleep(step)
    return bool(what())


def owned(owner: str) -> list[str]:
    name = f"label={OWNER}={owner}"
    return (docker("ps", "-a", "--filter", name, "--format", "{{.Names}}").split()
            + docker("network", "ls", "--filter", name, "--format", "{{.Name}}").split())


class Proxy:
    """Loopback TCP relay to the gateway: delays, drops, freezes or refuses connections."""

    def __init__(self, target: int, delay: float = 0.0):
        self.target, self.delay = target, delay
        self.frozen = self.refuse = self.closed = False
        self.socks: list[socket.socket] = []
        self.listener = socket.create_server((HOST, 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self.closed:
            try:
                client, _ = self.listener.accept()
                if self.refuse:
                    client.close()
                    continue
                upstream = socket.create_connection((HOST, self.target))
            except OSError:
                continue
            self.socks += [client, upstream]
            for source, sink in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(source, sink), daemon=True).start()

    def _pipe(self, source: socket.socket, sink: socket.socket) -> None:
        pending: queue.Queue = queue.Queue()

        def write() -> None:
            while True:
                due, data = pending.get()
                time.sleep(max(0.0, due - time.monotonic()))
                while self.frozen and not self.closed:
                    time.sleep(0.05)
                try:
                    if not data:
                        sink.shutdown(socket.SHUT_WR)
                        return
                    sink.sendall(data)
                except OSError:
                    return

        threading.Thread(target=write, daemon=True).start()
        while True:
            try:
                data = source.recv(65536)
            except OSError:
                data = b""
            pending.put((time.monotonic() + self.delay, data))
            if not data:
                return

    def drop(self) -> None:
        socks, self.socks = self.socks, []
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        self.closed = True
        self.listener.close()
        self.drop()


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
        return wait_for(lambda: text in self.log() or self.proc.poll() is not None, timeout) and text in self.log()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        self.file.close()


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print("WEFT_TEST_DATABASE_URL is not set", file=sys.stderr)
        return 1
    run_id = secrets.token_hex(4)
    schema = f"weft_test_shim_{run_id}"
    credential = "local-shim-sandbox-credential-placeholder"
    server = f"srv_sb_{run_id}"
    tag = f"weft-mill-sandbox:shim-{run_id}"
    decoy = f"weft-job-decoy-{run_id}-a1"
    hidden = url_redaction_hints(url) + [credential, AUTH_SECRET]

    def redact(text: str) -> str:
        return redact_secrets(text, hidden)

    psql = Psql(url)
    shims: list[Shim] = []
    gateways = None
    created = False
    proxies: list[Proxy] = []
    image = ""
    workers: list[str] = []
    logs: list[str] = []
    failed = False
    try:
        with tempfile.TemporaryDirectory(prefix="weft-shim-sandbox-") as tmp_name:
            tmp = Path(tmp_name)
            blood = find_blood()
            binaries = {}
            for module in ("worker_gateway", "worker_shim", "worker_it"):
                binaries[module] = tmp / module
                run_checked([blood, "build", f"mill.{module}.main", "-o", str(binaries[module])],
                            env=os.environ.copy(), step=f"build {module}", timeout=600, redact=redact)
            docker("build", "--quiet", "--tag", tag, "sandbox")
            image = docker("image", "inspect", tag, "--format", "{{.Id}}")
            rootless = "name=rootless" in docker("info", "--format", "{{json .SecurityOptions}}")

            psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
            created = True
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
INSERT INTO repository (id, workspace_id, full_name) VALUES ('repo_a', 'ws_a', 'Weftsh/mill'),
    ('repo_b', 'ws_a', 'Weftsh/mill-b');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('ws_a', 'proj_a', 'repo_a'),
    ('ws_a', 'proj_a', 'repo_b');
INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, runtime_supported)
VALUES ('{server}', 'ws_a', '{server}', 'offline', '{digest_for(server, credential)}', now(), false);
""")
            gateways = Gateways(binaries["worker_gateway"], url, schema, redact)
            _name, port, gateway_proc = gateways.start()

            def seed(job: str, max_time: int = 600, repo: str = "repo_a", number: int = 1) -> None:
                psql.run(
                    "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, "
                    "provider, model, max_tokens, max_time_seconds, budget_reserve_micro_usd, release_version) "
                    f"VALUES ('{job}', 'ws_a', 'proj_a', '{repo}', 'key:{job}', 'issue', {number}, 'builder', "
                    f"'stub-provider', 'stub-model', 10000, {max_time}, 100, '2027.1.0'); "
                    "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                    f"VALUES ('ws_a', 'proj_a', '{job}', 0, 'stub-provider', 'stub-model');"
                )

            def state(job: str) -> str:
                return psql.scalar(f"SELECT state FROM job WHERE id = '{job}';")

            def slots() -> str:
                return psql.scalar(f"SELECT leased_slots FROM server WHERE id = '{server}';")

            def sweep() -> None:
                env = dict(os.environ, WEFT_TEST_DATABASE_URL=url, WEFT_TEST_SCHEMA=schema)
                run_checked([str(binaries["worker_it"])], env=env, step="sweep", timeout=60, redact=redact)

            def start(worker: str, stage: str, **extra: str) -> Shim:
                workers.append(worker)
                env = {k: v for k, v in os.environ.items() if not k.startswith("WEFT_")}
                env.update({
                    "WEFT_WORKER_URL": f"ws://{HOST}:{port}/worker/ws",
                    "WEFT_WORKER_SERVER_ID": server,
                    "WEFT_WORKER_CREDENTIAL": credential,
                    "WEFT_WORKER_ID": worker,
                    "WEFT_WORKER_VERSION": "0.1.0",
                    "WEFT_WORKER_OPENCODE_IMAGE": image,
                    "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
                    "WEFT_DEV_LOCAL": "1",
                    "WEFT_WORKER_RUNTIME": "docker",
                    "WEFT_WORKER_SANDBOX_ROOTFUL": "0" if rootless else "1",
                    "WEFT_WORKER_SANDBOX_STAGE_COMMAND": stage,
                    "WEFT_WORKER_HEARTBEAT_SECS": "1",
                    "WEFT_WORKER_RENEW_SECS": "2",
                    "WEFT_WORKER_LEASE_SECS": str(LEASE_SECS),
                })
                env.update(extra)
                shim = Shim(binaries["worker_shim"], env, tmp / f"{worker}-{len(shims)}.log")
                shims.append(shim)
                return shim

            def owner(worker: str) -> str:
                return f"{len(server)}.{server}.{worker}"

            def sandbox(job: str) -> str:
                return f"weft-job-{job}-a1"

            def running(job: str, shim: Shim) -> bool:
                return (shim.wait_log(f"event=stage job={job} result=running", 60)
                        and wait_for(lambda: state(job) == "running", 10))

            def finish(shim: Shim) -> None:
                shim.stop()
                logs.append(shim.log())

            # --- hosts that must lease nothing --------------------------------------
            job = f"none-{run_id}"
            seed(job)
            cases = [
                ("unreachable Docker", {"DOCKER_HOST": "unix:///nonexistent/docker.sock"}, "docker_unavailable"),
                ("missing image", {"WEFT_WORKER_OPENCODE_IMAGE": "sha256:" + "0" * 64}, "image_missing"),
                ("no stage", {"WEFT_WORKER_SANDBOX_STAGE_COMMAND": ""}, "no_stage"),
                ("runtime flag off", {"WEFT_WORKER_RUNTIME_SUPPORTED": "0"}, "disabled"),
            ]
            if not rootless:
                cases.append(("rootful daemon", {"WEFT_WORKER_SANDBOX_ROOTFUL": "0"}, "unsupported_host"))
            for label, extra, reason in cases:
                shim = start(f"w-none-{run_id}", "true", **extra)
                ok = shim.wait_log(f"event=sandbox_probe result={reason}")
                time.sleep(3)
                check(ok and state(job) == "queued"
                      and psql.scalar(f"SELECT count(*) FROM lease WHERE job_id = '{job}';") == "0",
                      f"{label}: leases no job", shim.log())
                finish(shim)
            psql.run(f"UPDATE job SET hold = true WHERE id = '{job}';")

            # --- longer than the lease period ---------------------------------------
            worker = f"w-long-{run_id}"
            job = f"long-{run_id}"
            seed(job)
            shim = start(worker, f"sleep {LEASE_SECS * 3}; test \"$(id -u)\" = 10001")
            check(running(job, shim), "claim reaches a running stage in the sandbox", shim.log())
            check(sorted(owned(owner(worker))) == [sandbox(job)], "the sandbox carries this worker's label")
            info = json.loads(docker("inspect", sandbox(job)))[0]
            check(info["HostConfig"]["NetworkMode"] == "none" and info["Mounts"] == []
                  and info["Config"]["User"] == "10001:10001", "offline, unmounted, non-root sandbox")
            top = docker("top", sandbox(job), "-eo", "pid,args")
            check(all(s not in json.dumps(info) and s not in top for s in (credential, AUTH_SECRET, url)),
                  "no credential in the sandbox configuration or process arguments")
            code = docker("exec", sandbox(job), "sh", "-c", "env; cat /proc/1/environ | tr '\\0' '\\n'")
            check(all(s not in code for s in (credential, AUTH_SECRET, url)),
                  "no credential in the sandbox environment")
            expiry = "SELECT extract(epoch FROM expires_at) FROM lease WHERE job_id = '{}' AND state = 'active';"
            first = float(psql.scalar(expiry.format(job)))
            start_time = time.monotonic()
            while time.monotonic() - start_time < LEASE_SECS * 2:
                sweep()
                time.sleep(1)
            check(state(job) == "running" and float(psql.scalar(expiry.format(job))) > first + LEASE_SECS,
                  "the lease is renewed while the stage blocks, past its original period", shim.log())
            check(wait_for(lambda: state(job) == "succeeded", 40), "the long job succeeds", shim.log())
            check(psql.scalar(f"SELECT count(*) || ':' || max(attempt) || ':' || min(state) FROM lease WHERE job_id = '{job}';")
                  == "1:1:released" and slots() == "0", "one attempt, lease released, no slot held")
            check(wait_for(lambda: owned(owner(worker)) == [], 10), "completion removes the sandbox")
            finish(shim)

            # --- stage outcomes ------------------------------------------------------
            for label, command, max_time, expected, error in [
                ("failing stage", "exit 3", 600, "failed", "runtime_error"),
                ("command exiting 124", "timeout 1 sleep 3", 600, "failed", "runtime_error"),
                ("stage over its time limit", "sleep 120", 3, "timed_out", "timeout"),
            ]:
                worker = f"w-out-{run_id}"
                job = f"out{passed}-{run_id}"
                seed(job, max_time)
                shim = start(worker, command)
                done = wait_for(lambda: state(job) == expected, 60)
                got = psql.scalar(f"SELECT state || ':' || coalesce(error_class, '') FROM job_attempt WHERE job_id = '{job}' AND attempt = 1;")
                check(done and got == f"{expected}:{error}", f"{label} completes {expected}/{error}", got + shim.log())
                check(wait_for(lambda: owned(owner(worker)) == [], 15), f"{label} leaves no sandbox")
                finish(shim)
                psql.run(f"UPDATE job SET hold = true WHERE id = '{job}';")

            # --- lost lease -----------------------------------------------------------
            worker = f"w-lost-{run_id}"
            job = f"lost-{run_id}"
            seed(job)
            shim = start(worker, "sleep 300")
            check(running(job, shim), "lost-lease job is running", shim.log())
            psql.run(f"UPDATE job SET hold = true WHERE id = '{job}'; "
                     "UPDATE lease SET acquired_at = now() - interval '20 seconds', expires_at = now() - interval '1 second' "
                     f"WHERE job_id = '{job}' AND state = 'active';")
            sweep()
            check(wait_for(lambda: owned(owner(worker)) == [], 15), "a lost lease kills the sandbox", shim.log())
            check(f"event=sandbox_abort job={job} result=lease_not_held" in shim.log()
                  and f"result=succeeded" not in shim.log() and state(job) != "succeeded" and slots() == "0",
                  "nothing is reported for the lost lease", shim.log())
            finish(shim)

            # --- dropped connection ---------------------------------------------------
            worker = f"w-drop-{run_id}"
            job = f"drop-{run_id}"
            seed(job)
            shim = start(worker, "sleep 300")
            check(running(job, shim), "dropped-connection job is running", shim.log())
            gateway_proc.kill()
            check(wait_for(lambda: owned(owner(worker)) == [], 15),
                  "losing the control plane removes the sandbox", shim.log())
            finish(shim)
            psql.run(f"UPDATE job SET hold = true WHERE id = '{job}'; "
                     "UPDATE lease SET acquired_at = now() - interval '20 seconds', expires_at = now() - interval '1 second' "
                     f"WHERE job_id = '{job}' AND state = 'active';")
            sweep()
            _name, port, gateway_proc = gateways.start()

            # --- crash and restart ------------------------------------------------------
            worker = f"w-crash-{run_id}"
            job = f"crash-{run_id}"
            seed(job)
            shim = start(worker, "sleep 300")
            check(running(job, shim), "crash job is running", shim.log())
            docker("create", "--name", decoy, "--label", f"{OWNER}={owner('someone-else')}", image, "true")
            shim.proc.send_signal(signal.SIGKILL)
            finish(shim)
            check(owned(owner(worker)) == [sandbox(job)], "a killed shim leaves its sandbox behind")
            psql.run(f"UPDATE job SET hold = true WHERE id = '{job}';")
            shim = start(worker, "true")
            check(shim.wait_log("event=sandbox_sweep result=removed") and owned(owner(worker)) == [],
                  "restart removes the leftover sandbox", shim.log())
            check(owned(owner("someone-else")) == [decoy], "another worker's container is left alone")
            next_job = f"after-{run_id}"
            seed(next_job)
            check(wait_for(lambda: state(next_job) == "succeeded", 60),
                  "the restarted worker completes the next job", shim.log())
            finish(shim)

            # --- the spy runtime outside local development ---------------------------
            env = {k: v for k, v in os.environ.items() if not k.startswith("WEFT_")}
            env.update({
                "WEFT_WORKER_URL": "wss://gateway.invalid/worker/ws", "WEFT_WORKER_SERVER_ID": server,
                "WEFT_WORKER_CREDENTIAL": credential, "WEFT_WORKER_ID": f"w-spy-{run_id}",
                "WEFT_WORKER_VERSION": "0.1.0", "WEFT_WORKER_RUNTIME_SUPPORTED": "1",
            })
            spy = subprocess.run([str(binaries["worker_shim"])], cwd=ROOT, env=env, text=True,
                                 capture_output=True, timeout=30)
            check(spy.returncode == 1 and "SpyNeedsDevLocal" in spy.stderr and "event=start" not in spy.stderr,
                  "a supported spy runtime is refused without WEFT_DEV_LOCAL", spy.stderr)

            # --- container wall clock ---------------------------------------------------
            worker = f"w-wall-{run_id}"
            job = f"wall-{run_id}"
            seed(job)
            shim = start(worker, "sleep 300", WEFT_WORKER_SANDBOX_WALL_SECS="8")
            attempt = f"SELECT state || ':' || coalesce(error_class, '') FROM job_attempt WHERE job_id = '{job}' AND attempt = 1;"
            check(wait_for(lambda: state(job) == "timed_out", 40) and psql.scalar(attempt) == "timed_out:timeout",
                  "the container wall clock is reported as a timeout", psql.scalar(attempt) + shim.log())
            finish(shim)
            psql.run(f"UPDATE job SET hold = true WHERE id = '{job}';")

            def proxied(worker: str, stage: str, delay: float = 0.0, **extra: str) -> tuple[Proxy, Shim]:
                proxy = Proxy(port, delay)
                proxies.append(proxy)
                url_through = f"ws://{HOST}:{proxy.port}/worker/ws"
                return proxy, start(worker, stage, WEFT_WORKER_URL=url_through, **extra)

            def resumed(job: str, proxy: Proxy, shim: Shim) -> bool:
                proxy.drop()
                line = f"event=stage job={job} result=running"
                return wait_for(lambda: shim.log().count(line) == 2, 40) and state(job) == "running"

            def release(job: str) -> None:
                psql.run(f"UPDATE job SET hold = true WHERE id = '{job}'; "
                         "UPDATE lease SET acquired_at = now() - interval '900 seconds', "
                         f"expires_at = now() - interval '1 second' WHERE job_id = '{job}' AND state = 'active';")
                sweep()

            # --- resumed leases keep the server's deadline -----------------------------
            worker = f"w-rs-{run_id}"
            job = f"rs-{run_id}"
            seed(job)
            proxy, shim = proxied(worker, "sleep 300")
            check(running(job, shim) and resumed(job, proxy, shim), "a short lease resumes", shim.log())
            proxy.frozen = True
            began = time.monotonic()

            def gone_while_sweeping() -> bool:
                sweep()
                return owned(owner(worker)) == []

            check(wait_for(gone_while_sweeping, 30, 1) and time.monotonic() - began < LEASE_SECS + 6,
                  "after a resume a silent control plane still fences within the lease",
                  f"{time.monotonic() - began:.1f}s\n{shim.log()}")
            finish(shim)
            release(job)
            proxy.close()

            worker = f"w-rl-{run_id}"
            job = f"rl-{run_id}"
            seed(job)
            proxy, shim = proxied(worker, "sleep 100", WEFT_WORKER_LEASE_SECS="300",
                                  WEFT_WORKER_RENEW_SECS="120")
            check(running(job, shim) and resumed(job, proxy, shim), "a long lease resumes", shim.log())
            check(wait_for(lambda: state(job) == "succeeded", 150, 1),
                  "a resumed 300 s lease outlives the default lease length", state(job) + shim.log())
            finish(shim)
            proxy.close()

            # --- slow round trips -------------------------------------------------------
            psql.run(f"UPDATE server SET total_slots = 3 WHERE id = '{server}';")
            for round_trip in (0.3, 1.2):
                label = int(round_trip * 1000)
                worker = f"w-rtt{label}-{run_id}"
                jobs = [f"rtt{label}-{i}-{run_id}" for i in range(8)]
                for i, job in enumerate(jobs):
                    seed(job, repo="repo_a" if i % 2 else "repo_b", number=i + 1)
                proxy, shim = proxied(worker, "sleep 1", round_trip / 2)
                done = wait_for(lambda: all(state(j) == "succeeded" for j in jobs), 180, 1)
                leases = psql.scalar("SELECT count(*) || ':' || max(attempt) FROM lease WHERE job_id LIKE "
                                     f"'rtt{label}-%-{run_id}';")
                check(done and leases == "8:1" and "unexpected_grant" not in shim.log() and slots() == "0",
                      f"eight jobs over a {label} ms round trip each run once and succeed",
                      leases + " " + " ".join(state(j) for j in jobs) + "\n" + shim.log())
                check(wait_for(lambda: owned(owner(worker)) == [], 15), f"{label} ms: no sandbox remains")
                finish(shim)
                proxy.close()

            # --- a removal that fails while disconnected --------------------------------
            worker = f"w-rm-{run_id}"
            job = f"rm-{run_id}"
            seed(job)
            fake = tmp / "fake"
            fake.mkdir()
            marker = fake / "failed"
            (fake / "docker").write_text(
                f'#!/bin/sh\nif [ "$1" = rm ] && [ ! -e "{marker}" ]; then : > "{marker}"; '
                f'echo "daemon busy"; exit 1; fi\nexec "{shutil.which("docker")}" "$@"\n')
            (fake / "docker").chmod(0o755)
            proxy, shim = proxied(worker, "sleep 300", PATH=f"{fake}:{os.environ['PATH']}")
            check(running(job, shim), "failed-removal job is running", shim.log())
            proxy.refuse = True
            proxy.drop()
            check(wait_for(lambda: marker.exists() and owned(owner(worker)) == [], 25),
                  "a failed removal is retried while disconnected", shim.log())
            check(f"event=sandbox_cleanup job={job} result=failed" in shim.log(),
                  "the first removal did fail", shim.log())
            finish(shim)
            release(job)
            proxy.close()

            text = "\n".join(logs) + gateways.stop_all()
            check(all(s not in text for s in (credential, AUTH_SECRET, url)) and "sleep 300" not in text,
                  "shim and gateway logs carry no credential, URL or stage command")
        print(f"PASS: {passed} checks (daemon rootless={rootless}; dev stage command, no model or broker)")
    except Exception as exc:  # noqa: BLE001
        failed = True
        print(f"FAIL: {redact(str(exc))}")
    finally:
        for proxy in proxies:
            proxy.close()
        for shim in shims:
            if shim.proc.poll() is None:
                shim.stop()
        if gateways is not None:
            gateways.stop_all()
        for worker in set(workers):
            for name in owned(f"{len(server)}.{server}.{worker}"):
                docker("rm", "--force", "--volumes", name, must=False)
        docker("rm", "--force", "--volumes", decoy, must=False)
        if "--keep-image" not in sys.argv and image:
            docker("rmi", tag, must=False)
        if created:
            psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
