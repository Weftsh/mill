# ADR-0004: Routing matrix covers only model callers

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-3, PRD-5, PRD-16
- **Invariants:** INV-ROUTE-1

## Context

Most Ops stages are described as deterministic scripts (`merge.py`, coordinator, scoreboard, deploy query), yet all eight had model tiers, weights and failover chains. Feedback classification calls a cheap model but was not in the matrix. This created failover logic, spend reporting and prompts for scripts that never call a model.

## Decision

The routing matrix, fallback chains and token spend reporting cover only components that call a model: Releaser (Ops), Builder, Fixer, Error fixer (Build), Reviewer, QA tester, Planner, Design explorer, Gardener (Judgment) and the Feedback classification utility. The seven scripted Ops stages have no model, no chain and no token accounting; they still have scheduler weight and script-failure handling.

## Consequences

- Deterministic stages are cheaper, faster and smaller attack surface.
- Script failures are retried/alerts/`needs-human`, never counted as model escalation strikes.
- Feedback classification gets budget, timeout and usage rows like a stage.
- The PRD/TRD stage tables mark `script` vs model tier explicitly.
