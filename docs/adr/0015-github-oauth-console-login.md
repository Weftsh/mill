---
id: ADR-0015
status: Accepted
date: 2026-12-30
requirements: [PRD-7, PRD-18, PRD-24, PRD-29, PRD-38]
invariants: [INV-META-1, INV-SEC-4]
depends_on: [ADR-0001, ADR-0002, ADR-0009, ADR-0012, TRD-03, TRD-08, TRD-12]
---

# ADR-0015: Hosted GitHub OAuth console login and workspace membership

## Context

Hosted Weft Factory is a multi-tenant SaaS console. Operators sign in to manage their
workspaces and projects; before this slice the local HTTP service only had an env-bound bearer
token for one `(workspace, project, repo)` hook context. Login must identify a GitHub user
without storing email, avatar or OAuth access tokens, without offering consumer subscription
OAuth, and without weakening the metadata-only (`ADR-0001`) or audited-crypto/TLS (`R-13`)
boundaries. The control plane is Postgres-only first-party Blood (`ADR-0009`), with production
HTTPS terminated at Caddy/nginx/Cloudflare (`R-13`).

## Decision

- **GitHub OAuth App login only:** hosted console authentication is a GitHub OAuth App flow
  (`GET /auth/github/login` -> GitHub authorize -> `GET /auth/github/callback`) using scope
  `read:user` only (no email scope). No "Sign in with Claude", "Sign in with ChatGPT" or other
  consumer OAuth flow is offered, stored or proxied (`PRD-18`, `INV-SEC-4`). The `/user`
  response is normalized to numeric `id` (`> 0`) and validated `login`; email, avatar, name and
  every other field are discarded.
- **Configuration fails closed per route:** auth configuration comes only from env:
  `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `WEFT_OAUTH_REDIRECT_URI` (or
  `WEFT_PUBLIC_URL`, deriving `<public_url>/auth/github/callback`), `WEFT_SESSION_SECRET`
  (at least 32 bytes, HMAC key), optional `WEFT_SESSION_TTL_SECS` (default 7 days =
  `604800`), optional `WEFT_CONSOLE_URL` (default `/`), and explicit `WEFT_DEV_LOCAL=1` for
  local loopback development only. Default GitHub endpoints are
  `https://github.com/login/oauth/authorize`,
  `https://github.com/login/oauth/access_token` and `https://api.github.com/user`.
  Overrides (`GITHUB_OAUTH_AUTHORIZE_URL`, `GITHUB_OAUTH_TOKEN_URL`,
  `GITHUB_OAUTH_USER_URL`) are accepted only for loopback hosts when `WEFT_DEV_LOCAL=1`;
  production rejects non-HTTPS, non-loopback or non-default endpoints. Missing or invalid auth
  configuration makes only the auth/console API routes return `503`; existing health, job-hook,
  jobs and Stripe webhook routes keep working. Config values and auth errors are never logged.
  `WEFT_DEV_LOCAL=1` is also the only mode that permits plaintext loopback OAuth HTTP and
  non-Secure cookies.
- **State, nonce and replay protection:** `GET /auth/github/login` generates a 256-bit random
  state nonce, stores only its keyed HMAC-SHA256 hex digest in `console_login_nonce` with a
  10-minute expiry, sets an `HttpOnly; SameSite=Lax; Path=/` state cookie named
  `__Host-weft_oauth_state` in Secure mode or non-prefixed `weft_oauth_state` only for explicit
  loopback HTTP dev mode (`Max-Age=600`) and redirects `302` to GitHub authorize with
  `client_id`, `redirect_uri`, `scope=read:user`, `state` (and `response_type=code`). `GET /auth/github/callback` requires
  the query `state` to equal the state cookie using fixed-work equality, then consumes the
  nonce atomically (`UPDATE ... WHERE consumed_at IS NULL AND expires_at > now() RETURNING`),
  so replay, already-consumed and expired nonces return `401`; missing/mismatched state or
  malformed callbacks return `400`. State/code values are never logged or persisted raw.
- **Token exchange and `/user` fetch:** the callback exchanges the code with the client secret
  and code at the GitHub token endpoint over bounded HTTP (`64 KiB` response cap, connect/header/
  total/idle timeouts), requires a `200` JSON object with a nonempty `access_token` and no
  `error` field, then fetches `/user` with `Authorization: Bearer <access_token>`. The access
  token is transient in request memory only, zeroized after use, and never stored, logged or
  returned. Any token-exchange/user-fetch failure or malformed GitHub response returns `502`
  with no user/session mutation.
