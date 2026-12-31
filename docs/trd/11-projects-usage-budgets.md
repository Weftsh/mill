---
id: TRD-11
status: active
summary: Usage ledger, attribution, project credentials, soft/hard budgets, provider backstops and segmented reports.
requirements: [PRD-8, PRD-24, PRD-25, PRD-26, PRD-28, PRD-33]
depends_on: [ADR-0001, ADR-0006, TRD-03, TRD-06]
---

# TRD: Projects, usage and budgets

## Data model and attribution

- Control-plane tenant is the workspace. Add `project` (id, workspace_id, name, budget, credential_refs, slack_channel, posthog_connection_id, digest settings) and `project_repo` (workspace_id, project_id, repo_id). Unique `(workspace_id, repo_id)` keeps a repository in one project.
- `job_usage` ledger: `run_id`, `attempt`, `workspace_id`, `project_id`, `repo_id`, `stage`, `model`, `report_seq` (monotonic sequence per key; 0 reserved for a reservation estimate), `input_tokens`, `cached_tokens`, `output_tokens`, `est_cost_micro_usd`, `billing_kind`, `price_table_version`, `estimated` (bool), `recorded_at`. One row per attempt and model so escalation/failover across models attributes correctly. `input_tokens` excludes cached tokens; cached tokens priced separately using the versioned price table in effect at run time. The caller supplies the price table and effective timestamp matching the run (including on a reconnect after a price change); the first real report for a `(run_id, attempt, model)` row pins that table version and rates for that row, and retries/later cumulative reports for the same key keep that pinned price and never reprice history. Usage reports carry cumulative totals and `report_seq` per `(run_id, attempt, model)`: a later report with a higher sequence replaces that row using the pinned price (adjusting charged spend by the delta, never adding on top); an older/lower sequence, a conflicting reuse of the same sequence, or an estimated report trying to replace a real row is ignored as stale; an exact retry with the same totals is a no-op, while a newer sequence with unchanged totals advances `report_seq` and keeps the pinned price/cost. Only a real report (`estimated=false`) replaces a reservation-estimate placeholder (seq 0), clearing `estimated` and pinning the price table of that first real report; an estimated report (including a zero-token provider omission) leaves the placeholder and reservation amount intact. Replacement always preserves the row's original workspace/project/repo/stage attribution.
- Every OpenCode session reports model and tokens; local Codex adapter reports same fields. Control plane aggregates into spend/reports. Usage writes are idempotent by `(run, attempt, model)`. Workers report cumulative totals periodically and when run ends, fails or times out. If provider omits usage, mark `estimated`.
- **Lost usage on crash:** worker persists unreported usage locally and sends on reconnect. Unreconciled attempts count as estimated at the reservation amount and appear as `estimated` in reports. A later real report for the same model replaces that estimated row (never added on top); a report for another model gets its own row and the unreported model estimate remains until that model reports. An estimated report carrying zero tokens is treated as unreported and ignored: it neither creates a row nor marks the attempt attributed, so closing the attempt still records the reservation estimate. The dispatcher should pass the leased model to `close_attempt`, and reconnect reconciliation should retire placeholder estimates that will never receive a report; until then a placeholder for a model that never ran remains alongside a reported row for another model.
- **Late and duplicate usage after close:** usage that arrives after a reservation is closed (for example a reconnecting worker reporting a lost attempt after `settle_estimated`) is not counted yet; the core budget ledger rejects writes to closed reservations. The usage ledger accepts late rows: `src/ledger_store.blood` persists them with the same sequence-ordering, pinned-price and replacement rules matching `src/usage.blood` and deduplicates by `(run, attempt, model)`; reconnect reconciliation must still charge accepted late rows to the project without bypassing its caps. Charge/cost overflow fails closed (`Rejected`) and leaves the attempt unattributed for reconciliation. Because the key is `(run_id, attempt, model)`, the persistent store must guarantee `run_id` is globally unique across workspaces (for example a UUID). `0003_budget_usage.sql` now stores `report_seq`, the pinned `price_table_version` and per-million rates, and an immutable-attribution trigger on `job_usage`; `src/ledger_store.blood` implements the persistent sequence-ordering, pinned-price, placeholder and attribution rules matching `src/usage.blood`.
- Capture project at run start. Moving a repo between projects changes future attribution only; historical usage keeps original project.
- Price table is versioned data in releases with effective dates; never hard-code prices in worker logic. Use integer micro-USD or decimal, no floats for money.

