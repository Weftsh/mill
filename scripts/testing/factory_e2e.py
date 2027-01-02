#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Live end-to-end factory test on the throwaway repo `Weftsh/mill-sandbox-test`.

Runs the real control-plane job hook HTTP service, worker gateway, worker shim and Docker
runtime against a disposable local Postgres schema and the real GitHub repository:

  issue (default #1, `--issue N`) -> job hook -> builder job -> sandbox -> checkout -> prompt fetch -> broker
  (hosted `iceman-contributor-free`) -> OpenCode -> branch push -> PR
  -> reviewer PR job (posts VERDICT comment) -> QA PR job (posts TEST VERDICT comment)
  -> merger PR job (requires PASS/PASS on exact head + green CI, then merges).

The short-lived GitHub token is read from `$WEFT_TEST_GITHUB_TOKEN_FILE` (default
`~/.config/weft/sandbox-test-token`) and the OpenCode Go key from `$WEFT_TEST_OPENCODE_KEY_FILE`
(default `~/.config/weft/opencode-e2e.key`). Neither is printed, logged, committed or placed in
argv. Not part of `scripts/gates.sh` or CI.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/factory_e2e.py [--issue N] [--keep-images]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from postgres_schema import MIGRATIONS_DIR, Psql, redact_secrets  # noqa: E402
from postgres_worker import AUTH_SECRET, HOST, Gateways, digest_for, find_blood  # noqa: E402

REPO = "Weftsh/mill-sandbox-test"
OWNER = "sh.weft.mill.owner"
MODEL_PROVIDER = "opencode_go"
MODEL_ID = "iceman-contributor-free"
MODEL_BASE_URL = "https://opencode.ai/inference/go/v1"
MODEL_KEY_ENV = "WEFT_UPSTREAM_KEY_OPENCODE_GO"


class Failure(Exception):
    pass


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


def run(args: list[str], *, env: dict | None = None, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, env=env, timeout=timeout, cwd=ROOT)


def docker(*args: str, must: bool = True, timeout: int = 1800) -> str:
    done = run(["docker", *args], timeout=timeout)
    if must and done.returncode != 0:
        raise Failure(f"docker {args[0]} failed: {done.stderr.strip()[-2000:]}")
    return done.stdout.strip()


class Shim:
    def __init__(self, binary: Path, env: dict[str, str], log: Path):
        self.log_path = log
        self.file = log.open("w")
        self.proc = subprocess.Popen([str(binary)], cwd=ROOT, env=env, text=True,
                                     stdout=self.file, stderr=subprocess.STDOUT)

    def log(self) -> str:
        return self.log_path.read_text()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        self.file.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


class GitHub:
    def __init__(self, token: str):
        self.token = token

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request("https://api.github.com" + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "weft-factory-e2e",
            "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            return e.code, raw

    def __call__(self, method: str, path: str, body: dict | None = None, expect=(200, 201)):
        status, data = self.call(method, path, body)
        if status not in expect:
            raise Failure(f"GitHub {method} {path} -> {status}: {str(data)[:400]}")
        return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue", type=int, default=1, help="open sandbox-test issue number")
    parser.add_argument("--keep-images", action="store_true")
    args = parser.parse_args()
    issue = args.issue
    branch = f"weft-builder-{issue}-a1"
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print("WEFT_TEST_DATABASE_URL is not set", file=sys.stderr)
        return 1
    token_file = Path(os.environ.get("WEFT_TEST_GITHUB_TOKEN_FILE",
                                     str(Path.home() / ".config" / "weft" / "sandbox-test-token")))
    key_file = Path(os.environ.get("WEFT_TEST_OPENCODE_KEY_FILE",
                                   str(Path.home() / ".config" / "weft" / "opencode-e2e.key")))
    try:
        github_token = token_file.read_text().strip()
        model_key = key_file.read_text().strip()
    except OSError as exc:
        print(f"token/key file not readable: {exc}", file=sys.stderr)
        return 1
    if len(github_token) < 20 or len(model_key) < 20:
        print("token/key file does not contain a credential", file=sys.stderr)
        return 1
    gh = GitHub(github_token)

    run_id = secrets.token_hex(4)
    schema = f"weft_test_factory_{run_id}"
    credential = "local-factory-e2e-credential"
    hook_token = secrets.token_hex(16)
    server = f"srv_fe_{run_id}"
    ws, proj, repo_id = "ws_e2e", "proj_e2e", "repo_e2e"
    owner = f"{len(server)}.{server}.w-e2e-{run_id}"
    tags = {
        "sandbox": f"weft-mill-sandbox:factory-e2e-{run_id}",
        "broker": f"weft-mill-broker:factory-e2e-{run_id}",
    }
    hidden = [github_token, model_key, hook_token, AUTH_SECRET, credential, url]

    def redact(text: str) -> str:
        return redact_secrets(text, hidden)

    psql = Psql(url)
    gateways = None
    http_proc = None
    shims: list[Shim] = []
    created_schema = False
    failed = False
    try:
        with tempfile.TemporaryDirectory(prefix="weft-factory-e2e-") as tmp_name:
            tmp = Path(tmp_name)
            blood = find_blood()
            binaries = {}
            for module in ("http_service", "worker_gateway", "worker_shim"):
                binaries[module] = tmp / module
                built = run([blood, "build", f"mill.{module}.main", "-o", str(binaries[module])],
                            env=os.environ.copy(), timeout=600)
                check(built.returncode == 0, f"{module} builds", built.stdout[-3000:] + built.stderr[-3000:])
            for repo_dir, name in (("sandbox", "sandbox"),):
                built = run(["docker", "build", "--quiet", "--tag", tags[name], repo_dir], timeout=1800)
                check(built.returncode == 0, f"{name} image builds", built.stderr[-3000:])
            built = run(["docker", "build", "--quiet", "--file", "broker/Dockerfile", "--tag",
                         tags["broker"], "."], timeout=1800)
            check(built.returncode == 0, "broker image builds", built.stderr[-3000:])
            sandbox_id = docker("image", "inspect", tags["sandbox"], "--format", "{{.Id}}")
            broker_id = docker("image", "inspect", tags["broker"], "--format", "{{.Id}}")

            psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
            created_schema = True
            psql.schema = schema
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                psql.run(path.read_text(encoding="utf-8"))
            psql.run(f"""
INSERT INTO workspace (id, name) VALUES ('{ws}', 'E2E Workspace');
INSERT INTO project (id, workspace_id, name, daily_soft_micro_usd, daily_hard_micro_usd,
    monthly_soft_micro_usd, monthly_hard_micro_usd, hard_cap_backstop_mode, hard_cap_backstop_ref,
    model_credential_refs)
VALUES ('{proj}', '{ws}', 'E2E', 100000000, 200000000, 500000000, 1000000000,
    'provider_cap', 'placeholder-provider-cap-ref', '{{}}');
INSERT INTO repository (id, workspace_id, full_name, default_branch)
    VALUES ('{repo_id}', '{ws}', '{REPO}', 'main');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES ('{ws}', '{proj}', '{repo_id}');
INSERT INTO server (id, workspace_id, name, status, connect_digest, connect_digest_issued_at, runtime_supported)
    VALUES ('{server}', '{ws}', '{server}', 'offline', '{digest_for(server, credential)}', now(), false);
INSERT INTO job_intake_config (workspace_id, project_id, repo_id, stage, budget_reserve_micro_usd,
    max_tokens, max_time_seconds, environment_name, codex_first) VALUES
    ('{ws}', '{proj}', '{repo_id}', 'builder', 5000000, 2000000, 1800, NULL, false),
    ('{ws}', '{proj}', '{repo_id}', 'reviewer', 5000000, 2000000, 1800, NULL, false),
    ('{ws}', '{proj}', '{repo_id}', 'qa_tester', 5000000, 2000000, 1800, NULL, false),
    ('{ws}', '{proj}', '{repo_id}', 'merger', 1000, 1000, 600, NULL, false);
INSERT INTO job_intake_model (workspace_id, project_id, repo_id, tier, position, provider, model, image_input) VALUES
    ('{ws}', '{proj}', '{repo_id}', 'build', 0, '{MODEL_PROVIDER}', '{MODEL_ID}', true),
    ('{ws}', '{proj}', '{repo_id}', 'judgment', 0, '{MODEL_PROVIDER}', '{MODEL_ID}', true),
    ('{ws}', '{proj}', '{repo_id}', 'ops', 0, '{MODEL_PROVIDER}', '{MODEL_ID}', true);
""")
            http_port = free_port()
            http_env = {k: v for k, v in os.environ.items() if not k.startswith(("WEFT_", "FACTORY_"))}
            http_env.update({
                "WEFT_DATABASE_URL": url, "WEFT_DATABASE_SCHEMA": schema,
                "WEFT_HTTP_PORT": str(http_port), "WEFT_HOOK_PATH": "/api/job-hook",
                "FACTORY_HOOK_TOKEN": hook_token, "WEFT_HOOK_WORKSPACE_ID": ws,
                "WEFT_HOOK_PROJECT_ID": proj, "WEFT_HOOK_REPO_ID": repo_id, "WEFT_HOOK_REPO": REPO,
            })
            http_log_path = tmp / "http_service.log"
            http_log = http_log_path.open("w")
            http_proc = subprocess.Popen([str(binaries["http_service"])], cwd=ROOT, env=http_env,
                                         text=True, stdout=http_log, stderr=subprocess.STDOUT)
            check(wait_for(lambda: _port_open(http_port) or http_proc.poll() is not None, 15),
                  "control-plane HTTP service starts", http_log_path.read_text()[-3000:])
            check(http_proc.poll() is None, "control-plane HTTP service stays up", http_log_path.read_text()[-3000:])

            gateways = Gateways(binaries["worker_gateway"], url, schema, redact)
            _name, ws_port, _proc = gateways.start(max_conns=4)

            models = [{
                "provider": MODEL_PROVIDER, "model": MODEL_ID, "base_url": MODEL_BASE_URL,
                "key_env": MODEL_KEY_ENV, "input_rate": 0, "cached_rate": 0, "output_rate": 0,
                "max_output_tokens": 4096, "input_overhead_tokens": 512, "reasoning_effort": "",
            }]

            def shim_env(who: str) -> dict[str, str]:
                env = {k: v for k, v in os.environ.items() if not k.startswith("WEFT_")}
                env.update({
                    "WEFT_WORKER_URL": f"ws://{HOST}:{ws_port}/worker/ws",
                    "WEFT_WORKER_SERVER_ID": server, "WEFT_WORKER_CREDENTIAL": credential,
                    "WEFT_WORKER_ID": who, "WEFT_WORKER_VERSION": "0.1.0",
                    "WEFT_WORKER_OPENCODE_IMAGE": sandbox_id,
                    "WEFT_WORKER_RUNTIME_SUPPORTED": "1", "WEFT_DEV_LOCAL": "1",
                    "WEFT_WORKER_RUNTIME": "docker", "WEFT_WORKER_SANDBOX_ROOTFUL": "1",
                    "WEFT_WORKER_BROKER_IMAGE": broker_id,
                    "WEFT_WORKER_BROKER_MODELS": json.dumps(models),
                    MODEL_KEY_ENV: model_key,
                    "WEFT_WORKER_CHECKOUT_IMAGE": sandbox_id,
                    "WEFT_WORKER_PUBLISH_NETWORK": "bridge",
                    "WEFT_DEV_ALLOW_ENV_TOKEN": "1",
                    "WEFT_DEV_CHECKOUT_TOKEN": github_token,
                    "WEFT_WORKER_HEARTBEAT_SECS": "5", "WEFT_WORKER_RENEW_SECS": "20",
                    "WEFT_WORKER_LEASE_SECS": "60",
                })
                return env

            def start_shim(who: str) -> Shim:
                shim = Shim(binaries["worker_shim"], shim_env(who), tmp / f"{who}.log")
                shims.append(shim)
                return shim

            def post_hook(payload: dict) -> dict:
                data = json.dumps(payload).encode()
                req = urllib.request.Request(f"http://127.0.0.1:{http_port}/api/job-hook", data=data,
                                             method="POST", headers={
                                                 "Authorization": f"Bearer {hook_token}",
                                                 "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=15) as r:
                        return json.loads(r.read().decode())
                except urllib.error.HTTPError as e:
                    raise Failure(f"job hook -> {e.code}: {e.read().decode()[:300]}") from None

            def hook(stage: str, kind: str, number: int, head: str, rule: str) -> str:
                nonce = f"{repo_id}:{stage}:{number}:{time.time_ns()}"
                delivery = hashlib.sha256(nonce.encode()).hexdigest()
                body = {
                    "version": 1, "delivery_id": delivery, "repo": REPO, "kind": kind,
                    "number": number, "rule": rule, "agent": stage, "label": rule,
                    "head_sha": head,
                    "url": f"https://github.com/{REPO}/{'pull' if kind == 'pull_request' else 'issues'}/{number}",
                }
                reply = post_hook(body)
                check(reply.get("job_id") is not None and reply.get("status") in ("created", "existing"),
                      f"{stage} hook creates a job", str(reply))
                return str(reply["job_id"])

            def job_state(job_id: str) -> str:
                return psql.scalar(f"SELECT state FROM job WHERE id = '{job_id}';")

            def wait_job(job_id: str, shim: Shim, timeout: int = 1200) -> str:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if shim.proc.poll() is not None:
                        raise Failure("shim exited before the job finished\n" + redact(shim.log()))
                    st = job_state(job_id)
                    if st in ("succeeded", "failed", "timed_out", "cancelled"):
                        return st
                    time.sleep(0.5)
                return job_state(job_id)

            def fork_update(job_id: str, head: str) -> None:
                psql.run(f"UPDATE job SET pr_from_fork = false, pr_from_fork_head_sha = '{head}' "
                         f"WHERE id = '{job_id}' AND kind = 'pr';")

            # Clean any branch/PR from a previous run of this fixed test branch.
            status, existing = gh.call("GET", f"/repos/{REPO}/git/ref/heads/{branch}")
            if status == 200 and isinstance(existing, dict):
                gh.call("DELETE", f"/repos/{REPO}/git/refs/heads/{branch}")
            open_prs = gh("GET", f"/repos/{REPO}/pulls?state=open&head=Weftsh:{branch}")
            for pr in open_prs or []:
                gh.call("PATCH", f"/repos/{REPO}/pulls/{pr['number']}", {"state": "closed"})

            # 1. Builder issue job through the job hook.
            builder_shim = start_shim("w-builder")
            builder_job = hook("builder", "issue", issue, "", "weft-builder")
            state = wait_job(builder_job, builder_shim)
            builder_shim.stop()
            check(state == "succeeded", f"builder job on issue #{issue} succeeds", redact(builder_shim.log()))
            prs = gh("GET", f"/repos/{REPO}/pulls?state=open&head=Weftsh:{branch}")
            check(len(prs) == 1, "builder opened one pull request", str(prs)[:500])
            pr = prs[0]
            pr_number = int(pr["number"])
            head = str(pr["head"]["sha"])
            check(pr["head"]["ref"] == branch and pr["base"]["ref"] == "main" and len(head) == 40,
                  "pull request is against main at the pushed head", str(pr)[:500])

            # 2. Reviewer and QA PR jobs (worker stopped so fork status is set before claim).
            verdicts = {"reviewer": "VERDICT: PASS", "qa_tester": "TEST VERDICT: PASS"}
            for stage, marker in verdicts.items():
                job = hook(stage, "pull_request", pr_number, head, f"weft-{stage}")
                fork_update(job, head)
                shim = start_shim(f"w-{stage}")
                state = wait_job(job, shim)
                shim.stop()
                check(state == "succeeded", f"{stage} job succeeds", redact(shim.log()))
                comments = gh("GET", f"/repos/{REPO}/issues/{pr_number}/comments?per_page=100")
                tag = f"{marker}\nCommit `{head}`"
                check(any(tag in str(c.get("body", "")) for c in (comments or [])),
                      f"{stage} posted a {marker} comment for head {head[:8]}",
                      str([str(c.get('body','')).splitlines()[:1] for c in (comments or [])]))

            # 3. Wait for CI checks on the exact head, then merger job.
            def ci_green() -> bool:
                data = gh("GET", f"/repos/{REPO}/commits/{head}/check-runs")
                runs = (data or {}).get("check_runs", [])
                if not runs:
                    return False
                return all(r.get("status") == "completed" and r.get("conclusion") == "success"
                           and r.get("head_sha") == head for r in runs)

            check(wait_for(ci_green, 420, 5), "CI checks are green on the PR head",
                  str(gh("GET", f"/repos/{REPO}/commits/{head}/check-runs"))[:800])
            merger_job = hook("merger", "pull_request", pr_number, head, "weft-merger")
            fork_update(merger_job, head)
            shim = start_shim("w-merger")
            state = wait_job(merger_job, shim)
            shim.stop()
            check(state == "succeeded", "merger job succeeds", redact(shim.log()))
            merged = gh("GET", f"/repos/{REPO}/pulls/{pr_number}")
            check(merged.get("merged") is True, "PR is merged after PASS review, PASS QA and green CI",
                  str(merged)[:500])
        print("PASS: factory end-to-end on", REPO)
    except Exception as exc:  # noqa: BLE001
        failed = True
        print(f"FAIL: {redact(str(exc))}")
    finally:
        for shim in shims:
            if not shim.file.closed:
                shim.stop()
        if http_proc is not None and http_proc.poll() is None:
            http_proc.kill()
            http_proc.wait(timeout=5)
        if gateways is not None:
            gateways.stop_all()
        for name in docker("ps", "--all", "--filter", f"label={OWNER}={owner}", "--format", "{{.Names}}", must=False).splitlines():
            docker("rm", "--force", "--volumes", name, must=False)
        for name in docker("network", "ls", "--filter", f"label={OWNER}={owner}", "--format", "{{.Name}}", must=False).splitlines():
            docker("network", "rm", "--force", name, must=False)
        if not args.keep_images:
            for tag in tags.values():
                docker("rmi", tag, must=False)
        if created_schema:
            psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False)
    return 1 if failed else 0


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=0.5):
            return True
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
