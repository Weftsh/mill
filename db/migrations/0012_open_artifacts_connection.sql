-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Metadata-only per-user Open Artifacts connection state (ADR-0042, INV-ART-1, TRD-03).
--
-- Connection metadata only: no daemon token, token digest, secret, local path, artifact id,
-- title, URL, file, comment or content column. A connection exists only for a current workspace
-- member through a composite tenant FK and cascades when the member or workspace is removed.
-- Status and the two opt-in keys are coherent by CHECK; revocation is terminal via trigger.

BEGIN;

CREATE TABLE open_artifacts_connection (
    connection_id text PRIMARY KEY
        CHECK (length(connection_id) BETWEEN 1 AND 128
            AND connection_id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'
            AND connection_id !~ '\.\.'),
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    github_user_id bigint NOT NULL CHECK (github_user_id > 0),
    status text NOT NULL DEFAULT 'not_connected'
        CHECK (status IN ('not_connected', 'host_ready', 'enabled', 'disabled', 'revoked')),
    control_plane_enabled boolean NOT NULL DEFAULT false,
    local_enrollment_present boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    enabled_at timestamptz,
    disabled_at timestamptz,
    revoked_at timestamptz,
    UNIQUE (workspace_id, github_user_id, connection_id),
    FOREIGN KEY (workspace_id, github_user_id)
        REFERENCES workspace_member (workspace_id, github_user_id)
        ON DELETE CASCADE,
    CHECK (updated_at >= created_at),
    CHECK (
        (status = 'not_connected'
            AND NOT control_plane_enabled AND NOT local_enrollment_present
            AND enabled_at IS NULL AND disabled_at IS NULL AND revoked_at IS NULL)
        OR (status = 'host_ready'
            AND NOT control_plane_enabled AND local_enrollment_present
            AND enabled_at IS NULL AND disabled_at IS NULL AND revoked_at IS NULL)
        OR (status = 'enabled'
            AND control_plane_enabled AND local_enrollment_present
            AND enabled_at IS NOT NULL AND disabled_at IS NULL AND revoked_at IS NULL)
        OR (status = 'disabled'
            AND NOT control_plane_enabled
            AND enabled_at IS NOT NULL AND disabled_at IS NOT NULL AND revoked_at IS NULL)
        OR (status = 'revoked'
            AND NOT control_plane_enabled AND NOT local_enrollment_present
            AND enabled_at IS NULL AND disabled_at IS NULL AND revoked_at IS NOT NULL)
    ),
    CHECK (enabled_at IS NULL OR enabled_at <= updated_at),
    CHECK (disabled_at IS NULL OR disabled_at <= updated_at),
    CHECK (revoked_at IS NULL OR revoked_at <= updated_at)
);

CREATE INDEX open_artifacts_connection_workspace_user_idx
    ON open_artifacts_connection (workspace_id, github_user_id, created_at, connection_id);

-- Revocation is terminal: no update may move a revoked row. Connection identity and creation
-- time are immutable as well; only lifecycle fields may change before revocation.
CREATE FUNCTION open_artifacts_connection_guard_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'revoked' THEN
        RAISE EXCEPTION 'revoked open artifacts connection is terminal'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.connection_id <> OLD.connection_id
        OR NEW.workspace_id <> OLD.workspace_id
        OR NEW.github_user_id <> OLD.github_user_id
        OR NEW.created_at <> OLD.created_at THEN
        RAISE EXCEPTION 'open artifacts connection identity is immutable'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER open_artifacts_connection_guard_update_trg
BEFORE UPDATE ON open_artifacts_connection
FOR EACH ROW EXECUTE FUNCTION open_artifacts_connection_guard_update();

COMMIT;
