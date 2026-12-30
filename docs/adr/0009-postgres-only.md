# ADR-0009: Postgres is the only datastore and queue backend

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-14
- **Invariants:** —

## Context

The draft listed pg-boss on Postgres and separately said SQLite was acceptable for single-tenant self-host. pg-boss is Postgres-only; supporting two backends doubles code, tests, migrations and failure modes and contradicts glue-first.

## Decision

Use Postgres everywhere for the control plane: hosted and self-hosted, queue (pg-boss or `SELECT … FOR UPDATE SKIP LOCKED`), outbox, usage ledger, mappings, releases. Self-host ships Postgres in Docker Compose. No SQLite control-plane path. Worker-local state may be files or SQLite only as a private local cache/checkpoint store, not as a shared datastore.

## Consequences

- One schema, one migration path, one set of transactional guarantees.
- Self-host requires Postgres (container included in install), slightly heavier than a single-file SQLite install.
- Migrations use expand/contract so rollback is code-only (`trd/09-updates.md`).
