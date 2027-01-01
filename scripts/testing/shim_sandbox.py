#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Live end-to-end test: worker gateway + Postgres + shim + Docker sandbox (ADR-0031).

Builds `sandbox/Dockerfile`, the gateway, the shim and the expiry sweep driver, then drives
real jobs from claim to completion against the local Docker daemon: a job longer than its lease
period, stage failure, exit 124 and deadline, a lost lease, a dropped connection, a killed and
restarted shim, and hosts that must lease nothing. The stage is the dev stage command; no model,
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
import secrets
import signal
import subprocess
import sys
import tempfile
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
INSERT INTO repository (id, workspace_id, full_name) VALUES ('repo_a', 'ws_a', 'Weftsh/mill');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('ws_a', 'proj_a', 'repo_a');
INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, runtime_supported)
VALUES ('{server}', 'ws_a', '{server}', 'offline', '{digest_for(server, credential)}', now(), false);
""")
            gateways = Gateways(binaries["worker_gateway"], url, schema, redact)
            _name, port, gateway_proc = gateways.start()

            def seed(job: str, max_time: int = 600) -> None:
                psql.run(
                    "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, "
                    "provider, model, max_tokens, max_time_seconds, budget_reserve_micro_usd, release_version) "
                    f"VALUES ('{job}', 'ws_a', 'proj_a', 'repo_a', 'key:{job}', 'issue', 1, 'builder', "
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
                return f"{server}.{worker}"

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
            docker("create", "--name", decoy, "--label", f"{OWNER}={server}.someone-else", image, "true")
            shim.proc.send_signal(signal.SIGKILL)
            finish(shim)
            check(owned(owner(worker)) == [sandbox(job)], "a killed shim leaves its sandbox behind")
            psql.run(f"UPDATE job SET hold = true WHERE id = '{job}';")
            shim = start(worker, "true")
            check(shim.wait_log("event=sandbox_sweep result=removed") and owned(owner(worker)) == [],
                  "restart removes the leftover sandbox", shim.log())
            check(owned(f"{server}.someone-else") == [decoy], "another worker's container is left alone")
            next_job = f"after-{run_id}"
            seed(next_job)
            check(wait_for(lambda: state(next_job) == "succeeded", 60),
                  "the restarted worker completes the next job", shim.log())
            finish(shim)

            text = "\n".join(logs) + gateways.stop_all()
            check(all(s not in text for s in (credential, AUTH_SECRET, url)) and "sleep 300" not in text,
                  "shim and gateway logs carry no credential, URL or stage command")
        print(f"PASS: {passed} checks (daemon rootless={rootless}; dev stage command, no model or broker)")
    except Exception as exc:  # noqa: BLE001
        failed = True
        print(f"FAIL: {redact(str(exc))}")
    finally:
        for shim in shims:
            if shim.proc.poll() is None:
                shim.stop()
        if gateways is not None:
            gateways.stop_all()
        for worker in set(workers):
            for name in owned(f"{server}.{worker}"):
                docker("rm", "--force", "--volumes", name, must=False)
        docker("rm", "--force", "--volumes", decoy, must=False)
        if "--keep-image" not in sys.argv and image:
            docker("rmi", tag, must=False)
        if created:
            psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
