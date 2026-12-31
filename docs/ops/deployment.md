---
id: OPS-DEPLOYMENT
status: active
summary: Production deployment, edge TLS reverse proxy, env reference and ops hardening for the control-plane HTTP service.
requirements: [PRD-29, PRD-37, PRD-38, PRD-39]
depends_on: [TRD-03, TRD-08, ADR-0001, ADR-0013, ADR-0014, ADR-0015, ADR-0016, ADR-0017, ADR-0020, R-13]
---

# Deployment and edge operations

Operational guide for the current main control-plane HTTP service (`mill.http_service.main`,
49 routes). Templates live in [`deploy/`](../../deploy/):

- [`deploy/Caddyfile.example`](../../deploy/Caddyfile.example) — Caddy automatic HTTPS reverse proxy
- [`deploy/nginx.conf.example`](../../deploy/nginx.conf.example) — nginx TLS reverse proxy
- [`deploy/weft-control-plane.service.example`](../../deploy/weft-control-plane.service.example) — systemd unit
- [`deploy/control-plane.env.example`](../../deploy/control-plane.env.example) — env var template (no values)

The examples are placeholders (`mill.example.com`, `ops@example.com`, certificate paths); replace
them for your host. They contain no secrets. Validate with `caddy validate --config ...` or
`nginx -t` before reloading. The Caddy example requires Caddy 2.8+ (validated on 2.8.4 and
2.11.9, where `request_body max_size` validates and enforces the 320 KiB cap).

## Topology and same-origin boundary

```text
client --HTTPS 443--> Caddy/nginx/Cloudflare --HTTP 127.0.0.1:8787--> mill-http (Blood) --Postgres
```

- **One public origin** serves `/`, `/auth/*`, `/api/*`, `/webhooks/stripe`, `/healthz` (plus
  `/workspaces`, `/w/*`, `/billing`, `/billing/*`, `/assets/*`). HTML, CSS, JS and JSON are all
  Blood-rendered/served: there is no static filesystem root, Node build or asset directory.
- **TLS terminates at the edge** (Caddy/nginx/Cloudflare, `R-13`; no hand-written TLS in the
  service). The Blood service binds `127.0.0.1` only and serves plaintext loopback HTTP on
  `WEFT_HTTP_PORT` (default `8787`). Do not expose `8787` on a public interface.
- **Same-origin, no cache:** proxies must preserve `Host`, `Origin`, `Cookie`, `Set-Cookie`,
  `Location` and forwarding headers (`X-Forwarded-Proto`, `X-Real-IP`, `X-Forwarded-For`). Do not
  rewrite cookie Domain/Path or `Location`. Configure no proxy cache; handled responses carry
  `Cache-Control: no-store` plus console security headers/CSP.
- **Body caps:** the app enforces 64 KiB on the job hook, 8 KiB on workspace create, 8 KiB on
  checkout/portal bodies and 256 KiB on `/webhooks/stripe` (server `MAX_HTTP_BODY`). The examples
  set a 320 KiB edge ceiling so the app's per-route `413` responses still apply.
- **Health:** `GET /healthz` (no auth) returns `200` metadata JSON with `no-store`/`nosniff`.
- **Worker gateway is pending:** PR #34 / GitHub App onboarding are not merged on main. No worker
  routes or worker config exist here; future worker gateway ingress/egress must use separate
  internal TLS and loopback/private-network separation, not this public origin.

## Build and run

Pin Blood from `.blood-version` (currently `0.0.28`). `blood pkg fetch` fetches the pinned
`crypto.awslc`/`tls.awslc` native archive; never install unpinned packages.

```sh
blood pkg fetch
blood build mill.http_service.main -o mill-http
# local/dev foreground run (same env as below):
blood run mill.http_service.main
```

