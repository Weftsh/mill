---
id: ADR-0021
status: Accepted
date: 2026-12-31
requirements: [PRD-1, PRD-12]
invariants: [INV-SEC-3, INV-META-1]
depends_on: [ADR-0001, ADR-0002, ADR-0019, TRD-04, TRD-08]
---

# ADR-0021: Pure GitHub App credential boundary contract and signer capability

## Context

The metadata-only GitHub App onboarding registry (`ADR-0019`) stores role app metadata and
KMS/secret-store reference names, but no credential contract exists between a stored
`github_role_app` installation and a future worker-side credential broker. Pinned `crypto.awslc`
exposes no RSA/JWT signing primitive, and control-plane private-key material is forbidden
(`ADR-0001`, `ADR-0002`, `R-13`). Real signing must run in a worker-side audited KMS/HSM adapter
with a separate process boundary, which is not built yet. This slice defines and tests the pure
metadata-only boundary so later minting code has one fail-closed contract without adding key
handling, a migration or a second crypto implementation.

## Decision

- **Pure contract module (`src/github_app_credentials.blood`).** No sockets, Postgres, clock
  reads, environment reads or signing. `GithubAppGrant` carries metadata only: `job_id`,
  `lease_id`, `workspace_id`, `role` (existing five roles), `source` (`hosted`/`self_host`),
  `app_id`, `installation_id`, single `owner/name` `repo`, `signing_key_ref`, `ttl_secs` and
  `expires_at`. `LeaseBinding` carries the expected job/lease/workspace/role/repo/app/installation,
  lease expiry and revocation flag.
- **Secret-ref grammar.** Only `kms://...` or `secret-ref://...`, bounded to 256 bytes, with a
  strict `[A-Za-z0-9._/-]` body and no leading/trailing dot or slash, `//`, `..` or `/./`
  segments. PEM (`-----BEGIN`/`-----END`), JWT-shaped (`eyJ...`), GitHub token prefixes
  (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`), other live-key prefixes (`sk_live_`,
  `rk_live_`, `AKIA`, `xoxb-`, `xoxp-`), whitespace, control bytes and non-ASCII bytes are
  rejected. Refs are names only; values never enter the contract. No schema migration: the
  contract reuses `github_role_app.signing_key_ref`/`webhook_secret_ref`/`installation_id`/
  `installation_status` and `github_app_install_state` as stored metadata.
- **Repository and ID grammar.** IDs are bounded 1..128 with `[A-Za-z0-9._:-]`; repository is
  exactly one `owner/name` (owner 1..39 `[A-Za-z0-9-]` without leading/trailing `-`, name
  1..100 `[A-Za-z0-9._-]` without leading/trailing `-` or `.`/`..`, total <= 140) and rejects
  extra slashes, traversal, whitespace/control/non-ASCII and PEM markers.
- **TTL caps.** GitHub App JWT claims require positive bounded `app_id`, `iat` within ±60s of
  `now`, `exp > iat`, `exp - iat <= 600s` and `exp > now`. Installation-token TTL is 1..3600s
  (`mill.broker.MAX_TOKEN_TTL_SECS`) and `cap_installation_ttl` caps the effective TTL at the
  remaining lease lifetime; grant `expires_at` must be after `now` and no later than
  `now + ttl_secs`, and full binding requires `ttl_secs <= lease_remaining` and
  `expires_at <= lease.expires_at`. `derive_grant` derives a grant from stored role-app metadata
  only when `installation_status == "installed"`, an `installation_id` and a valid
  `signing_key_ref` are present, and caps the requested TTL at lease remaining;
  unverified `pending_verification` claims are rejected as `NotInstalled`.
- **Binding and replay validation.** `validate_grant_binding` requires an active unrevoked lease
  and exact job/lease/workspace/role/repo/app/installation matches; mismatches return the fixed
  `GrantError` variant (`JobMismatch`, `LeaseMismatch`, `WorkspaceMismatch`, `RoleMismatch`,
  `RepoMismatch`, `AppMismatch`, `InstallationMismatch`, `LeaseRevoked`, `LeaseExpired`,
  `TtlExceedsLease`, etc.). `record_replay` is a pure bounded ledger (1024 entries) keyed by a
  deterministic metadata-only `replay_key` (workspace/job/lease/role/repo/app/installation;
  excludes `expires_at` so re-deriving the same lease later still replays) rejecting duplicates
  (`ReplayDetected`) and overflow (`ReplayCapacity`).
- **Signer capability contract.** `AppSigner` is the trait a future audited KMS/HSM adapter
  implements; `SignerKind` distinguishes `KmsHsm` from `FakeTestOnly`. No hand-written crypto
  and no new dependency: `UnavailableKmsSigner` is a fail-closed production placeholder that
  reports `KmsHsm` and returns no JWT until the real adapter lands, and
  `production_signer_allowed`/`sign_app_jwt_production` reject `FakeTestOnly` before any call.
  `FakeAppSigner`/`FakeTokenMinter` are test-only deterministic sentinel fakes with
  field-private sentinel fields and constructors; tests verify determinism, binding validation
  and that the fake cannot be selected by the production path (Blood 0.0.28 package-readability
  caveat remains until the process-boundary split).
- **Metadata-only projections.** `GithubAppGrantMetadata` (DTO) drops the reference name, exposes
  only `signing_key_configured: bool` and has no token/JWT/sentinel field; `grant_log_line` is a
  fixed role/source/app/installation/ttl/expiry line; `error_label` returns fixed labels with no
  payload. Tests assert signer/minter sentinel values never appear in DTO JSON, log lines or
  error labels. `src/main.blood` includes a pure smoke self-check of derivation, binding,
  metadata/log projection, replay and the fail-closed production signer gate (no fakes).
- **Still pending.** Real audited KMS/HSM asymmetric signing adapter, real installation-token
  minting, worker credential-broker HTTP/WebSocket process boundary and secret-store loading,
  live lease-table wiring of the replay ledger, GitHub API token/permission/identity calls,
  webhook secret loading/signature verification, and rate limiting. No token is minted and no
  credential leaves a process in this slice. Follow-up `ADR-0044` implements the AWS KMS RS256
  signer boundary, GitHub installation ownership verification client and metadata-only
  pending-to-installed promotion store contract; installation-token minting, HTTP route wiring,
  live credentials and the worker credential broker remain pending.

## Verification

Offline Blood tests (`./scripts/gates.sh`, 439 tests total: 402 main-module + 27 broker + 10
console): `src/github_app_credentials_verify.blood` adds 14 tests covering valid grant and
metadata-only DTO/log, ref grammar accept/reject (PEM/JWT/GitHub tokens/live-key prefixes/
whitespace/control/unicode/oversize/traversal), repo grammar bounds and hostile shapes, grant
shape/TTL/expiry boundaries, installation TTL cap and lease cap, app JWT `iat`/`exp` caps,
lease active and job/lease/workspace/role/repo/app/installation mismatches, expiry/TTL vs lease
remaining, stored-metadata derivation requirements and TTL capping, replay key/duplicate/capacity/expiry-change replay,
fake signer determinism + production rejection, fake minter binding + sentinel, sentinel
non-exposure in DTO/errors/logs, and a hostile-input sweep. No `.Proved` model is claimed; this
is contract/unit evidence for `INV-SEC-3`/`INV-META-1`. No migration, no new dependency and no
protected gate/workflow/checker changes were required; the existing local Postgres suites are
unaffected.
