---
id: PRD-07
status: active
summary: Workspace → project → repos, token spend attribution, soft/hard budgets, provider hard caps and segmented reports.
requirements: [PRD-24, PRD-25, PRD-26]
depends_on: [TRD-11, ADR-0006]
---

# PRD: Projects, spend and reports

Work is organized as Workspace → Project → Repos (1..N). A workspace is one customer account and owns billing, members and server limits. A project groups repositories that belong to the same product, so spend, budgets and reports can be separated by product.

| Project | Repositories |
|---|---|
| Weft | `weft`, `weft-starter` |
| AssetRemix | `asset-getter-frontend`, `asset-getter-backend` |
| Getter Suite | The 12 add-on repositories and `getterpack-marketing-website` |

During onboarding, users assign selected repositories to a new or existing project. If they skip this, the factory creates a default project so every repository still has an owner for spend and reports. A repository belongs to one project at a time. Projects inherit workspace defaults, and repositories keep their own overrides.

## Token spend and budgets per project

- Every job run, including retries and escalations, records `workspace_id`, `project_id`, `repo_id`, `stage`, `model`, `input_tokens`, `cached_tokens`, `output_tokens`, `est_cost_usd`, `billing_kind` and timestamp.
- Projects share workspace-level inference credentials by default, such as one Vercel Token Pass / AI Gateway key or one local CLI subscription used across the workspace. Dedicated per-project API keys are optional, for teams that want separate provider invoices.
- Weft Factory separates spend and enforces budgets at the application level. Every OpenCode session reports model and token usage tagged with workspace, project, repo and stage. The control plane aggregates these records for spend and reports.
- Each project can set daily and monthly budgets with a soft cap and a hard cap. Reaching either cap pauses dispatch for that project only: at the soft cap the owner can explicitly resume; at the hard cap dispatch resumes only when the budget resets or the owner raises the cap. Other projects continue; events for the paused project are retained and deduplicated.
- **Provider-side backstop is required, not optional.** At least one of: a provider/gateway hard spend cap scoped to the project, or a dedicated per-project gateway key with its own cap. Per-job max-token and max-time caps in the runtime are also required. Application-level metering alone does not enforce a hard cap (`ADR-0006`).
- Tokens used through local Claude or Codex subscriptions are recorded separately as subscription usage. Their API cost is recorded as zero, and reports show these tokens alongside API spend.
- If a provider does not report usage, the entry is flagged `estimated`. Reports label estimated cost.

## Segmented reports and Scoreboard

- Dashboard views filter by project, with a workspace-wide view across all projects. Metrics include token spend, cost per merged pull request, merged pull requests and PostHog error/feedback counts.
- Cost per merged pull request is the project's total estimated API spend in the period, including failed runs and retries, divided by the number of pull requests merged in that period. If none merged, show no value rather than zero.
- Scoreboard sends daily and weekly digests per project. The owner can also enable a workspace-wide summary. Digests are built from stored aggregates without model calls.
- A project can optionally bind its own Slack channel and its own PostHog project. Without a project Slack channel, digests go to the workspace default. Repositories inherit the project's PostHog binding and may override it with repository-specific filters or a different connection.
