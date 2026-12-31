---
id: TRD-08
status: active
summary: GitHub App roles, optional review/QA tokens, token/scoping rules, gate-file approval, secrets, sandbox rules and consumer subscription security.
requirements: [PRD-11, PRD-12, PRD-18, PRD-34, PRD-36, PRD-37, PRD-38, PRD-39]
depends_on: [ADR-0002, ADR-0008, ADR-0014, ADR-0015, ADR-0016, ADR-0017, TRD-04, ADR-0007, TRD-03]
---

# TRD: Identity and security

## GitHub App roles

Hosted uses five Weft-published role apps; self-host operators register their own five apps through GitHub's App Manifest flow. Onboarding installs the roles together. Every role is a distinct GitHub App identity, so GitHub cannot confuse a builder with a reviewer or merger.

| GitHub App | Used by | Access |
|---|---|---|
| `weft-factory-build` | Builder, Fixer, Error fixer, Planner, Design explorer, Issue checker | Contents, pull requests and issues write |
| `weft-factory-qa` | QA tester | Contents read; comments and issues write |
| `weft-factory-review` | Reviewer, Gardener | Contents read; reviews and issues write |
| `weft-factory-merge` | Merger, Coordinator | Write; the only identity allowed to merge |
| `weft-factory-ops` | Deploy watcher, Releaser, Release watcher, Questions, Scoreboard | As each stage needs; releases write only for Releaser |

- App private keys live in KMS/envelope-encrypted storage, never on workers. Installation tokens last one hour, are minted per job and role, bound to the leased repo/role/TTL, and travel only over the worker's authenticated connection. A worker cannot request tokens for another repo, role or tenant (`INV-SEC-3`).
- The factory check counts verdicts from the QA and Review apps — or from the configured `QA_TOKEN` / `REVIEW_TOKEN` account identities when those optional tokens are set — instead of one shared account.
- Branch rules on `main` require CI and the factory check; setup guides the owner through enabling them.

### Self-host manifest, provisioning conversion and label-mapping helpers

- **Pure offline helpers (`ADR-0022`).** `src/github_app_manifest.blood` (14 offline tests in
  `src/github_app_manifest_verify.blood`) is independent of the control plane, HTTP, Postgres,
  environment and network. It generates deterministic metadata-only GitHub App manifest JSON for
  the five roles (`weft-factory-build`, `weft-factory-qa`, `weft-factory-review`,
  `weft-factory-merge`, `weft-factory-ops`) using the pending onboarding-registry
  least-privilege permission matrix (that registry is on the unmerged onboarding branch, not
  `main`). App names are bounded to GitHub's 1..34 character limit; descriptions are 1..256
  printable ASCII with full JSON C0 escaping. Follows GitHub's manifest schema: no
  `hook_attributes` or `default_events` when no hook URL is configured; when a hook URL is
  provided, `hook_attributes:{"url":"...","active":false}` and conservative minimal per-role
  `default_events` are emitted (never a webhook secret); `public:false` and
  `request_oauth_on_install:false` always apply. URLs are bounded HTTPS with strict host-label
  validation; loopback HTTP is allowed only for redirect/callback/setup/hook under an explicit
  dev flag (homepage always HTTPS). The secret-shape filter rejects realistic PEM/JWT-dot/
  GitHub/Stripe/Anthropic/Slack token shapes with token boundaries and minimum lengths plus
  case-sensitive AWS `AKIA`/`ASIA` followed by exactly 16 `[A-Z0-9]` and a non-alphanumeric
  boundary/end, while accepting innocent names such as `network_test_suite`,
  `task_test_runner`, `slovakia`, `keyjs-lib`, `highs_and_lows`, `monkeyjump`, `nakia`,
  `asia-pacific-gateway`, `asia_region_deployments`, `akia-kurosawa-archive`,
  `https://asia-northeast1-docker.pkg.dev` and
  `https://mill.example.com/asia-pacific-rollout`; `sk-proj-*`, `xapp-*`, unprefixed secrets and
  glued prefixes are documented limits.
