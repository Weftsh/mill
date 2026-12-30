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

The plugin normally starts an OpenCode session itself. If used unmodified in Weft Factory, GitHub-triggered runs would bypass control-plane leases, budgets, slot accounting, Postgres job dedupe and the per-job sandbox. `zenibako/opencode-webhooks` was also evaluated for outbound Slack, but it is an OpenCode V1 plugin and does not run on the target OpenCode 2.7 V2 plugin API, and it only reacts to OpenCode events rather than control-plane digests.

## Decision

- **Inbound GitHub label/webhook triggers:** use `Weftsh/opencode-github-triggers` v0.1.0, pinned commit `96ec78aa547519729383f52a5c99c7351a672f78` (MIT), as the only GitHub trigger engine. We do not build a second GitHub poller, label-rule matcher, stop-label handler, run-dedupe store or webhook-wake listener.
- **Thin job hook:** wrap the plugin at its runner/start boundary (preferably an upstream hook) so a matched rule does not call session start directly. Instead it emits a metadata-only trigger (repo, issue/PR number, kind, stage/agent, label, head SHA, rule id, trigger id) to a job hook that idempotently creates/reuses one control-plane Postgres job (`job_key`, delivery/trigger dedupe). The control plane then applies leases, budgets, slots, routing, provider credentials, audit metadata and the per-job sandbox before dispatching to a worker. The plugin's own run state remains its bookkeeping; the job hook and Postgres uniqueness are the authoritative dedupe. No session is started without a leased job.
- **Webhook wake semantics:** the plugin's optional listener only wakes the poller. Verify `X-Hub-Signature-256` (HMAC-SHA256 over the raw body) and reject missing/wrong signatures (401); require POST + JSON and cap bodies at 5 MB (413); `ping` 200; `issues` and `pull_request` for the configured repo 202; other events/repos 202 ignored. Never trust webhook content beyond signature and repository. Polling remains the recovery path so missed deliveries or restarts cannot lose work. Weft Factory does not implement a second GitHub webhook wake path.
- **Outbound Slack/webhooks:** do not build a duplicate Slack delivery/retry/rate-limit stack. Outbound Slack uses the owner-provided notifier when shared; integrate and pin that component, and keep payloads metadata-only (no transcripts, diffs, log tails, session content or secrets; `ADR-0001`). Until then, control-plane digests stay metadata aggregates and are not claimed to be delivered by an unbuilt integration.
- **Allowed imported plugin vs bridge rule:** `opencode-github-triggers` is imported runtime/plugin tooling, not a first-party Blood bridge; its internal polling/bookkeeping and HTTP listener are external behavior covered by contract tests. Weft Factory's own queue, lease, budget, slot, routing, dedupe and secret policy stays in Blood/control plane.
- **Thin glue only:** any custom wrapper beyond the job hook or metadata-only payload filter needs a written reason why the existing component does not fit, plus verification models/tests like any first-party logic.

## Consequences

- GitHub label triggers use the existing MIT plugin's poller, label rules, stop label, run bookkeeping and signed webhook wake; Weft Factory owns only the job hook and control-plane policy.
- Pin the plugin by commit (and record its license/version in `THIRD-PARTY-NOTICES.md` and release SBOM). Do not upgrade without rerunning contract tests.
- Webhook listeners bind localhost by default; TLS terminates at Caddy/nginx/Cloudflare (`R-13`).
- Gaps in the plugin's hook boundary are handled by a minimal upstream change or thin wrapper, not by reimplementing the trigger engine.
- Outbound Slack integration is blocked on the owner-provided notifier; `zenibako/opencode-webhooks` is not adopted.
