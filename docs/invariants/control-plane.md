---
id: INV-CONTROL-PLANE
status: active
summary: Job, dedupe, metadata-only console, PostHog and usage-attribution invariants.
requirements: [PRD-4, PRD-5, PRD-7, PRD-10, PRD-29, PRD-20, PRD-21, PRD-22, PRD-25]
depends_on: [TRD-03, TRD-10, TRD-11]
---

# Control-plane invariants

| ID | Invariant | Kind | Target | Status |
|---|---|---|---|---|
| INV-JOB-1 | A job is created only for a valid label/cron transition; a deterministic script stage creates no model-routing row and a model stage always has a chain. | M | `src/scheduler_verify.blood` (job intake model) | core model proved + implementation equivalence; queue persistence, label ingestion and dispatch pending |
| INV-JOB-2 | For a fixed `job_key`, at most one job is queued/leased/running; duplicate deliveries are idempotent and an expired lease requeues once, then is caught by the coordinator sweep. | M | `src/jobs_verify.blood` (job lifecycle + dedupe model) | core model proved + implementation transition equivalence; Postgres store and coordinator sweep pending |
| INV-JOB-3 | `stop-all` blocks new work except Deploy watcher, Questions and Scoreboard; `hold` items are skipped; `urgent` is selected before normal; `needs-human` is not auto-started. | M | `src/scheduler_verify.blood` (stop/hold scheduler model) | core model proved + implementation equivalence; queue persistence, label ingestion and dispatch pending |
| INV-JOB-4 | The job-hook receiver rejects unauthenticated and malformed metadata-only triggers before mutating state, treats delivery IDs as opaque bounded idempotency keys, preserves one active job per `job_key` (a new delivery ID may re-arm after terminal; repeating the same delivery ID returns 200 Existing and creates no job), stores metadata only by typed payload/state fields (direct tests, not model-proved), and maps responses to 201 created / 200 existing / 409 conflict / 400,401,422 rejected with plugin accepted or permanent classification. Known gap: issue label re-arm reuses the same delivery ID and currently creates no new job until an epoch/nonce or explicit re-arm signal is added. | M | `src/job_hook_verify.blood` (job-hook receiver model) | core model proved + implementation equivalence; HTTP endpoint, Postgres persistence and issue re-arm gap pending |
| INV-META-1 | No API response, Postgres row, log or analytics event contains transcript, diff, log-tail or session-content fields; source proxy responses are `no-store`, bounded to the request and never persisted. | T | DB/API/log acceptance scan | planned |
| INV-META-2 | When the owning worker is offline or removed, source-view requests return metadata plus “source unavailable” and never fall back to cached content. | T | console proxy test | planned |
| INV-PH-1 | PostHog webhook with invalid/missing signature, timestamp older than 5 minutes, wrong repo/project or oversized body is rejected before creating a job or mapping row; valid delivery returns 202 without a model call. | M + T | `src/posthog_verify.blood` (webhook receiver model + boundary tests) | core model proved + implementation transition equivalence with the signature verdict injected from the audited crypto.awslc adapter (no hand-written HMAC); accepted metadata scoped by repo+event ID; HTTP endpoint, audited crypto bridge, request rate limiting, header-secret fallback mode, Postgres persistence and downstream job/mapping creation wiring pending |
| INV-PH-2 | Duplicate PostHog occurrences for the same repo-scoped mapping key never create a second issue or start a second run; an issued GitHub update is batched at most once per 5 minutes per issue; a crash between DB reserve and GitHub create recovers via the safe exact hidden marker. | M | `src/posthog_verify.blood` (mapping dedupe/crash-recovery, 5-minute batch and two-repo scope models) | core models proved + implementation transition equivalence; safe hex marker encoding/exact lookup, occurrences while Reserved queued for count update; Postgres mapping store, GitHub hidden-marker/issue writer and downstream job wiring pending |
| INV-PH-3 | A revert PR is never opened without a confirmed spike meeting configured absolute and multiplier thresholds and a clean PostHog read; at most one revert PR per repo+deploy SHA; revert merging requires human approval bound to the revert PR current head in v1. | M + T | `src/posthog_verify.blood` (deploy-watcher model + threshold/approval tests) | core model proved + implementation transition equivalence with overflow fail-closed thresholds and head-bound human approval; normal-checks and merge-gate adapter wiring pending; Postgres/GitHub revert PR creator, PostHog query adapter and fake PostHog integration tests pending |
| INV-USAGE-1 | Each usage write is idempotent by `(run, attempt, model)`; every attempt has one attribution row (estimated if unreported); cached tokens are priced separately from input tokens. | M + P | usage ledger model; cost property test | planned |
| INV-USAGE-2 | A repository belongs to one project per workspace; moving a repo affects future attribution only; historical rows never change project. | P | attribution property test | planned |

## Notes

- Performance/liveness: a valid job eventually leaves `queued` if a capable worker exists and no budget/environment block applies, or is surfaced to the owner.
- Time is modeled abstractly for lease expiry and the 5-minute PostHog batch window.