- **Manifest conversion runs outside the control plane.** GitHub's manifest code exchange returns
  a private key and webhook secret that must go directly to KMS/worker secret storage, never to
  this helper or control plane. `convert_provisioning` accepts only metadata (role, app id, slug,
  owner/repo) and strict `kms://...` / `secret-ref://...` reference names (bounded 256 bytes,
  body `[A-Za-z0-9._/-]`, no leading/trailing `.`/`/`, `//`, `..`, `/./`, whitespace, controls,
  non-ASCII, PEM/JWT or token/secret-shaped prefixes including `whsec_`, `sk-ant-`, live/test
  keys and `ghp_` rejected at the start of any ref segment regardless of suffix length, so
  short `kms://whsec_abc`/`kms://sk-ant-abc` are rejected while
  `kms://weft/asia-pacific-signing-key` is accepted), producing metadata-only role-app row
  inputs (`github_role_app`: `self_host`,
  `not_installed`, refs only) and owner/repo lineage. It has no field for private keys, client
  secrets, webhook secret values or tokens. The shape/name check is defense in depth, not proof
  that an arbitrary name cannot contain a secret. Remote manifest code exchange, live GitHub API
  validation and control-plane routes remain pending.
- **Role bot identity and label/trigger metadata.** `RoleBotIdentity` requires non-human
  `<slug>[bot]` logins with five distinct roles, slugs, logins and account IDs. Canonical labels
  and stage-start trigger labels come from PRD-05/06/09; `role_trigger_labels`/`validate_trigger`
  enforce the `mill.broker` stage→role ownership (Build, QA, Review, Merge, Ops), bounded
  issue/PR numbers and canonical trigger labels. This is validation metadata only; the pinned
  `opencode-github-triggers` plugin remains the only poller, label-rule engine and webhook-wake
  listener (`ADR-0013`, R-15). No `.Proved` model is claimed for this slice.

## Hosted console GitHub OAuth login