- **Session cookies and digests only:** on success the callback creates a new 256-bit random
  session token, stores only its domain-separated keyed HMAC-SHA256 hex digest in
  `console_login_session` with the configured expiry, and sets an
  `HttpOnly; SameSite=Lax; Path=/` session cookie named `__Host-weft_session` in Secure mode or
  non-prefixed `weft_session` only for explicit loopback HTTP dev mode (`Max-Age=<ttl>`). The
  `__Host-` prefix requires Secure, Path=/ and no Domain, preventing sibling-subdomain cookie
  tossing; production uses it by default. No caller-supplied session is accepted. Each
  successful login revokes the user's previous active sessions (rotation); old session
  tokens stop working immediately. `POST /auth/logout` revokes the current session digest and
  clears the session cookie idempotently (`204`). `GET /api/me` resolves a live unrevoked,
  unexpired session digest and returns only `{github_user_id, login}` (updates `last_seen_at`);
  missing/invalid/expired/revoked sessions return `401`. Auth responses set
  `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. Logs remain metadata-only
  (`weft-http route=N status=CODE`); cookies, state, code, Authorization, tokens, secrets and
  bodies are never logged.
- **Crypto/TLS boundary:** HMAC-SHA256 digests use the pinned `crypto` package over
  `crypto.Crypto` wired at the root to audited `crypto.awslc.Sys`/`crypto.awslc.Live`; no
  `std.crypto` primitive or hand-written crypto appears in production modules. Outbound GitHub
  HTTPS uses `http.ClientFetch` with `tls.awslc.Sys`/`tls.awslc.Live` (pinned audited AWS-LC
  backend) and fail-closed defaults (HTTPS only, no private IPs); in explicit `WEFT_DEV_LOCAL=1`
  mode only, the client permits loopback HTTP for the local mock GitHub test server. The root
  entrypoint no longer provides test-only `tls.Disabled`; the local loopback Postgres test
  database runs with SSL off, and the same audited TLS layer is wired for outbound TLS and for
  Postgres TLS when a connection negotiates it. This local/dev service rejects non-loopback
  database hosts; production non-loopback Postgres wiring remains pending and must require TLS
  explicitly (`sslmode=require` or `verify-full`) or use a TLS proxy because pinned `pg` defaults
  to `sslmode=prefer`, which can fall back to plaintext if the server declines TLS. Production
  HTTPS for the console itself still terminates at Caddy/nginx/Cloudflare (`R-13`).
  `tls.awslc` is pinned in `package.blood`/`package.lock`
  and shares the same `anomalyco/awslc` archive as `crypto.awslc`; its package README marks the
  binding/shim early pre-alpha/unaudited and makes no FIPS claim.
- **Workspace tenant boundary:** migration `0005_console_auth.sql` adds metadata-only
  `console_user` (`github_user_id` bigint PK > 0, `login`, timestamps),
  `console_login_nonce` (`nonce_digest` 64-hex PK, created/expires/consumed timestamps),
  `console_login_session` (`session_digest` 64-hex PK, `github_user_id` FK, created/expires/
  revoked/last-seen timestamps) and `workspace_member` (`workspace_id` FK, `github_user_id` FK,
  `role` in `owner`/`admin`/`member`, created_at, composite PK `(workspace_id, github_user_id)`,
  user-scoped membership index). There are no email, avatar, OAuth access token, raw session
  token, cookie, secret or card/PII columns. One callback transaction upserts `console_user`,
  locks the user row (`FOR UPDATE`) to serialize concurrent first logins, revokes old sessions,
  creates a default hosted workspace named `<login>'s workspace` (`ws_<random>`, plan fixed
  `hosted`) and owner membership only when the user has no memberships, and inserts the session
  digest. `GET /api/workspaces` lists only workspaces where the session user is a member
  (id/name/plan/role metadata); `POST /api/workspaces` validates name 1..200 chars and creates
  a random `ws_...` workspace with fixed `hosted` plan and owner membership atomically (caller
  cannot choose plan/role); `GET /api/workspaces/{id}` returns metadata only for a member and
  returns non-enumerating `404` for missing or non-member workspaces. Reusable
  `authorize_workspace_role(conn, user_id, workspace_id, required_role)` enforces the
  owner >= admin >= member hierarchy for future checkout/console APIs. Session auth is separate
  from the existing env-bound hook/jobs bearer auth; those routes are unchanged. All SQL is
  constant positional parameters and every membership query is scoped by `github_user_id`
  and/or `workspace_id`.

## Consequences

- Hosted auth state is metadata-only and auditable; raw cookies/state, OAuth access tokens,
  email and avatars are never persisted or logged. Session rotation is single-active-session
  per user in this slice; multi-device sessions are pending.
- Contract/integration tests cover config endpoint/redirect/secret validation, HMAC domain
  separation, cookie attributes, callback query/token/user parsing, SQL scoping, full login
  flow, state/CSRF replay/expiry, rotation/logout, tenant isolation, failure handling,
  missing-config fail-closed, metadata-only DB/log scans and schema constraints
  (`src/auth_verify.blood`, `src/auth_store_verify.blood`, `src/http_api_verify.blood`,
  `src/http_service_verify.blood`, `scripts/testing/postgres_schema.py`,
  `scripts/testing/postgres_auth.py`). No new `.Proved` model is claimed; these are
  contract/integration tests (`INV-META-1`, `INV-SEC-4`).
- Pending work: login/callback rate limiting and abuse controls, expired nonce/session row
  purge or retention policy (rows currently expire logically but are not deleted), workspace
  invites/member management UI/API, additional roles/ownership transfer, multi-session/device
  management, session/account revocation and deletion/export flows, SSO/enterprise/GitHub
  org/team mapping, profile/login-change history, last-seen retention policy, audit-event
  logging beyond route/status, same-origin/JSON enforcement on future session-mutating API
  routes, production HTTPS termination/edge configuration, production non-loopback Postgres
  wiring with explicit `sslmode=require`/`verify-full` (or TLS proxy) enforcement (pinned `pg`
  defaults to `sslmode=prefer`, which can fall back to plaintext if the server declines TLS),
  and live TLS integration testing. Access tokens are transient and the first-party token string
  is zeroized after use; response-body and HTTP client header copies are dropped with the request
  but not explicitly wiped by first-party code. Real TLS to GitHub and Postgres TLS when
  negotiated are wired through `tls.awslc` but not exercised against live endpoints in local/CI
  tests (tests use loopback HTTP mock GitHub and loopback Postgres with SSL off). This slice changes
  protected gate files (`.github/workflows/ci.yml` postgres step, `scripts/ci/check_rules.py`
  pinned digest) and requires human owner approval on the current head under `ADR-0008`,
  `INV-GATE-1` and `R-14`; the merge guard does not itself enforce gate-file owner approval.
