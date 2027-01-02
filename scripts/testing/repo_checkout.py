#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Live test for the worker-side repository checkout (ADR-0033).

Builds `sandbox/Dockerfile` and `mill.repo_checkout_it.main` and drives the Blood checkout
against the local Docker daemon:

- hostile cases against local fixture repositories served over HTTPS inside a private Docker
  network, with a test sentinel as the credential;
- one read-only fetch of `Weftsh/mill` from GitHub with the token in `GH_TOKEN` (skipped only
  with `--offline`). The token is removed from this process's environment at start, handed only
  to the driver process, and searched for everywhere the checkout could leave it.

A `docker` wrapper on the driver's PATH records every argv and inspects the fetch container.
It creates only objects whose names carry a random run id and removes them on exit. Not part of
`scripts/gates.sh` or CI.

Usage:
  python3 scripts/testing/repo_checkout.py --offline
  GH_TOKEN=<read-only token already in the environment> python3 scripts/testing/repo_checkout.py

GH_TOKEN must come from the caller's environment or a secret store; do not capture it with
`gh auth token` inside a script.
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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOKEN = os.environ.pop("GH_TOKEN", "")
os.environ.pop("GITHUB_TOKEN", None)
passed = 0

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

# Records argv (never values) and, around the one command that carries the credential and before
# the fetch container is removed, searches that container for it. While `<log>.hang` exists the
# fetch `create` succeeds and then never returns, as when the daemon answers after the deadline.
WRAPPER = r"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
REAL, LOG = %r, %r
argv = sys.argv[1:]
record = {"argv": argv, "env": sorted(os.environ), "secret": "WEFT_SECRET_0" in os.environ}
def write(extra):
    with open(LOG, "a") as out:
        out.write(json.dumps(dict(record, **extra)) + "\n")
def holds(name, token):
    scan = "grep -rlIF -f - /tmp /etc /home /var /run 2>/dev/null; true"
    found = subprocess.run([REAL, "exec", "-i", name, "sh", "-c", scan], input=token, capture_output=True, text=True)
    info = subprocess.run([REAL, "inspect", name], capture_output=True, text=True).stdout
    control = subprocess.run([REAL, "exec", "-i", name, "sh", "-c", scan], input="refs/", capture_output=True, text=True)
    return {"scanned": found.returncode == 0 and control.stdout.split() != [],
            "in_files": found.stdout.split(), "in_inspect": token in info}
if argv[:3] == ["exec", "--env", "WEFT_SECRET_0"]:
    token, name = os.environ["WEFT_SECRET_0"], argv[3]
    open(LOG + "." + name, "w").close()
    done = subprocess.run([REAL, *argv])
    write(holds(name, token))
    sys.exit(done.returncode)
write({})
if argv[:1] == ["create"] and "fetch" in argv and os.path.exists(LOG + ".hang"):
    subprocess.run([REAL, *argv])
    time.sleep(600)