- **Login boundary:** hosted console users authenticate only through a GitHub OAuth App (`read:user` scope, never email scope) at `GET /auth/github/login` -> `GET /auth/github/callback`; no consumer OAuth flow (Claude/ChatGPT) is exposed and no consumer subscription token is accepted, stored, relayed or refreshed (`PRD-18`, `PRD-38`, `INV-SEC-4`, `ADR-0015`). The `/user` response is reduced to numeric `id` and validated `login`; email, avatar and other profile fields are discarded.
- **Config and fail-closed:** env-only `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `WEFT_OAUTH_REDIRECT_URI` (or `WEFT_PUBLIC_URL`), `WEFT_SESSION_SECRET` (>=32 bytes HMAC key), optional `WEFT_SESSION_TTL_SECS` (default 7 days), `WEFT_CONSOLE_URL` (default `/`), and explicit `WEFT_DEV_LOCAL=1` for local loopback mocks only. Default endpoints are `https://github.com/login/oauth/authorize`, `https://github.com/login/oauth/access_token` and `https://api.github.com/user`; overrides are allowed only for loopback hosts with `WEFT_DEV_LOCAL=1`. Missing/invalid auth config (including non-HTTPS/non-default production endpoints) fails auth/console API routes closed `503` while existing health/job-hook/jobs/Stripe routes keep working; secrets are never logged.
- **CSRF, replay and sessions:** login stores a 256-bit random state nonce only as a keyed HMAC-SHA256 digest in `console_login_nonce` with a 10-minute expiry and sets an `HttpOnly; SameSite=Lax; Path=/` state cookie named `__Host-weft_oauth_state` Secure by default (non-prefixed `weft_oauth_state` only for explicit loopback HTTP dev mode). Callback requires fixed-work equality between query `state` and the state cookie, atomically consumes the single-use unexpired nonce (replay/expired returns `401`; missing/mismatched/malformed returns `400`), exchanges the code with bounded JSON request/response caps and timeouts, fetches `/user` with a transient Bearer access token (first-party copy zeroized after use, never persisted/logged), then creates a fresh 256-bit random session token stored only as a domain-separated HMAC-SHA256 digest in `console_login_session` with expiry. Each login rotates (revokes) prior active sessions; state cookie is cleared and a session cookie (`HttpOnly; SameSite=Lax; Path=/`, named `__Host-weft_session` Secure by default or non-prefixed `weft_session` only in explicit loopback dev mode) is set, followed by `303` redirect to the console URL. Failures (`400`/`401`/`502`/`503`) never set a session cookie. `POST /auth/logout` requires same-origin `Origin` (`403` otherwise), revokes the current session digest and clears the cookie idempotently (`204`); `POST /api/workspaces` requires same-origin `Origin` (`403` otherwise) and `Content-Type: application/json` (`415` otherwise); `GET /api/me` returns metadata-only `{github_user_id, login}` or `401`; auth responses use `Cache-Control: no-store` and no cookies/state/code/Authorization/tokens/secrets/bodies are logged.
- **Storage and tenant boundary:** migration `0005_console_auth.sql` adds metadata-only `console_user`, `console_login_nonce`, `console_login_session` and `workspace_member` (`workspace_id`, `github_user_id`, role `owner`/`admin`/`member`, composite PK). No email, avatar, OAuth access token, raw session token, cookie, secret or card/PII columns exist. Callback creates a default hosted workspace (`<login>'s workspace`, plan `hosted`) and owner membership atomically only when the user has no memberships (user-row lock serializes concurrent first logins). `GET /api/workspaces`, `POST /api/workspaces` (name 1..200, fixed hosted plan, owner membership) and member-only `GET /api/workspaces/{id}` (non-enumerating `404`) plus reusable `authorize_workspace_role` enforce the workspace tenant boundary; session auth is separate from the env-bound hook/job bearer auth. The console metadata read routes (`GET /api/workspaces/{id}/projects`, `/jobs`, `/servers`, `/usage`, `/overview`) reuse the same session lookup and membership helper: any member (owner/admin/member) can read, non-member/unknown workspace and cross-workspace `project_id` filters return non-enumerating `404`, missing/invalid/expired/revoked sessions return `401`, queries are strictly validated (`400`), every query is constant parameterized SQL filtered by `workspace_id` (and `project_id` when project-scoped), responses return only explicit allowlisted metadata (`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`) with integer micro-USD decimal strings, all text SQL ordering uses `COLLATE "C"` to match byte-order response validation, DTO length checks count bounded UTF-8 scalars matching PostgreSQL character bounds (multibyte names/stages/models validate; invalid UTF-8 fails closed), and logs contain only route/status (`src/console_read.blood`, `src/console_read_store.blood`, 7 offline tests, 60 local integration checks in `scripts/testing/postgres_console_read.py`). No new migration, auth behavior change or secret/crypto change was required; web UI and live source proxy remain pending.
- **Crypto/TLS:** digests use `crypto.hmac.sha256` over `crypto.Crypto` wired at the root to `crypto.awslc.Sys`/`crypto.awslc.Live`; outbound GitHub HTTPS uses `http.ClientFetch` with `tls.awslc.Sys`/`tls.awslc.Live` (audited AWS-LC TLS layer, fail-closed HTTPS/private-IP defaults; loopback HTTP only with `WEFT_DEV_LOCAL=1`). The root no longer provides `tls.Disabled`; production console HTTPS still terminates at Caddy/nginx/Cloudflare (`R-13`). This local/dev service still rejects non-loopback database hosts; production non-loopback Postgres wiring remains pending and must require TLS explicitly (`sslmode=require` or `verify-full`) or use a TLS proxy because pinned `pg` defaults to `sslmode=prefer`, which can fall back to plaintext if the server declines TLS. Production modules contain no `std.crypto`/`crypto.Unaudited`; `crypto.Unaudited` remains test-only in `_verify.blood` files. Rate limiting, expired nonce/session row cleanup/retention, live TLS integration testing, invites/member management UI, multi-session management, SSO/org mapping and account deletion remain pending; future session-mutating endpoints must enforce the same Origin/Content-Type checks.

## Optional Review and QA tokens

