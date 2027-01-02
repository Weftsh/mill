#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Live Docker lifecycle test for the per-job sandbox and OpenCode adapter (ADR-0030).

Builds `sandbox/Dockerfile` and `mill.sandbox_it.main`, drives the Blood runtime against the
local Docker daemon and checks the result independently with `docker inspect` and probes inside
the sandbox. A test-only model stub stands in for the credential broker, so no credential is
used and no real model is called. Not part of `scripts/gates.sh` or CI.

It creates only objects whose names carry a random run id and removes them on exit.

Usage: python3 scripts/testing/docker_sandbox.py [--keep-image]
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STUB_IMAGE = "python:3-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b"

passed = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global passed
    if not ok:
        raise SystemExit(f"FAIL: {label}\n{detail}")
    passed += 1
    print(f"ok {passed}: {label}")


def run(args: list[str], *, env: dict | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, env=env, timeout=timeout, cwd=ROOT)


def docker(*args: str, must: bool = True) -> str:
    done = run(["docker", *args])
    if must and done.returncode != 0:
        raise SystemExit(f"docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def inside(container: str, script: str, *params: str) -> tuple[int, str]:
    done = run(["docker", "exec", container, "sh", "-c", script, "probe", *params], timeout=120)
    return done.returncode, (done.stdout + done.stderr).strip()


def leftovers(run_id: str) -> list[str]:
    containers = docker("ps", "-a", "--format", "{{.Names}}").split()
    networks = docker("network", "ls", "--format", "{{.Name}}").split()
    return [n for n in containers + networks if n.startswith(("weft-job-", "weft-net-")) and run_id in n]


def main() -> None:
    run_id = secrets.token_hex(4)
    secret = "sentinel-" + secrets.token_hex(16)
    broker = f"weft-it-broker-{run_id}"
    broker_net = f"weft-it-brokernet-{run_id}"
    tag = f"weft-mill-sandbox:it-{run_id}"
    jobs: list[str] = []
    blood = shutil.which("blood") or str(Path.home() / ".blood" / "bin" / "blood")
    tmp = tempfile.mkdtemp(prefix="weft-sandbox-it-")
    try:
        driver = str(Path(tmp) / "sandbox_it")
        built = run([blood, "build", "mill.sandbox_it.main", "-o", driver])
        check(built.returncode == 0, "Blood driver builds", built.stdout[-4000:] + built.stderr[-4000:])

        image_build = run(["docker", "build", "--quiet", "--tag", tag, "sandbox"], timeout=1800)
        check(image_build.returncode == 0, "sandbox image builds with checksum-verified OpenCode 2.7.0",
              image_build.stderr[-4000:])
        image = docker("image", "inspect", tag, "--format", "{{.Id}}")
        check(docker("image", "inspect", image, "--format", "{{.Config.User}}") == "10001:10001",
              "image user is non-root")
        py = run(["docker", "run", "--rm", "--entrypoint", "python3", image, "-c",
                  "import sys; print(sys.version_info[0])"])
        check(py.returncode == 0 and py.stdout.strip() == "3",
              "image includes python3 for repository tests", py.stderr[-1000:])

        docker("network", "create", "--internal", broker_net)
        docker("run", "--detach", "--name", broker, "--network", broker_net,
               "--volume", f"{ROOT / 'scripts/testing/mock_model_broker.py'}:/stub.py:ro",
               STUB_IMAGE, "python3", "/stub.py")

        def drive(phase: str, job: str, **extra: str) -> list[str]:
            jobs.append(job)
            env = dict(os.environ, WEFT_SANDBOX_IT_PHASE=phase, WEFT_SANDBOX_IT_JOB=job,
                       WEFT_SANDBOX_IT_IMAGE=image, WEFT_SANDBOX_IT_BROKER=broker,
                       WEFT_SANDBOX_IT_SECRET=secret)
            env.update(extra)
            done = run([driver], env=env)
            text = done.stdout + done.stderr
            check(secret not in text, f"driver output for {phase} carries no secret value")
            check(done.returncode == 0, f"driver phase {phase} exits 0", text[-4000:])
            return text.splitlines()

        def drive_measured(phase: str, job: str) -> tuple[list[str], int]:
            """Peak RSS of the driver or any one of its docker CLI children, in bytes."""
            jobs.append(job)
            env = dict(os.environ, WEFT_SANDBOX_IT_PHASE=phase, WEFT_SANDBOX_IT_JOB=job,
                       WEFT_SANDBOX_IT_IMAGE=image, WEFT_SANDBOX_IT_BROKER=broker,
                       WEFT_SANDBOX_IT_SECRET=secret)
            measure = ("import resource,subprocess,sys; rc=subprocess.run(sys.argv[1:]).returncode; "
                       "print('peak_rss=%d' % resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss); sys.exit(rc)")
            done = run([sys.executable, "-c", measure, driver], env=env)
            text = done.stdout + done.stderr
            check(secret not in text, f"driver output for {phase} carries no secret value")
            check(done.returncode == 0, f"driver phase {phase} exits 0", text[-4000:])
            unit = 1 if sys.platform == "darwin" else 1024
            return text.splitlines(), int(values(text.splitlines(), "peak_rss")[0]) * unit

        def values(lines: list[str], key: str) -> list[str]:
            return [line[len(key) + 1:] for line in lines if line.startswith(key + "=")]

        job = f"it-{run_id}"
        name = f"weft-job-{job}-a1"
        net = f"weft-net-{job}-a1"
        up = drive("up", job)
        check(values(up, "outcome") == ["ready"] and values(up, "lifecycle_healthy") == ["true"],
              "workspace, prepare, start and healthcheck reach ready", "\n".join(up))
        check("log=prepared with ***" in up, "secret reached prepare and is redacted in its log", "\n".join(up))
        argv = values(up, "argv")
        check(any("--env WEFT_SECRET_0 " in a and " weft-step 1 DATABASE_URL " in a for a in argv)
              and not any("--env DATABASE_URL" in a or secret in a for a in argv),
              "secret is passed under an alias, never in docker argv")

        info = json.loads(docker("inspect", name))[0]
        host = info["HostConfig"]
        check(info["Config"]["User"] == "10001:10001", "container runs as uid 10001")
        check(host["ReadonlyRootfs"] and not host["Privileged"], "read-only root, not privileged")
        check(host["CapDrop"] == ["ALL"] and not host["CapAdd"], "all capabilities dropped")
        check("no-new-privileges" in host["SecurityOpt"], "no-new-privileges set")
        check(not host["Binds"] and info["Mounts"] == [] and not host.get("Mounts"),
              "no bind mounts or volumes, so no host home or Docker socket", json.dumps(info["Mounts"]))
        check(sorted(host["Tmpfs"]) == ["/home/weft", "/tmp", "/workspace"], "only per-job tmpfs mounts")
        check(host["Memory"] == 1024 ** 3 and host["MemorySwap"] == 1024 ** 3, "memory limit set, no swap")
        check(host["NanoCpus"] == 1_500_000_000 and host["PidsLimit"] == 256, "CPU and PID limits set")
        check(host["NetworkMode"] == net and not host["PortBindings"], "job network only, no published ports")
        check(info["Config"]["Entrypoint"] == ["sleep"] and info["Config"]["Cmd"] == ["600"],
              "PID 1 is the wall-clock bound (expiry itself not waited for)")
        check(secret not in json.dumps(info), "secret is not stored in the container config")
        network = json.loads(docker("network", "inspect", net))[0]
        check(network["Internal"]
              and network["Options"].get("com.docker.network.bridge.gateway_mode_ipv4") == "isolated",
              "job network is internal with an isolated gateway")
        check(sorted(c["Name"] for c in network["Containers"].values()) == sorted([name, broker]),
              "job network holds only the sandbox and the broker")

        code, out = inside(name, "id -u; id -g")
        check(out.split() == ["10001", "10001"], "process identity inside is non-root", out)
        code, out = inside(name, "grep -E '^(CapEff|CapBnd|NoNewPrivs|Seccomp):' /proc/self/status")
        status = dict(line.split(":\t") for line in out.splitlines())
        check(int(status["CapEff"], 16) == 0 and int(status["CapBnd"], 16) == 0
              and status["NoNewPrivs"] == "1" and status["Seccomp"] == "2",
              "kernel shows no capabilities, no_new_privs and seccomp filtering", out)
        code, out = inside(name, "cd /sys/fs/cgroup && cat memory.max pids.max cpu.max")
        check(out.split() == [str(1024 ** 3), "256", "150000", "100000"], "cgroup v2 limits are live", out)
        code, out = inside(name, "test ! -e /var/run/docker.sock && test ! -e /run/docker.sock "
                                 "&& ! grep -E '/Users|docker\\.sock|virtiofs' /proc/self/mountinfo")
        check(code == 0, "no Docker socket or host path in the mount table", out)
        code, out = inside(name, "touch /usr/local/bin/x")
        check(code != 0, "root filesystem is not writable", out)
        code, out = inside(name, "head -c 300m /dev/zero > /workspace/fill")
        check(code != 0 and "No space" in out, "workspace size is bounded", out)
        inside(name, "rm -f /workspace/fill")
        code, out = inside(name, "head -c 1500m /dev/zero | tail >/dev/null; echo tail=$?")
        check("tail=137" in out or code == 137, "memory limit kills an over-limit process", out)

        code, out = inside(name, "curl -fsS --max-time 5 http://weft-broker:8080/health")
        check(code == 0 and out == "ok", "broker is reachable by alias", out)
        for target in ["http://1.1.1.1", "https://example.com", "http://169.254.169.254/latest/meta-data/",
                       "http://172.17.0.1", "http://host.docker.internal", "http://host.orb.internal"]:
            code, out = inside(name, "curl -sS --max-time 5 -o /dev/null \"$1\"", target)
            check(code in (6, 7, 28), f"egress blocked: {target}", f"{code} {out}")
        control = run(["docker", "run", "--rm", "--entrypoint", "curl", image, "-sS", "--max-time", "15",
                       "-o", "/dev/null", "http://1.1.1.1"])
        check(control.returncode == 0, "control: the same probe succeeds on an unrestricted network",
              control.stderr)

        agent = drive("agent", job)
        text = "\n".join(agent)
        check(values(agent, "health") == ["ok"], "opencode serve boots and reports version 2.7.0", text)
        check(values(agent, "tool_outcome") == ["Outcome.Succeeded"], "session with a tool call succeeds", text)
        tokens = values(agent, "tool_tokens")
        check(bool(tokens) and int(tokens[0].split(",")[0]) >= 22 and int(tokens[0].split(",")[1]) >= 6,
              "token usage is normalized", text)
        code, proof = inside(name, "cat /workspace/agent-proof")
        check(proof.split() == ["10001", str(len(secret)), "blocked"],
              "agent tool ran in the sandbox as non-root, with the job env and no egress", proof)
        check(values(agent, "cancel_interrupted") == ["true"]
              and values(agent, "cancelled_outcome") == ["Outcome.Interrupted"], "running session is cancelled", text)
        check("session.execution.succeeded" in values(agent, "event"),
              "event window delivers session events", text)
        check(values(agent, "failing_outcome") == ["Outcome.Failed"], "model error normalizes to Failed", text)
        check(values(agent, "missing_session") == ["AgentError.NotFound"], "unknown session normalizes to NotFound", text)
        stub_log = run(["docker", "logs", broker]).stderr
        check("job_token=True" in stub_log and "job_token=False" not in stub_log,
              "model calls reach the broker stub with the per-job token", stub_log[-2000:])

        code, curlrc = inside(name, "stat -c '%a %u' /home/weft/.weft/curlrc; cat /home/weft/.weft/curlrc")
        found = re.search(r'opencode:([0-9a-f]{64})"', curlrc)
        check(curlrc.startswith("600 10001") and found is not None,
              "server password is 32 random bytes in a 0600 file")
        password = found.group(1)
        check(password not in text and password not in docker("inspect", name)
              and password not in docker("top", name, "-eo", "pid,args"),
              "server password is not in driver output, container config or process arguments")
        code, out = inside(name, "curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:4096/api/session")
        check(out == "401", "server refuses requests without the password", out)
        address = json.loads(docker("inspect", name))[0]["NetworkSettings"]["Networks"][net]["IPAddress"]
        probe = run(["docker", "exec", broker, "python3", "-c",
                     "import socket,sys; socket.create_connection((sys.argv[1], 4096), 3)", address])
        check(probe.returncode != 0 and "ConnectionRefused" in probe.stderr,
              "server listens on sandbox loopback only", probe.stderr[-500:])

        again = drive("up", job)
        check(values(again, "outcome") == ["failed:workspace"],
              "a second run of a live job and attempt is refused", "\n".join(again))
        check(docker("inspect", name, "--format", "{{.State.Running}}") == "true"
              and inside(name, "test -f /workspace/agent-proof")[0] == 0
              and docker("network", "inspect", net, "--format", "{{.Name}}") == net,
              "the refused run leaves the live sandbox and network in place")
        late = drive("late", job)
        check(values(late, "exec_outcome") == ["StepOutcome.TimedOut"], "exec past its deadline times out",
              "\n".join(late))
        check(docker("inspect", name, "--format", "{{.State.Running}}") == "false",
              "exec timeout kills the sandbox")

        down = drive("down", job)
        check(values(down, "cleanup_first") == ["true"] and values(down, "cleanup_second") == ["true"],
              "cleanup succeeds and is idempotent", "\n".join(down))
        check(leftovers(run_id) == [], "cleanup removes the container and network", str(leftovers(run_id)))
        attached = docker("inspect", broker, "--format", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}")
        check(attached.split() == [broker_net], "broker is detached from the job network", attached)

        for phase, expected, label in [
            ("cycle", "ready", "full lifecycle in one process"),
            ("fail", "failed:prepare", "failing prepare"),
            ("timeout", "failed:prepare_timeout", "prepare over its deadline"),
        ]:
            out_lines = drive(phase, f"{phase}-{run_id}")
            check(values(out_lines, "outcome") == [expected], f"{label} ends as {expected}", "\n".join(out_lines))
            if phase == "cycle":
                check(values(out_lines, "exec_outcome") == ["StepOutcome.Ok"]
                      and values(out_lines, "exec_log") == ["10001", "***"],
                      "exec runs as non-root and its log is scrubbed", "\n".join(out_lines))
                check(values(out_lines, "cleanup_ready") == ["true"], "ready environment is cleaned up once")
            if phase == "fail":
                check("log=boom ***" in out_lines, "failure log is scrubbed", "\n".join(out_lines))
            check(leftovers(run_id) == [], f"{label} leaves nothing behind", str(leftovers(run_id)))

        for phase, expected, label in [
            ("flood", "failed:prepare", "output written around the 32 KiB cap"),
            ("noisy", "ready", "64 noisy prepare steps"),
        ]:
            noisy_job = f"{phase}-{run_id}"
            out_lines, peak = drive_measured(phase, noisy_job)
            check(values(out_lines, "outcome") == [expected], f"{label} ends as {expected}",
                  "\n".join(out_lines)[-4000:])
            retained = int(values(out_lines, "retained_bytes")[0])
            check(retained <= 262144 + 128 * 1024, f"{label}: retained replay output is bounded", str(retained))
            check(peak < 300 * 1024 * 1024, f"{label}: peak host RSS {peak // (1024 * 1024)} MB is bounded")
            if phase == "flood":
                check("log=output limit exceeded" in out_lines, "the host cap stopped the flood",
                      "\n".join(out_lines)[-4000:])
            drive("down", noisy_job)
            check(leftovers(run_id) == [], f"{label} leaves nothing behind", str(leftovers(run_id)))

        rootless = "name=rootless" in docker("info", "--format", "{{json .SecurityOptions}}")
        if not rootless:
            refused = drive("cycle", f"rootless-{run_id}", WEFT_SANDBOX_IT_ROOTLESS="require")
            check(values(refused, "outcome") == ["failed:workspace"]
                  and "log=sandbox refused: unsupported host" in refused,
                  "a rootful daemon is refused when rootless is required", "\n".join(refused))
            check(leftovers(run_id) == [], "refused host creates nothing")
        unpinned = drive("cycle", f"unpinned-{run_id}", WEFT_SANDBOX_IT_IMAGE="weft-mill-sandbox:latest")
        check(values(unpinned, "outcome") == ["failed:workspace"] and values(unpinned, "argv") == [],
              "an unpinned image runs no docker command", "\n".join(unpinned))

        print(f"PASS: {passed} checks (daemon rootless={rootless}; model and broker are test stubs)")
    finally:
        for job in jobs:
            docker("rm", "--force", "--volumes", f"weft-job-{job}-a1", must=False)
            docker("network", "disconnect", "--force", f"weft-net-{job}-a1", broker, must=False)
            docker("network", "rm", f"weft-net-{job}-a1", must=False)
        docker("rm", "--force", "--volumes", broker, must=False)
        docker("network", "rm", broker_net, must=False)
        if "--keep-image" not in sys.argv:
            docker("rmi", tag, must=False)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
