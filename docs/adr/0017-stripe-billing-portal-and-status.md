---
id: ADR-0017
status: Accepted
date: 2026-12-30
requirements: [PRD-6, PRD-29, PRD-37, PRD-38, PRD-39]
invariants: [INV-BILL-1, INV-META-1]
depends_on: [ADR-0001, ADR-0009, ADR-0014, ADR-0015, ADR-0016, TRD-03, TRD-08, TRD-11]
---

# ADR-0017: Read-only billing status and owner-only Stripe Billing Portal sessions

## Context

Hosted billing has a metadata-only `workspace_billing` row updated by signed Stripe webhooks
(`ADR-0014`) and owner-only Checkout Session creation (`ADR-0016`). Signed-in console users now
need to see their workspace's plan and subscription metadata without exposing Stripe ids or
secrets, and a workspace owner needs a CSRF-protected route to open a Stripe Billing Portal
Session so Stripe can handle payment methods, invoices, cancellation and subscription changes
without Weft Factory storing card/PII data or implementing direct update/cancel endpoints.

## Decision

- **Read-only billing status:** `GET /api/workspaces/{workspace_id}/billing` in
  `src/http_api.blood`/`src/http_service.blood`. It requires a live console session cookie via
  the existing auth lookup (`401` missing/invalid/expired/revoked) and any workspace membership
  role (`owner`/`admin`/`member`; missing workspace and non-member both return non-enumerating
  `404`). Read-only tenant-scoped SQL in `src/billing_portal_store.blood`
  (`SQL_BILLING_STATUS`) joins `workspace`, `workspace_member` (by `workspace_id` and
  authenticated `github_user_id`) and `LEFT JOIN workspace_billing`. Response is metadata-only
  JSON with `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`:
  `{workspace_id, plan, billing_plan, status, server_quantity, current_period_end,
  cancel_at_period_end, has_subscription}` where `plan` is the workspace plan, `billing_plan`
  and `status` are `workspace_billing` values or `"none"` when no billing row exists, optional
  quantity/period are `null` when absent, and `has_subscription` is true only when
  `workspace_billing.stripe_subscription_id` is non-null. Stripe customer/subscription ids,
  secrets, card/PII data and raw provider payloads are never selected into the response or
  logged. The route needs no Stripe config and works while checkout/portal config is missing.
- **Owner-only portal session:** `POST /api/workspaces/{workspace_id}/billing/portal` requires a
  live console session (`401`), the workspace membership role `owner` (missing/non-member
  `404`, non-owner `admin`/`member` `403`), and enforces the existing auth session-mutating CSRF
  policy before body/DB/Stripe work: same-origin `Origin` against the auth expected origin
  (`403 forbidden` when missing/mismatched/invalid) and `Content-Type: application/json`
  (`415 unsupported_media_type` otherwise). It reuses `src/checkout_store.blood`
  (`load_checkout_context`) for the tenant-scoped read of `workspace_billing.stripe_customer_id`
  (and stored subscription metadata). A missing billing row or absent customer id fails closed
  `409 {"error":"no_customer"}` without leaking whether a row/customer exists; a stored customer
  is sufficient even when no subscription id is stored. Direct subscription cancel/update APIs
  are intentionally not added; the Stripe portal handles customer management.
- **Shared Stripe configuration:** the portal reuses the validated checkout config
  (`src/checkout.blood` `parse_checkout_config`/`CheckoutConfig`, env `STRIPE_SECRET_KEY`,
  required absolute `WEFT_CONSOLE_URL`, optional `STRIPE_API_BASE`, and explicit
  `WEFT_DEV_LOCAL=1` only for loopback HTTP mocks; same HTTPS/fragment/price validation). Missing
  or invalid config fails closed on the portal route with `503 {"error":"billing_config"}` (not
  `store_unavailable`) without logging config values; health, auth, GET billing status and other
  routes keep working.
