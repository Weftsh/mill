-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Lease-bound worker job payload metadata and atomic budget reservation link
-- (ADR-0024, TRD-04, TRD-11).
--
-- Metadata only by schema contract: no transcript, diff, log, prompt, session-content
-- or secret-value columns. Model chains hold provider/model names only; secret
-- references stay names resolved on the worker, never values. `0007` is reserved by
-- the GitHub App onboarding branch; this migration intentionally follows `0006`.

BEGIN;

-- Ordered provider/model chain for a queued job. Positions are 0..63 and the primary
-- key covers ordered lookup by (workspace, project, job). Deterministic script stages
-- carry no rows; model-calling stages require a non-empty chain (checked in Blood and
-- re-verified before claiming; the schema keeps rows bounded and control-free).
CREATE TABLE job_model_chain (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    job_id text NOT NULL,
    position smallint NOT NULL CHECK (position BETWEEN 0 AND 63),
    provider text NOT NULL CHECK (length(provider) BETWEEN 1 AND 128 AND provider !~ '[[:cntrl:]]'),
    model text NOT NULL CHECK (length(model) BETWEEN 1 AND 256 AND model !~ '[[:cntrl:]]'),
    PRIMARY KEY (workspace_id, project_id, job_id, position),
    FOREIGN KEY (workspace_id, project_id, job_id)
        REFERENCES job (workspace_id, project_id, id) ON DELETE CASCADE
);

CREATE INDEX job_model_chain_job_idx
    ON job_model_chain (workspace_id, project_id, job_id, position);

-- Per-job environment selection and exact budget estimate reserved at claim time.
-- `budget_reserve_micro_usd` is nullable because older/unprepared jobs fail closed at
-- claim instead of receiving a default amount; `max_tokens`/`max_time_seconds` are
-- reused from 0001.
ALTER TABLE job
    ADD COLUMN environment_name text
        CHECK (environment_name IS NULL OR (length(environment_name) BETWEEN 1 AND 200 AND environment_name !~ '[[:cntrl:]]')),
    ADD COLUMN budget_reserve_micro_usd bigint
        CHECK (budget_reserve_micro_usd IS NULL OR (budget_reserve_micro_usd > 0 AND budget_reserve_micro_usd <= 9223372036854775807));

-- Link an active or ended lease to the exact budget reservation created for its claim.
-- The composite FK keeps the reservation in the same workspace/project as the lease;
-- the partial unique index guarantees one lease per reservation. Deleting a referenced
-- reservation is restricted so budget history cannot disappear under a lease.
ALTER TABLE lease
    ADD COLUMN budget_reservation_id bigint
        CHECK (budget_reservation_id IS NULL OR budget_reservation_id > 0),
    ADD CONSTRAINT lease_budget_reservation_fk
        FOREIGN KEY (workspace_id, project_id, budget_reservation_id)
        REFERENCES budget_reservation (workspace_id, project_id, id) ON DELETE RESTRICT;

CREATE UNIQUE INDEX lease_budget_reservation_unique_idx
    ON lease (workspace_id, project_id, budget_reservation_id)
    WHERE budget_reservation_id IS NOT NULL;

-- A job may have at most one open reservation at a time (requeue/retry must not
-- duplicate an open reservation); closed/settled history and job-less reservations
-- are unaffected by the partial predicate.
CREATE UNIQUE INDEX budget_reservation_one_open_per_job_idx
    ON budget_reservation (workspace_id, project_id, job_id)
    WHERE state = 'open' AND job_id IS NOT NULL;

COMMIT;
