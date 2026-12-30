---
id: CTX-ROUTING-BUDGETS
status: active
summary: Task packet for provider routing, failover, usage, budgets and slot accounting.
requirements: [PRD-3, PRD-6, PRD-16, PRD-17, PRD-25, PRD-27, PRD-28, PRD-33]
depends_on: [TRD-06, TRD-07, TRD-11, INV-ROUTING-BUDGETS]
---

# Context: routing, budgets and slots

## Read

1. [`AGENTS.md`](../../AGENTS.md)
2. [`docs/trd/06-routing-failover.md`](../trd/06-routing-failover.md)
3. [`docs/trd/07-autosizing.md`](../trd/07-autosizing.md)
4. [`docs/trd/11-projects-usage-budgets.md`](../trd/11-projects-usage-budgets.md)
5. [`docs/invariants/routing-budgets.md`](../invariants/routing-budgets.md)

## Non-negotiables

- Only model callers are routed; deterministic script stages have no model/chain/usage.
- Deterministic assignment for same inputs; overrides survive changes; removed-provider override is flagged, never silently replaced.
- Failover is not an escalation strike; each chain entry tried once per cycle; cheap→frontier pay-as-you-go spillover requires opt-in.
- Budgets use integer micro-USD/decimal, reservation + reconcile; hard caps need a provider/gateway cap or dedicated capped key plus per-job token/time caps (`ADR-0006`).
- Capacity is from totals minus reserves; occupancy separate; `free_slots >= weight` required; no “runs alone” exception (`ADR-0003`).
- Usage rows are idempotent per attempt/model; estimated rows are flagged; historical project attribution never changes.
- Price tables are versioned with effective dates.

## Surface

- Routing resolver: provider catalog → 16 stage rows (`script` or model) → chains → overrides.
- Failover/cooldown state, worker error normalization, recovery probe.
- Usage ledger, budget reservation/reconcile, pause states.
- Slot calculator, placement, lease/free transitions.

## Commands

```sh
./scripts/gates.sh   # runs blood check, blood lint, blood test --frozen and the rule checks
```

## Done when

- INV-ROUTE-*, INV-BUDGET-*, INV-SLOT-* models/properties pass and mutation checks catch mutants.
- Money/slot property tests cover monotonicity, conservation and cap enforcement.
- No floating-point money anywhere.
