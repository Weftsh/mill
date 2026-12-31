---
id: ADR-0014
status: Accepted
date: 2026-12-30
requirements: [PRD-6, PRD-29, PRD-37, PRD-39]
invariants: [INV-BILL-1, INV-META-1]
depends_on: [ADR-0001, ADR-0005, ADR-0009, ADR-0016, ADR-0017, TRD-03, TRD-11, TRD-13]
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
  handles card numbers or stores PII. Checkout Session creation is implemented in `ADR-0016`
  (`POST /api/workspaces/{workspace_id}/billing/checkout`) with a thin stateless Blood HTTPS
  client and host-only `STRIPE_SECRET_KEY`. Read-only billing status and owner-only Stripe
  Billing Portal sessions are implemented in `ADR-0017`. No Stripe SDK dependency is pinned.
  The control plane stores no card, email, customer name, raw payload or secret-value columns.
- **Webhook route:** `POST /webhooks/stripe` in the control-plane HTTP service. Read the exact
  raw body (cap 256 KiB), require header `Stripe-Signature` and env
  `STRIPE_WEBHOOK_SECRET`; missing/empty/whitespace-only configuration fails closed `503`
  without logging the secret. Verify signature and timestamp tolerance (default 300 seconds,
  past or future) before JSON parsing or any DB mutation; bad/missing/stale signature is
  `401`, malformed/cross-workspace-mismatched/out-of-range payload is `400`, oversized body
  is `413`, DB failure is `503`. Event `created` and `current_period_end` values must be
  `<= 9_000_000_000` seconds (out-of-range returns `400` malformed instead of a retryable DB
  error).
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
- **State and idempotency:** migration `0004_billing.sql` adds metadata-only
  `workspace_billing` (`workspace_id` PK/FK, unique nullable `stripe_customer_id`/
  `stripe_subscription_id`, `plan`, `server_quantity`, `status`, `current_period_end`,
  `cancel_at_period_end`, `last_event_created`, `updated_at`) and `stripe_webhook_event`
  (`event_id` PK, `type`, `workspace_id`, customer/subscription/object ids, `status`,
  `event_created`, `processed_at`). No raw body, email, card or secret fields exist.
- **Supported Stripe shapes:** baseline webhook shape is Stripe API `2025-03-31.basil` (and
  later). Subscription period end is read from top-level `current_period_end` and/or
  `items.data[].current_period_end` (maximum; quantity from `items.data[0].quantity` with
  metadata fallback). Invoice subscription id is read from top-level `subscription`,
  `subscription_details.subscription` and `parent.subscription_details.subscription`
  (conflicting ids fail `400`). Invoice service period end is taken **only** from
  `lines.data[].period.end` (deterministically the maximum; subscription lines are preferred
  when identifiable) — never from top-level invoice `period_end` (Stripe documents that as the
  invoice-item attachment window, not the service period) or top-level `current_period_end`.
  Invoice events must resolve a subscription id (one-off subscription-less invoices are
  rejected `400` malformed rather than changing billing status). Checkout-session creation
  (`ADR-0016`) and Billing Portal sessions (`ADR-0017`) pin this API version and send only
  workspace/billing metadata. Nested subscription-details metadata continues to supply
  workspace/plan/quantity hints.
- **Event mapping:** `checkout.session.completed` -> `active`; `customer.subscription.created`/
  `updated` -> mapped Stripe status (`active`/`trialing` -> `active`, `past_due`/`unpaid`/
  `paused` -> `past_due`, `canceled`/`incomplete_expired` -> `canceled`, `incomplete` ->
  `incomplete`); `customer.subscription.deleted` -> `canceled`; `invoice.paid` -> `active`;
  `invoice.payment_failed` -> `past_due`. Workspace id comes from validated Stripe metadata
  (and checkout `client_reference_id`); conflicting hints fail closed `400`. Unknown event
  types return `200 ignored` with no mutation.
- **Transaction and ordering:** one Postgres transaction per event. Lock the workspace row
  with `FOR NO KEY UPDATE` (serializes billing writes without blocking job foreign-key
  checks), reject/ignore a customer or subscription id already bound to another workspace,
  and insert the event id `ON CONFLICT (event_id) DO NOTHING` (conflict returns `200
  duplicate` no-op). State transitions live in pure `mill.billing.transition_billing`: with
  no stored subscription the event binds it; a different subscription id may replace the
  binding only for `checkout.session.completed` or `customer.subscription.created` (new
  purchase/resubscribe, resetting plan/quantity/period/cancel from the new event), while
  update/delete/invoice events for a superseded subscription are recorded for idempotency and
  ignored without changing binding/status/plan/quantity/period. An `incomplete` second
  subscription must not displace an existing `active` or `past_due` subscription (ignored and
  recorded); it may bind only when there is no non-terminal binding (absent/canceled/
  incomplete), and a later active `checkout.session.completed` can replace it. For the same
  subscription id a stored `canceled` status is terminal (only a new subscription id via
  allowed replacement can activate again), strictly older `event_created` is stale/ignored,
  and at equal `event_created` an `incomplete` status never downgrades a non-incomplete
  status. Unknown or unmatched-workspace events/binding conflicts are still dropped without a
  dedicated outcome log line (pending observability). Known out-of-order limitation: if an
  old subscription's deletion with a newer `event_created` arrives before an earlier-dated
  `checkout.session.completed` for the replacement subscription, the checkout is stale and
  ignored, and later events for the replacement subscription do not bind while the canceled
  old binding is stored; a full reconciliation/event-watermark redesign is pending and this
  slice does not claim full out-of-order subscription-lifecycle support.
- **Logs:** metadata-only per-route line (`weft-http route=N status=CODE`); never log the
  secret, signature header, event payload, email or card data.

## Consequences

- Hosted billing state is metadata-only and auditable; Stripe is the source of truth for
  card data and invoices. Raw webhook bodies are discarded after request processing.
- Contract tests cover signature parsing/verification, tolerance, event normalization,
  idempotency, ordering, cross-workspace mismatch, metadata-only storage/logs and HTTP +
  Postgres integration (`scripts/testing/postgres_stripe_webhook.py`). No new `.Proved` model
  is claimed; these are contract/integration tests (`INV-BILL-1`).
- Pending work: cancellation/refund handling beyond the listed events and the Stripe Customer
  Portal, tax/receipt flows, checkout/portal configuration, rate limiting and pending-checkout
  reconciliation. Hosted plan server-limit enforcement is implemented at server registration
  by `ADR-0025` (`POST /api/workspaces/{id}/servers`). The local HTTP service serves plaintext
  loopback HTTP only and its root entrypoint wires audited `crypto.awslc` (HMAC) and audited
  `tls.awslc` (TLS 1.3 for outbound GitHub OAuth/Stripe HTTPS and Postgres TLS when
  negotiated), with no `tls.Disabled` layer; local loopback Postgres tests use a server with SSL
  off. Production HTTPS terminates at Caddy/nginx/Cloudflare. This local/dev service rejects
  non-loopback database hosts; production non-loopback Postgres wiring remains pending and must
  require TLS explicitly (`sslmode=require` or `verify-full`) or use a TLS proxy because pinned
  `pg` defaults to `sslmode=prefer`, which can fall back to plaintext if the server declines
  TLS.