os.execv(REAL, [REAL, *argv])
"""


def check(ok: bool, label: str, detail: str = "") -> None:
    global passed
    if not ok:
        for value in [TOKEN]:
            if value:
                detail = detail.replace(value, "<token>")
        raise SystemExit(f"FAIL: {label}\n{detail}")
    passed += 1
    print(f"ok {passed}: {label}", flush=True)


def run(args, *, env=None, timeout=600, text=True, data=None) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=text, env=env, timeout=timeout, cwd=ROOT, input=data)


def docker(*args: str, must: bool = True) -> str:
    done = run(["docker", *args])
    if must and done.returncode != 0:
        raise SystemExit(f"docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def main() -> None:
    offline = "--offline" in sys.argv
    if not offline and not TOKEN:
        raise SystemExit("set GH_TOKEN (read-only use) or pass --offline")
    run_id = secrets.token_hex(4)
    sentinel = "sentinel_" + secrets.token_hex(16)
    server, net = f"weft-ck-git-{run_id}", f"weft-ck-net-{run_id}"
    tags = [f"weft-mill-checkout:{kind}-{run_id}" for kind in ("sandbox", "server", "fetch")]
    jobs: list[str] = []
    blood = shutil.which("blood") or str(Path.home() / ".blood" / "bin" / "blood")
    real_docker = shutil.which("docker")
    tmp = Path(tempfile.mkdtemp(prefix="weft-checkout-it-"))
    started = int(time.time()) - 5
    try:
        driver = str(tmp / "repo_checkout_it")
        built = run([blood, "build", "mill.repo_checkout_it.main", "-o", driver])
        check(built.returncode == 0, "Blood driver builds", built.stdout[-4000:] + built.stderr[-4000:])

        done = run(["docker", "build", "--quiet", "--tag", tags[0], "sandbox"], timeout=1800)
        check(done.returncode == 0, "sandbox image builds", done.stderr[-4000:])
        context = tmp / "fixture"
        context.mkdir()
        (context / "Dockerfile").write_text(FIXTURE_DOCKERFILE)
        shutil.copy(ROOT / "scripts/testing/git_fixture_server.py", context)
        for target, tag in [("server", tags[1]), ("fetch", tags[2])]:
            done = run(["docker", "build", "--quiet", "--build-arg", f"BASE={tags[0]}", "--target", target,
                        "--tag", tag, str(context)], timeout=1800)
            check(done.returncode == 0, f"fixture {target} image builds", done.stderr[-4000:])
        sandbox_image = docker("image", "inspect", tags[0], "--format", "{{.Id}}")
        fixture_fetch_image = docker("image", "inspect", tags[2], "--format", "{{.Id}}")

        docker("network", "create", "--internal", net)
        docker("run", "--detach", "--name", server, "--network", net, "--network-alias", "git.fixture.test",
               "--network-alias", "other.fixture.test", "--env", f"SENTINEL={sentinel}", tags[1],
               "python3", "/server.py")
        for _ in range(120):
            got = run(["docker", "exec", server, "cat", "/tmp/refs.json"])
            if got.returncode == 0 and got.stdout:
                break
            time.sleep(0.5)
        check(got.returncode == 0, "fixture server is serving", docker("logs", server, must=False))
        refs = json.loads(got.stdout)

        log = tmp / "docker.log"
        wrapper_dir = tmp / "bin"
        wrapper_dir.mkdir()
        (wrapper_dir / "docker").write_text(WRAPPER % (real_docker, str(log)))
        (wrapper_dir / "docker").chmod(0o755)

        def drive(case: str, token: str, source: str = "dev", flag: str = "1", **settings: str):
            job = f"ck{len(jobs)}-{run_id}"
            jobs.append(job)
            env = {k: v for k, v in os.environ.items() if not k.startswith("WEFT_")}
            env["PATH"] = f"{wrapper_dir}{os.pathsep}{env['PATH']}"
            env.update(WEFT_CHECKOUT_IT_JOB=job, WEFT_CHECKOUT_IT_SOURCE=source,
                       WEFT_DEV_CHECKOUT_TOKEN=token, WEFT_DEV_ALLOW_ENV_TOKEN=flag,
                       WEFT_CHECKOUT_IT_SANDBOX_IMAGE=sandbox_image,
                       WEFT_CHECKOUT_IT_FETCH_IMAGE=fixture_fetch_image, WEFT_CHECKOUT_IT_NETWORK=net,
                       WEFT_CHECKOUT_IT_BASE="https://git.fixture.test/", WEFT_CHECKOUT_IT_BRANCH="main",
                       WEFT_CHECKOUT_IT_KIND="issue")
            env.update({f"WEFT_CHECKOUT_IT_{k.upper()}": v for k, v in settings.items()})
            before = log.read_text().count("\n") if log.exists() else 0
            done = run([driver], env=env)
            text = done.stdout + done.stderr
            if token and token in text:
                check(False, f"{case}: driver output carries no credential")
            if done.returncode != 0:
                check(False, f"{case}: driver exits 0", text[-4000:])
            out = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
            records = [json.loads(line) for line in log.read_text().splitlines()[before:]] if log.exists() else []
            return job, out, records, text

        def fetch_left(job: str) -> bool:
            return f"weft-fetch-{job}-a1" in docker("ps", "-a", "--format", "{{.Names}}").split()

        def inside(job: str, *args: str) -> subprocess.CompletedProcess:
            return run(["docker", "exec", f"weft-job-{job}-a1", *args])

        def drop(job: str) -> None:
            docker("rm", "--force", "--volumes", f"weft-job-{job}-a1", must=False)

        def no_leak(label: str, job: str, token: str, records: list, image: str) -> None:
            carriers = [r for r in records if r["secret"]]
            check(len(carriers) == 1 and carriers[0]["argv"][:3] == ["exec", "--env", "WEFT_SECRET_0"]
                  and carriers[0]["argv"][3] == f"weft-fetch-{job}-a1",
                  f"{label}: exactly one docker command, the fetch, has the credential in its environment")
            check(all(token not in " ".join(r["argv"]) for r in records), f"{label}: no docker argv holds it")
            check(carriers[0]["scanned"] and carriers[0]["in_files"] == [] and not carriers[0]["in_inspect"],
                  f"{label}: not in the fetch container's files or config after the fetch",
                  str(carriers[0]["in_files"]))
            name = f"weft-job-{job}-a1"
            check(token not in docker("inspect", name) and token not in docker("image", "inspect", image)
                  and token not in docker("history", "--no-trunc", image),
                  f"{label}: not in sandbox inspect or the image")
            archive = run(["docker", "exec", name, "tar", "-C", "/", "-cf", "-", "workspace", "home", "tmp"],
                          text=False)
            objects = run(["docker", "exec", name, "git", "-C", "/workspace", "cat-file", "--batch-all-objects",
                           "--batch"], text=False)
            environ = run(["docker", "exec", name, "sh", "-c", "cat /proc/[0-9]*/environ 2>/dev/null; env"],
                          text=False)
            check(archive.returncode == 0 and objects.returncode == 0 and len(objects.stdout) > 0
                  and all(token.encode() not in p.stdout for p in (archive, objects, environ)),
                  f"{label}: not in the sandbox filesystem, git objects or process environments")
            config = inside(job, "cat", "/workspace/.git/config").stdout
            remotes = inside(job, "git", "-C", "/workspace", "remote", "-v")
            check(remotes.returncode == 0 and remotes.stdout == "" and "url" not in config
                  and "credential" not in config and "http" not in config,
                  f"{label}: the workspace has no remote, URL or credential config", config)

        # -- fixtures --------------------------------------------------------------
        basic = dict(repo="acme/basic")
        job, out, records, text = drive("default branch", sentinel, **basic)
        check(out.get("outcome") == "ok" and out.get("sha") == refs["basic_main"],
              "default branch is checked out at its tip", text[-4000:])
        check((out["symlinks"], out["submodules"], out["files"]) == ("1", "1", "9"), "tree is counted", str(out))
        check(not fetch_left(job), "the fetch container is removed")
        created = [r["argv"] for r in records if r["argv"][:1] == ["create"] and f"weft-fetch-{job}-a1" in r["argv"]]
        check(len(created) == 1 and created[0][created[0].index("--cpus") + 1] == "2.000",
              "the fetch container has a CPU limit")
        check(inside(job, "cat", "/workspace/README").stdout == "basic\n", "files arrive byte for byte (no smudge filter)")
        check(inside(job, "/workspace/bin/run.sh").stdout == "ran\n", "executable bit survives")
        check(inside(job, "readlink", "/workspace/dir/up").stdout.strip() == "../README", "inner symlink survives")
        check(inside(job, "sh", "-c", "ls -A /workspace/vendored | wc -l").stdout.strip() == "0",
              "submodule is an empty directory")
        check(inside(job, "head", "-n1", "/workspace/large.bin").stdout.startswith("version https://git-lfs"),
              "LFS pointer is left as is")
        check(inside(job, "sh", "-c", "ls /workspace/.git/hooks /tmp/co 2>/dev/null").stdout == "",
              "no git hooks, and nothing ran from the repository")
        check(inside(job, "git", "-C", "/workspace", "status", "--porcelain").stdout == "",
              "the workspace is a clean repository at HEAD")
        check(inside(job, "stat", "-c", "%u", "/workspace/README").stdout.strip() == "10001",
              "files belong to the sandbox user")
        server_log = run(["docker", "logs", server]).stderr
        check("auth=sentinel" in server_log and "auth=other" not in server_log, "git authenticates with the credential")
        check("submodule.git" not in server_log and "other.fixture.test" not in server_log,
              "no submodule or LFS request was made")
        no_leak("fixture", job, sentinel, records, sandbox_image)
        planted = run(["docker", "exec", "-i", f"weft-job-{job}-a1", "sh", "-c", "cat > /workspace/planted"],
                      data=sentinel)
        found = run(["docker", "exec", f"weft-job-{job}-a1", "tar", "-C", "/", "-cf", "-", "workspace"], text=False)
        check(planted.returncode == 0 and sentinel.encode() in found.stdout,
              "control: the same search finds a planted credential")
        drop(job)

        job, out, _, text = drive("branch tip", sentinel, sha=refs["basic_feature"], kind="pr", fork="false", **basic)
        check(out.get("outcome") == "ok" and out.get("sha") == refs["basic_feature"],
              "a same-repository PR head that is a branch tip is checked out", text[-4000:])
        drop(job)

        job, out, _, text = drive("contained link chain", sentinel, repo="acme/chainok")
        check(out.get("outcome") == "ok" and inside(job, "cat", "/workspace/current/f", "/workspace/latest/f").stdout
              == "two\none\n", "a link chain that stays inside is accepted and resolves in the workspace", text[-3000:])
        drop(job)

        job, out, _, text = drive("conversion attributes", sentinel, repo="acme/attributes", max_bytes="1000000")
        check(out.get("outcome") == "ok", "a repository with conversion attributes is checked out", text[-3000:])
        sizes = inside(job, "stat", "-c", "%s", "/workspace/wide.txt", "/workspace/crlf.txt", "/workspace/id.txt")
        check(sizes.stdout.split() == ["900000", "4", "5"] and int(out["bytes"]) < 1_000_000,
              "files are the blobs: no re-encoding, line ending or ident expansion", sizes.stdout)
        check(inside(job, "git", "-C", "/workspace", "status", "--porcelain").stdout == "",
              "git in the sandbox agrees with the files")
        drop(job)

        def refused(label: str, expected: str, token: str = sentinel, **settings: str):
            job, out, records, text = drive(label, token, **settings)
            check(out.get("outcome") == expected, f"{label}: {expected}", text[-3000:])
            check(not fetch_left(job), f"{label}: no fetch container left")
            listing = inside(job, "ls", "-A", "/workspace")
            check(listing.returncode == 0 and listing.stdout == "", f"{label}: workspace stays empty", listing.stdout)
            drop(job)
            return records

        for label, sha in [("fork head mislabelled same-repo", refs["basic_fork"]),
                           ("superseded commit", refs["basic_old"])]:
            refused(label, "CheckoutError.HeadNotBranchTip", sha=sha, kind="pr", fork="false", **basic)
        for label, extra in [("fork PR", dict(kind="pr", fork="true")), ("unclassified PR", dict(kind="pr", fork=""))]:
            records = refused(label, "CheckoutError.ForkRefused", sha=refs["basic_fork"], **extra, **basic)
            check(not any(r["secret"] for r in records) and len(records) == 2,
                  f"{label}: no fetch and no credential use")
        refused("wrong credential", "CheckoutError.FetchFailed", token="ghs_wrong" + "0" * 30, **basic)
        refused("wrong credential for a commit", "CheckoutError.RemoteRefused", token="ghs_wrong" + "0" * 30,
                sha=refs["basic_main"], **basic)
        refused("missing branch", "CheckoutError.FetchFailed", repo="acme/basic", branch="nope")
        for name in ["abslink", "escape", "chain", "loop", "reenter", "climbtmp", "climbproc"]:
            refused(f"symlink {name}", "CheckoutError.UnsafeSymlink", repo=f"acme/{name}")
        for name in ["dotgit", "dotgitcase", "dotdot"]:
            refused(f"tree {name}", "CheckoutError.FetchFailed", repo=f"acme/{name}")
        refused("newline in a file name", "CheckoutError.UnsafeTree", repo="acme/newline")
        refused("byte limit", "CheckoutError.LimitExceeded", repo="acme/big", max_bytes="1000000")
        refused("file limit", "CheckoutError.LimitExceeded", repo="acme/many", max_files="10")
        refused("disk limit", "CheckoutError.FetchFailed", repo="acme/bomb", tmp_mb="16")
        refused("time limit", "CheckoutError.Timeout", repo="acme/slow", timeout_secs="5")
        mark = len(run(["docker", "logs", server]).stderr)
        refused("redirect", "CheckoutError.FetchFailed", repo="acme/redirect")
        after = run(["docker", "logs", server]).stderr[mark:]
        check("redirect.git" in after and "other.fixture.test" not in after and "basic.git" not in after,
              "a redirect is not followed", after)

        for label, source, flag, reason in [
            ("no dev flag", "dev", "", "DevModeDisabled"),
            ("production source", "production", "1", "ProductionUnavailable"),
        ]:
            records = refused(label, "CheckoutError.NoCredential { reason: TokenError.%s }" % reason,
                              source=source, flag=flag, **basic)
            check([r["argv"][0] for r in records] == ["create", "start", "info", "exec"],
                  f"{label}: no fetch container is created")
        records = refused("real host as dev remote", "CheckoutError.InvalidConfig",
                          base="https://github.com/", **basic)
        check(not any(r["secret"] for r in records), "the dev remote cannot point at a real host")

        hang = Path(str(log) + ".hang")
        hang.touch()
        records = refused("create past its deadline", "CheckoutError.FetchContainer", **basic)
        hang.unlink()
        check([r["argv"][0] for r in records][-2:] == ["inspect", "rm"] and not any(r["secret"] for r in records),
              "the container that create left behind is recognized by its run label and removed")

        # -- GitHub ----------------------------------------------------------------
        if not offline:
            github = dict(repo="Weftsh/mill", base="", network="", fetch_image=sandbox_image)
            job, out, records, text = drive("GitHub default branch", TOKEN, **github)
            check(out.get("outcome") == "ok" and len(out.get("sha", "")) == 40,
                  "Weftsh/mill default branch is fetched read-only", text[-3000:])
            head = out["sha"]
            print(f"   Weftsh/mill main {head}: {out['files']} files, {out['bytes']} bytes")
            no_leak("GitHub", job, TOKEN, records, sandbox_image)
            check(inside(job, "head", "-n1", "/workspace/AGENTS.md").stdout.startswith("# AGENTS.md"),
                  "repository files are in the workspace")
            drop(job)
            job, out, records, text = drive("GitHub exact head", TOKEN, sha=head, **github)
            check(out.get("outcome") == "ok" and out.get("sha") == head, "the exact head SHA is fetched", text[-3000:])
            no_leak("GitHub exact head", job, TOKEN, records, sandbox_image)
            drop(job)
            job, out, _, text = drive("GitHub invalid token", "ghs_invalid" + "0" * 30, sha=head, **github)
            check(out.get("outcome") == "CheckoutError.RemoteRefused",
                  "GitHub rejects an invalid credential, so the successful fetches were authenticated", text[-3000:])
            drop(job)

        everything = log.read_text() + docker("events", "--since", str(started), "--until", str(int(time.time()) + 1))
        check(sentinel not in log.read_text(), "the command log holds no sentinel")
        if TOKEN:
            check(TOKEN not in everything, "the GitHub token is in no recorded argv or Docker event")
            files = [p for p in tmp.rglob("*") if p.is_file()]
            check(all(TOKEN.encode() not in p.read_bytes() for p in files), "nor in any file this test wrote")
            tracked = run(["git", "ls-files", "-co", "--exclude-standard"]).stdout.splitlines()
            check(all(TOKEN.encode() not in (ROOT / p).read_bytes() for p in tracked if (ROOT / p).is_file()),
                  "nor anywhere in this worktree")
        print(f"PASS: {passed} checks (GitHub fetch {'skipped' if offline else 'done'}; rootful daemon)")
    finally:
        for job in jobs:
            docker("rm", "--force", "--volumes", f"weft-job-{job}-a1", f"weft-fetch-{job}-a1", must=False)
        docker("rm", "--force", "--volumes", server, must=False)
        docker("network", "rm", net, must=False)
        for tag in reversed(tags):
            docker("rmi", tag, must=False)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
