---
id: ADR-0044
status: Accepted
date: 2027-01-02
requirements: [PRD-1, PRD-12]
invariants: [INV-SEC-3, INV-META-1]
depends_on: [ADR-0001, ADR-0002, ADR-0019, ADR-0021, ADR-0027, TRD-08, TRD-13]
---

# ADR-0044: AWS KMS GitHub App signing and installation ownership verification

## Context

`ADR-0021` defines the metadata-only GitHub App credential boundary and a fail-closed
`AppSigner` placeholder, and `ADR-0019`/`ADR-0027` keep callback installations unverified
(`pending_verification`) and non-grant-eligible until GitHub ownership verification. The
production-hardening decision is that GitHub App signing uses an external cloud KMS asymmetric
`Sign` API so the private key never exists in the worker or control plane. This slice chooses
AWS KMS and implements the bounded RS256 App JWT signer boundary, GitHub installation ownership
verification policy/client, and metadata-only pending-to-installed promotion store contract
without real credentials, a migration, new dependencies or protected gate changes.

## Decision

- **AWS KMS signer boundary (`src/kms_signer.blood`, 6 offline tests).** GitHub App JWTs use the
  bounded header `{"alg":"RS256","typ":"JWT"}` and claims `iss` (app id), `iat`, `exp`;
  `new_app_jwt_claims` + `app_jwt_signing_input` reuse
  `mill.github_app_credentials.validate_app_jwt_claims` (±60s `iat` window, `exp > iat`,
  lifetime <=600s, not expired). The signing input is `base64url(header).base64url(payload)`;
  its SHA-256 digest is sent to AWS KMS `Sign` (`X-Amz-Target: TrentService.Sign`) as
  `{KeyId, Message(base64 digest), MessageType:"DIGEST",
  SigningAlgorithm:"RSASSA_PKCS1_V1_5_SHA_256"}` with a configured `RSA_2048`/`RSA_4096` key
  spec (`RSA_2048`/`RSA_4096` selects a fixed 256/512-byte signature length check). KMS
  performs PKCS#1 v1.5 SHA-256 RSA signing; no private key, PEM, client secret or token mint
  exists in first-party code. Response parsing requires the exact algorithm, matching `KeyId`
  (configured UUID or exact ARN, or same-region KMS ARN ending `/key/<uuid>`) and strict
  standard-base64 signature decoding, with bounded 4 KiB request / 16 KiB response caps.
- **Grant-scoped signing.** `grant_app_jwt_claims` validates the stored grant against its active
  lease through `mill.github_app_credentials.validate_grant_binding` (job/lease/workspace/role/
  repo/app/installation, revocation, TTL and expiry) and caps the App JWT lifetime at
  `min(grant remaining, 600s)`. `sign_grant_app_jwt` is the grant-scoped entry point;
  `grant_sign_log_line` emits only role/source/app id/installation id/ttl/outcome (never the
  signing reference, repo, token or credentials). Any binding failure returns the fixed
  `invalid_grant` label before a request is built.
- **Strict config, credentials and transport.** `KmsConfig` contains metadata only (`region`,
  `key_id`, `key_spec`, derived `endpoint`/`host`, `dev_local`); strict grammar accepts
  lowercase AWS regions, UUID/ARN keys scoped to the region, and only RSA key specs.
  `AwsRawCredentials`/`AwsCredentials` carry host-side access key id/secret/optional session
  token from env or a secret store in a non-`Show`, non-serializable type; errors are fixed
  labels and credentials never appear in logs, argv, errors or request bodies. SigV4
  (`AWS4-HMAC-SHA256`, service `kms`, fixed `POST /` and `TrentService.Sign` headers) derives
  the signature with `crypto.hmac.sha256` over the injected `crypto.Crypto` service (root-wired
  to audited `crypto.awslc`). Pinned `crypto.awslc` 0.0.28 exposes HMAC-SHA256/384/512 but not
  a bare SHA-256 function, so the non-secret canonical-request/payload SHA-256 hash uses the
  pinned standard library `std.crypto.sha256` (FIPS 180-4); no hand-written crypto, RSA or
  ASN.1 is used. Replacing that non-secret hash call with an audited bare SHA-256 API is a
  follow-up when the crypto package exposes one. Production target is always
  `https://kms.<region>.amazonaws.com`; `http://127.0.0.1:<port>` is accepted only with
  explicit `WEFT_DEV_LOCAL=1`. The injected `http.Client` (audited `tls.awslc` at the root)
  performs one single-hop request with 5s/10s/15s/5s timeouts, no redirects, status 200 only
  and a 16 KiB response bound. The SigV4 implementation matches the published AWS
  `get-vanilla` test vector.
