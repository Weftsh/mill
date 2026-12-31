---
id: ADR-0029
status: Accepted
date: 2026-12-31
requirements: [PRD-3, PRD-16, PRD-25, PRD-33]
invariants: [INV-ROUTE-1, INV-BUDGET-1, INV-BUDGET-3, INV-SLOT-2, INV-JOB-4]
depends_on: [ADR-0006, ADR-0024, ADR-0028, TRD-06, TRD-11]
---

# ADR-0029: Claim skips over-budget jobs and accepts any ready chain entry

## Context

Under `ADR-0024` one over-budget head job made every claim in the workspace answer
`budget_blocked`, so one project's limit stopped all others. A model job was also claimable only
by a server with every chain entry ready, although failover needs one entry to start.

## Decision

### Skip budget-blocked candidates

- A candidate whose reserve is refused, or whose caps or estimate are missing or invalid, is
  skipped and the next one in the same order is examined. `lease_none` `budget_blocked` means
  every candidate examined was budget-blocked.
- The order and filters are unchanged: unconfigured jobs last, then urgent before normal, oldest
  first, id; not held; fits in free slots; `FOR UPDATE OF j SKIP LOCKED`. The scan moves forward
  with that sort key as a cursor.
- A candidate with an invalid payload (`lease_none` `empty`) still ends the claim, also when
  blocked candidates were skipped before it.
- **Bound:** at most 32 candidates per claim (`MAX_CLAIM_CANDIDATES`), because the scan runs
  under the server row lock. A refused reserve also excludes that project's jobs asking for at
  least as much, for the rest of the claim: the budget gate refuses them too. So one project's
  backlog costs one candidate per successively smaller amount, not one per job. Jobs behind 32
  blocked candidates are not reached by that server until one of those is no longer blocked.
- **Locks:** each candidate is examined under a savepoint, and a blocked one is rolled back to
  it. That undoes period-row writes and releases its job and project row locks, so a claim holds
  at most one project lock and two servers with different candidate orders cannot deadlock on
  projects. Lock order stays server -> job -> project -> budget rows -> lease.

### Any eligible model

- A server qualifies when at least one `job_model_chain` entry has both its provider and its
  model reported ready. A job without a chain is unaffected. The job-level `job.provider` and
  `job.model` checks stay.
- **Payload:** `lease_granted.model_chain` carries only the entries ready on the claiming server,
  in stored order. The worker therefore cannot start or fail over to an unready entry, and the
  wire format does not change (protocol v3). The stored chain is unchanged and is validated in
  full before filtering, so an invalid unready entry still fails closed.
- Readiness is read at claim under the server lock. Later changes are handled by failover.

No migration.

## Verification

`src/worker_store_verify.blood` (SQL contract), `src/worker_job_verify.blood` (`ready_chain`);
no new `.Proved` claim. `scripts/testing/postgres_worker.py` covers the skip, all blocked with no
mutation, urgent order, backlog, the bound, lock release, crossed candidate orders, concurrent
claims, one ready entry and none.

## Pending

- A worker does not learn about entries that become ready after the grant.
- Provider and model readiness are separate capability names; "ready" does not show that the
  provider serves that model.
- Invalid-payload head jobs still block the jobs behind them.
