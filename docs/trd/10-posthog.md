---
id: TRD-10
status: active
summary: PostHog webhook signing, fallback polling, dedupe/state mapping, deploy comparison, worker access and config.
requirements: [PRD-20, PRD-21, PRD-22, PRD-23]
depends_on: [ADR-0007, TRD-11]
---

# TRD: PostHog integration

## Webhook intake and signing

- Control plane exposes `POST /webhooks/posthog/:repo_id` for real-time error alerts, in-app feedback and Survey responses. Setup creates customized PostHog webhook destinations filtered to `$exception`, configured feedback events and `survey sent`, plus an error-tracking alert destination where the PostHog instance supports it.
- Each repository gets its own rotatable signing secret. The receiver verifies `X-Weft-Timestamp` and `X-Weft-Signature` — HMAC-SHA256 over timestamp and exact body bytes — in constant time (AWS-LC), rejects timestamps older than 5 minutes, checks project matches repository, and limits payload size and request rate.
- **Verify first:** confirm the target PostHog version/plan can set custom destination headers and send the HMAC. If not, fallback is a long random per-repo secret in a header (or URL) delivered over HTTPS, with the event details fetched from PostHog by ID using the worker's API key instead of trusting the payload. Record which mode is active per repo.
- The signing secret is stored encrypted in the control plane because the receiver must verify deliveries; rotate with overlap. No other PostHog secret is stored there in worker mode.
- Receiver stores accepted delivery metadata/event IDs durably and returns `202 Accepted` without calling a model. Invalid/unauthenticated requests rejected. Raw payloads are not persisted beyond request processing; if transient retention is ever needed it is encrypted, ≤24h and purged after processing.
- Optional fallback polling is off by default. If enabled, worker runs an incremental API query from last stored cursor; if nothing new it exits without starting an agent or using tokens. Webhooks and polling share dedupe keys.

## Deduplication and state mapping

| Mapping | Unique key | Stored fields |
|---|---|---|
| `posthog_error` | `(repo_id, posthog_issue_id)`, else `(repo_id, fingerprint)` | fingerprint, GitHub issue number, occurrence count, first/last seen, latest release SHA, PR number, state |
| `posthog_feedback` | `(repo_id, feedback_event_id)` | classification, GitHub issue number, PR number, state, redacted context |
| `posthog_deploy` | `(repo_id, deploy_sha)` | merge PR, baseline and post-deploy rates, revert PR, state |

- Reserve mapping row in a DB transaction before creating a GitHub issue; store same mapping key in a hidden marker in the issue so a crash retry finds an existing issue. Webhooks, fallback polling and Error fixer use one mapping.
- Repeated occurrences increment count and edit one occurrence-count block on the existing open issue, batched at most one GitHub update every 5 minutes per issue; no new issue or agent run.
- Normal error starts `needs-check`; gains `urgent` at threshold (proposed default 50 occurrences in 10 minutes) or returns after fix was deployed. Existing open issue is upgraded once.
- Error states: `open → fixing → deployed → resolved`. Return after fix live: reopen existing issue `urgent`, record recurrence, set `needs-check`. Closed as not planned: keep suppressed, update counts only.
- Duplicate feedback ignored. Feedback states: `received → classified → needs-check (bug) / needs-human or needs-plan (feature) → pr_opened → merged or declined`. Feature in `needs-plan` is planning only; building needs human approval.
- `stop-all`, `hold` and existing open error-fix PR limit still apply. While intake stopped, accepted events retained/deduplicated; Deploy watcher continues.

## Deployment comparison

- After each merge, Deploy watcher waits for successful deployment. Deterministic worker query compares exceptions/min in the hour before deployment with the following 35 minutes, preferring scheduled short checks over holding an agent session open. Incoming error webhook during window requests immediate recheck.
- Rule: errors above 5 per minute and above 3 times pre-deploy average for 3 consecutive minutes; thresholds configurable per repo and should require a minimum absolute increase. Low-traffic repos use their configured thresholds.
- Confirmed spike: Deploy watcher opens one revert PR with both rates. If several merges deployed together, newest watcher covers them. Never a second revert for same deployment. Missing PostHog data produces an alert, not a revert.
- **Revert PRs require human approval to merge in v1** (normal checks still apply). The PR records the deploy SHA, merge PR and baseline/post rates.
- Fix deployed and error quiet for existing 10-minute observation: mark mapping resolved. With optional write permission, add note or mark PostHog error resolved.
- Scoreboard reads daily aggregates from mapping tables.

## Worker access and security

- Default `credentials.mode: worker`: PostHog personal API key stored on customer's BYO worker. Jobs leased only to a worker holding key. Supports private-network self-hosted PostHog.
- Optional `credentials.mode: control_encrypted`: if owner enables webhook-only enrichment on control plane, store key as envelope-encrypted tenant-specific secret; use only that tenant's key; require HTTPS and block private/loopback/link-local addresses.
- Separate webhook signing secret stored encrypted by control plane; rotate with short overlap. `factory.json` contains only secret references.
- Required key scopes: `error_tracking:read`, `query:read`, `survey:read`, restricted to selected project. Optional `error_tracking:write` lets Error fixer resolve/annotate; keep write key separate, give only to Error fixer.
- Deploy watcher, Feedback intake and Scoreboard get read-only access. Feedback intake does not need session replay content; session links included only when enabled and subject to PostHog permissions.
- Redact secrets and personal data before persisting context, sending to a model or writing GitHub issues. Error text and feedback are untrusted data.

## factory.json configuration

```json
{
  "workspace_id": "internal",
  "project_id": "assetremix",
  "ERRORS": "PostHog project 12345; query through the worker's PostHog connection",
  "integrations": {
    "posthog": {
      "enabled": false,
      "host": "https://us.posthog.com",
      "project_id": "12345",
      "credentials": {
        "mode": "worker",
        "api_key_ref": "worker:posthog/12345",
        "webhook_secret_ref": "control:posthog-webhook/repo-123",
        "webhook_signing": "hmac-sha256"
      },
      "filters": { "environment": "production", "service": "acme-web" },
      "fallback_poll": { "enabled": false, "interval_min": 60 },
      "error_fixer": { "enabled": true, "urgent_occurrences": 50, "urgent_window_min": 10, "resolve_in_posthog": false },
      "deploy_watcher": {
        "enabled": true, "baseline_min": 60, "watch_min": 35,
        "min_errors_per_min": 5, "spike_multiplier": 3, "sustained_min": 3,
        "open_revert_pr": true, "human_merge_revert": true
      },
      "feedback_intake": {
        "enabled": true, "events": ["feedback_submitted"], "survey_ids": [],
        "feature_route": "needs-human", "include_session_links": false
      },
      "scoreboard": { "enabled": true }
    }
  }
}
```
