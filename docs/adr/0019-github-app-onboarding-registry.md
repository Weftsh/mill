---
id: ADR-0019
status: Accepted
date: 2026-12-30
requirements: [PRD-1, PRD-12]
invariants: [INV-SEC-3, INV-META-1]
depends_on: [ADR-0001, ADR-0009, ADR-0015, ADR-0018, TRD-03, TRD-08]
---

# ADR-0019: Metadata-only GitHub App onboarding registry and install state

## Context

Onboarding step 1 asks a workspace to install the five Weft Factory GitHub App roles
(`build`, `qa`, `review`, `merge`, `ops`). Hosted workspaces use the five published Weft role
apps; self-host operators create their own five apps through GitHub's App Manifest flow. Before
this slice the control plane had console GitHub OAuth login, workspace membership, billing and
metadata read APIs, but no registry for role app metadata or install state.

The control plane stores metadata only (`ADR-0001`), is Postgres-only first-party Blood
(`ADR-0009`), and uses audited `crypto.awslc` for HMAC (`ADR-0015`, `ADR-0018`). No app private
key, PEM, client secret, webhook secret value, JWT, installation token or state value may be
stored, returned or logged in the control plane.

## Decision

- **Metadata-only schema (`0007_github_apps.sql`).** Adds `github_role_app` (workspace-scoped
  role/source/app id/slug/installation id/status, optional `signing_key_ref` and
  `webhook_secret_ref` names, configured/installed/updated timestamps, PK `(workspace_id,
  role)`, role/source/status checks, slug regex, ref prefix/whitespace/control checks,
  self-host requires `signing_key_ref`) and `github_app_install_state` (64-hex keyed state
  digest PK, workspace/user FKs with cascade, role/source checks, created/expires/consumed
  timestamps with `expires_at > created_at`, workspace/user/expiry index). A partial unique
  index on `github_role_app.installation_id` makes one installation belong to exactly one
  workspace and role. Refs are names only (`kms://...` / `secret-ref://...`), never values.
- **Pure policy (`src/github_apps.blood`).** Hosted config comes only from env: five role app
  IDs (`WEFT_GITHUB_APP_{BUILD,QA,REVIEW,MERGE,OPS}_ID`), five slugs (`..._SLUG`), optional
  per-role `..._SIGNING_KEY_REF` and `..._WEBHOOK_SECRET_REF` names. The five non-zero IDs are
  validated as distinct through `mill.broker.role_apps_valid`; slugs and refs are strictly
  validated; duplicate IDs/slugs fail closed. The manifest redirect is
  `WEFT_GITHUB_MANIFEST_REDIRECT_URL` (HTTPS; loopback HTTP only with `WEFT_DEV_LOCAL=1`) and
  the GitHub web base defaults to `https://github.com` (`WEFT_GITHUB_WEB_BASE_URL` override
  only for loopback hosts with `WEFT_DEV_LOCAL=1`). No PEM/private key/client secret/webhook
  secret env variable is read or accepted. Install state is a 256-bit random hex value shown
  only in the install URL and `HttpOnly; SameSite=Lax; Path=/` cookie
  (`__Host-weft_github_app_state` Secure by default, non-prefixed `weft_github_app_state`
  only for explicit loopback dev mode, `Max-Age=600`); Postgres stores only
  `HMAC-SHA256(WEFT_SESSION_SECRET, "weft-github-app-install-state-v1:" + state)` hex.
  Callback query parsing is strict (`state` 64-hex, positive decimal `installation_id`,
  `setup_action` `install`/`update`; missing/duplicate/unknown/malformed rejected).
- **Self-host manifests.** `manifest_json` generates deterministic pure JSON per role with
  `name` (`weft-factory-<role>`), `url` (redirect origin), `redirect_url`, `public: false` and
  `default_permissions`: build `metadata:read, contents:write, pull_requests:write,
  issues:write`; qa `metadata:read, contents:read, pull_requests:read, issues:write`; review
  `metadata:read, contents:read, pull_requests:write, issues:write`; merge `metadata:read,
  contents:write, pull_requests:write, issues:write`; ops `metadata:read, contents:write,
  pull_requests:read, issues:write, deployments:write` (releases write is the Releaser path;
  stage policy restricts other ops stages). Manifests contain no webhook/secret/PEM fields.
  Registration bodies allowlist only `{app_id, app_slug, signing_key_ref,
  webhook_secret_ref?}`; unknown or secret-bearing keys and PEM/whitespace/control refs are
  rejected before any DB write. Converting a generated manifest into a real self-host app and
  storing the resulting private key/webhook secret happens outside the control plane.
