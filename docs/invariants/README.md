---
id: INV-README
status: active
summary: Invariant catalog format, proof/test requirements and ID index.
requirements: [PRD-35]
depends_on: [ADR-0010, TRD-13]
---

# Invariants

An invariant is a property that must hold for every reachable state or transition of a component. Each entry names its proof or test target. **Status is `planned` until the spec exists and the command runs in CI.**

## Kinds

- **M** — `pkg/verify` model check; critical invariants need `.Proved`, `ReachTracker` anti-vacuity and mutation checks (`verify.breaks` / `verify.assert_all_break`).
- **P** — property-based test with shrinking and stored replay/regress token.
- **T** — contract/integration test against fakes or sandboxed live services (external boundaries).

The hosted console releases/updates metadata view adds evidence under `INV-META-1` / `INV-SEC-4` in [`control-plane.md`](control-plane.md) (allowed `release`/`server_release` metadata only, no changelog/signature/JSONB; no new invariant ID).

`requires`/`ensures` are runtime checks and do not satisfy an invariant.

## Catalog

| ID | File |
|---|---|
| INV-JOB-1, INV-JOB-2, INV-JOB-3, INV-JOB-4 | [`control-plane.md`](control-plane.md) |
| INV-META-1, INV-META-2 | [`control-plane.md`](control-plane.md) |
| INV-PH-1, INV-PH-2, INV-PH-3 | [`control-plane.md`](control-plane.md) |
| INV-USAGE-1, INV-USAGE-2 | [`control-plane.md`](control-plane.md) |
| INV-MEM-1 | [`control-plane.md`](control-plane.md) |
| INV-SEC-1, INV-SEC-2, INV-SEC-3, INV-SEC-4, INV-SEC-5, INV-SEC-6, INV-SEC-8, INV-ART-1 | [`security.md`](security.md) |
| INV-GATE-1 | [`security.md`](security.md) |
| INV-ROUTE-1, INV-ROUTE-2, INV-ROUTE-3, INV-ROUTE-4 | [`routing-budgets.md`](routing-budgets.md) |
| INV-BUDGET-1, INV-BUDGET-2, INV-BUDGET-3 | [`routing-budgets.md`](routing-budgets.md) |
| INV-SLOT-1, INV-SLOT-2 | [`routing-budgets.md`](routing-budgets.md) |
| INV-UPD-1, INV-UPD-2 | [`updates-environments.md`](updates-environments.md) |
| INV-ENV-1, INV-ENV-2, INV-ENV-3, INV-ENV-4 | [`updates-environments.md`](updates-environments.md) |
| INV-VERIFY-1 | [`updates-environments.md`](updates-environments.md) |

## Adding or changing an invariant

1. Add or edit the row here and in the right file.
2. Add the model/spec under the Blood workspace and link its path in the row.
3. Add the requirement link in [`docs/TRACEABILITY.md`](../TRACEABILITY.md).
4. Add a mutant for each critical invariant and prove the model catches it.
5. Update status only after CI runs the command and records the verdict.
