-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Budget periods, reservations and persistent usage ledger (TRD-11, ADR-0001, ADR-0009).
--
-- Metadata only by schema contract: no transcript, diff, log, prompt or session-content
-- columns and no secret-value columns. Money is bigint micro-USD; timestamps are timestamptz.
-- Usage pricing fields pin the price table version and its integer rates per million tokens
-- for each `(run_id, attempt, model)` row. Attribution fields are immutable after insert.

BEGIN;

ALTER TABLE project
    ADD COLUMN budget_margin_micro_usd bigint NOT NULL DEFAULT 0
        CHECK (budget_margin_micro_usd >= 0),
    ADD COLUMN hard_cap_backstop_cap_micro_usd bigint
        CHECK (hard_cap_backstop_cap_micro_usd IS NULL OR hard_cap_backstop_cap_micro_usd >= 0);

-- One current period row per project and window. `period_start` is the local date in the
-- project's timezone; the store advances it on rollover/reset while carrying reserved funds.
CREATE TABLE budget_period (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    window_kind text NOT NULL CHECK (window_kind IN ('daily', 'monthly')),
    period_start date NOT NULL,
    soft_cap_micro_usd bigint CHECK (soft_cap_micro_usd IS NULL OR soft_cap_micro_usd >= 0),
    hard_cap_micro_usd bigint CHECK (hard_cap_micro_usd IS NULL OR hard_cap_micro_usd >= 0),
    reserved_micro_usd bigint NOT NULL DEFAULT 0 CHECK (reserved_micro_usd >= 0),
    spent_micro_usd bigint NOT NULL DEFAULT 0 CHECK (spent_micro_usd >= 0),
    overrun_micro_usd bigint NOT NULL DEFAULT 0 CHECK (overrun_micro_usd >= 0),
    has_estimated boolean NOT NULL DEFAULT false,
    hard_stop boolean NOT NULL DEFAULT false,
    gate text NOT NULL DEFAULT 'clear' CHECK (gate IN ('clear', 'paused', 'acked')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, window_kind),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    CHECK (soft_cap_micro_usd IS NULL OR hard_cap_micro_usd IS NULL OR soft_cap_micro_usd <= hard_cap_micro_usd),
    CHECK (overrun_micro_usd <= spent_micro_usd)
);

CREATE INDEX budget_period_lookup_idx ON budget_period (workspace_id, project_id, window_kind);

-- A reservation is tied to one project (and optionally one of its captured jobs) and settles
-- exactly once from open to closed (remainder released) or settled (remainder charged as
-- estimated spend). amount/recorded/remaining are all integer micro-USD.
CREATE TABLE budget_reservation (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    job_id text,
    amount_micro_usd bigint NOT NULL CHECK (amount_micro_usd > 0),
    remaining_micro_usd bigint NOT NULL CHECK (remaining_micro_usd >= 0),
    recorded_micro_usd bigint NOT NULL DEFAULT 0 CHECK (recorded_micro_usd >= 0),
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed', 'settled')),
    estimated boolean NOT NULL DEFAULT false,
    closed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, project_id, id),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, project_id, job_id)
        REFERENCES job (workspace_id, project_id, id) ON DELETE RESTRICT,
    CHECK (remaining_micro_usd <= amount_micro_usd),
    CHECK (
        (state = 'open' AND closed_at IS NULL AND estimated = false)
        OR (state = 'closed' AND closed_at IS NOT NULL AND estimated = false)
        OR (state = 'settled' AND closed_at IS NOT NULL AND estimated = true)
    )
);

CREATE INDEX budget_reservation_open_idx
    ON budget_reservation (workspace_id, project_id, state)
    WHERE state = 'open';
CREATE INDEX budget_reservation_job_idx
    ON budget_reservation (workspace_id, project_id, job_id)
    WHERE job_id IS NOT NULL;

-- Persistent usage ledger extensions: monotonic report sequence and pinned price table rates.
ALTER TABLE job_usage
    ADD COLUMN report_seq bigint NOT NULL DEFAULT 0 CHECK (report_seq >= 0),
    ADD COLUMN input_rate_per_million bigint NOT NULL DEFAULT 0 CHECK (input_rate_per_million >= 0),
    ADD COLUMN cached_rate_per_million bigint NOT NULL DEFAULT 0 CHECK (cached_rate_per_million >= 0),
    ADD COLUMN output_rate_per_million bigint NOT NULL DEFAULT 0 CHECK (output_rate_per_million >= 0);

ALTER TABLE job_usage DROP CONSTRAINT job_usage_billing_kind_check;
ALTER TABLE job_usage ADD CONSTRAINT job_usage_billing_kind_check
    CHECK (billing_kind IN ('api', 'subscription', 'gateway', 'local_cli', 'free', 'estimated', 'unknown'));

-- report_seq 0 is reserved for a reservation-estimate placeholder: estimated, zero tokens and
-- zero pinned rates. Real reports (estimated or not) carry a positive monotonic sequence.
ALTER TABLE job_usage ADD CONSTRAINT job_usage_placeholder_shape_check
    CHECK (
        report_seq > 0
        OR (
            estimated
            AND input_tokens = 0
            AND cached_tokens = 0
            AND output_tokens = 0
            AND input_rate_per_million = 0
            AND cached_rate_per_million = 0
            AND output_rate_per_million = 0
        )
    );

-- Attributed identity and attribution columns never change on replacement or repo moves.
CREATE FUNCTION reject_job_usage_attribution_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.run_id IS DISTINCT FROM OLD.run_id
        OR NEW.attempt IS DISTINCT FROM OLD.attempt
        OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
        OR NEW.project_id IS DISTINCT FROM OLD.project_id
        OR NEW.repo_id IS DISTINCT FROM OLD.repo_id
        OR NEW.stage IS DISTINCT FROM OLD.stage
        OR NEW.model IS DISTINCT FROM OLD.model THEN
        RAISE EXCEPTION 'job_usage attribution and key fields are immutable'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER job_usage_immutable_attribution_trg
BEFORE UPDATE OF run_id, attempt, workspace_id, project_id, repo_id, stage, model ON job_usage
FOR EACH ROW EXECUTE FUNCTION reject_job_usage_attribution_change();

CREATE INDEX job_usage_project_run_idx
    ON job_usage (workspace_id, project_id, run_id, attempt);

COMMIT;