Install the built binary (for example `/opt/weft/bin/mill-http`) and run it under the systemd
template with `EnvironmentFile=/etc/weft/control-plane.env` (root-owned, mode `0600`). There is no
automatic migration runner: apply `db/migrations/0001_control_plane.sql` through
`0008_worker_job_payload.sql` (including `0007_github_apps.sql`) in order to Postgres before starting.

### Postgres (current main limit)

- Postgres only (`ADR-0009`); no SQLite path or second queue.
- Current main **accepts only loopback database hosts** (`localhost`/`127.0.0.1`/`::1`).
  Non-loopback URLs fail closed at startup (`NonLoopbackDatabase`/`InvalidDatabaseUrl`) before any
  connection. For a single host, run Postgres on loopback or a local loopback TLS proxy.
- Production non-loopback wiring is **pending** and must require TLS explicitly
  (`sslmode=require`/`verify-full`, or a TLS proxy): pinned `pg` defaults to `sslmode=prefer`,
  which can fall back to plaintext if the server declines TLS.
- Each request opens/closes a Postgres connection synchronously on the event loop; pooling and
  offload are pending, so a stalled DB can delay `/healthz`. Bound connects with URL
  `connect_timeout`/`options` where possible; use generous but finite proxy timeouts.

## Production setup checklist

1. **Host/firewall:** create a system user `weft`, directories `/opt/weft/bin` and `/etc/weft`;
   allow inbound 443/80 on the edge only, keep Postgres and `127.0.0.1:8787` off public
   interfaces. Firewall/security group must block direct access to 8787.
2. **Database:** provision Postgres/database and a least-privilege role, apply migrations, and put
   the loopback URL in the host env file created in step 3 only.
3. **Build/install:** build `mill-http` as above, install it mode `0755` root-owned, and install the
   systemd unit (`deploy/weft-control-plane.service.example` to
   `/etc/systemd/system/weft-control-plane.service`). Create the env file before starting:
   `install -o root -g root -m 0600 deploy/control-plane.env.example /etc/weft/control-plane.env`,
   then edit `/etc/weft/control-plane.env` on the host and fill the required values (secrets only on
   the host, never in git). `EnvironmentFile=` is mandatory. Leave `WEFT_DEV_LOCAL` unset in
   production. Then `systemctl daemon-reload && systemctl enable --now weft-control-plane.service`;
   verify `curl -fsS http://127.0.0.1:8787/healthz` and logs show only the listening line and
   `weft-http route=N status=CODE`.
4. **Edge:** install Caddy or nginx with the example; point DNS at the host; set the real domain
   and ACME/cert paths; reload and verify HTTPS, HSTS enabled by default (keep it for an
   HTTPS-only origin), `/healthz`, `Cache-Control: no-store`, and `__Host-` cookies on login.
5. **GitHub OAuth App:** set homepage `https://mill.example.com` and callback URL
   `https://mill.example.com/auth/github/callback` (scope `read:user`). Put client id/secret in
   env; `WEFT_OAUTH_REDIRECT_URI` (or `WEFT_PUBLIC_URL`) and `WEFT_CONSOLE_URL` must use the same
   public origin. No consumer Claude/ChatGPT OAuth exists or should be configured.
6. **Stripe:** configure webhook endpoint `https://mill.example.com/webhooks/stripe` with events
   `checkout.session.completed`, `customer.subscription.created`, `customer.subscription.updated`,
   `customer.subscription.deleted`, `invoice.paid`, `invoice.payment_failed`; put the signing
   secret in `STRIPE_WEBHOOK_SECRET`. Set hosted base/extra Price IDs and the Customer Portal in
   the Stripe dashboard. Checkout/portal return URLs are derived from `WEFT_CONSOLE_URL`
   (`/billing/success`, `/billing/cancel`, `/billing`); `/billing/success` ignores `session_id`.
7. **Health checks:** probe `https://mill.example.com/healthz` (or loopback) from monitoring with a
   short timeout; alert on non-200 and on service restart. Do not probe with authenticated routes.