## Project credentials and budgets

```json
{
  "workspace_id": "internal",
  "project_id": "assetremix",
  "name": "AssetRemix",
  "repos": ["admin-remix/asset-getter-frontend", "admin-remix/asset-getter-backend"],
  "model_credentials": { "gateway": "worker:workspace/internal/vercel-ai-gateway" },
  "budget": {
    "daily_usd": { "soft": 15, "hard": 20 },
    "monthly_usd": { "soft": 240, "hard": 300 },
    "timezone": "UTC"
  },
  "hard_cap_backstop": { "mode": "provider_cap", "provider_cap_ref": "vercel:project-key-1" },
  "integrations": {
    "slack_channel": "#assetremix-factory",
    "posthog": { "host": "https://us.posthog.com", "project_id": "12345", "api_key_ref": "worker:projects/assetremix/posthog" }
  },
  "scoreboard": { "daily": true, "weekly": true }
}
```

- Budget illustration only; null means no cap. Each repo's `factory.json` references workspace_id and project_id.
- Optional project-scoped model keys stay on worker under project-specific ref. Only jobs for that project receive the key. Missing/invalid project key pauses that project's jobs; never fall back to workspace key or another project's key.
- Default: all projects share workspace inference credentials (one gateway key or local CLI subscription across workspace). Dedicated key only if team opts in.
- **Hard cap backstop is required** (`ADR-0006`): each project with a hard budget must have either a provider/gateway hard spend cap or a dedicated per-project gateway key with its own cap. Provider-side caps are the backstop for metering lag; app-level budgets are the primary policy.
- Before leasing a job, atomically reserve estimated amount against both daily and monthly budgets inside a project transaction. Reconcile with recorded usage as job runs; release remainder at end.
- Apply same checks to retries, escalations, failover and feedback classification. Escalation/fallback uses only credentials allowed for that project.
- Soft cap: running jobs finish; no new dispatch; owner can acknowledge and resume. Hard cap: no dispatch; running job interrupted when approaching cap; reserve margin because final model response can arrive after check; resumes only on reset or raised cap.
- Per-job `max_tokens` and `max_time` caps are enforced by worker/broker. Gateway allowance spillover skip only if gateway exposes allowance state; otherwise capped key is required.
- Periods reset in project timezone (UTC default). A pause affects only that project.

## Segmented dashboards and digests

- All queries filter by `workspace_id` and authorized `project_id`. PostHog mappings carry both. Shared PostHog project: route by repo service/environment filter; unmatched events go to project shared queue, never duplicated across repos.
- `POST /webhooks/posthog/:repo_id` remains; shared project receiver `POST /webhooks/posthog/projects/:project_id` has its own secret.
- Daily/weekly Scoreboard jobs deduplicated by `(workspace_id, project_id, cadence, period)`, session event notifications are delivered to Slack through the host-side `opencode-slack-notify` component (`ADR-0013`). Scoreboard digest delivery to a project Slack channel or workspace default still needs a separate control-plane Slack path, because the session-event plugin cannot send digests; digest payloads stay metadata-only. Build digests from stored aggregates, no model calls.
- Each project digest reports spend by stage/model, cost per merged PR, remaining budget, PostHog errors triaged/resolved, feedback converted to PRs and regression reverts.
- Invariants: `INV-BUDGET-1` reservations + recorded usage ≤ hard cap (modulo bounded in-flight reservation); `INV-BUDGET-2` failover/escalation/retry cannot bypass paused project; `INV-BUDGET-3` hard-cap project has backstop and per-job caps; `INV-USAGE-1` usage idempotent and attributed per attempt/model; `INV-USAGE-2` repo in one project, historical attribution stable.

