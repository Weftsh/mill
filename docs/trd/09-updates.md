---
id: TRD-09
status: active
summary: Signed release manifests, key custody, canary/stable delivery, override merge, rollback and migrations.
requirements: [PRD-15, PRD-19]
depends_on: [ADR-0009, TRD-03, TRD-04]
---

# TRD: Factory update delivery

Managed, pushed updates are the core of the $5/month Hosted plan. Each release is an immutable, signed manifest.

## Manifest

```json
{
  "version": "2027.1.0",
  "channel": "canary",
  "files": {
    "agents/": "checksum of each of the 16 prompts",
    "render.py": "sha256",
    "scripts/coordinator.py": "sha256",
    "scripts/merge.py": "sha256",
    "gates/": "security and quality gate checksums",
    "routing-presets.json": "sha256",
    "environment-profile.schema.json": "sha256"
  },
  "opencode_image": "ghcr.io/anomalyco/opencode@sha256:...",
  "worker_version": "2027.1.0",
  "min_compatible_version": "2026.12.0",
  "changelog": "summary of changes",
  "signature": "release signature"
}
```

## Signing and promotion governance

- Release signing key lives in KMS/HSM or an offline signer, never on a worker or general CI host. Documented rotation and revocation; workers pin trusted public keys at install and accept rotation signed by a previous trusted key.
- Build from pinned inputs with reproducible/provenance attestation and SBOM; publish exact artifacts once, promote the **same** artifacts from canary to stable.
- Define canary promotion criteria before launch: minimum canary duration, update success rate, worker health, job failure rate, rollback-free window. Automatic promotion requires documented thresholds; otherwise a named human approves. Either way, automatic halt on regression.
- A compromised control plane must not be able to silently ship unsigned code; workers verify signature and every checksum before staging.

## Delivery steps

| Step | Behavior |
|---|---|
| Publish | Build and test whole bundle against pinned OpenCode. Publish to canary; promote same artifacts to stable after canary checks pass |
| Preview | Show changelog, changed files, OpenCode version and conflicts between the new release and each repo's overrides |
| Push | Send release notice over worker's outbound connection. Offline servers receive current channel release on reconnect |
| Verify and stage | Worker verifies signature/checksums, pulls image by digest, stages release beside current one, renders every repo's prompts into a temp directory as dry run |
| Drain and switch | Stop leasing new jobs, let running jobs finish on the version they started with, then atomically switch. Canary servers first; stable in batches |
| Health check | Check `GET /api/info`, prompt rendering, provider discovery and an environment test. Failure restores previous release automatically and stops rollout |
| Rollback | One click drains server and restores previous worker, OpenCode image, prompts, scripts and gates, then holds server on restored version until owner resumes |
| Repository files | Never push directly to customer `main`. Changes to committed files (`tools/factory/merge.py`, factory check workflow) open a PR. Worker and repo must run compatible versions; until PR merges, release marks repo pending |

## Offline and skip-level upgrades

If an offline server missed releases and `min_compatible_version` is newer than its current version, the worker installs intermediate releases in order or holds and alerts; it never jumps directly across an incompatible boundary. Pending repo PRs are shown in console before switch.

## Migrations

Releases must use backward-compatible expand/contract migrations. A release never runs a destructive migration in the same version that depends on it; rollback is code-only and must work with data written by the new release. Backups protect against disasters, not as the rollback mechanism (restoring a backup would lose post-upgrade data).

## Per-repo overrides

- Effective config = release defaults + repo overrides + per-stage overrides. Store only differences; unedited settings receive new defaults.
- `factory.json` keeps repo values (`GATES`, `STACK_UP`, `WALK`, `FOLDERS`, repo-specific settings) as configuration passed to `render.py`, not edits to shipped scripts.
- Repo-specific prompt additions append as a separate managed layer. Removed settings or conflicts are flagged in preview and kept until owner resolves.
- Custom override cannot remove required security gates. Local API keys and user `claude`/`codex` installs and credentials are never included in or changed by a release.
- Gate-file changes in a release-generated repo PR still require human approval to merge (`ADR-0008`).

## Release records and controls

- Control plane stores release metadata, each server's channel, delivery mode (`automatic` or `approve`), current version, previous version, update status and every job's release version.
- Default: stable with automatic delivery for dedicated workers in a maintenance window; owner can switch to approval. Shared Marketplace OpenCode servers keep manual update rule.
- Worker retains current and previous release on disk for rollback.
- Invariants: `INV-UPD-1` no job starts on a release failing verification; `INV-UPD-2` rollback restores previous version and holds server until resumed.
