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
  role/source/app id/slug/active verified `installation_id`, unverified
  `pending_installation_id` + `pending_claimed_at`, status
  `not_installed`/`pending_verification`/`installed`/`suspended`/`removed`, optional
  `signing_key_ref` and `webhook_secret_ref` names, configured/installed/updated timestamps,
  PK `(workspace_id, role)`, role/source/status checks, slug regex, strict ref backstop
  checks, self-host requires `signing_key_ref`, unique `(workspace_id, app_id)`, and checks
  tying `pending_verification` to `pending_installation_id` with `installation_id` NULL and
  `installed` to a non-null `installation_id`) and `github_app_install_state` (64-hex keyed
  state digest PK, workspace/user FKs with cascade, role/source checks,
  created/expires/consumed timestamps with `expires_at > created_at`, workspace/user/expiry
  index). A partial unique index on `github_role_app.installation_id` applies only to active
  verified bindings: one verified installation belongs to exactly one workspace and role.
  `pending_installation_id` is not globally unique and does not hold that claim; two
  workspaces may record pending claims for the same installation_id without locking each
  other out. Refs are names only (`kms://...` / `secret-ref://...`), never values.
- **Pure policy (`src/github_apps.blood`).** Hosted config comes only from env: five role app
  IDs (`WEFT_GITHUB_APP_{BUILD,QA,REVIEW,MERGE,OPS}_ID`), five slugs (`..._SLUG`), optional
  per-role `..._SIGNING_KEY_REF` and `..._WEBHOOK_SECRET_REF` names. The five non-zero IDs are
  validated as distinct through `mill.broker.role_apps_valid`; slugs and refs are strictly
  validated; duplicate IDs/slugs fail closed. All ingress reference values use the one
  canonical strict grammar in `mill.github_app_credentials.secret_ref_ok`/`signing_key_ref_ok`
  (length <=256, body `[A-Za-z0-9._/-]`, no whitespace/control/non-ASCII/traversal or
  PEM/JWT/GitHub-token/live-key shapes); the SQL checks are a backstop. The manifest redirect
  is `WEFT_GITHUB_MANIFEST_REDIRECT_URL` (HTTPS; loopback HTTP only with `WEFT_DEV_LOCAL=1`)
  and the GitHub web base defaults to `https://github.com` (`WEFT_GITHUB_WEB_BASE_URL`
  override only for loopback hosts with `WEFT_DEV_LOCAL=1`). No PEM/private key/client
  secret/webhook secret env variable is read or accepted. Install state is a 256-bit random
  hex value shown
  only in the install URL and `HttpOnly; SameSite=Lax; Path=/` cookie
  (`__Host-weft_github_app_state` Secure by default, non-prefixed `weft_github_app_state`
  only for explicit loopback dev mode, `Max-Age=600`); Postgres stores only
  `HMAC-SHA256(WEFT_SESSION_SECRET, "weft-github-app-install-state-v1:" + state)` hex.
  Callback query parsing is strict (`state` 64-hex, positive decimal `installation_id`,
  `setup_action` `install`/`update`; missing/duplicate/unknown/malformed rejected).
- **Self-host manifests.** `manifest_json` generates deterministic pure JSON per role with
  `name` (`weft-factory-<role>`), `url` (redirect origin), `redirect_url`,
  `setup_url` (`<origin>/api/github/apps/install/callback`, so GitHub redirects post-install
  to the callback), `public: false` and `default_permissions`: build `metadata:read,
  contents:write, pull_requests:write, issues:write`; qa `metadata:read, contents:read,
  pull_requests:read, issues:write`; review `metadata:read, contents:read,
  pull_requests:write, issues:write`; merge `metadata:read, contents:write,
  pull_requests:write, issues:write`; ops `metadata:read, contents:write,
  pull_requests:read, issues:write, deployments:write` (releases write is the Releaser path;
  stage policy restricts other ops stages). Manifests contain no webhook/secret/PEM fields.
  The route uses the single canonical strict manifest generator
  `mill.github_app_manifest.self_host_manifest_json` (consolidated with `ADR-0022`; strict
  role/URL/secret-shape validation, 1..34 char role name, JSON escaping and the shared
  least-privilege permission matrix); `mill.github_apps.manifest_json` is a thin compatibility
  wrapper delegating to it, and `manifest_redirect_ok` delegates to the canonical strict
  `manifest_url_ok`. The route's exact metadata-only JSON shape (`name`, `url` = redirect
  origin, `redirect_url`, `setup_url`, `public:false`, `default_permissions`) is unchanged;
  no `hook_attributes`/`default_events` are emitted when no hook URL is configured, and no
  hook, webhook, secret or private-key field is ever present.
  Registration bodies allowlist only `{app_id, app_slug, signing_key_ref,
  webhook_secret_ref?}`; unknown or secret-bearing keys and non-canonical/PEM/JWT/GitHub-token/
  live-key/traversal refs are rejected before any DB write. Converting a generated manifest
  into a real self-host app and storing the resulting private key/webhook secret happens
  outside the control plane.
