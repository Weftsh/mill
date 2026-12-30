---
id: TRD-06
status: active
summary: Provider discovery, routing algorithm, local CLI adapters, rate limits, cooldowns, failover and recovery.
requirements: [PRD-3, PRD-16, PRD-17, PRD-27, PRD-28]
depends_on: [ADR-0004, ADR-0006, TRD-11]
---

# TRD: Automatic routing and failover

## Scope

Routing and failover cover model callers only: Releaser, Builder, Fixer, Error fixer, Reviewer, QA tester, Planner, Design explorer, Gardener and the Feedback classification utility. Deterministic script stages have no routing/fallback row; their failures are script failures.

## Provider discovery

The factory config stores `providers: [...]` — the choices the user ticked. API/gateway keys are entered on the customer's server. The worker reports a non-secret catalog built from `GET /api/provider`, `GET /api/model` and local CLI checks, with model IDs and capabilities such as image input. No key values, key prefixes or account identifiers leave the worker.

## Assignment algorithm

1. Load versioned routing presets shipped with the current factory release. Intersect with the catalog of selected providers that are ready.
2. Ops model caller (Releaser): choose DeepSeek Flash, then a lower-cost GLM model, from a selected gateway (Vercel, OpenRouter, OpenCode Go).
3. Build (Builder, Fixer, Error fixer): choose GLM 5.4, then Kimi, then another strong coding model from selected gateways.
4. Judgment and escalation after 2 failures: prefer local Claude CLI, then local Codex CLI (or reversed priority), then frontier model on a selected direct API, then strongest suitable model on a selected gateway.
5. Utility (Feedback classification): cheapest suitable model on the selected providers, or rules only if none.
6. If a tier has no preferred candidate, fall back to the closest available candidate: lower-cost model of a direct API for ops/utility, stronger model for build, selected local CLI for remaining stages. Prefer a model different from the Builder's for Reviewer when available, always with a separate session and GitHub identity.
7. Require image input for QA tester and Design explorer. If no selected model qualifies, mark that stage unresolved and keep it from starting.
8. Apply per-repo, per-stage overrides last. Save 16-stage rows with `model_kind` (script or model), provider, model, escalation target, chain and source (`auto` or `override`). Script rows have no model fields.

Regeneration is deterministic for the same input. It runs when providers change; a new release previews routing changes in its changelog. Overrides survive both. Provider-specific model IDs and prices live in release presets with effective dates, not worker code.

## Local CLI execution

- **Claude:** OpenCode's Claude Agent provider (`claude-agent`) runs the user's unmodified local `claude` CLI inside the per-job sandbox.
- **Codex:** worker-side adapter runs the user's `codex` CLI in the job's worktree with the same rendered prompt, inside the sandbox. Do not substitute OpenCode's hosted/OAuth ChatGPT sign-in.
- A local-CLI job is leased only to a server reporting its provider ready or another eligible chain entry. Local CLI concurrency is limited separately, default 1 job per CLI per server, and still counts toward slots.
- All execution paths share timeouts, cleanup, credential broker, GitHub role separation and merge gates. CLI credentials are broker-supplied or per-job short-lived copies; never a host home mount.
- Local-CLI-only setups are best-effort; provider terms can change (`prd/04`).

## Error normalization and failover

- Normalize worker errors: `usage_limit` for HTTP 429, HTTP 403 with quota-exhausted code, recognized local `claude`/`codex` rate-limit message, or gateway allowance exhausted. A plain 403 for missing permission is not quota: mark credential unhealthy, alert owner, no timed reset.
- Provider limit is not a failed build attempt and never counts toward the 2-strike escalation.
- On failover: stop the exhausted attempt, confirm it can no longer write, save a job-local checkpoint, then start the next eligible chain entry **in the same worktree** with the original task and a short checkpoint summary. Keep the same job, claim and GitHub identity. A dirty worktree is carried only through this checkpoint; never skip the kill step.
- Try each chain entry at most once per failover cycle. If none eligible, job stays `queued` until earliest reset; owner notified.
- Pay-as-you-go spillover from a cheap open-weight stage to an expensive frontier key requires `allow_payg_frontier_spillover = true`; skip gateway pay-as-you-go use when included allowance is exhausted unless opted in. Skipping pre-charge requires a verified gateway API that reports allowance state; otherwise the project's gateway key must have a hard cap (`ADR-0006`).
- Cooldown keyed by `(workspace, provider, credential_ref, optional model)`, shared across projects/workers using the same credential. End time from `Retry-After`, provider/CLI reset, or exponential backoff with jitter 1→30 minutes. Persist across worker restarts and report to control plane.
- Recovery: when cooldown expires, one new job probes the primary; if it hits the limit again, restore cooldown. Never interrupt running fallback jobs.
- Escalation: after 2 quality failures, use escalation target for the next attempt; if escalated attempt fails and no escalation exists, move item to `needs-human`.

## Guardrails and reporting

- Before every attempt, including failover, check project soft/hard caps and reserve expected cost against daily and monthly budgets (`trd/11`). Provider/gateway hard cap is the backstop.
- Every entry must be user-selected and meet stage capabilities (image input for QA).
- Record `failover_event`: time, workspace, project, repo, job, stage, source/target provider and model, reason, cooldown end, cost band. Never credentials. Show in dashboard and aggregate in daily Scoreboard.
- Invariants: `INV-ROUTE-1` deterministic assignment; `INV-ROUTE-2` overrides preserved; `INV-ROUTE-3` failover tries each entry once and never bypasses budget; `INV-ROUTE-4` cheap→expensive spillover requires opt-in.
