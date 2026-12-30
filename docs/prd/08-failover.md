---
id: PRD-08
status: active
summary: Ordered fallback chains per model-calling stage, automatic failover on exhaustion, return to primary after cooldown and reporting.
requirements: [PRD-27, PRD-28]
depends_on: [TRD-06, TRD-11, ADR-0006]
---

# PRD: Automatic model failover

During onboarding, Weft Factory generates an ordered fallback chain for each model-calling stage and utility from the providers and subscriptions the user selected. Users can reorder, add or remove entries for any stage, or reset that stage to the generated chain. Deterministic script stages have no chain.

| Stages | Example chain with Vercel Token Pass, local Claude CLI and local Codex CLI |
|---|---|
| Ops (Releaser) | DeepSeek Flash on Vercel → GLM on Vercel → lighter model on local Codex CLI |
| Build: Builder, Fixer, Error fixer | GLM 5.4 on Vercel → Kimi on Vercel → local Codex CLI → local Claude CLI |
| Judgment | Local Claude CLI → local Codex CLI → strongest suitable open-weight model on Vercel |
| Utility: Feedback classification | Cheap open-weight on Vercel → lighter local model → rules only |

## Rules

- When a subscription or key runs out — HTTP 429, HTTP 403 caused by an exhausted quota, a 5-hour or weekly limit, or a local CLI rate-limit error — the worker automatically retries on the next available entry. This keeps the factory running whenever another eligible model remains.
- When the primary provider's limit resets, new jobs return to it automatically. Runs already using a fallback finish on that fallback, with one probe job testing recovery.
- A cheap open-weight stage never silently fails over to an expensive pay-as-you-go frontier key. That requires the owner to opt in to pay-as-you-go spillover, which is off by default.
- Every switch respects the project's soft and hard budget caps and provider-side hard caps. Failover never bypasses a project budget pause (`ADR-0006`).
- If no eligible entry remains, the job stays queued until the earliest reset and the owner is notified. Only providers and subscriptions chosen by the user are used.
- Failover is not a failed build attempt and never counts toward the 2-strike quality escalation.
- The dashboard and daily Scoreboard show each failover: project, stage, previous and new model, reason and cooldown end.