## Persistence mapping (Postgres slice)

- `project` keeps the caps, `timezone`, `hard_cap_backstop_mode`/`ref`, `budget_margin_micro_usd` and `hard_cap_backstop_cap_micro_usd` (`0003_budget_usage.sql`). `budget_period` holds one current `daily`/`monthly` row per `(workspace_id, project_id)` with `period_start` (local date in the project timezone), cap snapshot, `reserved_micro_usd`, `spent_micro_usd`, `overrun_micro_usd`, `has_estimated`, `hard_stop`, `gate` (`clear|paused|acked`) and timestamps; composite `(workspace_id, project_id)` FK scopes it to the project.
- `budget_reservation` maps `mill.budget.Reservation`: `amount_micro_usd`, `remaining_micro_usd`, `recorded_micro_usd`, `state` (`open|closed|settled`), `estimated` (true only for settled-estimated), `closed_at`, timestamps, project FK and optional composite `(workspace_id, project_id, job_id)` -> `job` FK. All money is `bigint` micro-USD with checks (`amount > 0`, `remaining <= amount`, nonnegative counters); no float columns.
- `src/ledger_store.blood` `budget_reserve`/`budget_record`/`budget_close`/`budget_settle_estimated`/`budget_resume`/`budget_raise_hard`/`budget_reset` lock the project row and current period rows, apply the corresponding pure `mill.budget` transition, and persist both periods plus the reservation in one transaction; `reserve` validates the project backstop and job max-token/max-time caps, checks optional job ownership in the same workspace/project, and refuses dispatch/overrun beyond caps. `close` releases the remaining reservation exactly once; `settle_estimated` charges the remainder once and sets `has_estimated`; `raise_hard` updates both project caps and the current period snapshot; `reset` carries open reservations forward and keeps a soft pause for owner resume.
- `job_usage` maps the usage ledger row: unique `(run_id, attempt, model)`, `report_seq` (0 only for an estimated zero-token placeholder with zero pinned rates; real reports have `report_seq > 0`), `estimated`, `price_table_version`, pinned integer rates per million tokens, `est_cost_micro_usd`, `billing_kind` (`api|subscription|gateway|local_cli|free|estimated|unknown`), timestamps and immutable workspace/project/repo/stage attribution validated by the composite `job`/`project`/`repository` FKs. `src/ledger_store.blood` `usage_record`/`usage_close_attempt` lock the `(workspace_id, run_id, attempt)` key and apply the merged `src/usage.blood` `UsageLedger.record`/`close_attempt` contract atomically: `decide_usage_write`/`close_attempt_decision` mirror the pure transitions (higher `report_seq` replaces using pinned rates, lower/conflicting sequences and estimated-over-real are stale, exact retries are idempotent no-ops keeping pinned price/version/cost, newer same-total sequences advance `report_seq` without repricing, zero-token estimated reports are ignored, only a real report for the same model replaces a seq-0 placeholder and pins its price, and every replacement preserves original workspace/project/repo/stage attribution). `usage_record` accepts late rows after a reservation closes, matching the usage contract; charging late rows back to a project budget through reconnect reconciliation remains pending.
- Local evidence: `src/ledger_store_verify.blood` (6 offline tests) and `src/ledger_store_it_verify.blood` (1) cover pure pricing/ordering/placeholder decisions, merged `mill.usage` conformance, validation and SQL plan scoping/locking; `scripts/testing/postgres_budget_usage.py` runs `mill.ledger_store_it.main` for 21 driver checks plus 2 concurrency checks (concurrent reserve over daily+monthly hard caps, concurrent duplicate usage report) against a temporary schema (23 checks). JSONB value validation/redaction, reconnect reconciliation, worker usage reporting, dispatcher/worker wiring, HTTP endpoints and CI Postgres service remain pending.
