---
id: ADR-0043
status: Accepted
date: 2027-01-02
requirements: [PRD-4, PRD-9, PRD-26, PRD-35]
invariants: [INV-META-1, INV-SEC-8]
depends_on: [ADR-0001, ADR-0002, ADR-0013, TRD-03, TRD-04, TRD-08, TRD-13]
---

# ADR-0043: Host-side outbound Slack notifier on pinned `opencode-slack-notify`

## Context

`ADR-0013` and `R-15` require outbound Slack session notifications to reuse pinned MIT
`Weftsh/opencode-slack-notify` v0.1.0 (commit `cf178e14a61a62fe3f9bbee6f8e8be7498df5612`) and
forbid rebuilding its Slack formatting, escaping, queue, spacing, retry, timeout or URL
redaction. The plugin is an OpenCode 2.7 V2 plugin: its `setup(ctx)` expects an OpenCode server
context and must not run inside a per-job sandbox (its webhook URL is a host secret, `ADR-0002`)
or on the unrelated control-plane server (that server does not see per-job sessions). Its package
entry exports only the plugin default and `shouldNotify`; the reusable pieces live in internal
TypeScript modules `src/config.ts` (`normalizeConfig`), `src/notify.ts` (`createNotifier`,
`shouldNotify`), `src/sender.ts` (`SlackSender`), `src/render.ts` and `src/log.ts`.

The worker-side OpenCode adapter already creates factory sessions with metadata-only tag
`{ source: "opencode-github-triggers", repo, kind, number, sha }`, which is what the plugin's
`projectID` and `sources` filters inspect. Outbound events must stay metadata-only (`ADR-0001`),
and failed-run error text is sensitive until classified/scrubbed.

## Decision

**Host-side boundary.** The notifier is a host-side component outside every job sandbox and
outside the control-plane server. Its incoming webhook URL exists only in that host component's
environment variable named by the plugin (`SLACK_WEBHOOK_URL`, default `webhookEnv`). It is
never written to git, config, docs, fixtures, Postgres, outbox/job payloads, logs, prompts,
sandbox environment or argv. Job sandboxes never load the plugin and never receive the URL.
Workers continue to tag factory sessions with the metadata-only source/repo/kind/number/sha
fields; the plugin source filter is fixed to `opencode-github-triggers`.

**Pinned plugin and thin host wrapper (no reimplementation).** This slice reuses the pinned
plugin's own delivery stack and does not add a second queue/retry/HTTP stack. Because upstream
does not yet export a host/library API, `scripts/slack_notifier/host_notifier.mjs` (Bun,
stateless tooling under `scripts/`, no domain logic; `R-04`, `TRD-13`) verifies a clean checkout
of the exact pinned commit (git HEAD, clean tracked tree, version `0.1.0`, required files),
imports the pinned internal `src/config.ts`, `src/notify.ts` and `src/sender.ts`, and calls
`normalizeConfig`, `createNotifier` and `SlackSender`. It maps one prevalidated metadata-only
`HostEnvelope` JSON line from stdin to the plugin's session/event DTOs, sends the event without
any raw `error`/message/prompt/body field, awaits the pinned sender, stops it at EOF and prints
one fixed-field metadata log line. The plugin's rendering, Slack escaping/truncation, per-webhook
queue and spacing, 429/5xx bounded retry, timeout and URL redaction are used unmodified. No
upstream source is vendored in this slice; the pinned checkout, commit and license notice are
recorded in `THIRD-PARTY-NOTICES.md`. Pending upstream improvement: an exported host/library API
or explicit internal-module compatibility guarantee; until then the pin verification and
contract tests guard against drift. The plugin's `setup(ctx)` is never run in a sandbox or
control plane.

**Metadata-only event contract (Blood).** `src/slack_notify.blood` owns all policy with no I/O:
strict `NotifyEvent` fields `event_id`, `outbox_id` (>0), `event_type` (`job.<state>`),
`session_id`, `job_id`, `workspace_id`, `project_id`, `repo_owner`, `repo_name`, `kind`
(`issue` or `pull_request`), `number`, `sha` (empty for issues, 40-hex lowercase for pull
requests), `stage`, `agent`, `source` (exactly `opencode-github-triggers`) and optional `title`
(empty unless an explicit `allow_title` policy; then bounded 200 bytes, single-line, no secret
shapes). Validation rejects controls, oversize, malformed values and secret-like shapes using
the existing `github_app_manifest.secret_like`/`repo_ok` and `opencode_adapter.session_id_ok`
helpers. The DTO has no error, message, prompt, body, transcript, diff or log field.

