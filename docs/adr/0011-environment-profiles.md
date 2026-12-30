# ADR-0011: Environment profiles for setup scripts and env injection

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-31, PRD-32
- **Invariants:** INV-ENV-1, INV-ENV-2, INV-ENV-3, INV-ENV-4

## Context

Like cloud coding agents, every repo needs a documented way to install dependencies, start services and receive environment variables and secrets before an agent runs. Without it, setup stays manual, fails nondeterministically and leaks credentials into scripts or prompts. Setup scripts are untrusted repo code; running PR-head versions with repo secrets would let a contributor exfiltrate them (the pull_request vs pull_request_target problem).

## Decision

Add per-repo (optionally per-project) Environment profiles with `prepare`, `start`, `healthcheck`, `env` (non-secret values plus secret references), `services`, `network`, `resources` and optional stage gating. Detect from devcontainer/lockfiles/scripts and let the owner confirm or edit. “Test environment” runs setup and healthcheck in a sandbox with no model.

- Secret values live only in the worker secret store; control plane stores names/metadata; job payload carries refs and an injection plan.
- Every job has an explicit resolved profile; missing secret fails closed.
- `prepare` output may be cached by repo/tenant/profile hash/lockfile/base/arch/image; never seeded by job output; never cross-tenant.
- Setup, start and healthcheck run inside the per-job sandbox. Failure is `environment_failed` with scrubbed logs, no model call and no retry loop.
- Effective profile for a PR head comes from the trusted default branch unless a human approves the environment change; fork PRs never receive repo secrets.

## Consequences

- Onboarding gets a concrete environment step and test button; M1 ships one working profile.
- Profile metadata/schema become part of releases and override previews.
- Resolver, trust gate, cache key and redaction are Blood with models/property tests.
