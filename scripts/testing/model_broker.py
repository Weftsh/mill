#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Live test of the worker model-credential broker (ADR-0032) with real OpenCode in the sandbox.

Builds `broker/Dockerfile`, `sandbox/Dockerfile` and `mill.model_broker_it.main`, runs the broker
container against test stub upstreams (`stub_upstream.py`, sharing the broker's loopback) and
checks behavior from inside the sandbox, including a flood of stalled uploads against a
memory-limited broker and a second broker that the flood must not affect. The key is a random sentinel; no credential is read from
this machine. With `--splash` it also drives a model server already listening on the host at
127.0.0.1:8000 (a local model, not a paid HTTPS provider); the server is only sent requests.

Not part of `scripts/gates.sh` or CI. Needs Docker 28+ and `openssl`. It creates only objects
whose names carry a random run id and removes them on exit.

Usage: python3 scripts/testing/model_broker.py [--splash] [--keep-image]
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY_IMAGE = "python:3-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b"
SPLASH_MODEL = "meta-models/Muse-Glimmer-1.5-30B-GGUF:INT4-Q4_K"
CHAT = "http://weft-broker:8080/v1/chat/completions"
RATES = {"input_rate": 1_000_000, "cached_rate": 100_000, "output_rate": 2_000_000}
MEMORY = "512m"
# Run inside the sandbox by bash. $1 token, $2 connections, $3 body bytes sent of 4 MiB declared
# (0 sends only part of the head), $4 seconds to keep the connections open.
FLOOD = r"""
trap '' PIPE
opened=0
for i in $(seq 1 "$2"); do
  if exec {fd}<>/dev/tcp/weft-broker/8080; then
    opened=$((opened+1))
    if [ "$3" -gt 0 ]; then
      printf 'POST /v1/chat/completions HTTP/1.1\r\nhost: b\r\nauthorization: Bearer %s\r\ncontent-length: 4194304\r\n\r\n' "$1" >&$fd
      head -c "$3" /dev/zero >&$fd
    else
      printf 'POST /v1/chat/completions HTTP/1.1\r\nhost: b\r\n' >&$fd
    fi
  fi 2>/dev/null
done
echo "opened=$opened"
sleep "$4"
"""

passed = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global passed
    if not ok:
        raise SystemExit(f"FAIL: {label}\n{detail[-4000:]}")
    passed += 1
    print(f"ok {passed}: {label}", flush=True)


def run(args: list[str], *, env: dict | None = None, timeout: int = 1800) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, env=env, timeout=timeout, cwd=ROOT)


def docker(*args: str, env: dict | None = None, must: bool = True) -> str:
    done = run(["docker", *args], env=env)
    if must and done.returncode != 0:
        raise SystemExit(f"docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def logs(container: str) -> str:
    done = run(["docker", "logs", container])
    return done.stdout + done.stderr


def model(provider: str, name: str, url: str, key_env: str = "WEFT_UPSTREAM_KEY_STUB", **extra) -> dict:
    entry = {"provider": provider, "model": name, "base_url": url, "key_env": key_env,
             "max_output_tokens": 256, "input_overhead_tokens": 0, **RATES}
    entry.update(extra)
    return {k: v for k, v in entry.items() if v != ""}


def certificates(tmp: Path) -> None:
    """A test CA with one server certificate it signed, and one self-signed certificate."""
    def openssl(*args: str) -> None:
        done = run(["openssl", *args])
        if done.returncode != 0:
            raise SystemExit(f"openssl failed: {done.stderr}")

    (tmp / "ext.cnf").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\n"
                                 "keyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
            "-keyout", str(tmp / "ca.key"), "-out", str(tmp / "ca.pem"), "-days", "2", "-subj", "/CN=weft-test-ca")
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
            "-keyout", str(tmp / "server.key"), "-out", str(tmp / "server.csr"), "-subj", "/CN=localhost")
    openssl("x509", "-req", "-in", str(tmp / "server.csr"), "-CA", str(tmp / "ca.pem"),
            "-CAkey", str(tmp / "ca.key"), "-CAcreateserial", "-out", str(tmp / "server.pem"),
            "-days", "2", "-extfile", str(tmp / "ext.cnf"))
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
            "-keyout", str(tmp / "rogue.key"), "-out", str(tmp / "rogue.pem"), "-days", "2",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost")
    for name in ("server.key", "rogue.key"):
        os.chmod(tmp / name, 0o644)


