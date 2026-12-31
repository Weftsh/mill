---
id: PRD-09
status: active
summary: Canonical requirement IDs PRD-1 to PRD-39.
requirements: [PRD-1, PRD-2, PRD-3, PRD-4, PRD-5, PRD-6, PRD-7, PRD-8, PRD-9, PRD-10, PRD-11, PRD-12, PRD-13, PRD-14, PRD-15, PRD-16, PRD-17, PRD-18, PRD-19, PRD-20, PRD-21, PRD-22, PRD-23, PRD-24, PRD-25, PRD-26, PRD-27, PRD-28, PRD-29, PRD-30, PRD-31, PRD-32, PRD-33, PRD-34, PRD-35, PRD-36, PRD-37, PRD-38, PRD-39]
depends_on: [TRACEABILITY]
---

# PRD: Requirements

| ID | Requirement |
|---|---|
| PRD-1 | Install the Weft Factory GitHub App roles, select repositories and seed labels automatically. |
| PRD-2 | Turn each stage on or off per repository. |
| PRD-3 | Assign a model tier and model per model-calling stage, with an escalation rule per stage. |
| PRD-4 | Start label stages from GitHub labeled webhooks and scheduled stages from control-plane cron. |
| PRD-5 | Deduplicate repeated deliveries and repeated triggers for the same item and commit. |
| PRD-6 | Enforce the plan server limit and each server's auto-sized job limit. |
| PRD-7 | Show live runs, queue, stage, model, duration and outcome in the console; source views are proxied live from the worker. |
| PRD-8 | Record token spend per stage, model, repo and project where reported, and show throughput, first-pass rate and fix loops. |
| PRD-9 | Send `needs-human` questions to Slack and carry answers back. |
| PRD-10 | Honour `stop-all`, `hold`, `urgent` and `needs-human` exactly as today. |
| PRD-11 | Keep verdicts bound to a commit; the factory check requires QA and Reviewer passes on the current head. |
| PRD-12 | Give each role its own GitHub App identity so a builder cannot approve its own work. |
| PRD-13 | Let an owner drain, pause or remove a server. |
| PRD-14 | Self-host the control plane with the same features and no plan caps. |
| PRD-15 | Pin OpenCode by image digest and deliver it only in a verified factory release on the owner's channel and delivery mode. |
| PRD-16 | Let users check off API/gateway providers and local CLI subscriptions during setup and automatically generate assignments for every model-calling stage. |
| PRD-17 | Allow overriding or resetting any individual stage's model and escalation model. |
| PRD-18 | Never offer Claude or ChatGPT consumer OAuth, and never store or proxy consumer subscription tokens in the control plane. |
| PRD-19 | Push versioned factory updates through canary and stable, with changelog preview, one-click rollback and preserved per-repo overrides. |
| PRD-20 | Allow an optional per-repository PostHog connection for US Cloud, EU Cloud or self-hosted instances. |
| PRD-21 | Turn PostHog errors into deduplicated `needs-check` issues, mark severe ones `urgent`, and use post-deploy comparisons to open revert pull requests. |
| PRD-22 | Classify PostHog feedback and Survey responses; route bugs to `needs-check` and feature requests to `needs-human` or `needs-plan`, requiring human approval before building features. |
| PRD-23 | Include PostHog errors triaged and resolved, feedback converted to pull requests and regression reverts in the Scoreboard. |
| PRD-24 | Group repositories into projects within a workspace (Workspace → Project → one or more repositories). |
| PRD-25 | Record usage for every job by workspace, project, repository, stage and model; share workspace inference credentials by default; enforce per-project soft and hard budgets; support optional dedicated project keys. |
| PRD-26 | Segment dashboards, cost per merged pull request, PostHog counts and daily/weekly Scoreboard digests by project, with optional project Slack channels and PostHog bindings. |
| PRD-27 | Generate an editable ordered fallback chain for each model-calling stage and utility from selected providers, fail over on exhaustion, and return new jobs to primary after cooldown. |
| PRD-28 | Require opt-in before cheap open-weight stages fail over to pay-as-you-go frontier keys, enforce project budgets on every failover, and report failovers in the dashboard and daily Scoreboard. |
| PRD-29 | The control plane stores metadata only. Transcripts, diffs, logs and session content are proxied live from the worker, never persisted, cached, logged or sent to analytics. |
| PRD-30 | Run the entire stage runtime — OpenCode, local CLIs and every tool call — in a per-job sandbox with no host credential files, a worker-side model credential broker, scoped per-job GitHub tokens and an egress allowlist. |
| PRD-31 | Support per-repo Environment profiles: `prepare`, `start`, `healthcheck`, env (non-secret values and secret references), services, network; auto-detect, edit, test without a model, and cache setup safely. |
| PRD-32 | Effective environment scripts and config for a PR head come from the default branch unless a human approves the change; unapproved PR-head scripts never receive repo secrets. |
| PRD-33 | Back project budgets with provider-side hard caps or per-project capped gateway keys, plus per-job token and time limits. |
| PRD-34 | Refuse to merge changes to gate files without a human approval on the current head; bot approvals never count. |
| PRD-35 | Write all first-party logic in pinned Blood; catalogue invariants, model-check critical ones to `.Proved`, mutation-test the models, and keep non-Blood SDK bridges stateless. |
| PRD-36 | Let owners optionally configure dedicated GitHub `REVIEW_TOKEN` and `QA_TOKEN` for Reviewer and QA tester identities via a worker-side comment/review broker (raw tokens never enter sandboxes or control plane); token identities are distinct from each other and the owner/merge account, never count as human gate-file approval, absent tokens use role app identities, invalid/expired tokens fail closed, and the owner/merge identity remains the only merger. |
| PRD-37 | Hosted workspaces subscribe through Stripe Hosted Checkout with owner-only authenticated Checkout Session creation and a signed Stripe billing webhook updating metadata-only workspace billing state with idempotent and out-of-order handling; no card data, email/PII, raw payload, idempotency keys or secret values are stored. |
| PRD-38 | Let hosted multi-tenant console users sign in only with a GitHub OAuth App using cookie sessions and workspace membership/roles for tenant-scoped console auth; GitHub login only (no consumer Claude/ChatGPT OAuth), metadata-only storage with no OAuth access-token/email/avatar/raw-cookie persistence, and fail-closed auth configuration. |
| PRD-39 | Let workspace members read metadata-only Stripe billing status (`plan`, `billing_plan`, `status`, `server_quantity`, `current_period_end`, `cancel_at_period_end`, `has_subscription`) and let workspace owners open a CSRF-protected Stripe Customer Portal session; tenant-scoped, no Stripe customer/subscription ids or secrets in responses/logs/storage, missing customer fails closed, and Stripe configuration/upstream failures return non-leaky errors. |

See [`docs/TRACEABILITY.md`](../TRACEABILITY.md) for design and invariant links.
