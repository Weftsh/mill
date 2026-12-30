# ADR-0007: PostHog webhook signing and human-approved reverts

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-20, PRD-21, PRD-22
- **Invariants:** INV-PH-1, INV-PH-2, INV-PH-3

## Context

PostHog webhooks trigger model runs and GitHub issue/PR creation, so an unauthenticated payload could inject untrusted text, open issues or trigger reverts. The integration needs a signing key and verification rules. PostHog custom-destination capabilities differ by plan and version, so HMAC header support must be confirmed, not assumed. Auto-merging a revert PR from an error spike is risky on low-traffic or mixed deployments.

## Decision

- Each repository gets its own rotatable webhook signing secret. The control plane stores it envelope-encrypted because the receiver verifies deliveries; no other PostHog secret is stored there in worker mode.
- Custom destinations send `X-Weft-Timestamp` and `X-Weft-Signature` (HMAC-SHA256 over timestamp and exact body). Receiver verifies in constant time using AWS-LC, rejects timestamps older than 5 minutes, validates project, limits payload size/rate, stores accepted event metadata and returns `202` without a model call. Raw payloads are not retained beyond request processing.
- Verify PostHog can send custom headers. Fallback: long random per-repo secret in a header over HTTPS, with event details fetched from PostHog by ID using the worker's API key rather than trusting body content. The active mode is recorded per repo.
- Revert pull requests opened by Deploy watcher require human approval to merge in v1; normal checks still apply. They are bound to the deploy SHA, require a minimum absolute error increase and honor per-repo thresholds.

## Consequences

- The control plane holds one encrypted signing secret per connected repo with rotation overlap; it still holds no PostHog API key in worker mode.
- Feature intake and error intake remain deduplicated and redacted before GitHub/model use.
- Auto-merge of revert PRs can be revisited after measured false-positive data exists.
