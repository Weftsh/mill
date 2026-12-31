---
id: ADR-0030
status: Accepted
date: 2026-12-31
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-1, INV-SEC-2, INV-ENV-1, INV-META-1]
depends_on: [ADR-0002, ADR-0013, ADR-0026, TRD-04, TRD-05]
---

# ADR-0030: Docker per-job sandbox and the OpenCode 2.7.0 adapter

## Context

`ADR-0002` requires the whole stage runtime to run in a per-job sandbox. Until now only
`FakeRuntime` and `SpyRuntime` implemented the `mill.env_runner.Runtime` trait. Blood 0.0.28
`impl` methods cannot declare `needs`, so a trait implementation cannot run a process.

## Decision

**Runtime.** The `docker` CLI, driven by argv (`std.sys.command`, no host shell). No Docker SDK
or socket client is added. Rootless Docker 28 or newer with cgroup v2 is the target; a rootful
daemon is refused unless `require_rootless` is turned off for local development. Before anything
is created, `docker info` must show server 28 or newer, cgroup v2 with a `systemd` or `cgroupfs`
driver, memory, swap, CPU and PID limit support and the built-in seccomp profile; missing or
unreadable fields are refused. Podman is not supported or tested.

**Replay drivers.** `mill.docker_runtime.DockerRuntime` implements the trait without I/O: it
consumes recorded command results or records the next command and suspends. The drivers
(`run_environment`, `cleanup_ready`) execute that one command through the `DockerCli` service
and replay the deterministic runner. Every command runs once. The existing trait and runner are
unchanged. A trait whose methods carry effects would remove the replay.

**Sandbox.** One container per `(job_id, attempt)`, named `weft-job-<job>-a<attempt>`:

- image by digest or local image ID only (tags and `latest` are refused), `--pull never`;
- uid 10001, read-only root, all capabilities dropped, `no-new-privileges`, default seccomp,
  private IPC, `--init`, no restart, no log driver;
- memory (no swap), CPU, PID and open-file limits; disk bounded by tmpfs for `/workspace`,
  `/home/weft` and `/tmp`, which count against the memory limit;
- no bind mounts, volumes, published ports or Docker socket;
- PID 1 is `sleep <wall clock>`, so the sandbox dies at the job deadline.

Invalid ids, limits or images run no command. The container is created, then started, so a
second run of a live job and attempt fails on the taken name. A run cleans up only the objects it
created, so it cannot remove another run's sandbox; `cleanup(job, attempt)` removes both
explicitly, for example after a worker crash. Cleanup succeeds only if Docker did the removal or
says the named object is already gone.

**Secrets.** Secret values go only to `docker exec`, in the CLI process environment under
`WEFT_SECRET_<n>` aliases that the in-sandbox shell renames, so they are not in argv or the
container config and no job-chosen name reaches the host CLI. The CLI environment is otherwise a
fixed allowlist. Job env names with the `OPENCODE_`/`WEFT_` prefixes are refused.

**Output bounds.** The 32 KiB `tail` inside the sandbox is a convenience, not a boundary: job code
can write to the wrapper's `docker exec` pipes. The host therefore reads at most 64 KiB per
command (1 MiB for adapter API calls) and kills the CLI beyond it; the step fails. A replayed run
keeps at most 256 KiB of output (plus results of 1 KiB or less); further output is withheld whole.
A direct `exec` that times out or overflows kills the sandbox.

**Egress and broker.** The sandbox has no network, or one internal network per job with
`gateway_mode_ipv4=isolated` (no address on the host) that holds only the sandbox and a broker
container, reachable as `weft-broker`. There is no Internet, metadata or host route. A
host-loopback broker cannot be reached by design, so the broker must run as a container. It must
authenticate the per-job token and must not forward arbitrary traffic.

**OpenCode pin.** 2.7.0 (MIT, `anomalyco/opencode`), installed from the release archive and
checked against SHA-256 (arm64 `15ed34eb…498a`, x64 baseline `da3079ad…1c60`) on a
digest-pinned `debian:trixie-slim`. `health` refuses any other version.

**Adapter.** `opencode serve` listens on loopback inside the sandbox and is called with
`docker exec` and `curl`. A 32-byte password is generated inside the sandbox at each server
start, written to a 0600 file and passed to the server as `OPENCODE_SERVER_PASSWORD`; it never
reaches the host. Prompts travel in an environment variable, not argv. Repository OpenCode
config is disabled; model access is one OpenAI-compatible route to the broker; tools run without
prompts except `question`, which is denied. The adapter offers health, start, wait, state
(outcome and usage), cancel and a bounded event window, with normalized errors and metadata-only
results.

## Proven and unproven

Proven on OrbStack (Docker 29.8.2, arm64, cgroup v2, **rootful**) by
`scripts/testing/docker_sandbox.py` (103 checks), with a **test stub** in place of both broker and
model: the lifecycle through the Blood runner; hardening seen by `docker inspect` and by probes
inside; egress blocked to the Internet, metadata address and host names, with a positive control;
OpenCode's real agent loop with a tool call, usage, cancel, failure and events; cleanup on
success, failure and timeout; a flood written around the in-sandbox cap is stopped with bounded
host memory; a second run leaves the live sandbox alone; an `exec` timeout kills the sandbox.

Not proven:

- A real model or provider call, and the real credential broker. None is wired; the token the
  stub sees is a placeholder. `INV-SEC-2` stays unmet.
- Rootless Docker and cgroup v2 delegation on a real Linux worker; x64 image and Docker Engine
  outside OrbStack.
- Wall-clock expiry was checked as configuration, not waited for.
- No `pkg/verify` model. Offline tests inject failures per lifecycle command.

## Limits and follow-ups

- Nothing checks out the repository: the workspace starts empty.
- The worker shim still uses `SpyRuntime`; no production binary uses this module.
- The drivers block during a command, so the shim must renew leases concurrently.
- Profile `services` are refused; the profile `network` allowlist is not applied (nothing but
  the broker is reachable), so `prepare` cannot download dependencies yet.
- Job code runs as the same user as `opencode serve`, inherits its environment and can read its
  password and broker token. Everything the sandbox reports, including usage and outcome, is
  untrusted; the broker must meter calls.
- Secret values are visible to the worker's own user in the `docker` CLI process environment and
  to anyone who controls the daemon.
- A crashed worker can leave a container until its wall-clock exit and a network until removed;
  no orphan sweep exists (objects carry the label `sh.weft.mill.sandbox=1`).
- Debian packages in the image are not version pinned, and the image is not published.
- Events outside the capture window are missed; live streaming is not implemented.

## Reuse (R-15, ADR-0013)

OpenCode and Docker are used as shipped. The custom parts are the command builder, replay
drivers and adapter: the pinned GitHub and Slack plugins do not run sandboxes, and the
`@opencode/client` TypeScript client cannot reach a loopback server in a network-isolated
container without a bridge process inside it.