Onboarding offers an optional worker-side step to add dedicated GitHub tokens for the accounts that drive reviews and QA comments. Either token may be omitted; when omitted, that role uses the matching GitHub App identity (`weft-factory-review` or `weft-factory-qa`).

- `REVIEW_TOKEN` is used only for Reviewer/Gardener comment and review activities; `QA_TOKEN` is used only by the QA tester. They are separate optional values: setting only one affects only that role. GitHub identity IDs for `REVIEW_TOKEN`, `QA_TOKEN`, the owner merge identity and the merge app must be distinct; comparing raw token strings is not sufficient (two tokens can belong to the same account). Values must not belong to the owner/main/merge account (`PRD-36`).
- Entry and storage: values are entered on the worker via the worker CLI/setup and live only in the worker secret store under the names `REVIEW_TOKEN` and `QA_TOKEN`. The control plane stores only configured status and secret-reference names/metadata (`review_token_ref`, `qa_token_ref`), never values. The onboarding UI offers the step and shows configured/not-configured status, but never accepts or posts the token value to the control plane. Tokens never appear in git, committed config, job payloads, prompts, sandbox images or environments, logs, transcripts, tests or analytics.
- Use dedicated automation machine accounts with least-privilege fine-grained personal access tokens (not short-lived GitHub App installation tokens) for `REVIEW_TOKEN`/`QA_TOKEN`: read repository contents/metadata and write pull-request reviews/comments; no admin and no merge permission. At configuration/rotation the worker validates each configured token's GitHub identity via the GitHub API (login/id/account type) and fails closed with an owner alert if it is missing, invalid, expired, not distinct from the other role or the owner/merge identity, or if a configured token has unexpected permissions. Never fall back to the owner, builder, merge or workspace token on an invalid configured token; absent tokens fall back to the matching role app identity.
- **No sandbox token exposure:** raw `REVIEW_TOKEN`/`QA_TOKEN` values never enter a job sandbox. The worker-side credential broker holds the token and exposes only a scoped review/comment broker endpoint for that leased Review/QA job (bound to repo, PR/head SHA and role). The stage's tools send the comment/review payload to the broker; the broker posts it to GitHub with the configured identity and returns metadata. The sandbox never receives the token in env, files, prompts, job payload or logs; destroying the job destroys the broker grant.
- When a configured token is present, that role's review/QA comments, verdicts and verdict labels are posted through the worker broker with the configured identity; the role app installation token is still used for repository operations that role needs beyond those comment/label actions, and is never substituted for a configured token on comments.
- **Gate approval semantics and identity registry:** configured Review/QA token identities are automation identities for the merge gate. At configuration/rotation the worker reports non-secret identity metadata (GitHub account ID, login and account type; never the token value) to the control plane, which keeps a non-secret registry of current and previously configured Review/QA identities so old reviews remain non-human after rotation. Even if the account has repository write access, the merge-gate adapter marks any identity in that registry as non-human (`is_bot`) so their reviews/approvals never satisfy human gate-file approval (`ADR-0008`, `INV-GATE-1`). If the registry is unavailable or an approving/review identity cannot be checked, the merge gate fails closed and refuses to merge. Configured review/QA identities can never merge; branch protection and the merger role keep merge authority with the owner/`weft-factory-merge` identity.
- Rotation/removal: rotate or revoke tokens in the worker secret store/settings; removing one returns that role to its role app identity. Values are redacted from logs/errors by the existing scrubber.
- Contract/acceptance tests: configured/not-configured status without value exposure; GitHub identity distinctness checks; only matching stage broker grant can post reviews/comments; raw token never in sandbox/control-plane DB/API/logs/payloads; configured accounts marked non-human and never count as gate approval; invalid/expired fails closed; verdict attribution by configured identity (`INV-SEC-5`).

## Gate files need human approval

Merger (`merge.py`) refuses to merge a PR that changes any gate file without approval by a human collaborator on the **current head** (`ADR-0008`, `INV-GATE-1`):

