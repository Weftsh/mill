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
- `job_usage` ledger: `run_id`, `attempt`, `workspace_id`, `project_id`, `repo_id`, `stage`, `model`, `report_seq` (monotonic sequence per key; 0 reserved for a reservation estimate), `input_tokens`, `cached_tokens`, `output_tokens`, `est_cost_usd`, `billing_kind`, `price_table_version`, `estimated` (bool), `recorded_at`. One row per attempt and model so escalation/failover across models attributes correctly. `input_tokens` excludes cached tokens; cached tokens priced separately using the versioned price table in effect at run time. The caller supplies the price table and effective timestamp matching the run (including on a reconnect after a price change); the first real report for a `(run_id, attempt, model)` row pins that table version and rates for that row, and retries/later cumulative reports for the same key keep that pinned price and never reprice history. Usage reports carry cumulative totals and `report_seq` per `(run_id, attempt, model)`: a later report with a higher sequence replaces that row using the pinned price (adjusting charged spend by the delta, never adding on top); an older/lower sequence, a conflicting reuse of the same sequence, or an estimated report trying to replace a real row is ignored as stale; an exact retry with the same totals is a no-op, while a newer sequence with unchanged totals advances `report_seq` and keeps the pinned price/cost. Only a real report (`estimated=false`) replaces a reservation-estimate placeholder (seq 0), clearing `estimated` and pinning the price table of that first real report; an estimated report (including a zero-token provider omission) leaves the placeholder and reservation amount intact. Replacement always preserves the row's original workspace/project/repo/stage attribution.
- Every OpenCode session reports model and tokens; local Codex adapter reports same fields. Control plane aggregates into spend/reports. Usage writes are idempotent by `(run, attempt, model)`. Workers report cumulative totals periodically and when run ends, fails or times out. If provider omits usage, mark `estimated`.
- **Lost usage on crash:** worker persists unreported usage locally and sends on reconnect. Unreconciled attempts count as estimated at the reservation amount and appear as `estimated` in reports. A later real report for the same model replaces that estimated row (never added on top); a report for another model gets its own row and the unreported model estimate remains until that model reports. An estimated report carrying zero tokens is treated as unreported and ignored: it neither creates a row nor marks the attempt attributed, so closing the attempt still records the reservation estimate. The dispatcher should pass the leased model to `close_attempt`, and reconnect reconciliation should retire placeholder estimates that will never receive a report; until then a placeholder for a model that never ran remains alongside a reported row for another model.
- **Late and duplicate usage after close:** usage that arrives after a reservation is closed (for example a reconnecting worker reporting a lost attempt after `settle_estimated`) is not counted yet; the core budget ledger rejects writes to closed reservations. The usage ledger accepts late rows: the persistent store and reconnect reconciliation must attribute and deduplicate them by `(run, attempt, model)` with the same sequence-ordering, pinned-price and replacement rules and charge them to the project without bypassing its caps. Charge/cost overflow fails closed (`Rejected`) and leaves the attempt unattributed for reconciliation. Because the key is `(run_id, attempt, model)`, the persistent store must guarantee `run_id` is globally unique across workspaces (for example a UUID). The Postgres schema prototype still needs `report_seq` (and storage/derivation of the pinned price version/rates) when the live store layer lands.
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
