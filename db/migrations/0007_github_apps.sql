-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Metadata-only GitHub App onboarding registry and install state (ADR-0019, TRD-03, TRD-08).
--
-- Metadata only: no GitHub App private key/PEM, client secret, webhook secret value, JWT,
-- installation token, TOTP/state value or cookie value columns. Secret-store/KMS references are
-- names only (`kms://...` or `secret-ref://...`) in `*_ref` columns. Install state is stored
-- only as a keyed HMAC-SHA256 hex digest with a short expiry.
--
-- `github_role_app.installation_id` is globally unique (partial unique index): one GitHub App
-- installation belongs to one workspace and one role. Two workspaces or roles cannot claim the
-- same installation.

BEGIN;

CREATE TABLE github_role_app (
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('build', 'qa', 'review', 'merge', 'ops')),
    source text NOT NULL CHECK (source IN ('hosted', 'self_host')),
    app_id bigint NOT NULL CHECK (app_id > 0),
    app_slug text NOT NULL
        CHECK (app_slug ~ '^[a-z0-9]([a-z0-9-]{0,98}[a-z0-9])?$'),
    installation_id bigint CHECK (installation_id IS NULL OR installation_id > 0),
    installation_status text NOT NULL DEFAULT 'not_installed'
        CHECK (installation_status IN ('not_installed', 'installed', 'suspended', 'removed')),
    signing_key_ref text
        CHECK (
            signing_key_ref IS NULL OR (
                length(signing_key_ref) BETWEEN 1 AND 256
                AND (signing_key_ref LIKE 'kms://%' OR signing_key_ref LIKE 'secret-ref://%')
                AND signing_key_ref !~ '[[:space:]]'
                AND signing_key_ref !~ '[[:cntrl:]]'
            )
        ),
    webhook_secret_ref text
        CHECK (
            webhook_secret_ref IS NULL OR (
                length(webhook_secret_ref) BETWEEN 1 AND 256
                AND (webhook_secret_ref LIKE 'kms://%' OR webhook_secret_ref LIKE 'secret-ref://%')
                AND webhook_secret_ref !~ '[[:space:]]'
                AND webhook_secret_ref !~ '[[:cntrl:]]'
            )
        ),
    configured_at timestamptz NOT NULL DEFAULT now(),
    installed_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, role),
    CHECK (source <> 'self_host' OR signing_key_ref IS NOT NULL)
);

CREATE UNIQUE INDEX github_role_app_installation_unique_idx
    ON github_role_app (installation_id) WHERE installation_id IS NOT NULL;

CREATE INDEX github_role_app_workspace_app_idx
    ON github_role_app (workspace_id, app_id);

CREATE TABLE github_app_install_state (
    state_digest text PRIMARY KEY CHECK (state_digest ~ '^[0-9a-f]{64}$'),
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    github_user_id bigint NOT NULL REFERENCES console_user (github_user_id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('build', 'qa', 'review', 'merge', 'ops')),
    source text NOT NULL CHECK (source IN ('hosted', 'self_host')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    CHECK (expires_at > created_at)
);

CREATE INDEX github_app_install_state_workspace_user_expiry_idx
    ON github_app_install_state (workspace_id, github_user_id, expires_at);

COMMIT;