Protected paths: `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**` (including `merge.py`, `factory-check.sh`, `render.py`), `factory.json`, `RULES.md`, `.opencode/agents/**`, `scripts/ci/**`, `scripts/agents/**`, `scripts/gates.sh`, `scripts/gates-blood.sh`, `scripts/gates-rules.sh`, `src/gate.blood`, `src/gate_verify.blood`, label/workflow config, release manifest files, and any repo file the owner marks protected. Renamed files carry their previous path, so moving a protected file is also a gate change.

- Approval means a GitHub review/approval from a non-bot human identity with write access, on the current head. Bot approvals, including Weft agents, configured `REVIEW_TOKEN`/`QA_TOKEN` automation identities and the owner's automations, never count. New commits dismiss approval.
- The rule is enforced by `merge.py`, not only by the check script. A PR that tries to weaken the rule is itself a gate-file change. The current local merge guard (`scripts/agents/merge_pr.py`) does not yet enforce gate-file owner approval; protected gate-file changes (including `.github/workflows/ci.yml` and `scripts/ci/check_rules.py`) are held for human owner approval on the current head under `ADR-0008`/`INV-GATE-1`/`R-14` until enforcement lands in a separate rule PR.
- Environment profile files are additionally covered by `ADR-0011`: unapproved PR-head scripts never receive repo secrets.

## Worker runtime connection credentials

- Worker connection credentials travel only in the outbound `Authorization: Bearer <credential>` header alongside `X-Weft-Server-Id`; the gateway authenticates in `check_head` before the WebSocket upgrade (missing/malformed 401, unknown/revoked/wrong generic 403 with no enumeration oracle, store failure 503). Postgres `server.connect_digest` stores only the 64-lowercase-hex `HMAC-SHA256(WEFT_WORKER_AUTH_SECRET, "weft-worker-connect-v1:"+server_id+":"+raw_credential)` computed through pinned `crypto.hmac.sha256` over root-wired audited `crypto.awslc`, compared with fixed-work `digest_eq`; raw credentials, authorization headers, frame bodies and transcripts are never stored or logged. `WEFT_WORKER_AUTH_SECRET` (>=32 bytes) fails closed at gateway startup when missing/invalid; the shim accepts `WEFT_WORKER_CREDENTIAL` or a bounded regular `WEFT_WORKER_CREDENTIAL_FILE` and never logs it. Production workers require `wss://` (plaintext `ws://` loopback only with explicit `WEFT_DEV_LOCAL=1`); local gateway is plaintext loopback with TLS terminated at Caddy/nginx/Cloudflare or audited `tls.awslc` wired at the root, no `tls.Disabled` or `Unauthorized` (see `ADR-0018`, `INV-SEC-6`). Admin digest seed/revoke helpers exist for integration; no unauthenticated enrollment route is exposed.

## Secrets and logs

- No secret values in git, control-plane storage, job payloads, logs, prompts, tests or docs. Worker local secret store holds values; control plane holds names/metadata only.
- Model keys are broker-held on the worker; sandbox receives no raw long-lived keys. OpenCode backups may contain keys; setup must say so and keep backups encrypted/local only.
- `opencode serve` listens on localhost with a random per-worker password stored in a restricted file, rotated on update, never logged. No fixed shared password.
- Logs and session events are scrubbed of known token/key patterns before leaving the worker; scrubbing is defense in depth.
- Issue and comment text is untrusted data. Prompt injection is expected; sandbox, egress allowlist, token scoping and gate rules are the controls, not policy text.

## Hosted billing and payment data