## Cookies, CSRF and auth/billing boundaries

- Production cookies are `__Host-weft_oauth_state` and `__Host-weft_session`: `Secure`, `HttpOnly`,
  `SameSite=Lax`, `Path=/`, no `Domain`. Non-prefixed `weft_*` cookies exist only with explicit
  `WEFT_DEV_LOCAL=1` on loopback HTTP. Never terminate TLS into an HTTP browser origin or rewrite
  cookie attributes at the edge.
- Session-mutating routes require same-origin `Origin` (matching the origin derived from the OAuth
  redirect URI; `403` otherwise) and JSON `Content-Type: application/json` (`415` otherwise) for
  JSON POSTs. Preserve `Origin` unchanged; do not add CORS rewrites.
- Auth/console config is fail-closed per route: missing/invalid auth env returns `503` on auth and
  console API routes while health, job-hook, jobs and Stripe webhook routes keep working. Same for
  missing `STRIPE_WEBHOOK_SECRET` (webhook `503`) and missing/invalid checkout config (checkout and
  billing portal `503 billing_config`). Plan server-limit enforcement, rate limiting and abuse
  controls, and pending-checkout reconciliation are not built yet.

## Secrets, logs and data handling

- **Host env only:** secrets live in `/etc/weft/control-plane.env` (root-owned `0600`) or rendered
  from a host secret store; never in git, config examples, logs, Postgres, job payloads or
  worker/sandbox environments. No KMS/secret-store integration exists yet.
- **Worker secrets stay worker-side:** optional `REVIEW_TOKEN`/`QA_TOKEN` belong in the worker
  secret store only; the control plane stores configured status/ref metadata, never values. Never
  add those tokens to control-plane env.
- **Logs are metadata-only:** the service logs the listening line and
  `weft-http route=N status=CODE`; never tokens, DB URLs, headers, cookies, bodies, query strings,
  Stripe/session ids or secrets. **Proxy logging must be query-free (mandatory):** never log
  request lines/query strings (`$request`, `$request_uri`, `$args`, `$http_referer`) and never log
  bodies, headers or cookies. OAuth callback `code`/`state` and Stripe query values must never
  reach disk or journald logs. The examples disable proxy access logging and keep error logs
  query-free: nginx uses `access_log off` + `error_log /dev/null` (OAuth callback location
  restricted further to `emerg`), and its port-80 redirect uses a `map` over raw
  `$request_uri` to drop only the query while preserving percent-encoding (never decoded `$uri`,
  which would allow `%0d%0a` header injection and corrupt encoded paths); Caddy discards site
  access logs (`log { output discard }`) and keeps the default runtime/certificate-issuance/error
  logger with a `format filter` that strips `?query` from `request>uri` via `regexp` and deletes
  `request>headers`. Check Caddy certificate issuance/renewal diagnostics via `journalctl -u caddy`
  (or the configured log output); they remain visible without request query strings. Do not
  replace these with `$request`/`$request_uri`/unfiltered default formats.
- **Metadata-only storage (`ADR-0001`):** Postgres stores metadata only (no transcripts, diffs,
  logs, prompts-with-source, session content, card data, customer email/PII, raw webhook bodies or
  secret values). Raw webhook bodies are discarded after processing. Backups inherit this boundary:
  encrypt at rest, restrict access, test restore, and apply the same retention policy. Backups,
  account export/deletion and expired nonce/session row cleanup are not built yet; expired rows
  expire logically but are not purged.
- Outbound GitHub OAuth and Stripe HTTPS uses audited `tls.awslc`; production modules have no
  `std.crypto` or hand-written TLS.

## Environment reference

Exact names read by current `src/http_service.blood`/`src/auth.blood`/`src/checkout.blood`. Set
values in the host env file only; the sample has classification comments.

