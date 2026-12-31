---
id: ADR-0028
status: Accepted
date: 2026-12-31
requirements: [PRD-3, PRD-16, PRD-25, PRD-33]
invariants: [INV-ROUTE-1, INV-BUDGET-1, INV-BUDGET-3, INV-JOB-4, INV-META-1]
depends_on: [ADR-0004, ADR-0006, ADR-0024, TRD-03, TRD-06, TRD-11]
---

# ADR-0028: Job intake writes the claim payload from server configuration

## Context

`ADR-0024` made claim require a budget estimate, token/time caps and, for model stages, a
model chain. No producer wrote them, so hook-created jobs could never be leased and stayed at
the head of the queue.

## Decision

- Migration `0011_job_intake_config.sql` adds two metadata-only tables keyed by workspace,
  project and repo: `job_intake_config` (per stage: `budget_reserve_micro_usd`, `max_tokens`,
  `max_time_seconds`, optional `environment_name`, `codex_first`) and `job_intake_model` (per
  `ops`/`build`/`judgment` tier: ordered provider, model, `image_input`).
- Provider ids are `vercel`, `openrouter`, `opencode_go`, `anthropic`, `openai`, `xai`,
  `claude_cli` and `codex_cli`. Workers must report the same names as `provider` capabilities.
- `store.accept_trigger_in_tx` calls `job_intake_store.populate_in_tx` for a newly created job,
  in the transaction that writes job, delivery and outbox. Replays and conflicts write nothing,
  so a job keeps the configuration it was accepted with.
- The chain is the stage's row from `mill.routing.assign` (`src/job_intake.blood`), with the
  repo's listed providers as the selected ones. Script stages get caps and no chain.
- The trigger payload contributes only the stage name, which selects a server row. Caps,
  estimate, environment and models never come from the request.
- No defaults and no inheritance. A missing or invalid configuration writes none of the fields:
  the job is accepted (the hook contract is unchanged) and claim refuses it.
- Project budgets are not checked at intake; claim admission (`ADR-0024`) remains the only gate.
- **Head of line:** claim orders jobs lacking the estimate or either cap after all others, so an
  unconfigured job no longer blocks configured ones. Alone, it is still selected and refused
  (`lease_none` `empty` for a model stage, `budget_blocked` for a script stage).
- **Fork status stays unclassified.** The bearer token authenticates the trigger, but
  `opencode-github-triggers` hook version 1 carries no head-repository fact, so
  `job.pr_from_fork` is not written and PR jobs stay untrusted.

## Verification

`src/job_intake_verify.blood` (4 tests, exhaustive over the 16 job stages and the invalid value
classes) and `src/job_intake_store_verify.blood` (1 SQL plan test); no new `.Proved` claim.
`scripts/testing/postgres_worker.py` drives hook -> claim -> `lease_granted`, rollback on a
failed chain insert, replay, ignored payload values, PR intake and the head-of-line case.

## Console editing (follow-up)

- `GET /w/{id}/intake` shows each mapped repository's stage rows and tier model lists to any
  member; owners and admins also get forms. No migration.
- `PUT /api/workspaces/{id}/intake/stage` upserts one repo/stage row;
  `PUT /api/workspaces/{id}/intake/models` replaces one repo/tier's whole ordered list in one
  transaction (empty clears it). Both need a session, same-origin `Origin`, JSON, owner/admin
  membership (`404` non-member, `403` member) and an existing workspace/project/repo mapping
  (`404` otherwise). Writes lock the workspace row.
- Bodies are strict (`src/intake_config.blood`): exactly the documented keys, amounts as decimal
  strings, claim-validator bounds, no C0/C1 controls, no duplicate provider/model in a tier.
  Rejections are fixed codes.
- The page lists at most 100 repositories. Its `Complete` status runs `mill.job_intake.plan`; it
  says nothing about server readiness.
- Position orders models only within a provider kind; `mill.routing` ranks the kinds.

## Pending

- Configuration rows cannot be deleted from the console (a tier list can be emptied).
- Per-stage overrides and escalation targets (`TRD-06` step 8) are not stored.
- A budget-blocked head job, or a configured job whose environment profile refs are invalid,
  still blocks the jobs behind it.
- Claim requires every chain entry to be ready on one server.
- Jobs accepted before configuration existed are not backfilled.