- Hosted billing uses Stripe Hosted Checkout and the Stripe Customer Portal; Weft Factory never stores card data, email, customer name, raw Stripe payloads or signature headers (`ADR-0014`, `ADR-0016`, `ADR-0017`, `PRD-37`, `PRD-39`). Postgres tables `workspace_billing` and `stripe_webhook_event` store only Stripe ids, plan, server quantity, mapped status and timestamps; checkout/status/portal routes are read-only and persist nothing.
- `STRIPE_WEBHOOK_SECRET` is read from the process environment only, never committed, logged or stored in the database; missing/empty/whitespace-only configuration fails closed `503`. Signature verification happens before parsing or DB access over the exact raw body with HMAC-SHA256 via the pinned `crypto` package service wired at the root to audited `crypto.awslc.Sys`/`crypto.awslc.Live` (AWS-LC); production modules contain no `std.crypto` primitive and signature hex comparison is a fixed-work 64-byte loop. Event `created` and period timestamps are bounded to `<= 9_000_000_000` (out-of-range `400` before DB access); invoice events must resolve a subscription id and invoice service period end comes only from `lines.data[].period.end` (not top-level `period_end`). `crypto.Unaudited` remains test-only. Logs contain only route/status metadata.
- `POST /api/workspaces/{workspace_id}/billing/checkout` requires a live console session via the existing auth session/cookie helpers and workspace role `owner` (non-member/missing workspace `404`, non-owner member/admin `403`, unauthenticated `401`). It applies the same `__Host-`/loopback-dev session cookie helper and same-origin `Origin` (`403 forbidden`) plus JSON `Content-Type` (`415 unsupported_media_type`) CSRF policy as auth mutating routes, reuses stored `workspace_billing.stripe_customer_id`, and only allows hosted workspaces without an active/past_due stored subscription. Checkout env (`STRIPE_SECRET_KEY`, `STRIPE_PRICE_HOSTED_BASE`, optional `STRIPE_PRICE_HOSTED_EXTRA_SERVER`, required `WEFT_CONSOLE_URL`, optional `STRIPE_API_BASE`) is host-only; missing/invalid config returns `503 billing_config` on the route and never logs/stores/returns the secret key. Outbound Stripe HTTPS uses the root audited `tls.awslc` client with bounded timeouts/response cap, `Stripe-Version: 2025-03-31.basil`, no redirects and a random non-secret Idempotency-Key; success returns metadata-only `{id,url,expires_at}` and Stripe/network/malformed failures return `502 checkout_failed` without leaking key/body/PII.
- `GET /api/workspaces/{workspace_id}/billing` lets any workspace member read metadata-only workspace/`workspace_billing` status (`plan`, `billing_plan`, `status`, `server_quantity`, `current_period_end`, `cancel_at_period_end`, `has_subscription`) with `no-store`; it never selects or returns Stripe customer/subscription ids, secrets, card/PII or raw payloads. `POST /api/workspaces/{workspace_id}/billing/portal` is owner-only (`403` for admin/member, `404` for non-member/missing), enforces the same Origin/JSON CSRF policy, reads the stored tenant-scoped customer id, and fails closed `409 no_customer` when no row/customer exists without ID leaks. The shared checkout config fails portal closed `503 billing_config`; the thin stateless client posts only `customer` and `return_url=<console_url>/billing` to `/v1/billing_portal/sessions` over audited `tls.awslc`, requires an absolute HTTPS (dev loopback only) `url`, returns metadata-only `{"url"}`, and maps upstream/malformed failures to `502 portal_failed` without leaking secrets/ids/body. Stripe handles payment methods, invoices, cancellation and subscription changes; rate limiting, plan server-limit enforcement, portal dashboard configuration and tax/receipts remain pending.

## Consumer subscription security

- The SaaS control plane never offers “Sign in with Claude” or “Sign in with ChatGPT” OAuth, and never stores or proxies consumer subscription tokens. Hosted UI does not expose OpenCode OAuth endpoints for these subscriptions.
- The user installs and signs in to `claude` and `codex` directly on their own BYO server. Credentials remain with vendor CLIs; per-job access is brokered or copied short-lived inside sandbox only.
- The worker reports only provider, available models and status (`ready`, `not_installed`, `signed_out`, `rate_limited`).
- A dispatched job carries job ID, stage, prompt version and a local provider/model reference. No control-plane endpoint accepts, stores, relays or refreshes consumer subscription tokens.
- Credential files and CLI home directories are excluded from synced data, caches and release bundles.
- Acceptance test scans control-plane DB, API schemas, logs and dashboard for any consumer OAuth flow or consumer token field (`INV-SEC-4`).
- Local-CLI jobs run in the same per-job worktree and sandbox limits; access is granted only for stages mapped to that CLI.
