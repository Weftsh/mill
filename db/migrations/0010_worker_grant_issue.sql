-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Durable replay/issue ledger for lease-bound GitHub App grant metadata (ADR-0027, TRD-08).
--
-- Metadata only by schema contract: which role app, installation, repository and permissions
-- were named for one lease, and the expiry ceiling. No token, JWT, key material, signing or
-- secret reference, or request body is stored; nothing is minted. A lease row is one job
-- attempt, so at most one issue row exists per attempt and replays return it unchanged.

BEGIN;

ALTER TABLE lease
    ADD CONSTRAINT lease_workspace_project_job_id_unique
        UNIQUE (workspace_id, project_id, job_id, id);

CREATE TABLE github_app_grant_issue (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    job_id text NOT NULL,
    lease_id bigint NOT NULL CHECK (lease_id > 0),
    attempt integer NOT NULL CHECK (attempt >= 1),
    server_id text NOT NULL,
    worker_id text NOT NULL CHECK (length(worker_id) BETWEEN 1 AND 128),
    role text NOT NULL CHECK (role IN ('build', 'qa', 'review', 'merge', 'ops')),
    app_id bigint NOT NULL CHECK (app_id > 0),
    installation_id bigint NOT NULL CHECK (installation_id > 0),
    repo_full_name text NOT NULL CHECK (length(repo_full_name) BETWEEN 3 AND 140),
    permissions text NOT NULL CHECK (length(permissions) BETWEEN 1 AND 512),
    issued_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    CHECK (expires_at > issued_at AND expires_at <= issued_at + interval '1 hour'),
    PRIMARY KEY (workspace_id, lease_id),
    FOREIGN KEY (workspace_id, project_id, job_id, lease_id)
        REFERENCES lease (workspace_id, project_id, job_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, server_id) REFERENCES server (workspace_id, id) ON DELETE CASCADE
);

COMMIT;