**State mapping and allowlist.** `mill.slack_notify` maps job states to plugin event types:
`job.queued`/`job.skipped` -> skip; `job.leased` -> `session.created`; `job.running` ->
`session.execution.started`; `job.succeeded` -> `session.execution.succeeded`;
`job.failed`/`job.timed_out`/`job.environment_failed` -> `session.execution.failed`;
`job.cancelled` -> `session.execution.interrupted`. The allowlist is configurable; the default
excludes `session.execution.failed`. Even when an operator explicitly enables failed events,
the metadata-only contract has no error text, so the pinned renderer emits only its fixed
`Error: unknown: unknown error` line. Raw error text is never included, and no raw error path
exists in this slice.

**Source filter and logs.** `source_filter_ok` requires an exact `opencode-github-triggers`
match against a bounded non-empty source list (empty fails closed); the host configures the
plugin's `sources` option to that same singleton list. The Blood `log_line` and the host stdout
line use fixed fields only: `outbox`, `event`, `job`, `project`, `event_type`, `outcome`
(`sent|skipped|failed|disabled`). They never contain the webhook URL, body, title, prompt or
error text. The wrapper passes a safe logger to the pinned plugin that records only whether an
error occurred and never forwards plugin log messages or webhook response snippets.

**Retry, queue and no duplicate stack.** Delivery is one-way, best-effort, in-memory and
one-way only: the pinned `SlackSender` serializes per webhook URL with at least 1 s spacing,
retries 429/5xx up to two times (Retry-After capped at 30 s, else 1 s), never follows redirects,
applies a bounded timeout and redacts the webhook URL from errors. Pending notifications are
lost on process restart; no durable queue, outbox dispatcher, multi-instance dedupe or second
retry stack is built. The host is one long-lived process per configured webhook so the plugin's
in-memory queue is shared; restarts are best effort.

**Explicitly excluded from this slice.** No interactive Slack features (Slack app/bot token,
Events API/Socket Mode, signing secret, slash commands, buttons, answer delivery), no
control-plane Scoreboard/digest delivery (the plugin cannot send digests; that needs a separate
Slack path/design), no Block Kit, no multi-channel/per-project routing, no durable notification
store, no failed-error classification/redaction, and no outbox-to-host envelope dispatcher or
production deployment/supervisor wiring yet. The worker session metadata tag exists in the
adapter; emitting envelopes from job/outbox rows and running the host component in deployment
remain pending.

## Consequences

- Slack delivery reuses the pinned plugin's tested sender/retry/redaction; Weft Factory owns
  only metadata validation/mapping (Blood) and a stateless host bridge.
- `scripts/slack_notifier/contract_test.py` exercises the pinned checkout through a loopback
  stub Slack webhook receiver with a runtime placeholder URL in child env only (no real
  credentials): 60 checks cover rendering/escaping, source filter skip, failed-event fixed
  metadata with injected raw-error/prompt/body sentinels rejected, 429 retry with the same
  payload, two-event queue order, missing-env failure, invalid-envelope non-echo, pin mismatch /
  missing dir / dirty checkout refusal, and URL/title/prompt absence from host logs.
- Blood policy has contract tests plus a seeded property over all job states and 32 allowlist
  masks (`src/slack_notify_verify.blood`), and `src/main.blood` smoke links the module. No
  `.Proved` finite-state model is claimed for this policy; it is a pure validation/mapping
  contract, not a state machine. Pinned plugin scheduling and Slack HTTP behavior are external
  assumptions covered by the stub contract tests, not vendor proofs.
- Pending decisions: upstream exported host API vs pinned internal module import; enabling
  failed events only after bounded error classification/scrubbing; outbox dispatcher vs worker
  lifecycle as envelope producer; deployment topology/supervision and per-project/channel opt-in;
  rate limiting and metrics. Interactive Slack and digest delivery require separate designs and
  credentials.
