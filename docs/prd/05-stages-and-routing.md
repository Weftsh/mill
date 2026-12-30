---
id: PRD-05
status: active
summary: The 16 stages, which are deterministic scripts versus model callers, tiers, weights and routing.
requirements: [PRD-2, PRD-3, PRD-4, PRD-10]
depends_on: [ADR-0004, TRD-06, TRD-07]
---

# PRD: Stages and model routing

Weight is the number of server slots a run reserves. The value in brackets applies to Rust or Playwright repositories. A stage listed as “None” is a deterministic script: it has no model, no failover chain and no token usage, but still consumes scheduler weight.

| Stage | Starts when | Bucket | Model | Weight |
|---|---|---|---|---|
| Coordinator | Hourly, PR opened or ready, after merge | Ops | None; script decides | 1 |
| Merger | `review-pass` | Ops | None; `merge.py` decides | 1 |
| Issue checker | `needs-check` | Ops | None; script | 1 |
| Deploy watcher | Merge into main | Ops | None; deterministic PostHog query | 2 |
| Release watcher | Hourly | Ops | None; script | 1 |
| Releaser | Hourly | Ops | Cheap open-weight; frontier if a release check fails twice | 2 |
| Questions | `needs-human`, hourly | Ops | None; script sends questions and records answers | 1 |
| Scoreboard | Every morning; weekly per project | Ops | None; deterministic report | 1 |
| Builder | `building` | Build | Strong open-weight; frontier after 2 failed attempts | 3 (4) |
| Fixer | `needs-fix` | Build | Strong open-weight; frontier after 2 returns to `needs-fix` | 3 (4) |
| Error fixer | PostHog webhook; hourly otherwise | Build | Strong open-weight; frontier after 2 failed attempts | 3 (4) |
| Reviewer | `needs-qa`, `needs-review` | Judgment | Frontier | 2 |
| QA tester | `needs-qa` | Judgment | Frontier; reads screenshots | 3 (4) |
| Planner | `prd`, `plan-approved`, `needs-plan` | Judgment | Frontier | 2 |
| Design explorer | `needs-design` | Judgment | Frontier | 2 |
| Gardener | Hourly | Judgment | Frontier | 2 |

**Feedback classification** is a model-calling utility, not a 17th agent: rules first, a cheap model only when the category is unclear, weight 1, routed, budgeted and metered like a stage (`trd/10-posthog.md`).

## Model-calling set

The routing matrix, failover chains and spend reporting cover only model callers:

- Ops: Releaser.
- Build: Builder, Fixer, Error fixer.
- Judgment: Reviewer, QA tester, Planner, Design explorer, Gardener.
- Utility: Feedback classification.

The seven scripted Ops stages have no routing row. Their failures are handled as script failures (retry, alert, `needs-human`), not model failover or escalation strikes.

## Tiers and overrides

Tiers are presets. Weft Factory automatically maps each model caller to a model from the providers selected during setup, and the user can override any stage or reset it to automatic. Tiers: cheap open-weight (ops/utility), strong open-weight (build), frontier (judgment and escalation). See `trd/06-routing-failover.md`.

## Rollout rule

Move bucket 1 (ops) first and measure how far the paid plan stretches, then move bucket 2 (build). Judgment stays on frontier models. Measure first-pass quality before each move; never move a bucket on cost alone.
