---
id: ADR-0016
status: Accepted
date: 2026-12-30
requirements: [PRD-6, PRD-29, PRD-37, PRD-38, PRD-39]
invariants: [INV-BILL-1, INV-META-1]
depends_on: [ADR-0001, ADR-0009, ADR-0014, ADR-0015, TRD-03, TRD-08, TRD-11]
---

# ADR-0016: Authenticated Stripe Checkout Session creation

## Context

Hosted workspaces subscribe through Stripe Hosted Checkout (`ADR-0014`). The webhook receiver and
metadata-only `workspace_billing`/`stripe_webhook_event` tables exist, but a signed-in workspace
owner still needs an owner-only, CSRF-protected route that creates a Checkout Session without
adding a Stripe SDK dependency, storing card data or customer PII, or leaking the Stripe secret
key. The control plane is Postgres-only first-party Blood (`ADR-0009`), login and workspace
membership are provided by the console auth slice (`ADR-0015`), and outbound TLS uses the pinned
audited `crypto.awslc`/`tls.awslc` boundary (`R-13`).

## Decision

- **Route and authorization:** `POST /api/workspaces/{workspace_id}/billing/checkout` in
  `src/http_api.blood`/`src/http_service.blood`. It requires a valid live console session cookie
  through the existing auth session lookup (`401` missing/invalid/expired/revoked) and the
  workspace membership role `owner`. A missing workspace or non-member returns non-enumerating
  `404`; a non-owner member (`admin`/`member`) returns `403`; cross-tenant checkout is denied.
  The route uses the auth slice's session/cookie helpers (production `__Host-weft_session`
  Secure cookie, loopback-dev `weft_session` only under `WEFT_DEV_LOCAL=1`) and its
  SameSite=Lax + same-origin `Origin` against the auth expected origin (derived from
  `WEFT_OAUTH_REDIRECT_URI`, missing/mismatched -> `403 forbidden`) + `Content-Type:
  application/json` (`415 unsupported_media_type`) CSRF policy for session-authenticated
  mutating routes; both checks run before any body/DB/Stripe work.
- **Configuration fails closed per route:** env-only `STRIPE_SECRET_KEY` (host-only secret,
  never logged/stored/returned, no `Show` derive; missing/empty/invalid -> `503
  {"error":"billing_config"}`, not `store_unavailable`), required recurring Price IDs
  `STRIPE_PRICE_HOSTED_BASE` ($5/month hosted base) and `STRIPE_PRICE_HOSTED_EXTRA_SERVER`
  (required only when `server_quantity > 2`; missing/invalid then -> `503 billing_config`),
  required absolute `WEFT_CONSOLE_URL` for success/cancel URLs (HTTPS required except explicit
  loopback `WEFT_DEV_LOCAL=1`), optional `STRIPE_API_BASE` defaulting to
  `https://api.stripe.com` (non-default HTTP/loopback overrides accepted only with
  `WEFT_DEV_LOCAL=1`, otherwise rejected fail closed). Price IDs must have `price_` shape and
  configuration URLs must be absolute with no userinfo/fragment. Missing/invalid checkout config affects only
  this route; health, auth, job-hook, jobs and Stripe webhook routes keep working. Config values
  and secrets are never logged.
- **Body and preconditions:** JSON body cap 8 KiB (`MAX_CHECKOUT_BODY`); only optional integer
  `server_quantity` (default 2, range 2..100000; missing `{}` -> 2; malformed/wrong type -> `400
  bad_request`; out of range -> `400 invalid_quantity`; oversized -> `413 payload_too_large`).
  Extra fields are ignored so callers cannot choose plan, price, role or Stripe customer. The
  workspace plan must be `hosted` (`self_host`/`enterprise` -> `409 plan_not_hosted`). If
  `workspace_billing.status` is `active` or `past_due` **and** a subscription id is stored, the
  route rejects `409 already_subscribed` to avoid a double subscription; `canceled`,
  `incomplete`, absent rows and an active/past_due row without a subscription id may create a
  checkout. Read-only parameterized tenant-scoped SQL in `src/checkout_store.blood`
  (`SQL_CHECKOUT_CONTEXT`) joins `workspace`, `workspace_member` (by `workspace_id` and
  authenticated `github_user_id`) and `workspace_billing`; no new migration is needed and no
  checkout state is written.
