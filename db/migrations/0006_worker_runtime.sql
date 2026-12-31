-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Worker runtime protocol metadata (ADR-0018, TRD-04, TRD-03).
--
-- Metadata only: no raw credential, bearer header, frame body, transcript, diff,
-- log or secret value columns. Workers authenticate with an HMAC-SHA256 digest
-- of a server-scoped credential; the raw credential never reaches Postgres or
-- logs. Capability rows report provider/model/environment/runtime readiness.

BEGIN;

ALTER TABLE server
    ADD COLUMN connect_digest text
        CHECK (connect_digest IS NULL OR connect_digest ~ '^[0-9a-f]{64}$'),
    ADD COLUMN connect_digest_issued_at timestamptz,
    ADD COLUMN connect_revoked_at timestamptz,
    ADD COLUMN connection_epoch bigint NOT NULL DEFAULT 0 CHECK (connection_epoch >= 0),
    ADD COLUMN runtime_supported boolean NOT NULL DEFAULT false,
    ADD COLUMN reported_cores integer CHECK (reported_cores IS NULL OR reported_cores >= 0),
    ADD COLUMN reported_mem_gb integer CHECK (reported_mem_gb IS NULL OR reported_mem_gb >= 0),
    ADD COLUMN reported_disk_gb integer CHECK (reported_disk_gb IS NULL OR reported_disk_gb >= 0);

CREATE UNIQUE INDEX server_connect_digest_unique_idx
    ON server (connect_digest) WHERE connect_digest IS NOT NULL;

CREATE TABLE server_capability (
    workspace_id text NOT NULL,
    server_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('provider', 'model', 'environment', 'runtime')),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200 AND name !~ '[[:cntrl:]]'),
    status text NOT NULL
        CHECK (status IN ('ready', 'not_installed', 'signed_out', 'rate_limited', 'unsupported')),
    reported_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, server_id, kind, name),
    FOREIGN KEY (workspace_id, server_id) REFERENCES server (workspace_id, id) ON DELETE CASCADE
);

CREATE INDEX server_capability_ready_idx
    ON server_capability (workspace_id, server_id, kind, name) WHERE status = 'ready';

ALTER TABLE job
    ADD COLUMN slot_weight integer NOT NULL DEFAULT 1
        CHECK (slot_weight BETWEEN 1 AND 1024);

ALTER TABLE lease
    ADD COLUMN slot_weight integer NOT NULL DEFAULT 1
        CHECK (slot_weight BETWEEN 1 AND 1024),
    ADD COLUMN acked_at timestamptz;

COMMIT;