- **Transactional store (`src/github_apps_store.blood`).** All SQL is compile-time constant
  positional parameters and workspace-scoped; list/get project refs only as configured
  booleans. Self-host registration upserts metadata only for self-host/enterprise workspaces,
  rejects duplicate `app_id` in a workspace (`409 app_not_distinct`) and changing `app_id`
  while installed (`409 app_installed`). Install start stores only the digest + 10-minute
  expiry bound to workspace/user/role/source. Callback verifies the live session, query/cookie
  fixed-work equality and live digest; `bind_installation` runs one transaction locking the
  state row, workspace-owner membership and role row, checks source/role/env metadata match,
  advisory-locks and checks global installation ownership, consumes the unexpired unused state
  once, then upserts hosted metadata from env or updates the existing self-host row (missing
  self-host registration -> `409 app_not_registered`; global conflict -> `409
  installation_in_use` with no partial write). Unknown/consumed/expired -> `401`; wrong state
  user/non-owner -> `403`.
- **HTTP routes (32 -> 37 after the hosted UI routes; five routes added) in `src/http_api.blood`/`src/http_service.blood`.** All workspace
  routes require a live console session and reuse `authorize` membership context (non-member or
  unknown workspace `404`), owner-only for mutating routes (`403` non-owner), same-origin
  `Origin` (`403`) and JSON `Content-Type` (`415`) plus handler body caps (`413`):
  `GET /api/workspaces/{id}/github/apps` (any member, fixed five-role metadata view, no refs),
  `POST /api/workspaces/{id}/github/apps/manifest` (owner, body `{role}`, self-host/enterprise
  only -> hosted `409 hosted_apps_only`, missing config `503 github_apps_config`, no DB
  write), `PUT /api/workspaces/{id}/github/apps/{role}` (owner, strict allowlist metadata/ref
  names), `POST /api/workspaces/{id}/github/apps/{role}/install` (owner, hosted env or
  registered self-host app -> `409 app_not_registered`, returns `{install_url, expires_at}`
  + state cookie), and `GET /api/github/apps/install/callback` (live session, strict query,
  state query/cookie equality, atomic consume/bind, clears cookie, `303` to
  `WEFT_CONSOLE_URL`). Responses are `no-store`/`nosniff` metadata; logs remain route/status
  only and never include query/state/refs/body/cookies. No outbound GitHub client/JWT/token
  mint is added in this slice.
- **Limits and pending work.** Token mint, audited KMS/RSA signing, installation token
  issuance/lease binding, webhook secret loading/signature verification, live GitHub API
  validation of self-host app IDs/slugs, app permission/installation event webhooks, bot
  identity mapping, self-host manifest conversion outside the control plane, member UI and
  rate limiting remain pending. No `.Proved` model is claimed; this is contract/integration
  evidence for `INV-SEC-3`/`INV-META-1`. Follow-up `ADR-0021` adds the pure metadata-only
  credential-boundary contract (`src/github_app_credentials.blood`, 14 tests) that derives a
  `GithubAppGrant` from this registry's stored role-app metadata and validates strict KMS/
  secret-ref grammar, app JWT/installation-token TTL caps, active-lease binding and replay;
  real audited KMS/HSM signing, installation-token minting and the worker credential-broker
  process boundary remain pending.

## Verification

Offline Blood tests (`./scripts/gates.sh`, 347 tests total): `src/github_apps_verify.blood` 4
tests (hosted env config/IDs/slugs/refs/URL rules, install state digest/cookie/URL/callback
strict query parsing, deterministic per-role manifests with no secret fields, strict
registration body allowlist and metadata views) and `src/github_apps_store_verify.blood` 2 tests
(parameterized workspace-scoped metadata-only SQL and transactional lock/consume/conflict
ordering). `src/http_service_verify.blood` route table updated to 37 routes. Schema harness
`scripts/testing/postgres_schema.py` applies `0001`-`0007` and passes 24 checks (31 tables,
359 required columns, new table constraints/refs/unique installation/cascades).
`scripts/testing/postgres_github_apps.py` creates a temporary schema, starts loopback mock
GitHub install pages and a local `mill.http_service.main`, and passes 65 checks covering auth
matrix, CSRF/body caps, secret/PEM field rejection before DB, missing/invalid hosted config and
non-dev web-base fail-closed behavior, manifests (no DB write, per-role exact permissions),
self-host register/update/conflicts, digest-only state rows/expiry/cookie flags/URL, callback
replay/expired/tampered/cross-user/non-owner/installation-conflict failures with no partial
writes, self-host installation update, metadata-only list no refs, logs and DB scans with no
raw state/PEM/sentinel values, and temp-schema cleanup. It runs in the required CI `postgres`
job. Protected gate changes (`.github/workflows/ci.yml`, `scripts/ci/check_rules.py`,
`scripts/ci/test_check_rules.py`) require human owner approval on the current head
(`ADR-0008`/`INV-GATE-1`/`R-14`); the merge guard does not enforce gate-file owner approval.