- **Transactional store (`src/github_apps_store.blood`).** All SQL is compile-time constant
  positional parameters and workspace-scoped; list/get project refs only as configured
  booleans. Self-host registration takes a workspace-wide advisory lock, checks for duplicate
  `(workspace_id, app_id)` under that lock and returns `app_not_distinct` (`409`), with the DB
  unique index/constraint as the race-safe backstop, and rejects changing `app_id` while an
  active verified binding exists (`409 app_installed`); pending claims are cleared when `app_id`
  changes. Install start stores
  only the digest + 10-minute expiry bound to workspace/user/role/source. Callback verifies
  the live session, query/cookie fixed-work equality and live digest; `bind_installation`
  runs one transaction locking the state row, workspace-owner membership and role row,
  checks source/role/env metadata match, refuses to overwrite an existing active binding
  (`409 app_installed`), checks global ownership of active verified `installation_id`
  (`409 installation_in_use` with no partial write), consumes the unexpired unused state
  once, and records only an unverified pending claim (`installation_status =
  pending_verification`, `pending_installation_id = installation_id`, active
  `installation_id` stays NULL, `installed_at` NULL) on the hosted row (env metadata) or
  existing self-host row (missing self-host registration -> `409 app_not_registered`).
  Pending claims are not grant-eligible (`derive_grant` requires `installed` + verified
  `installation_id`) and do not hold the global unique index. Unknown/consumed/expired ->
  `401`; wrong state user/non-owner -> `403`. Installation ownership verification is not
  performed in this slice: a future audited GitHub API/KMS verification step must turn a
  pending claim into an active `installed` binding, and nothing in this slice marks a
  callback's installation_id verified.
- **HTTP routes (34 -> 39 after hosted UI and budget routes; five routes added, ids 34-38) in `src/http_api.blood`/`src/http_service.blood`.** All workspace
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
  `WEFT_CONSOLE_URL`; callback records a pending verification claim, never active
  `installed`). Member-readable list returns `installation_status` `pending_verification`
  with `installation_id` null until verification, and booleans only for refs. Responses are
  `no-store`/`nosniff` metadata; logs remain route/status only and never include
  query/state/refs/body/cookies. No outbound GitHub client/JWT/token mint is added in this
  slice.
- **Limits and pending work.** Ownership verification of callback `installation_id` values
  (GitHub API/app-token proof or audited signer path), promotion of pending claims to active
  verified `installed` bindings, token mint, audited KMS/RSA signing, installation token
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

Offline Blood tests (`./scripts/gates.sh`, 407 tests total): `src/github_apps_verify.blood` 4
tests (hosted env config/IDs/slugs/refs/URL rules, install state digest/cookie/URL/callback
strict query parsing, deterministic per-role manifests with no secret fields, strict
registration body allowlist and metadata views) and `src/github_apps_store_verify.blood` 2 tests
(parameterized workspace-scoped metadata-only SQL and transactional lock/consume/conflict
ordering). `src/http_service_verify.blood` route table updated to 42 routes. Schema harness
`scripts/testing/postgres_schema.py` applies `0001`-`0008` and passes 26 checks (33 tables,
382 required columns, pending/active semantics, strict ref backstop, unique workspace/app id,
unique active installation and cascades). `scripts/testing/postgres_github_apps.py` creates a
temporary schema, starts loopback mock GitHub install pages and a local
`mill.http_service.main`, and passes 71 checks covering auth matrix, CSRF/body caps,
secret/PEM field and secret-shaped/JWT/GitHub-token/live-key/traversal ref rejection before
DB, missing/invalid hosted config and non-dev web-base fail-closed behavior, manifests
(`setup_url`, no DB write, per-role exact permissions), self-host register/update/conflicts,
concurrent role registration serialization/409, digest-only state rows/expiry/cookie
flags/URL, callback replay/expired/tampered/cross-user/non-owner/pending-claim/active-conflict
behaviour with no partial writes or lockout, pending-self-host update, metadata-only list no
refs, logs and DB scans with no raw state/PEM/sentinel values, and temp-schema cleanup. It runs in the required CI `postgres`
job. Protected gate changes (`.github/workflows/ci.yml`, `scripts/ci/check_rules.py`,
`scripts/ci/test_check_rules.py`) require human owner approval on the exact current head
(`ADR-0008`/`INV-GATE-1`/`R-14`), enforced by `scripts/agents/merge_pr.py`.
