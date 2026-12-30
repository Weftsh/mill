---
id: CTX-UPDATES
status: active
summary: Task packet for signed factory releases, delivery, rollback and migrations.
requirements: [PRD-15, PRD-19]
depends_on: [TRD-09, INV-UPDATES-ENVIRONMENTS]
---

# Context: factory updates

## Read

1. [`AGENTS.md`](../../AGENTS.md)
2. [`docs/trd/09-updates.md`](../trd/09-updates.md)
3. [`docs/invariants/updates-environments.md`](../invariants/updates-environments.md) (INV-UPD-*)
4. [`docs/trd/05-environment-profiles.md`](../trd/05-environment-profiles.md) when profiles are in the bundle

## Non-negotiables

- Manifest is immutable and signed; workers verify signature + every checksum + image digest before staging.
- Same artifacts promote canary → stable; promotion criteria and halt-on-regression documented; canary/stable/rollback server states tracked.
- Signing key never on worker or general CI host; rotation/revocation documented; workers pin trusted public keys at install.
- Never push to customer `main`; committed-file changes open a PR and stay pending until merged; gate files still need human approval.
- Offline incompatible server installs intermediate releases in order or holds; never jumps.
- Migrations are expand/contract and rollback is code-only; backups are not the rollback mechanism.
- Overrides are stored as differences; conflicts flagged; security gates cannot be removed; user credentials/CLIs untouched.
- Default: stable, automatic delivery in maintenance window for dedicated workers; shared Marketplace servers manual.

## Surface

- Manifest schema, signer/publisher, verifier, staging and atomic switch, health check, rollback, server hold.
- Per-repo override merge and update preview.
- Release records, channels, delivery modes, job release version.
- Repo compatibility PR generation.

## Commands

```sh
./scripts/gates.sh   # runs blood check, blood lint, blood test --frozen and the rule checks
```

## Done when

- INV-UPD-1/2 models and signed-manifest contract tests pass with mutation checks.
- A staged bad release automatically restores and holds; an offline skip-level server follows the documented path.
- Rollback test confirms overrides, secrets and user CLI installs are unchanged.
