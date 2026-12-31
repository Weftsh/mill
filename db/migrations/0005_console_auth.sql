-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Hosted console GitHub OAuth login metadata (ADR-0015, TRD-03, TRD-08).
--
-- Metadata only by schema contract: no email, avatar, OAuth access token, raw
-- session token, secret or cookie value columns. Sessions and single-use OAuth
-- state nonces are stored only as keyed HMAC-SHA256 hex digests; the raw values
-- live only in HttpOnly cookies and request memory. Workspace membership is a
-- composite-tenant relationship (workspace_id, github_user_id) with role.

BEGIN;

CREATE TABLE console_user (
    github_user_id bigint PRIMARY KEY CHECK (github_user_id > 0),
    login text NOT NULL
        CHECK (login ~ '^[A-Za-z0-9]([A-Za-z0-9-]{0,37}[A-Za-z0-9])?$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE console_login_nonce (
    nonce_digest text PRIMARY KEY CHECK (nonce_digest ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    CHECK (expires_at > created_at)
);

CREATE INDEX console_login_nonce_expiry_idx ON console_login_nonce (expires_at);

CREATE TABLE console_login_session (
    session_digest text PRIMARY KEY CHECK (session_digest ~ '^[0-9a-f]{64}$'),
    github_user_id bigint NOT NULL REFERENCES console_user (github_user_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    last_seen_at timestamptz,
    CHECK (expires_at > created_at)
);

CREATE INDEX console_login_session_user_idx
    ON console_login_session (github_user_id, expires_at DESC)
    WHERE revoked_at IS NULL;

CREATE TABLE workspace_member (
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    github_user_id bigint NOT NULL REFERENCES console_user (github_user_id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('owner', 'admin', 'member')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, github_user_id)
);

CREATE INDEX workspace_member_user_idx ON workspace_member (github_user_id, workspace_id);

COMMIT;
