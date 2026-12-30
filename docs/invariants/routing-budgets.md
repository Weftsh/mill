---
id: INV-ROUTING-BUDGETS
status: active
summary: Routing determinism, failover, budget enforcement and slot accounting invariants.
requirements: [PRD-3, PRD-6, PRD-16, PRD-17, PRD-27, PRD-28, PRD-33]
depends_on: [TRD-06, TRD-07, TRD-11, ADR-0003, ADR-0006]
---

# Routing, budget and slot invariants

| ID | Invariant | Kind | Target | Status |
|---|---|---|---|---|
| INV-ROUTE-1 | Routing assignment is deterministic for the same selected providers, catalog, presets and overrides; script stages have no model/chain; every model caller gets exactly one chain or is marked unresolved and cannot start. | M + P | routing assignment model + property test | planned |
| INV-ROUTE-2 | A user override survives provider changes and releases when its provider is still ready; an override to a removed provider is flagged and never silently replaced; reset returns the deterministic auto assignment. | P | override merge property test | planned |
| INV-ROUTE-3 | In a failover cycle each chain entry is tried at most once; failover never increments the 2-strike escalation counter; a stopped attempt cannot write after checkpoint; plain permission 403 never sets a timed quota cooldown; no eligible entry leaves the job queued, not failed; a recovery probe stays claimed and keeps its pending cooldown end when another job reports a limit; a successful probe clears the cooldown and discards that pending end. | M | `src/failover_verify.blood`: two exhaustive `FailoverModel` configurations (`Proof.Proved`; one job with chain length 0..2, and two jobs for recovery) plus exhaustive `ProbeModel` (`Proof.Proved`), mutants `bug=1`..`bug=11` and probe-ownership mutants `bug=12`/`bug=13`, `ReachTracker`, exhaustive job/key transition tables, seeded properties | core model proved over implementation transitions; worker runtime kill, persistence, alerts and budget lookup pending |
| INV-ROUTE-4 | No attempt (primary, retry, escalation, failover, feedback classification) runs on a pay-as-you-go frontier entry for a cheap stage unless `allow_payg_frontier_spillover` is true; no failover bypasses a project budget pause. | M | guardrail model | planned |
| INV-BUDGET-1 | For each project and period, reserved + recorded spend never exceeds the hard cap beyond the bounded in-flight reservation; a reservation and its usage rows reconcile so the remainder is released exactly once. | M + P | budget reservation model; money property test | planned |
| INV-BUDGET-2 | Soft cap blocks new dispatch for the project until the owner resumes; hard cap blocks until reset or raised; other projects continue; running jobs are interrupted when approaching the hard cap; failover/retry/classification never bypass these states. | M | budget state model with concurrent jobs | planned |
| INV-BUDGET-3 | Every project with a hard cap has a provider/gateway hard cap or dedicated capped gateway key configured, and every job has max-token and max-time caps; a project with a missing required backstop cannot lease jobs. | T | config validation + contract test | planned |
| INV-SLOT-1 | `slots = max(0, min(cpu, mem, disk, ceiling))` from totals minus reserves; `slots` is monotone in resources/ceiling; `free_slots = slots - leased_slots`; a lease requires `weight <= free_slots`; over-capacity leases are impossible. A local-CLI job also requires its CLI (`claude`, `codex`) to be under its per-server limit (default 1) and still takes its full slot weight; jobs without a local CLI ignore CLI counts. | M + P | `src/slots_verify.blood`: exhaustive `SlotModel` with CLI limits 0–2 (`Proof.Proved`), mutants `bug=1`, `bug=5`, `bug=7` (over limit), `bug=8` (CLI ignores slots), `bug=10` (wrong default), `bug=12` (CLI blocks non-CLI job), `bug=13` (shared CLI count), `bug=14` (CLI takes no weight), `ReachTracker` walk tied to `lease_job`, exhaustive transition-equivalence tests, properties; `src/slots.blood` | core model proved + implementation transition equivalence, including local CLI concurrency |
| INV-SLOT-2 | Capacity drop below occupancy stops new leases without killing running jobs; draining/paused/offline servers grant no new leases while existing leases survive, and a removed server holds no leases; completing/failing/expiring a lease releases exactly its weight and, for a local-CLI job, its CLI count; local CLI concurrency counts within slots. | M | `src/slots_verify.blood`: exhaustive `SlotModel` (`Proof.Proved`), mutants `bug=2` (drop kills leases), `bug=3` (inactive server leases), `bug=4` (finish releases all), `bug=5` (old peak after drop), `bug=6` (status change kills leases), `bug=9` (release keeps CLI count), `bug=11` (status change forgets CLI counts), `ReachTracker` walk and exhaustive transition-equivalence tests tied to `lease_job`/`release_job`/`set_status` in `src/slots.blood`; capacity drop is checked in the model and walk | core model proved + implementation transition equivalence, including local CLI concurrency |

## Notes

- Budget model uses integer micro-USD so model checking is finite and exact.
- Provider allowance-state skip is only available when the gateway adapter exposes a verified allowance API; otherwise the capped-key path is required (`ADR-0006`).
- Slot capacity uses `total_mem_gb` / `total_disk_gb`; test that 2 CPU / 2 GB yields 0 slots and weight 4 never starts on fewer than 4 slots.
