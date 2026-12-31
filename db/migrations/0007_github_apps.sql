-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Metadata-only GitHub App onboarding registry and install state (ADR-0019, ADR-0021,
-- TRD-03, TRD-08).
--
-- Metadata only: no GitHub App private key/PEM, client secret, webhook secret value, JWT,
-- installation token, TOTP/state value or cookie value columns. Secret-store/KMS references are
-- names only (`kms://...` or `secret-ref://...`) in `*_ref` columns; the SQL checks are a
-- backstop for the canonical strict grammar in `src/github_app_credentials.blood`. Install
-- state is stored only as a keyed HMAC-SHA256 hex digest with a short expiry.
--
-- Verification semantics: callback `installation_id` values are unverified until a future
-- audited GitHub/KMS verification step confirms ownership. A callback therefore records only a
-- pending claim in `pending_installation_id` with `installation_status = 'pending_verification'`
-- and keeps `installation_id` (the verified/active binding) NULL. `pending_installation_id` is
-- NOT globally unique and does not hold the global unique claim; two workspaces may both record
-- pending claims without locking each other out. Only an active/verified `installation_id`
-- holds the global partial unique index (one workspace/role per installation), is grant-eligible
-- (`derive_grant` requires `installed`), and must never be overwritten by a pending callback.
--
-- App identities are distinct per workspace: `(workspace_id, app_id)` is unique. Hosted role
-- app IDs are repeated per workspace; within one workspace all role apps must have distinct
-- app IDs.

BEGIN;

CREATE TABLE github_role_app (
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('build', 'qa', 'review', 'merge', 'ops')),
    source text NOT NULL CHECK (source IN ('hosted', 'self_host')),
    app_id bigint NOT NULL CHECK (app_id > 0),
    app_slug text NOT NULL
        CHECK (app_slug ~ '^[a-z0-9]([a-z0-9-]{0,98}[a-z0-9])?$'),
    installation_id bigint CHECK (installation_id IS NULL OR installation_id > 0),
    pending_installation_id bigint CHECK (pending_installation_id IS NULL OR pending_installation_id > 0),
    installation_status text NOT NULL DEFAULT 'not_installed'
        CHECK (installation_status IN ('not_installed', 'pending_verification', 'installed', 'suspended', 'removed')),
    signing_key_ref text
        CHECK (
            signing_key_ref IS NULL OR (
                length(signing_key_ref) BETWEEN 1 AND 256
                AND signing_key_ref ~ '^(kms|secret-ref)://[A-Za-z0-9._/-]+$'
                AND signing_key_ref !~ ':///'
                AND signing_key_ref !~ '\.\.'
                AND signing_key_ref !~ '/\./'
                AND substring(signing_key_ref from position('://' in signing_key_ref) + 3 for 1) NOT IN ('/', '.')
                AND right(signing_key_ref, 1) NOT IN ('/', '.')
                AND position('//' in substring(signing_key_ref from position('://' in signing_key_ref) + 3)) = 0
                AND lower(signing_key_ref) !~ '(-----begin|-----end|eyj|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|sk_live_|rk_live_|akia|xoxb-|xoxp-)'
            )
        ),
    webhook_secret_ref text
        CHECK (
            webhook_secret_ref IS NULL OR (
                length(webhook_secret_ref) BETWEEN 1 AND 256
                AND webhook_secret_ref ~ '^(kms|secret-ref)://[A-Za-z0-9._/-]+$'
                AND webhook_secret_ref !~ ':///'
                AND webhook_secret_ref !~ '\.\.'
                AND webhook_secret_ref !~ '/\./'
                AND substring(webhook_secret_ref from position('://' in webhook_secret_ref) + 3 for 1) NOT IN ('/', '.')
                AND right(webhook_secret_ref, 1) NOT IN ('/', '.')
                AND position('//' in substring(webhook_secret_ref from position('://' in webhook_secret_ref) + 3)) = 0
                AND lower(webhook_secret_ref) !~ '(-----begin|-----end|eyj|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|sk_live_|rk_live_|akia|xoxb-|xoxp-)'
            )
        ),
    pending_claimed_at timestamptz,
    configured_at timestamptz NOT NULL DEFAULT now(),
    installed_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, role),
    CHECK (source <> 'self_host' OR signing_key_ref IS NOT NULL),
    CHECK ((installation_status = 'pending_verification') = (pending_installation_id IS NOT NULL)),
    CHECK (installation_status <> 'pending_verification' OR installation_id IS NULL),
    CHECK (installation_status IN ('installed', 'suspended', 'removed') OR installation_id IS NULL),
    CHECK (installation_status <> 'installed' OR installation_id IS NOT NULL)
);

CREATE UNIQUE INDEX github_role_app_installation_unique_idx
    ON github_role_app (installation_id) WHERE installation_id IS NOT NULL;

CREATE UNIQUE INDEX github_role_app_workspace_app_unique_idx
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
