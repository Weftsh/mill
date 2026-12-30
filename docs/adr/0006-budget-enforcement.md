# ADR-0006: Hard budget backstop and per-job limits are required

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-25, PRD-28, PRD-33
- **Invariants:** INV-BUDGET-1, INV-BUDGET-2, INV-BUDGET-3

## Context

Application-level metering plus an estimated reservation is not a hard cap: a runaway job, stale price table, delayed usage report or gateway pay-as-you-go spillover can spend past the cap before the control plane sees it. “Skip pay-as-you-go when a gateway allowance runs out” also needs the gateway to expose allowance state before charging.

## Decision

Every project with a hard budget must have a provider/gateway hard spend cap or a dedicated per-project gateway key with its own cap. The runtime enforces per-job max-token and max-time caps through the worker broker. Application-level soft/hard budgets remain the primary policy and reservation system. Gateway-allowance skipping is used only where a verified gateway API exposes allowance state; otherwise a capped key is required.

## Consequences

- Budgets fail closed on metering lag; the provider backstop bounds the worst case.
- Project setup requires either a provider cap reference or a dedicated capped gateway key.
- Price tables are versioned with effective dates and reconciled with provider-reported cost where available.
- Gateway capability must be verified before claiming pre-charge allowance detection.
