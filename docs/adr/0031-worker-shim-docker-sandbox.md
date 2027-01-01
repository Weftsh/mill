---
id: ADR-0031
status: Accepted
date: 2026-12-31
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-1, INV-SEC-2, INV-ENV-1, INV-META-1]
depends_on: [ADR-0002, ADR-0018, ADR-0026, ADR-0030, TRD-04]
---

# ADR-0031: The worker shim runs leased jobs in the Docker sandbox

## Context

`ADR-0030` added the sandbox but left the shim on `SpyRuntime`. Docker commands block for up to
the step deadline, far longer than the 90 s lease, and Blood trait methods cannot declare
`needs`.

## Decision

**Selection.** `WEFT_WORKER_RUNTIME=docker` selects the sandbox; unset or `spy` keeps the spy
runtime; any other value fails startup. The image is `WEFT_WORKER_OPENCODE_IMAGE` (digest or
local ID only). `WEFT_WORKER_SANDBOX_WALL_SECS` (default 1800) bounds the container.
`WEFT_WORKER_LEASE_SECS` (default 90) must exceed `WEFT_WORKER_RENEW_SECS`.

The spy runtime reports success without doing work, so a spy worker with
`WEFT_WORKER_RUNTIME_SUPPORTED` set fails startup unless `WEFT_DEV_LOCAL=1`.

**Stage.** Until the credential broker lands, the stage is one operator command,
`WEFT_WORKER_SANDBOX_STAGE_COMMAND`, run in the sandbox with a deadline of the job's
`max_time_seconds`, capped by what is left of the wall clock. It and `WEFT_WORKER_SANDBOX_ROOTFUL=1` require
`WEFT_DEV_LOCAL=1`, so a production worker cannot report placeholder work as a success: **this
slice makes the Docker runtime usable for local development only.**

**Fail closed.** The worker advertises `runtime_supported` only if
`WEFT_WORKER_RUNTIME_SUPPORTED` is set, `docker info` passes `host_supported` (`ADR-0030`), the
image is present and a stage is configured. Otherwise it claims nothing. These checks run at
startup only.

**Flow.** Claim, ack, then workspace, prepare, start and healthcheck; `lease_start`; the stage;
sandbox removal; `lease_complete`. Exit 0 is `succeeded`, the deadline or the container wall
clock `timed_out`/`timeout`, anything else `failed`/`runtime_error`; a failed setup step is `environment_failed`.

**Lease upkeep.** Cooperative, on the shim's one thread. The replay driver (`EnvDrive`) yields
one `docker` command at a time; its CLI child is read in slices of at most 100 ms, and between
slices `pump` sends due heartbeats and renewals and applies `lease_renewed`, `lease_lost` and
errors; every other frame is kept for the main loop. `pump` never runs Docker. If the lease is
lost or expires locally, or the connection drops, the CLI child is killed and the container
removed. A lost lease or dropped connection reports nothing. A local expiry on a live
connection sends `lease_complete` `failed`/`timeout` (`ADR-0018`), which the server accepts only
if its lease is still live. Cleanup commands also pump but are never aborted. Threads were not
used: the state that renewal and abort share would then need locking.

**Local deadline.** It counts from when the claim or renewal was *sent*, so it never outlasts
the server's lease. A resume does not extend the server's lease, so the shim keeps the old
deadline and renews at once.

**One job.** One `lease_claim` is outstanding at a time and one lease is held. A claim
unanswered for 30 s, or a second grant, drops the connection; reconnecting without the extra
lease in `active_leases` makes the server release it.

**Leftovers.** Containers and networks carry
`sh.weft.mill.owner=<length of server_id>.<server_id>.<worker_id>`; ids may contain dots, and the
length keeps two pairs from colliding. The
worker removes everything with its label at startup (crash or restart) and, after each job,
before the next claim (objects the daemon created after their CLI was killed). A failed removal
reports `runtime_supported=false` until a retry every 10 s, connected or not, succeeds. Two processes must not
share a server and worker id on one daemon.

**`ADR-0030` review follow-ups.**

- Exit 124 is now only the in-sandbox deadline; a command that exits 124 is reported as 1.
- A network or container `create` whose CLI timed out, overflowed or was killed sets
  `cleanup_failed`.
- `exec` and `kill` report a kill that failed (`kill_failed`, `cleanup_failed`).

**Seams.** `mill.worker_sandbox.stage_invocation` is where the broker slice starts OpenCode (and
sets `Network.Broker` in the settings). `checkout_invocations`, run through
`DockerRuntime.seed` after the sandbox starts and before `prepare`, is the repository checkout
hook; it returns nothing. The checkout of `ADR-0033` (`mill.repo_checkout.checkout`) is not wired
here, and neither is the broker (`ADR-0032`, which lists the mismatches with these seams). The stage gets no secrets.

## Proven and unproven

`scripts/testing/shim_sandbox.py` (44 checks, OrbStack, arm64, **rootful**) drives the real
gateway, Postgres, shim and Docker: a job three times its 8 s lease with expiry sweeps running;
stage failure, exit 124 and deadline; a lost lease; a killed gateway; `kill -9` and restart; and
hosts that lease nothing (unreachable daemon, missing image, no stage, flag off, rootful daemon
without the waiver); and, through a TCP proxy, resumed 8 s and 300 s leases, eight jobs each
over 300 ms and 1.2 s round trips, a removal that fails while disconnected, the container wall
clock, and refusal of a production spy. 21 offline tests cover settings, the busy-frame, claim,
deadline and hold rules, create timeouts, failed kills, seed ordering and leftover handling. No `pkg/verify` model.

Not proven: rootless Docker or a real Linux worker; a model, broker or checkout; renewal or
lease loss during a long *setup* step (same code path, but profiles are empty, so setup is
short); a hung daemon.

## Limits

- One job at a time per worker, whatever its slot count.
- Sandbox removal is skipped when the shim is killed; the container lives until restart or its
  wall clock.
- An unreachable daemon at startup needs a restart, and leftovers wait for it.
- Capabilities still name the stub provider and model; environment profiles are empty and
  profile secrets unresolved.
- Outcomes come from sandboxed code and are untrusted (`ADR-0030`).

## Reuse (R-15)

No new dependency: this connects existing modules with `std.sys.spawn_io`.
