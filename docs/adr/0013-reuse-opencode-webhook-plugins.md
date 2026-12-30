---
id: ADR-0013
status: Accepted
date: 2026-12-30
requirements: [PRD-4, PRD-9, PRD-26]
invariants: [INV-JOB-1, INV-META-1]
---

# ADR-0013: Reuse existing OpenCode plugins for GitHub triggers and outbound webhooks

## Context

`Weftsh/opencode-github-triggers` and `zenibako/opencode-webhooks` already implement GitHub label triggering and outbound webhook delivery for OpenCode. Rebuilding a GitHub label poller, signed webhook listener, stop-label handling, run dedupe, Slack workflow formatting, retry/backoff and rate-limit queuing is duplicate work and adds new security surface. Glue-first (`TRD-01`) says to import and compose proven components instead.

## Decision

Use the existing MIT plugins; do not rebuild their capabilities.

- **Inbound GitHub label/webhook triggers:** use `Weftsh/opencode-github-triggers`, pinned by commit. It polls issues and pull requests and applies label rules, `without` veto labels, `stop-all`/stopLabel handling, draft/fork filters, canonical-checkout ownership, per-rule run dedupe and worktree concurrency. Its optional webhook listener only wakes the poller: verify `X-Hub-Signature-256` over the raw body (HMAC-SHA256), reject missing/wrong signatures (401), require POST JSON, cap bodies at 5 MB (413), answer `ping` with 200 and `issues`/`pull_request` for the configured repo with 202, and ignore other events/repositories (202). Never trust webhook content beyond signature and repository; polling remains the recovery path so missed deliveries or restarts cannot lose work. Weft Factory must not build a second GitHub label poller or webhook wake path.
- **Outbound Slack and webhook notifications:** use `zenibako/opencode-webhooks`, pinned by exact version/commit. It provides Slack Workflow Builder integration, custom payload transforms, filters, exponential-backoff retries and rate-limit queuing. Payloads must be metadata-only: no transcripts, diffs, log tails, session content or secrets (`ADR-0001`). Slack/webhook URLs are secrets referenced by name and never logged.
- **Thin glue only:** map matched trigger metadata into the control-plane job queue/leases/budgets and apply metadata-only filters to outbound notifications. Any custom replacement or wrapper that adds state or policy needs a written reason why the existing plugin does not fit, plus a verification model and tests like any first-party logic.

## Consequences

- Less custom code and fewer webhook security paths to audit.
- Pin both plugins by exact commit/version and record their MIT license in `THIRD-PARTY-NOTICES.md` and the release SBOM.
- Plugin behavior (poll fallback, label re-arming, webhook wake semantics, retry queue) is the default contract; vendor exceptions are external assumptions and need contract tests.
- Webhook listeners bind localhost by default; TLS terminates at Caddy/nginx/Cloudflare (`R-13`).
