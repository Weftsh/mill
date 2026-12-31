---
id: ADR-0014
status: Accepted
date: 2026-12-30
requirements: [PRD-6, PRD-29, PRD-37]
invariants: [INV-BILL-1, INV-META-1]
depends_on: [ADR-0001, ADR-0005, ADR-0009, TRD-03, TRD-11, TRD-13]
---

# ADR-0014: Stripe Hosted Checkout and metadata-only billing webhook

## Context

Hosted workspaces pay for the control plane through Stripe. Card data and customer PII must
never enter Weft Factory control-plane storage, logs or job payloads (`ADR-0001`), and the
control plane is Postgres-only first-party Blood (`ADR-0009`). Stripe Billing delivers
webhooks at least once and out of order, so the receiver needs signature verification,
timestamp tolerance, idempotent event processing and stale-event protection without storing
raw payloads.

## Decision

- **Checkout:** use Stripe Hosted Checkout for hosted subscriptions; Weft Factory never
  handles card numbers or stores PII. Creating a Checkout Session (`POST /billing/checkout`
  or similar) is pending a Stripe secret-key reference and a thin stateless SDK/HTTP bridge;
  no Stripe SDK dependency is pinned in this slice. The control plane stores no card, email,
  customer name, raw payload or secret-value columns.
- **Webhook route:** `POST /webhooks/stripe` in the control-plane HTTP service. Read the exact
  raw body (cap 256 KiB), require header `Stripe-Signature` and env
  `STRIPE_WEBHOOK_SECRET`; missing configuration fails closed `503` without logging the
  secret. Verify signature and timestamp tolerance (default 300 seconds, past or future)
  before JSON parsing or any DB mutation; bad/missing/stale signature is `401`, malformed or
  cross-workspace-mismatched payload is `400`, oversized body is `413`, DB failure is `503`.
- **Signature crypto:** parse `Stripe-Signature` (`t=`, one or more `v1=`, ignore unknown
  keys), sign `${t}.${raw_body_bytes}`, and compute HMAC-SHA256 through the pinned `crypto`
  package (`crypto.hmac.sha256` over the swappable `crypto.Crypto` service). The root HTTP
  entrypoint wires the pinned audited AWS-LC backend `provide { crypto.awslc.Sys,
  crypto.awslc.Live }`; no `std.crypto` primitive or hand-written crypto/HMAC exists in
  production modules (`R-13`). Signature hex strings are compared with a fixed-work 64-byte
  XOR/OR helper (`mill.billing.signature_hex_eq`) that visits every byte without an early
  mismatch exit; malformed signatures are rejected before comparison. `crypto.awslc` is
  pinned in `package.blood`/`package.lock` (`allow_ffi: true`); the package README marks the
  Blood bindings/shim early pre-alpha and unaudited (upstream AWS-LC and reference Argon2
  are maintained separately; no FIPS claim). `crypto.Unaudited` is test-only and appears only
  in verification files.
- **State and idempotency:** migration `0003_billing.sql` adds metadata-only
  `workspace_billing` (`workspace_id` PK/FK, unique nullable `stripe_customer_id`/
  `stripe_subscription_id`, `plan`, `server_quantity`, `status`, `current_period_end`,
  `cancel_at_period_end`, `last_event_created`, `updated_at`) and `stripe_webhook_event`
  (`event_id` PK, `type`, `workspace_id`, customer/subscription/object ids, `status`,
  `event_created`, `processed_at`). No raw body, email, card or secret fields exist.
- **Event mapping:** `checkout.session.completed` -> `active`; `customer.subscription.created`/
  `updated` -> mapped Stripe status (`active`/`trialing` -> `active`, `past_due`/`unpaid`/
  `paused` -> `past_due`, `canceled`/`incomplete_expired` -> `canceled`, `incomplete` ->
  `incomplete`); `customer.subscription.deleted` -> `canceled`; `invoice.paid` -> `active`;
  `invoice.payment_failed` -> `past_due`. Workspace id comes from validated Stripe metadata
  (and checkout `client_reference_id`); conflicting hints fail closed `400`. Unknown event
  types return `200 ignored` with no mutation.
- **Transaction and ordering:** one Postgres transaction per event. Lock the workspace row,
  reject/ignore a customer or subscription id already bound to another workspace, insert the
  event id `ON CONFLICT (event_id) DO NOTHING` (conflict returns `200 duplicate` no-op), then
  upsert `workspace_billing` only when `event_created >= last_event_created`; a strictly older
  event is recorded for idempotency and returns `200 ignored` without overwriting newer state.
  Equal timestamps are allowed (event-id dedupe prevents replay double-effects).
- **Logs:** metadata-only per-route line (`weft-http route=N status=CODE`); never log the
  secret, signature header, event payload, email or card data.

## Consequences

- Hosted billing state is metadata-only and auditable; Stripe is the source of truth for
  card data and invoices. Raw webhook bodies are discarded after request processing.
- Contract tests cover signature parsing/verification, tolerance, event normalization,
  idempotency, ordering, cross-workspace mismatch, metadata-only storage/logs and HTTP +
  Postgres integration (`scripts/testing/postgres_stripe_webhook.py`). No new `.Proved` model
  is claimed; these are contract/integration tests (`INV-BILL-1`).
- Pending work: checkout-session creation route and Stripe secret-key handling (thin
  stateless bridge, no domain logic), provisioning/enforcement of hosted plan server limits
  from `workspace_billing.server_quantity`/`plan`, cancellation/refund handling beyond the
  listed events, tax/receipt flows and rate limiting. The local HTTP service still serves
  plaintext loopback HTTP and uses test-only `tls.Disabled` only for its loopback Postgres
  connection; production HTTPS terminates at Caddy/nginx/Cloudflare and Postgres TLS/audited
  TLS or proxy remains pending.
