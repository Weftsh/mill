---
id: ADR-0013
status: Accepted
date: 2026-12-30
requirements: [PRD-4, PRD-9, PRD-26]
invariants: [INV-JOB-1, INV-META-1]
depends_on: [TRD-01, TRD-03, TRD-13]
---

# ADR-0013: Reuse opencode-github-triggers with a job hook; do not rebuild GitHub triggers

## Context

`Weftsh/opencode-github-triggers` already implements GitHub label triggers for OpenCode 2.7: polling issues and pull requests, matching label/`without` rules, `stopLabel` handling, draft/fork filtering, canonical-checkout ownership, per-rule run dedupe, worktree concurrency, and an optional signed webhook listener that only wakes the poller. Rebuilding those rules, dedupe and webhook listener would duplicate tested code and add new security surface. Glue-first (`TRD-01`) says to import and compose existing components instead.

The plugin normally starts an OpenCode session itself. If used unmodified in Weft Factory, GitHub-triggered runs would bypass control-plane leases, budgets, slot accounting, Postgres job dedupe and the per-job sandbox. `Weftsh/opencode-slack-notify` is the owner-provided OpenCode 2.7 V2 Slack notifier for session notifications; `zenibako/opencode-webhooks` was evaluated and rejected because it is an OpenCode V1 plugin that does not run on the target 2.7 V2 plugin API.

## Decision

- **Inbound GitHub label/webhook triggers:** use `Weftsh/opencode-github-triggers` v0.1.0, pinned commit `96ec78aa547519729383f52a5c99c7351a672f78` (MIT), as the only GitHub trigger engine. We do not build a second GitHub poller, label-rule matcher, stop-label handler, run-dedupe store or webhook-wake listener.
- **Thin job hook:** wrap the plugin at its runner/start boundary (preferably an upstream hook) so a matched rule does not call session start directly. Instead it emits a metadata-only trigger (repo, issue/PR number, kind, stage/agent, label, head SHA, rule id, trigger id) to a job hook that idempotently creates/reuses one control-plane Postgres job (`job_key`, delivery/trigger dedupe). The control plane then applies leases, budgets, slots, routing, provider credentials, audit metadata and the per-job sandbox before dispatching to a worker. The plugin's own run state remains its bookkeeping; the job hook and Postgres uniqueness are the authoritative dedupe. No session is started without a leased job.
- **Webhook wake semantics:** the plugin's optional listener only wakes the poller. Verify `X-Hub-Signature-256` (HMAC-SHA256 over the raw body) and reject missing/wrong signatures (401); require POST + JSON and cap bodies at 5 MB (413); `ping` 200; `issues` and `pull_request` for the configured repo 202; other events/repos 202 ignored. Never trust webhook content beyond signature and repository. Polling remains the recovery path so missed deliveries or restarts cannot lose work. Weft Factory does not implement a second GitHub webhook wake path.
- **Outbound Slack session notifications:** use `Weftsh/opencode-slack-notify` v0.1.0, pinned commit `cf178e14a61a62fe3f9bbee6f8e8be7498df5612` (MIT), as the Slack incoming-webhook notifier. It is an OpenCode 2.7 V2 plugin that subscribes to session events (`session.created`, `session.execution.started/succeeded/failed/interrupted`; default outcomes succeeded/failed/interrupted), filters by owning project and optional `sources` (use `["opencode-github-triggers"]` for factory sessions), sends one message per event across loaded instances with a process-wide event-id claim set, serializes a queue per webhook URL with at least 1 s spacing, retries 429/5xx up to 2 times (Retry-After capped 30 s, else 1 s), and redacts the webhook URL from logs/errors. The incoming webhook URL comes only from the environment variable named by `webhookEnv` (default `SLACK_WEBHOOK_URL`), never git/config/logs/errors. Messages contain repo names, issue/PR titles, agent names, session IDs and failed-run error type/message escaped and truncated for Slack (about 200/500 chars); they do not attach transcripts, diffs or log tails. Point the webhook at a channel allowed to see that metadata. It is **one-way, best-effort, and in-memory**: pending notifications are lost on server restart, it cannot read Slack replies, send Block Kit, or deliver control-plane Scoreboard digests. Interactive questions/approvals and digest delivery need a separate Slack app/bot or control-plane path and remain pending. Do not build a duplicate session-notification retry/queue stack.
- **Allowed imported plugin vs bridge rule:** `opencode-github-triggers` is imported runtime/plugin tooling, not a first-party Blood bridge; its internal polling/bookkeeping and HTTP listener are external behavior covered by contract tests. Weft Factory's own queue, lease, budget, slot, routing, dedupe and secret policy stays in Blood/control plane.
- **Thin glue only:** any custom wrapper beyond the job hook or metadata-only payload filter needs a written reason why the existing component does not fit, plus verification models/tests like any first-party logic.

## Consequences

- GitHub label triggers use the existing MIT plugin's poller, label rules, stop label, run bookkeeping and signed webhook wake; Weft Factory owns only the job hook and control-plane policy.
- Pin the plugin by commit (and record its license/version in `THIRD-PARTY-NOTICES.md` and release SBOM). Do not upgrade without rerunning contract tests.
- Webhook listeners bind localhost by default; TLS terminates at Caddy/nginx/Cloudflare (`R-13`).
- Gaps in the plugin's hook boundary are handled by a minimal upstream change or thin wrapper, not by reimplementing the trigger engine.
- Outbound Slack session notifications reuse `opencode-slack-notify`; `zenibako/opencode-webhooks` is not adopted. Control-plane digest and interactive Slack features remain pending.
