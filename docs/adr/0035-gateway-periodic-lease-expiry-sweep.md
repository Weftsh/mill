---
id: ADR-0035
status: Accepted
date: 2027-01-02
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-6, INV-META-1]
depends_on: [ADR-0018, ADR-0024, ADR-0029, TRD-04]
---

# ADR-0035: Periodic lease-expiry sweep in the worker gateway

## Context

Expired leases were reclaimed only when something invoked the sweep: `mill.worker_it` drove
`store.expire_due_leases` manually in tests, and no gateway path ran it. A real worker fleet needs
expired leases released (slots, reservations, requeue-once, timed-out jobs) without an operator.

## Decision

**In-process sweeper task.** `mill.worker_gateway.main` starts one sweeper task on the existing
task pool next to the connection workers. `WEFT_WORKER_SWEEP_SECS` selects the interval in
seconds: unset, empty or malformed keeps the default 5 s; `0` disables the sweep; values are
clamped to 1..3600 s. The task wakes every interval, opens one fresh Postgres connection, applies
the configured schema, and calls `mill.worker_store.expire_due_leases_all`. It logs only
`weft-worker-gateway sweep applied=N` when a tick expired something, and
`weft-worker-gateway event=sweep result=store_unavailable` on store failure, then retries next
tick. It ends with the task scope. No new secret, prompt or item content is read or logged.

**All workspaces.** `mill.store.expire_due_leases_all` selects up to 100 active leases with
`expires_at <= now()` across every workspace (`SQL_DUE_LEASES_ALL`, the only due-lease query
without a workspace parameter) and expires each in its own transaction through the same
`expire_lease_core` as the workspace sweep: server row lock, active-to-expired winner gate,
`server.leased_slots` decrement by `slot_weight`, budget reservation release/settle, requeue
once then timeout, and `job_attempt` metadata. Per-lease statements stay workspace-scoped and
carry the lease's owning `workspace_id` from the row.

**Compatibility.** The workspace-scoped `expire_due_leases` and `mill.worker_it` sweep driver
stay. The Postgres test harness disables the sweep by default (`WEFT_WORKER_SWEEP_SECS=0`) so
tests that drive expiry explicitly keep their counts; the periodic-sweep check starts a dedicated
gateway with `WEFT_WORKER_SWEEP_SECS=1`.

## Proven and unproven

- `src/worker_gateway_verify.blood`: `sweep_interval_secs` default, empty/malformed fallback,
  disable (`0`), minimum and clamp (`MAX_SWEEP_SECS`).
- `src/store_verify.blood`: `SQL_DUE_LEASES_ALL` selects active due leases across workspaces
  with a bounded order and no bind parameter; workspace-scoped queries remain parameterized.
- `scripts/testing/postgres_worker.py` (201 checks): a gateway with a 1 s sweep expires a due
  lease across workspaces and requeues the job with slots released, without the sweep driver;
  all existing manual-sweep and concurrency checks pass with the sweeper disabled in the
  harness.

No new `.Proved` model: expiry safety comes from the existing per-lease transaction and lock
order tested by the store/worker suites.

## Limits

- Every gateway sweeps; correctness relies on the per-lease transaction and winner gate, not on
  leader election.
- One tick expires at most 100 due leases; a backlog drains one tick at a time.
- A stopped gateway sweeps nothing; another running gateway (or the next one started) catches up.
- A sweep tick can overlap another gateway's tick; each lease is still expired once.

## Reuse (R-15, ADR-0013)

No new dependency: reuses pinned `pkg/pg` and `std.tasks`.