| Variable | Requirement | Secret? | Notes |
|---|---|---|---|
| `FACTORY_HOOK_TOKEN` | required for hook/jobs auth (`[REQUIRED-FOR-ROUTE]`) | secret | Bearer token; service starts without it; missing/empty returns `401` on hook/jobs routes |
| `WEFT_HOOK_WORKSPACE_ID` | required (startup) | no | single configured context |
| `WEFT_HOOK_PROJECT_ID` | required (startup) | no | single configured context |
| `WEFT_HOOK_REPO_ID` | required (startup) | no | repository row id |
| `WEFT_HOOK_REPO` | required (startup) | no | full `owner/name` |
| `WEFT_DATABASE_URL` | required (startup) | secret | loopback only on current main |
| `WEFT_DATABASE_SCHEMA` | optional | no | validated `search_path` schema; leave unset in prod |
| `WEFT_HTTP_PORT` | optional | no | default `8787`; match proxy |
| `WEFT_HOOK_PATH` | optional | no | default `/api/job-hook`; must not shadow fixed routes |
| `STRIPE_WEBHOOK_SECRET` | required for webhook route | secret | missing/blank fails `/webhooks/stripe` `503` |
| `GITHUB_OAUTH_CLIENT_ID` | required for auth routes | no | OAuth App (read:user only) |
| `GITHUB_OAUTH_CLIENT_SECRET` | required for auth routes | secret | OAuth App secret |
| `WEFT_OAUTH_REDIRECT_URI` | auth: one of URI/`WEFT_PUBLIC_URL` | no | `https://mill.example.com/auth/github/callback` |
| `WEFT_PUBLIC_URL` | auth: alternative to redirect URI | no | derives `<url>/auth/github/callback` |
| `WEFT_SESSION_SECRET` | required for auth routes | secret | HMAC key, >= 32 bytes |
| `WEFT_SESSION_TTL_SECS` | optional | no | default `604800`, range 1..31536000 |
| `WEFT_CONSOLE_URL` | required for checkout/portal | no | absolute URL; auth defaults `/`; use `https://mill.example.com` |
| `WEFT_DEV_LOCAL` | optional; unset in prod | no | `1` only for loopback HTTP mocks/insecure dev cookies |
| `GITHUB_OAUTH_AUTHORIZE_URL` | optional dev override | no | loopback-only with `WEFT_DEV_LOCAL=1`; leave unset in prod |
| `GITHUB_OAUTH_TOKEN_URL` | optional dev override | no | loopback-only with `WEFT_DEV_LOCAL=1`; leave unset in prod |
| `GITHUB_OAUTH_USER_URL` | optional dev override | no | loopback-only with `WEFT_DEV_LOCAL=1`; leave unset in prod |
| `STRIPE_SECRET_KEY` | required for checkout/portal | secret | missing/invalid fails billing routes `503` |
| `STRIPE_PRICE_HOSTED_BASE` | required for checkout | no | `price_...` hosted base ($5/mo, 2 servers) |
| `STRIPE_PRICE_HOSTED_EXTRA_SERVER` | optional; required if quantity > 2 | no | `price_...` extra server |
| `STRIPE_API_BASE` | optional | no | default `https://api.stripe.com`; overrides dev-loopback only |

## Pending hardening

Edge templates/docs are added, but production hardening still needs: non-loopback Postgres TLS
wiring (`sslmode=require`/`verify-full` or TLS proxy) plus pooling/offload and per-context
credentials; rate limiting/abuse controls (login/callback, checkout/portal/status, hook, webhook);
KMS/secret-store integration; live TLS integration tests and edge validation in CI; worker gateway
routes/ingress with internal TLS/loopback separation and GitHub App onboarding rollout; account
deletion/export and nonce/session cleanup/retention; structured metrics/audit logging; Stripe
portal dashboard configuration, reconciliation and tax/receipts; JSONB metadata validation and
`INV-META-1` data/log acceptance scan.