- **Stripe request:** a thin stateless Blood HTTPS/HTTP client call (no Stripe SDK dependency)
  posts `application/x-www-form-urlencoded` to `{api_base}/v1/checkout/sessions` with bounded
  connect/headers/total/idle timeouts, a 64 KiB response cap, no redirect following, audited
  `tls.awslc` at the root entrypoint, `Authorization: Bearer <STRIPE_SECRET_KEY>`,
  `Stripe-Version: 2025-03-31.basil`, `Accept: application/json`, `User-Agent: weft-factory` and
  a per-request random `Idempotency-Key: weft-checkout-<32 hex>` header (generated from
  `std.sys.Random`, non-secret, never stored). Required form fields: `mode=subscription`,
  `success_url=<console_url>/billing/success?session_id={CHECKOUT_SESSION_ID}`,
  `cancel_url=<console_url>/billing/cancel`, `client_reference_id=<workspace_id>`,
  `metadata[workspace_id]`, `metadata[plan]=hosted`, `metadata[server_quantity]=N`,
  `subscription_data[metadata][workspace_id]`, `subscription_data[metadata][plan]=hosted`,
  `subscription_data[metadata][server_quantity]=N`, base line item
  `line_items[0][price]=STRIPE_PRICE_HOSTED_BASE` quantity 1, and when `N > 2` extra line item
  `line_items[1][price]=STRIPE_PRICE_HOSTED_EXTRA_SERVER` quantity `N-2`. If
  `workspace_billing.stripe_customer_id` exists it is reused as `customer`. No card, email,
  customer name, secret or arbitrary payload is sent or stored; the form string is zeroized.
- **Response and errors:** require Stripe HTTP `200` JSON object with `id` starting `cs_` (safe
  bounded id chars), absolute `url` (HTTPS required; loopback HTTP only in explicit dev mode; an
  optional valid RFC 3986 fragment is preserved verbatim for the client redirect and never
  appended to a request target, while configuration URLs continue to reject fragments) and
  optional `expires_at` in `1..9_000_000_000`; any other fields are ignored and never logged or
  returned. Success returns `200` metadata-only `{id, url, expires_at}` with
  `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. Stripe non-200, network
  failure, oversized/malformed response or validation failure returns `502
  {"error":"checkout_failed"}` without leaking the key, request headers, Stripe body or PII; DB
  failure returns `503 store_unavailable`. Logs stay metadata-only (`weft-http route=11
  status=CODE`); no secret, session cookie, header, form body, checkout URL or Stripe response is
  logged.
- **Storage and crypto:** no new database migration, table or column; checkout is read-only over
  existing metadata tables and does not persist Stripe session ids, idempotency keys, emails,
  card data, customer names, raw payloads or secrets. Outbound Stripe transport uses the
  existing pinned `tls.awslc`/`crypto.awslc` AWS-LC boundary at the root entrypoint with
  fail-closed HTTPS/private-IP defaults; production modules contain no `std.crypto` or hand-written
  crypto/TLS. Local integration uses a loopback mock Stripe HTTP server only under
  `WEFT_DEV_LOCAL=1`.
- **Verification:** pure config/body/origin/gate/form/response policy in `src/checkout.blood`
  (`src/checkout_verify.blood`, 6 tests, including production Stripe fragment URL acceptance and
  invalid fragment/config-fragment rejection) and store SQL contract in
  `src/checkout_store.blood` (`src/checkout_store_verify.blood`, 1 test), HTTP policy/route
  tests in `src/http_api_verify.blood`/`src/http_service_verify.blood`, and live HTTP + Postgres
  integration in `scripts/testing/postgres_checkout.py` (59 local checks: temporary schema,
  seeded sessions/memberships/billing rows, loopback mock Stripe, config/network variants,
  metadata-only DB/log scans and cleanup). No new `.Proved` model is claimed; these are contract/integration tests
  (`INV-BILL-1`, `INV-META-1`).

## Consequences

- Hosted checkout creation is owner-only, tenant-scoped, metadata-only and fail closed on missing
  config or malformed Stripe responses; Stripe remains the source of truth for card data,
  invoices and the resulting subscription lifecycle handled by the webhook route.
- This slice changes protected gate files (`.github/workflows/ci.yml` postgres step,
  `scripts/ci/check_rules.py` pinned digest, `scripts/ci/test_check_rules.py` fixture) and
  requires explicit human owner approval on the final head under `ADR-0008`, `INV-GATE-1` and
  `R-14`; the repository ruleset already requires the `blood`, `rules` and `postgres` checks and
  the merge guard (`scripts/agents/merge_pr.py`) now enforces gate-file owner approval on the
  exact current head via a strict unedited column-0 owner-approval comment or write-access
  `APPROVED` review (owner self-approval requires pinned login `hkd987` with admin permission).
- Pending work: checkout/portal/status rate limiting and abuse controls, subscription
  update/cancel beyond Stripe's Customer Portal (`ADR-0017` implements read-only billing status
  and owner-only portal sessions), persisting or reconciling pending Checkout Sessions and
  abandoned checkouts, end-to-end checkout-to-webhook integration testing beyond the local
  mock, tax/receipt flows, portal dashboard configuration and production HTTPS termination.
  Hosted plan server-limit enforcement is implemented at server registration by `ADR-0025`
  (`POST /api/workspaces/{id}/servers`). Config validation errors are intentionally collapsed to the
  fixed `billing_config` code; structured operability metrics remain pending.
