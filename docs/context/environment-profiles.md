---
id: CTX-ENVIRONMENT
status: active
summary: Task packet for Environment profiles — setup/start scripts, env injection, caching and trust.
requirements: [PRD-31, PRD-32]
depends_on: [TRD-05, ADR-0011, INV-UPDATES-ENVIRONMENTS]
---

# Context: environment profiles

## Read

1. [`AGENTS.md`](../../AGENTS.md)
2. [`docs/trd/05-environment-profiles.md`](../trd/05-environment-profiles.md)
3. [`docs/adr/0011-environment-profiles.md`](../adr/0011-environment-profiles.md)
4. [`docs/invariants/updates-environments.md`](../invariants/updates-environments.md) (INV-ENV-*)

## Non-negotiables

- Profile = `prepare`, `start`, `healthcheck`, `env` (non-secret values + secret refs), `services`, `network`, `resources`, optional stage gating.
- Detect from devcontainer/lockfiles/package scripts; confirm or edit before running.
- Secret values only in worker secret store; control plane stores names/metadata; job payload carries refs and injection plan only.
- Every job has an explicit resolved profile; missing secret fails closed.
- PR-head profile changes are untrusted: default-branch profile is effective unless a human approves the environment change on the current head; fork PRs get no repo secrets.
- `prepare` cache key includes repo, tenant, profile hash, lockfile/base hash, arch and worker image digest; never seeded by job output; never cross-tenant.
- Setup/start/healthcheck run inside the per-job sandbox. Failure → `environment_failed`, scrubbed logs, no model call, no retry loop.
- Resolver, schema parser, trust gate, cache key, redaction are Blood with `pkg/verify` and property tests.

## Surface

- Profile schema + `devcontainer` importer + detector.
- Worker runner: prepare/start/healthcheck lifecycle, service sidecars, cache/snapshot.
- Control-plane metadata: `repo_environment_meta`, `setup_run_meta`; UI Test environment button; live logs only.
- Update previews and override merge for profiles.

## Commands

```sh
./scripts/gates.sh   # runs blood check, blood lint, blood test --frozen and the rule checks
```

## Done when

- INV-ENV-1..4 models/properties pass with mutation checks.
- A repo with node + Playwright and a repo with no setup both work in the sandbox.
- Unapproved PR-head script cannot read a test secret or hit the network beyond policy; cache isolation test passes.