- **Stripe request and response:** thin stateless Blood HTTP client (no Stripe SDK) posts
  `application/x-www-form-urlencoded` to `{api_base}/v1/billing_portal/sessions` through the
  root-audited `tls.awslc` client with the checkout bounded timeouts (5/10/15/5s), 64 KiB
  response cap, no redirect following, `Authorization: Bearer <STRIPE_SECRET_KEY>`,
  `Stripe-Version: 2025-03-31.basil`, `Accept: application/json` and `User-Agent:
  weft-factory`. Form fields are only `customer=<stored customer id>` and
  `return_url=<console_url>/billing`; the form string is zeroized and no card/email/PII/secret
  is sent. Response requires HTTP `200` JSON object with an absolute `url` (HTTPS required;
  loopback HTTP only in explicit dev mode; optional valid RFC 3986 fragment preserved verbatim
  through the shared response-URL validator, while config URLs reject fragments) and bounded
  length; all other fields (portal session
  id, customer, email, etc.) are ignored. Success returns `200` metadata-only `{"url": "..."}`
  with `no-store`/`nosniff`. Upstream non-200, network failure, malformed/oversized response or
  invalid URL fails closed `502 {"error":"portal_failed"}` without leaking the key, customer id,
  headers, raw body or PII; DB failure returns `503 store_unavailable`.
- **No storage/logging changes:** no new migration, table, column or persisted portal state;
  both routes are read-only over existing metadata tables and never store Stripe ids, portal
  URLs, idempotency keys, secrets, card/PII or raw payloads. Logs stay metadata-only
  (`weft-http route=12|13 status=CODE`); no secret, session cookie, header, form body,
  customer/subscription id, forwarded URL or Stripe response is logged. Production modules contain
  no `std.crypto`, hand-written crypto/TLS or `tls.Disabled`; local integration uses a loopback
  mock Stripe HTTP server only under `WEFT_DEV_LOCAL=1`.
- **Verification:** pure gate/form/request/response policy in `src/billing_portal.blood`
  (`src/billing_portal_verify.blood`, 3 tests), store SQL contract in
  `src/billing_portal_store.blood` (`src/billing_portal_store_verify.blood`, 1 test), HTTP
  policy/route tests in `src/http_api_verify.blood`/`src/http_service_verify.blood`, and live
  HTTP + Postgres integration in `scripts/testing/postgres_billing_portal.py` (63 local checks:
  GET 401/404/member/admin/owner metadata shapes, no-row/none/null shape, portal 401/403/404/
  409 no_customer, Origin/Content-Type CSRF, exact Stripe path/headers/form, metadata-only
  `{url}`, config/network failure variants, metadata-only DB/log scans and cleanup). No new
  `.Proved` model is claimed; these are contract/integration tests (`INV-BILL-1`, `INV-META-1`).

## Consequences

- Workspace members can read metadata-only subscription status; only owners can open Stripe's
  Billing Portal. Stripe remains the source of truth for card data, invoices, payment methods,
  tax and subscription changes.
- This slice changes protected gate files (`.github/workflows/ci.yml` postgres step,
  `scripts/ci/check_rules.py` pinned digest, `scripts/ci/test_check_rules.py` fixture) and
  requires explicit human owner approval on the final head under `ADR-0008`, `INV-GATE-1` and
  `R-14`; the merge guard enforces gate-file owner approval on the exact current head, and the repository
  ruleset already requires the `blood`, `rules` and `postgres` checks.
- Pending work: configuring the Stripe Customer Portal in the Stripe dashboard (allowed
  payment methods, invoices, cancellation/plan-change options), tax/receipt flows, rate
  limiting/abuse controls for status/checkout/portal, pending-checkout reconciliation,
  structured operability metrics/audit logging beyond route/status, production HTTPS
  termination and non-loopback Postgres TLS enforcement, and end-to-end live Stripe testing
  beyond the local mock. Hosted plan server-limit enforcement is implemented at server
  registration by `ADR-0025` (`POST /api/workspaces/{id}/servers`).
