# ADR-0001: Console stores metadata only

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-7, PRD-29
- **Invariants:** INV-META-1, INV-META-2

## Context

The PRD says the control plane holds no customer source code, while earlier TRD drafts had the console showing persisted transcripts, diffs and logs, which contain customer code and data.

## Decision

The control plane stores metadata only. Transcripts, diffs, logs and session content are fetched live from the owning worker through an authenticated proxy request. They are never persisted, cached beyond the request, logged, sent to analytics or error reporting, or written to browser storage; responses set `Cache-Control: no-store`. When the worker is offline the console shows metadata and “source unavailable.”

## Consequences

- Run history survives worker offline as metadata; source views do not.
- Acceptance tests scan Postgres, API schemas, logs, backups and fixtures for transcript/diff/log fields.
- PostHog raw payload retention is minimized and encrypted if transiently needed.
- The console cannot offer history of old transcripts from the control plane; replay requires the worker and its retained local files.
