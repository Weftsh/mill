-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Hosted Stripe billing metadata (ADR-0014, TRD-11, PRD-37).
--
-- Metadata only by schema contract: no card data, email, customer name, raw
-- webhook body, payload, signature header or secret-value columns. Stripe
-- object identifiers, plan/quantity/status and timestamps only. Idempotency is
-- keyed by the Stripe event id; no raw event payload is retained.

BEGIN;

CREATE TABLE workspace_billing (
    workspace_id text PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    stripe_customer_id text UNIQUE
        CHECK (stripe_customer_id IS NULL OR stripe_customer_id ~ '^[A-Za-z0-9_.-]{1,128}$'),
    stripe_subscription_id text UNIQUE
        CHECK (stripe_subscription_id IS NULL OR stripe_subscription_id ~ '^[A-Za-z0-9_.-]{1,128}$'),
    plan text NOT NULL DEFAULT 'hosted'
        CHECK (plan IN ('hosted', 'self_host', 'enterprise')),
    server_quantity integer NOT NULL DEFAULT 1
        CHECK (server_quantity BETWEEN 1 AND 100000),
    status text NOT NULL DEFAULT 'incomplete'
        CHECK (status IN ('active', 'past_due', 'canceled', 'incomplete')),
    current_period_end timestamptz,
    cancel_at_period_end boolean NOT NULL DEFAULT false,
    last_event_created bigint NOT NULL CHECK (last_event_created >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE stripe_webhook_event (
    event_id text PRIMARY KEY
        CHECK (event_id ~ '^[A-Za-z0-9_.-]{1,128}$'),
    type text NOT NULL
        CHECK (type ~ '^[a-z][a-z0-9_.]{0,127}$'),
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    stripe_customer_id text
        CHECK (stripe_customer_id IS NULL OR stripe_customer_id ~ '^[A-Za-z0-9_.-]{1,128}$'),
    stripe_subscription_id text
        CHECK (stripe_subscription_id IS NULL OR stripe_subscription_id ~ '^[A-Za-z0-9_.-]{1,128}$'),
    object_id text NOT NULL
        CHECK (object_id ~ '^[A-Za-z0-9_.-]{1,128}$'),
    status text NOT NULL
        CHECK (status IN ('active', 'past_due', 'canceled', 'incomplete')),
    event_created bigint NOT NULL CHECK (event_created >= 0),
    processed_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX stripe_webhook_event_workspace_idx ON stripe_webhook_event (workspace_id, processed_at DESC);

COMMIT;