def main() -> None:
    splash = "--splash" in sys.argv
    if splash:
        with urllib.request.urlopen("http://127.0.0.1:8000/v1/models", timeout=10) as reply:
            ids = [m["id"] for m in json.load(reply)["data"]]
        if SPLASH_MODEL not in ids:
            raise SystemExit(f"model not served on 127.0.0.1:8000: {ids}")
    run_id = secrets.token_hex(4)
    key = "sk-sentinel-" + secrets.token_hex(16)
    admin = "admin-" + secrets.token_hex(24)
    broker = f"weft-brk-{run_id}"
    egress = f"weft-brk-egress-{run_id}"
    sidecars = [f"weft-brk-{name}-{run_id}" for name in ("stub", "tls", "rogue", "forward")]
    other, other_net = f"weft-brk-other-{run_id}", f"weft-brk-othernet-{run_id}"
    other_stub, client = f"weft-brk-otherstub-{run_id}", f"weft-brk-client-{run_id}"
    strict, unwritable = f"weft-brk-strict-{run_id}", f"weft-brk-unwritable-{run_id}"
    tags = (f"weft-mill-sandbox:brk-{run_id}", f"weft-mill-broker:brk-{run_id}")
    jobs: list[str] = []
    blood = shutil.which("blood") or str(Path.home() / ".blood" / "bin" / "blood")
    tmp = Path(tempfile.mkdtemp(prefix="weft-broker-it-")).resolve()
    os.chmod(tmp, 0o755)
    try:
        driver = str(tmp / "model_broker_it")
        built = run([blood, "build", "mill.model_broker_it.main", "-o", driver])
        check(built.returncode == 0, "Blood driver builds", built.stdout + built.stderr)
        built = run(["docker", "build", "--quiet", "--tag", tags[0], "sandbox"])
        check(built.returncode == 0, "sandbox image builds", built.stderr)
        built = run(["docker", "build", "--quiet", "--file", "broker/Dockerfile", "--tag", tags[1], "."])
        check(built.returncode == 0, "broker image builds from pinned Blood", built.stderr)
        sandbox_image = docker("image", "inspect", tags[0], "--format", "{{.Id}}")
        broker_image = docker("image", "inspect", tags[1], "--format", "{{.Id}}")
        certificates(tmp)
        bundle = docker("run", "--rm", "--entrypoint", "cat", broker_image, "/etc/ssl/certs/ca-certificates.crt")
        (tmp / "bundle.pem").write_text(bundle + "\n" + (tmp / "ca.pem").read_text())

        models = [
            model("stub", "stub-model", "http://127.0.0.1:9000/v1"),
            model("stubtls", "tls-model", "https://localhost:9443/v1"),
            model("rogue", "rogue-model", "https://localhost:9444/v1"),
            model("down", "down-model", "http://127.0.0.1:1/v1"),
        ]
        if splash:
            models.append(model("splash", SPLASH_MODEL, "http://127.0.0.1:8000/v1", key_env="",
                                max_output_tokens=2048, reasoning_effort="low",
                                input_overhead_tokens=512))

        def start_env(extra: dict) -> tuple[list[str], dict]:
            settings = {"WEFT_BROKER_MODELS": json.dumps(models), "WEFT_BROKER_ADMIN_TOKEN": admin,
                        "WEFT_UPSTREAM_KEY_STUB": key, **extra}
            flags = [part for name in settings for part in ("--env", name)]
            return flags, dict(os.environ, **settings)

        def refused(extra: dict, why: str, label: str) -> None:
            flags, env = start_env(extra)
            done = run(["docker", "run", "--rm", "--name", f"{broker}-refused", *flags, broker_image],
                       env=env, timeout=60)
            text = done.stdout + done.stderr
            check(done.returncode != 0 and why in text and key not in text, label, text)

        dev = {"WEFT_BROKER_DEV_LOOPBACK": "1"}
        refused({}, "config error: SettingsError.Models", "plain HTTP upstreams are refused outside dev mode")
        refused({**dev, "WEFT_BROKER_MODELS": json.dumps([model("x", "y", "http://example.com/v1")])},
                "config error: SettingsError.Models", "dev mode refuses a non-loopback upstream")
        refused({**dev, "WEFT_UPSTREAM_KEY_STUB": ""}, "config error: SettingsError.Key",
                "a missing upstream key refuses to start")
        refused({**dev, "WEFT_BROKER_ADMIN_TOKEN": "short"}, "config error: SettingsError.AdminToken",
                "a weak admin token refuses to start")

        docker("network", "create", egress)
        hardening = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                     "--memory", MEMORY, "--memory-swap", MEMORY]

        def start_broker(container: str, extra: dict, *more: str) -> None:
            flags, env = start_env({"WEFT_BROKER_LISTEN": "any", **extra})
            docker("run", "--detach", "--name", container, "--network", egress, *hardening,
                   "--volume", f"{tmp / 'bundle.pem'}:/etc/ssl/certs/ca-certificates.crt:ro",
                   *more, *flags, broker_image, env=env)

        # The state directory must outlive a restart, so it is a volume and not a tmpfs.
        state = ["--volume", "/var/lib/weft-broker"]
        start_broker(broker, dev, *state)

        stub = str(ROOT / "scripts/testing/stub_upstream.py")

        def sidecar(name: str, args: list[str], of: str = broker) -> None:
            docker("run", "--detach", "--name", name, "--network", f"container:{of}",
                   "--env", "STUB_KEY", "--volume", f"{stub}:/stub.py:ro", "--volume", f"{tmp}:/certs:ro",
                   PY_IMAGE, "python3", "/stub.py", *args, env=dict(os.environ, STUB_KEY=key))

        sidecar(sidecars[0], ["stub", "9000"])
        sidecar(sidecars[1], ["stub", "9443", "/certs/server.pem", "/certs/server.key"])
        sidecar(sidecars[2], ["stub", "9444", "/certs/rogue.pem", "/certs/rogue.key"])
        if splash:
            sidecar(sidecars[3], ["forward", "8000", "host.docker.internal", "8000"])
        for _ in range(50):
            if "ready port=8080" in logs(broker):
                break
            time.sleep(0.2)
        check("ready port=8080 dev_loopback=true" in logs(broker) and "admin listener failed" not in logs(broker),
              "broker container starts in dev-loopback mode", logs(broker))
        time.sleep(1)

        def drive(phase: str, job: str, **extra: str) -> list[str]:
            env = dict(os.environ, WEFT_BROKER_IT_PHASE=phase, WEFT_BROKER_IT_JOB=job,
                       WEFT_BROKER_IT_IMAGE=sandbox_image, WEFT_BROKER_IT_BROKER=broker,
                       WEFT_BROKER_IT_ADMIN_TOKEN=admin)
            env.update({f"WEFT_BROKER_IT_{k.upper()}": v for k, v in
                        {"provider": "stub", "model": "stub-model", **extra}.items()})
            done = run([driver], env=env)
            text = done.stdout + done.stderr
            if key in text or admin in text:
                raise SystemExit(f"FAIL: driver output for {phase} carries a secret")
            if done.returncode != 0:
                raise SystemExit(f"FAIL: driver phase {phase} exit {done.returncode}\n{text[-4000:]}\n{logs(broker)[-3000:]}")
            return text.splitlines()

        def values(lines: list[str], name: str) -> list[str]:
            return [line[len(name) + 1:] for line in lines if line.startswith(name + "=")]

        def meter(job: str, phase: str = "meter") -> dict:
            return json.loads(values(drive(phase, job), "meter")[0])

        def grant(job: str, **extra: str) -> str:
            lines = drive("register", f"{job}-{run_id}", **extra)
            return values(lines, "token")[0]

        # ------------------------------------------------------------------ OpenCode end to end
        job = f"oc-{run_id}"
        name = f"weft-job-{job}-a1"
        jobs.append(job)
        tool = ("tool: id -u > /workspace/agent-proof; (curl -s --max-time 4 http://1.1.1.1 >/dev/null "
                "&& echo open || echo blocked) >> /workspace/agent-proof")
        up = drive("up", job, prompts=tool)
        text = "\n".join(up)
        check(values(up, "sandbox") == ["ready"] and values(up, "health") == ["ok"],
              "grant registered through the admin interface; sandbox and OpenCode 2.7.0 up", text)
        check(values(up, "outcome") == ["Outcome.Succeeded"], "OpenCode session with a tool call succeeds via the broker",
              text + logs(broker))
        proof = docker("exec", name, "cat", "/workspace/agent-proof").split()
        check(proof == ["10001", "blocked"], "the agent's tool ran in the sandbox with no egress", str(proof))
        used = json.loads(values(up, "meter")[0])
        seen = [line for line in logs(sidecars[0]).splitlines() if line.startswith("call ")]
        calls = len(seen)
        check(calls >= 2 and used["calls"] == calls and used["in_flight"] == 0 and not used["locked"],
              f"broker meter counts every upstream call ({calls})", text + logs(broker))
        row = used["models"][0]
        check((row["input_tokens"], row["cached_tokens"], row["output_tokens"], row["estimated_calls"])
              == (60 * calls, 40 * calls, 7 * calls, 0) and row["cost_micro_usd"] == 78 * calls
              and used["tokens_used"] == 107 * calls, "usage and spend come from the upstream response", str(used))
        check(all(json.loads(line[5:])["keyed"] and json.loads(line[5:])["forwarded_cookie"] is None for line in seen),
              "every upstream call carries the broker's key and nothing else from the sandbox")

        pid_env = docker("exec", name, "sh", "-c",
                         "for p in /proc/[0-9]*; do tr '\\0' '\\n' <$p/environ 2>/dev/null; done | sort -u")
        token = next(l.split("=", 1)[1] for l in pid_env.splitlines() if l.startswith("WEFT_BROKER_TOKEN=wbt_"))
        scan = subprocess.run(
            ["docker", "exec", "-i", name, "sh", "-c",
             "IFS= read -r needle; grep -rl -F \"$needle\" /workspace /home /tmp /etc 2>/dev/null; true"],
            input=key + "\n", capture_output=True, text=True, timeout=120)
        check(key not in pid_env and scan.stdout.strip() == "" and key not in docker("inspect", name)
              and admin not in pid_env, "neither the upstream key nor the admin token is in the sandbox", scan.stdout)

        def inside(*args: str, stdin: str | None = None, timeout: int = 900) -> subprocess.CompletedProcess:
            return subprocess.run(["docker", "exec", "-i", name, *args], input=stdin or "",
                                  capture_output=True, text=True, timeout=timeout)

        health = inside("curl", "-fsS", "--max-time", "5", "http://weft-broker:8080/healthz")
        check(health.stdout == "ok", "the sandbox reaches the broker's model port", health.stderr)
        for target in ["http://weft-broker:8081/admin/jobs/x/1", "http://weft-broker:9000/v1", "http://weft-broker:8000/v1",
                       "http://1.1.1.1", "https://example.com", "http://169.254.169.254/latest/meta-data/",
                       "http://host.docker.internal:8000/v1/models", "http://172.17.0.1"]:
            done = inside("curl", "-sS", "--max-time", "5", "-o", "/dev/null", target)
            check(done.returncode in (6, 7, 28), f"sandbox cannot reach {target}", f"{done.returncode} {done.stderr}")
        network = json.loads(docker("network", "inspect", f"weft-net-{job}-a1"))[0]
        check(network["Internal"] and sorted(c["Name"] for c in network["Containers"].values()) == sorted([name, broker]),
              "the job network is internal and holds only the sandbox and the broker")

        def curl_args(tok: str | None, seconds: int) -> list[str]:
            args = ["curl", "-sS", "-i", "-N", "--max-time", str(seconds), CHAT, "-H", "content-type: application/json",
                    "-H", "cookie: a=b", "--data-binary", "@-"]
            if tok:
                args += ["-H", f"authorization: Bearer {tok}"]
            return args

        def body(ask: str = "hi", name_: str = "stub-model", stream: bool = False, **extra) -> str:
            return json.dumps({"model": name_, "stream": stream,
                               "messages": [{"role": "user", "content": ask}], **extra})

        def call(tok: str | None, payload: str, seconds: int = 60, box: str = "") -> tuple[int, str, int]:
            done = subprocess.run(["docker", "exec", "-i", box or name, *curl_args(tok, seconds)], input=payload,
                                  capture_output=True, text=True, timeout=900)
            head = [l for l in done.stdout.split("\n") if l.startswith("HTTP/1.1 ") and " 100 " not in l]
            status = int(head[0].split()[1]) if head else 0
            if key in done.stdout:
                raise SystemExit("FAIL: a response carries the upstream key")
            return status, done.stdout, done.returncode

        # ------------------------------------------------------------------ authentication
        status, out, _ = call(None, body())
        check(status == 401, "no token is refused", out)
        status, out, _ = call("wbt_" + "0" * 64, body())
        check(status == 401, "an unknown token is refused", out)
        status, out, _ = call(admin, body())
        check(status == 401, "the admin token is not a model token", out)
        done = inside("curl", "-sS", "-i", "--max-time", "10", "-H", f"authorization: Bearer {token}",
                      "http://weft-broker:8080/admin/jobs")
        check(" 404 " in done.stdout, "the model port has no admin routes", done.stdout)

        main_token = grant("main")
        before = len([l for l in logs(sidecars[0]).splitlines() if l.startswith("call ")])
        for label, payload, expect in [
            ("a model outside the job's chain", body(name_="tls-model"), 403),
            ("image content", json.dumps({"model": "stub-model", "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "http://x"}}]}]}), 400),
            ("a duplicate key", '{"model":"stub-model","model":"tls-model","messages":[{"role":"user","content":"x"}]}', 400),
            ("a hosted tool type", body(tools=[{"type": "web_search"}]), 400),
            ("a body that is not JSON", "not json", 400),
        ]:
            status, out, _ = call(main_token, payload)
            check(status == expect, f"{label} is refused with {expect}", out)
        done = inside("sh", "-c", "head -c 5000000 /dev/zero | tr '\\0' a | curl -sS -i --max-time 20 "
                      "-H \"authorization: Bearer $1\" --data-binary @- " + CHAT, "sh", main_token)
        check(" 413 " in done.stdout or done.returncode != 0, "an oversized request body is refused", done.stdout[:400])
        check(len([l for l in logs(sidecars[0]).splitlines() if l.startswith("call ")]) == before,
              "refused requests never reach the upstream")

        status, out, _ = call(main_token, body(max_tokens=999999, n=5, user="x"))
        last = json.loads([l for l in logs(sidecars[0]).splitlines() if l.startswith("call ")][-1][5:])
        check(status == 200 and "stub reply" in out and last["max_tokens"] == 256 and last["n"] is None
              and "user" not in last["fields"], "output is clamped and unlisted fields are dropped", out + str(last))
        status, out, _ = call(main_token, body(stream=True))
        last = json.loads([l for l in logs(sidecars[0]).splitlines() if l.startswith("call ")][-1][5:])
        check(status == 200 and "data: [DONE]" in out and "text/event-stream" in out
              and "set-cookie" not in out.lower() and last["stream_options"] == {"include_usage": True},
              "streaming is relayed with usage forced on and upstream headers dropped", out)
        m = meter(f"main-{run_id}")
        check(m["tokens_used"] == 214 and m["cost_used_micro_usd"] == 156 and m["models"][0]["estimated_calls"] == 0,
              "streamed and non-streamed usage is metered exactly", str(m))

        status, out, _ = call(main_token, body("redirect"))
        check(status == 502 and "location" not in out.lower(), "upstream redirects are not followed or relayed", out)
        status, out, _ = call(main_token, body("fail"))
        check(status == 400 and "upstream_error" in out and "upstream detail" not in out,
              "upstream error bodies are replaced", out)
        m2 = meter(f"main-{run_id}")
        check(m2["models"][0]["estimated_calls"] == 1 and m2["tokens_held"] == 0,
              "a redirect is charged as unknown; a refused call releases its reservation", str(m2))
        status, out, code = call(main_token, body("echo-key", stream=True))
        check("the key is" not in out, "a response echoing the key is cut off", out)
        status, out, _ = call(main_token, body("echo-key"))
        check("the key is" not in out, "a non-streamed echo of the key is cut off", out)

        status, out, _ = call(main_token, body("echo-key-escaped", stream=True))
        check("the key is" not in out, "a JSON-escaped echo of the key is cut off in a stream", out)
        status, out, code = call(main_token, body("echo-key-escaped"))
        check("the key is" not in out, "a JSON-escaped echo of the key is cut off in a body", out)
        status, out, _ = call(main_token, json.dumps({"model": "stub-model", "messages": [
            {"role": "user", "audio": {"id": "smuggle"}, "content": [
                {"type": "text", "text": "hi", "image_url": {"url": "http://smuggle"}}]}]}))
        last = json.loads([l for l in logs(sidecars[0]).splitlines() if l.startswith("call ")][-1][5:])
        check(status == 200 and last["smuggled"] is False, "nested fields outside the allowlist are dropped",
              out + str(last))
        started = time.monotonic()
        status, out, _ = call(main_token, body("slow 40"), seconds=90)
        check(status == 200 and "stub reply" in out,
              f"a slow upstream is not cut by the request read deadline ({time.monotonic() - started:.0f}s)", out)
        for code_ in (201, 206):
            tok = grant(f"odd{code_}")
            status, out, _ = call(tok, body(f"status {code_}"))
            status2, out2, _ = call(tok, body())
            m = meter(f"odd{code_}-{run_id}")
            check(status == 502 and "stub reply" not in out and m["locked"] and status2 == 403,
                  f"an upstream {code_} is charged in full and locks the job", out + out2 + str(m))

        # ------------------------------------------------------------------ fail closed on usage
        for label, ask, stream in [("no usage", "nousage", False), ("no usage in a stream", "nousage", True),
                                   ("a truncated stream", "truncate", True)]:
            slug = f"lock{len(label)}"
            tok = grant(slug)
            status, out, code = call(tok, body(ask, stream=stream))
            status2, out2, _ = call(tok, body())
            m = meter(f"{slug}-{run_id}")
            check(m["locked"] and m["models"][0]["estimated_calls"] == 1 and m["tokens_used"] > 100
                  and status2 == 403 and "job_locked_unmetered" in out2,
                  f"{label}: charged the reservation and the job is locked", out + out2 + str(m))
            if not stream:
                check("stub reply" not in out and code != 0, "an unmetered body is never released", out)

        # ------------------------------------------------------------------ caps
        tok = grant("tokens", max_tokens="300")
        statuses = [call(tok, body())[0] for _ in range(4)]
        status, out, _ = call(tok, body())
        m = meter(f"tokens-{run_id}")
        check(statuses[0] == 200 and status == 403 and "job_token_cap" in out and m["tokens_used"] <= 300,
              "the token cap is enforced from broker metering", f"{statuses} {out} {m}")
        tok = grant("spend", budget="650")
        first = call(tok, body())[0]
        status, out, _ = call(tok, body())
        m = meter(f"spend-{run_id}")
        check(first == 200 and status == 403 and "job_spend_cap" in out and m["cost_used_micro_usd"] == 78,
              "the spend cap is enforced from broker metering", f"{first} {out} {m}")
        tok = grant("expiry", ttl="2")
        time.sleep(3)
        status, out, _ = call(tok, body())
        check(status == 401 and "token_expired" in out, "an expired token is refused", out)
        tok = grant("deadline", ttl="5")
        started = time.monotonic()
        status, out, code = call(tok, body("slow 30", stream=True))
        took = time.monotonic() - started
        time.sleep(1)
        m = meter(f"deadline-{run_id}")
        check("[DONE]" not in out and took < 15 and m["in_flight"] == 0 and m["models"][0]["estimated_calls"] == 1,
              f"a stream cannot outlive its grant (cut after {took:.1f}s)", out + str(m))

        tok = grant("disconnect")
        call(tok, body("slow 30", stream=True), seconds=3)
        time.sleep(2)
        m = meter(f"disconnect-{run_id}")
        check(m["in_flight"] == 0 and m["models"][0]["estimated_calls"] == 1,
              "a client disconnect is charged and releases the flight", str(m) + logs(broker)[-1500:])

        def background(tok: str, payload: str, seconds: int = 60) -> subprocess.Popen:
            proc = subprocess.Popen(["docker", "exec", "-i", name, *curl_args(tok, seconds)], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            proc.stdin.write(payload)
            proc.stdin.close()
            return proc

        tok = grant("busy")
        running = [background(tok, body("slow 25", stream=True)) for _ in range(4)]
        time.sleep(3)
        status, out, _ = call(tok, body())
        check(status == 429 and "job_busy" in out, "concurrent calls per job are bounded", out)
        second_job = grant("neighbour")
        status, out, _ = call(second_job, body())
        check(status == 200, "another job is served while streams are in flight", out)
        revoked = meter(f"busy-{run_id}", "revoke")
        streams = [p.stdout.read() for p in running]
        check(revoked["revoked"] and all("[DONE]" not in s for s in streams), "revocation cuts running streams",
              streams[0])
        time.sleep(1)
        m = meter(f"busy-{run_id}")
        status, out, _ = call(tok, body())
        check(status == 401 and "token_revoked" in out and m["in_flight"] == 0 and m["models"][0]["estimated_calls"] == 4,
              "a revoked token is refused and cut streams are charged", out + str(m))
        again = drive("register", f"busy-{run_id}")
        check(values(again, "register_error") == ["AdminError.Refused"],
              "re-registering an attempt cannot reset its meter", "\n".join(again))

        # ------------------------------------------------------------------ upstream transport
        tok = grant("tls", provider="stubtls", model="tls-model")
        status, out, _ = call(tok, body(name_="tls-model", stream=True))
        check(status == 200 and "data: [DONE]" in out and '"keyed": true' in logs(sidecars[1]),
              "HTTPS upstream through tls.awslc with a verified certificate", out + logs(broker)[-1500:])
        tok = grant("rogue", provider="rogue", model="rogue-model")
        status, out, _ = call(tok, body(name_="rogue-model"))
        check(status == 502 and "call " not in logs(sidecars[2]), "an untrusted certificate is refused before any request",
              out + logs(sidecars[2]))
        tok = grant("downjob", provider="down", model="down-model")
        status, out, _ = call(tok, body(name_="down-model"))
        time.sleep(1)
        m = meter(f"downjob-{run_id}")
        check(status == 502 and m["in_flight"] == 0, "an unreachable upstream answers 502 and holds nothing", out + str(m))

        # ------------------------------------------------------------------ stalled requests
        def flood(tok: str, count: int, sent: int, hold: int) -> subprocess.Popen:
            return subprocess.Popen(["docker", "exec", name, "bash", "-c", FLOOD, "flood", tok,
                                     str(count), str(sent), str(hold)], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)

        def alive(container: str) -> bool:
            return docker("inspect", container, "--format",
                          "{{.State.Running}} {{.State.OOMKilled}} {{.RestartCount}}") == "true false 0"

        started = time.monotonic()
        closed = inside("bash", "-c", "exec 3<>/dev/tcp/weft-broker/8080; printf 'POST /v1/chat/completions "
                        "HTTP/1.1\\r\\nhost: b\\r\\nauthorization: Bearer %s\\r\\ncontent-length: 100\\r\\n\\r\\n{' "
                        "\"$1\" >&3; cat <&3", "x", grant("stall"), timeout=120)
        took = time.monotonic() - started
        check(" 408 " in closed.stdout and 5 < took < 25, f"a stalled upload is closed after {took:.0f}s",
              closed.stdout)

        tok = grant("uploads")
        held = flood(tok, 4, 100, 6)
        time.sleep(2)
        status, out, _ = call(tok, body())
        check(status == 429 and "job_busy" in out, "a job's fifth concurrent upload is refused from its head", out)
        held.communicate(timeout=120)
        time.sleep(6)
        status, out, _ = call(tok, body())
        check(status == 200, "abandoned uploads give their slots back", out)

        before = meter(f"main-{run_id}")
        neighbour = grant("bystander")
        attacker = grant("flood")
        attack = flood(attacker, 511, 4_194_000, 20)
        served = []
        while attack.poll() is None and len(served) < 10:
            served.append(call(neighbour, body(), seconds=20)[0])
            time.sleep(1)
        opened, _ = attack.communicate(timeout=600)
        check("opened=511" in opened and alive(broker),
              f"511 stalled 4 MiB uploads leave a {MEMORY} broker running", opened + logs(broker)[-2000:])
        check(len(served) >= 5 and served.count(200) == len(served),
              "another job on the same broker is served throughout", str(served))
        check(meter(f"main-{run_id}") == before, "earlier meters survive the flood")

        # A second job has its own broker, as every job does outside dev mode.
        docker("network", "create", "--internal", other_net)
        start_broker(other, dev, *state)
        docker("network", "connect", "--alias", "weft-broker", other_net, other)
        sidecar(other_stub, ["stub", "9000"], other)
        docker("run", "--detach", "--name", client, "--network", other_net, sandbox_image, "sleep", "600")
        time.sleep(2)
        registered = drive("register", f"far-{run_id}", broker=other)
        check(bool(values(registered, "token")), "a second broker takes its own job", "\n".join(registered) + logs(other))
        far = values(registered, "token")[0]
        attack = flood("none", 600, 0, 25)
        time.sleep(3)
        served = [call(far, body(), seconds=10, box=client)[0] for _ in range(5)]
        check(served == [200] * 5 and alive(other) and alive(broker),
              "header stalls that fill one job's broker do not affect another job's broker", str(served))
        attack.communicate(timeout=600)
        time.sleep(11)
        status, out, _ = call(neighbour, body())
        check(status == 200, "the flooded broker serves again once the read deadline passes", out)

        # ------------------------------------------------------------------ one attempt, no restart
        https_only = {"WEFT_BROKER_MODELS": json.dumps(
            [model("stub", "stub-model", "https://api.example.invalid/v1")])}

        def register_on(container: str, job: str) -> list[str]:
            return drive("register", f"{job}-{run_id}", broker=container)

        def ready(container: str, count: int) -> None:
            for _ in range(50):
                if logs(container).count("ready port=8080 dev_loopback=false") >= count:
                    break
                time.sleep(0.2)
            time.sleep(1)

        start_broker(strict, https_only, *state)
        ready(strict, 1)
        first = values(register_on(strict, "one"), "token")
        second = register_on(strict, "two")
        check(bool(first) and values(second, "register_error") == ["AdminError.Refused"],
              "outside dev mode a broker takes one attempt only", "\n".join(second) + logs(strict))
        docker("restart", strict)
        ready(strict, 2)
        again = register_on(strict, "one")
        check(values(again, "register_error") == ["AdminError.Refused"]
              and "registration refused" in logs(strict), "a restarted broker registers nothing",
              "\n".join(again) + logs(strict))
        start_broker(unwritable, https_only)
        ready(unwritable, 1)
        refused_ = register_on(unwritable, "one")
        check(values(refused_, "register_error") == ["AdminError.Refused"],
              "a broker that cannot record its start registers nothing", "\n".join(refused_) + logs(unwritable))

        # ------------------------------------------------------------------ real local model
        if splash:
            direct = grant("sdirect", provider="splash", model=SPLASH_MODEL, max_tokens="1500")
            ask = body("Reply with the single word ok.", SPLASH_MODEL, stream=True, max_tokens=128)
            status, out, _ = call(direct, ask, seconds=600)
            m1 = meter(f"sdirect-{run_id}")
            check(status == 200 and "data: [DONE]" in out and m1["models"][0]["estimated_calls"] == 0
                  and m1["models"][0]["output_tokens"] > 0, "real model, streamed: metered by the broker",
                  out[-1500:] + str(m1) + logs(broker)[-1500:])
            status, out, _ = call(direct, body("Reply with the single word ok.", SPLASH_MODEL, max_tokens=128), seconds=600)
            m2 = meter(f"sdirect-{run_id}")
            reported = json.loads(out[out.index("\r\n\r\n") + 4:] if "\r\n\r\n" in out else out[out.index("\n\n") + 2:])["usage"]
            check(status == 200 and m2["tokens_used"] - m1["tokens_used"] == reported["total_tokens"],
                  "real model, not streamed: meter matches the response's usage", f"{m1} {m2} {reported}")
            for attempt in range(12):
                status, out, _ = call(direct, ask, seconds=600)
                if status != 200:
                    break
            m3 = meter(f"sdirect-{run_id}")
            check(status == 403 and "job_token_cap" in out and m3["tokens_used"] <= 1500,
                  f"real model: token cap enforced after {m3['calls']} calls at {m3['tokens_used']}/1500 tokens",
                  out + str(m3))
            budget = grant("smoney", provider="splash", model=SPLASH_MODEL, budget="4500")
            for attempt in range(40):
                status, out, _ = call(budget, ask, seconds=600)
                if status != 200:
                    break
            m4 = meter(f"smoney-{run_id}")
            check(status == 403 and "job_spend_cap" in out and 0 < m4["cost_used_micro_usd"] <= 4500,
                  f"real model: spend cap enforced at {m4['cost_used_micro_usd']}/4500 micro-USD after {m4['calls']} calls",
                  out + str(m4))

        down = drive("down", job)
        check(values(down, "cleanup") == ["true"], "OpenCode sandbox cleaned up", "\n".join(down))

        if splash:
            sjob = f"splash-{run_id}"
            jobs.append(sjob)
            ask = ("Use the shell tool exactly once to run: id -u > /workspace/splash-proof\n"
                   "After the command has run, answer with the single word done.")
            started = time.monotonic()
            up = drive("up", sjob, provider="splash", model=SPLASH_MODEL, prompts=ask, wait_secs="900")
            text = "\n".join(up)
            check(values(up, "outcome") == ["Outcome.Succeeded"],
                  f"real OpenCode session on the local model succeeds ({time.monotonic() - started:.0f}s)",
                  text + logs(broker)[-3000:])
            proof = docker("exec", f"weft-job-{sjob}-a1", "cat", "/workspace/splash-proof", must=False)
            check(proof.strip() == "10001", "the real model's tool call ran inside the sandbox", proof + text)
            m = json.loads(values(up, "meter")[0])
            row = m["models"][0]
            check(m["calls"] >= 2 and row["estimated_calls"] == 0 and not m["locked"] and row["output_tokens"] > 0
                  and row["input_tokens"] + row["cached_tokens"] > 1000,
                  f"broker metered the real session: {m['calls']} calls, input {row['input_tokens']}, "
                  f"cached {row['cached_tokens']}, output {row['output_tokens']} "
                  f"(sandbox reported {values(up, 'sandbox_tokens')})", str(m))
            down = drive("down", sjob)
            check(values(down, "cleanup") == ["true"], "real-model sandbox cleaned up", "\n".join(down))

        log = logs(broker)
        check(key not in log and admin not in log and "wbt_" not in log and "upstream detail" not in log
              and "stub reply" not in log, "broker logs carry no key, token, content or upstream error text", log)
        print(f"PASS: {passed} checks (upstreams: test stubs{' and a local model on 127.0.0.1:8000' if splash else ''}; "
              "no paid HTTPS provider)")
    finally:
        for job in jobs:
            docker("rm", "--force", "--volumes", f"weft-job-{job}-a1", must=False)
            docker("network", "disconnect", "--force", f"weft-net-{job}-a1", broker, must=False)
            docker("network", "rm", f"weft-net-{job}-a1", must=False)
        for container in [*sidecars, other_stub, client, other, strict, unwritable, f"{broker}-refused", broker]:
            docker("rm", "--force", "--volumes", container, must=False)
        docker("network", "rm", other_net, must=False)
        docker("network", "rm", egress, must=False)
        if "--keep-image" not in sys.argv:
            docker("rmi", *tags, must=False)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
