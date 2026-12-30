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
| INV-ROUTE-1 | Routing assignment is deterministic for the same selected providers, catalog, presets and overrides; script stages have no model/chain; every model caller gets exactly one chain or is marked unresolved and cannot start. | M + P | `src/routing_verify.blood`: exhaustive `RouteModel` through `assign` (`Proof.Proved`, 12960 states), mutants `bug=1`–`bug=6` and `bug=10`–`bug=12` (every asserted check has a mutant), `ReachTracker` walk, permutation/repeat properties; `src/routing.blood` | assignment core proved over the finite model + properties; release preset data, provider discovery and lease-time enforcement pending |
| INV-ROUTE-2 | A user override survives provider changes and releases when its provider is still ready; an override to a removed provider is flagged and never silently replaced; reset returns the deterministic auto assignment. | P | `src/routing_verify.blood`: `RouteModel` override/reset checks (`Proof.Proved`), mutants `bug=7`–`bug=9` and `bug=13`–`bug=16` (every asserted check has a mutant), `ReachTracker` walk, random override/reset properties; `src/routing.blood` | merge core proved over the finite model + properties; override storage and console flag display pending |
| INV-ROUTE-3 | In a failover cycle each chain entry is tried at most once; failover never increments the 2-strike escalation counter; a stopped attempt cannot write after checkpoint; plain permission 403 never sets a timed quota cooldown; no eligible entry leaves the job queued, not failed. | M | failover/cooldown state model | planned |
| INV-ROUTE-4 | No attempt (primary, retry, escalation, failover, feedback classification) runs on a pay-as-you-go frontier entry for a cheap stage unless `allow_payg_frontier_spillover` is true; no failover bypasses a project budget pause. | M | `src/routing_verify.blood`: exhaustive `GuardModel` through `admit` (`Proof.Proved`, all inputs), mutants `bug=1`–`bug=9` (every asserted check has a mutant), `ReachTracker` witnesses; `src/routing.blood` | guard function proved; dispatcher/failover wiring, billing/price classification and allowance detection pending |
| INV-BUDGET-1 | For each project and period, reserved + recorded spend never exceeds the hard cap beyond the bounded in-flight reservation; a reservation and its usage rows reconcile so the remainder is released exactly once. | M + P | budget reservation model; money property test | planned |
| INV-BUDGET-2 | Soft cap blocks new dispatch for the project until the owner resumes; hard cap blocks until reset or raised; other projects continue; running jobs are interrupted when approaching the hard cap; failover/retry/classification never bypass these states. | M | budget state model with concurrent jobs | planned |
| INV-BUDGET-3 | Every project with a hard cap has a provider/gateway hard cap or dedicated capped gateway key configured, and every job has max-token and max-time caps; a project with a missing required backstop cannot lease jobs. | T | config validation + contract test | planned |
| INV-SLOT-1 | `slots = max(0, min(cpu, mem, disk, ceiling))` from totals minus reserves; `slots` is monotone in resources/ceiling; `free_slots = slots - leased_slots`; a lease requires `weight <= free_slots`; over-capacity leases are impossible. | M + P | `src/slots_verify.blood`: exhaustive `SlotModel` (`Proof.Proved`), mutants `bug=1` and `bug=5`, `ReachTracker` walk tied to `lease`/`release`, exhaustive `lease`/`release` transition-equivalence test, properties; `src/slots.blood` | core model proved + implementation transition equivalence; local CLI concurrency pending |
| INV-SLOT-2 | Capacity drop below occupancy stops new leases without killing running jobs; draining/paused/offline servers grant no new leases while existing leases survive, and a removed server holds no leases; completing/failing/expiring a lease releases exactly its weight; local CLI concurrency counts within slots. | M | `src/slots_verify.blood`: exhaustive `SlotModel` (`Proof.Proved`), mutants `bug=2` (drop kills leases), `bug=3` (inactive server leases), `bug=4` (finish releases all), `bug=5` (old peak after drop), `bug=6` (status change kills leases), `ReachTracker` walk tied to `lease`/`release`, exhaustive `lease`/`release` transition-equivalence test; drop/status transitions and lease survival are checked in the model and walk | core model proved + implementation `lease`/`release` transition equivalence; local CLI concurrency pending |

## Notes

- Budget model uses integer micro-USD so model checking is finite and exact.
- Provider allowance-state skip is only available when the gateway adapter exposes a verified allowance API; otherwise the capped-key path is required (`ADR-0006`).
- Slot capacity uses `total_mem_gb` / `total_disk_gb`; test that 2 CPU / 2 GB yields 0 slots and weight 4 never starts on fewer than 4 slots.