- **Installation ownership verification (`src/github_app_install.blood`, 4 offline tests).**
  `parse_api_config` fixes production to `https://api.github.com`; dev loopback
  `http://127.0.0.1:<port>` requires `dev_local`. `verify_installation` signs a short-lived App
  JWT through KMS and calls `GET /app` then `GET /app/installations/{id}` with the JWT only in
  the Authorization header, bounded 64 KiB response, timeouts, no redirects, 200 only and no
  token/body logging. Strict parsers accept only metadata (`id`, `slug`, `permissions` on
  `/app`; installation `id`, `app_id`, `app_slug`, `target_id`, `target_type`,
  `account{id,login,type}`, `repository_selection`, `permissions`, `suspended_at`) and reject
  missing/duplicate/malformed/oversized fields and non-null `suspended_at`. `permissions` are
  `read`/`write`/`admin` entries bounded to 64; verification requires app id, slug (when
  expected), installation id, account id/login (when expected), target type, repository
  selection (`all`/`selected`) and target/account consistency to match exactly; every returned
  permission must be inside the role's least-privilege matrix from
  `mill.github_app_manifest.role_permissions` and the installation permissions must be a
  subset of the app's declared permissions. Mismatch, network/status/body errors or a
  suspended installation fail closed with fixed labels; success returns a metadata-only
  `VerifiedInstallation` (no token/JWT/credential/body field). `verified_log_line` includes
  only role/app/installation/account/selection/permission metadata.
- **Metadata-only promotion store (`src/github_apps_store.blood`).** No migration:
  `promote_verified_installation` reuses the existing `github_role_app` columns/checks.
  In one transaction it locks the workspace row (`FOR NO KEY UPDATE`), owner membership, the
  role row (`FOR UPDATE`) and the installation advisory lock, verifies the verified metadata
  role/app id/slug/installation id exactly matches a `pending_verification` row, checks global
  active installation ownership, then atomically sets `installation_id = pending_installation_id`,
  `pending_installation_id = NULL`, `installation_status = 'installed'`,
  `pending_claimed_at = NULL`, `installed_at = now()` (only when `installation_id IS NULL`).
  Outcomes are metadata-only (`Promoted`/`Invalid`/`NotFound`/`Forbidden`/`NotPending`/
  `Mismatch`/`InstallationInUse`); no token/body is stored. No HTTP route or callback calls the
  promotion in this slice, so callback pending claims remain non-grant-eligible until wiring.
- **Unchanged boundaries.** The five distinct production role app identities, hosted env
  config and broker separation remain; `WEFT_DEV_ALLOW_ENV_TOKEN`/`WEFT_DEV_CHECKOUT_TOKEN`
  remains dev-only. No new dependency, no migration, no hand-written crypto/TLS, and no real
  AWS/GitHub credentials or token minting in tests or repository.

## Verification

- `src/kms_signer_verify.blood` (6 tests): JWT header/claims/signing-input exactness and bounds;
  published AWS SigV4 `get-vanilla` vector; strict config/key-spec/key-id/region/endpoint and
  credential grammar (no credentials in errors/logs); KMS request/response shapes, signature
  length, key-id/algorithm mismatch and bounds; full HTTP sign flow through `http.Client.Stub`
  asserting fixed production URL, SigV4 headers, no Host header injection, response parsing,
  non-200/transport/mismatch failures and dev loopback endpoint; grant-scoped claims TTL/binding
  and metadata-only log.
- `src/github_app_install_verify.blood` (4 tests): fixed production/dev-loopback API base;
  strict app/installation parsing (missing/duplicate/malformed/suspended/oversized rejected);
  exact metadata and permission-policy verification (app/slug/installation/account/target/
  selection mismatches, admin/extra permission, app-subset violation, optional expected
  fields); full KMS-signed `/app` + `/app/installations/{id}` flow through `http.Client.Stub`
  with token only in Authorization, no token/log leak, dev loopback base, non-200/malformed/
  transport failures.
- `src/github_apps_store_verify.blood` (2 tests, extended): SQL contract for workspace lock and
  exact pending-to-installed promotion (workspace/role scoped, no secret/token columns,
  `installation_id IS NULL` guard, status check, outcome variants).
- `src/main.blood` smoke runs the full KMS-signed installation verification flow against the
  deterministic HTTP stub with audited `crypto.awslc` wired at the root and no network or real
  credentials; smoke output is unchanged on success.
- Verification matrix: INV-SEC-3 / INV-META-1 -> pure/client contract + stubbed HTTP flow tests
  and SQL contract -> `./scripts/gates.sh` (646 Blood tests total, Blood check/lint/test/build
  smoke, rule checker 85 self-tests, merge guard 116 tests) -> pass; no `.Proved` model is
  claimed (no new critical finite-state model in this slice; existing models unchanged).

## Consequences and pending wiring

- Real production live-credential work remains: AWS KMS key creation/IAM policy limited to
  `kms:Sign` with `RSASSA_PKCS1_V1_5_SHA_256`, host-side credential loading from the deployment
  secret store, and a live KMS/GitHub contract test outside CI (never checked-in credentials).
- HTTP/route/service wiring for App verification and promotion (e.g. post-callback verification
  or admin verification action) is deliberately left to the parallel wiring slice; it must
  authenticate, rate-limit and log only route/status, and never persist token/body. The current
  promotion function has offline SQL contract evidence only; local Postgres integration needs
  a protected `scripts/testing/**` addition or a follow-up approved change.
- Installation token minting, worker credential-broker transport, refresh/replay rules for
  long leases, installation/webhook event handling and audit persistence remain pending.
- The non-secret SHA-256 call on `std.crypto` is documented above; no `.Proved` claim is made
  for the external KMS/GitHub transport or vendor behavior.
