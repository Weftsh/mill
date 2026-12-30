-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Control-plane Postgres schema (ADR-0009, ADR-0001, TRD-03, TRD-08, TRD-11).
--
-- Metadata only by schema contract: no transcript, diff, log, prompt or
-- session-content columns and no secret-value columns. Names, references and
-- configured booleans only. Column-name checks are not a proof about values;
-- the store layer must validate JSONB metadata and reject secret values.
-- Money is bigint micro-USD; timestamps are timestamptz. Future changes use
-- expand/contract migrations (TRD-09).

BEGIN;

CREATE TABLE workspace (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 128),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    slug text UNIQUE CHECK (slug IS NULL OR length(slug) BETWEEN 1 AND 128),
    plan text NOT NULL DEFAULT 'self_host'
        CHECK (plan IN ('hosted', 'self_host', 'enterprise')),
    build_token_configured boolean NOT NULL DEFAULT false,
    build_token_ref text CHECK (build_token_ref IS NULL OR length(build_token_ref) BETWEEN 1 AND 256),
    qa_token_configured boolean NOT NULL DEFAULT false,
    qa_token_ref text CHECK (qa_token_ref IS NULL OR length(qa_token_ref) BETWEEN 1 AND 256),
    review_token_configured boolean NOT NULL DEFAULT false,
    review_token_ref text CHECK (review_token_ref IS NULL OR length(review_token_ref) BETWEEN 1 AND 256),
    merge_token_configured boolean NOT NULL DEFAULT false,
    merge_token_ref text CHECK (merge_token_ref IS NULL OR length(merge_token_ref) BETWEEN 1 AND 256),
    ops_token_configured boolean NOT NULL DEFAULT false,
    ops_token_ref text CHECK (ops_token_ref IS NULL OR length(ops_token_ref) BETWEEN 1 AND 256),
    settings jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE project (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 128),
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    daily_soft_micro_usd bigint CHECK (daily_soft_micro_usd IS NULL OR daily_soft_micro_usd >= 0),
    daily_hard_micro_usd bigint CHECK (daily_hard_micro_usd IS NULL OR daily_hard_micro_usd >= 0),
    monthly_soft_micro_usd bigint CHECK (monthly_soft_micro_usd IS NULL OR monthly_soft_micro_usd >= 0),
    monthly_hard_micro_usd bigint CHECK (monthly_hard_micro_usd IS NULL OR monthly_hard_micro_usd >= 0),
    timezone text NOT NULL DEFAULT 'UTC' CHECK (length(timezone) BETWEEN 1 AND 64),
    model_credential_refs jsonb NOT NULL DEFAULT '{}'::jsonb,
    hard_cap_backstop_mode text
        CHECK (hard_cap_backstop_mode IS NULL OR hard_cap_backstop_mode IN ('provider_cap', 'dedicated_key')),
    hard_cap_backstop_ref text CHECK (hard_cap_backstop_ref IS NULL OR length(hard_cap_backstop_ref) BETWEEN 1 AND 256),
    slack_channel text,
    posthog_connection_id text,
    scoreboard_daily boolean NOT NULL DEFAULT false,
    scoreboard_weekly boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, name),
    CHECK (daily_soft_micro_usd IS NULL OR daily_hard_micro_usd IS NULL OR daily_soft_micro_usd <= daily_hard_micro_usd),
    CHECK (monthly_soft_micro_usd IS NULL OR monthly_hard_micro_usd IS NULL OR monthly_soft_micro_usd <= monthly_hard_micro_usd)
);

CREATE INDEX project_workspace_idx ON project (workspace_id);

CREATE TABLE repository (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 128),
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    github_repo_id bigint CHECK (github_repo_id IS NULL OR github_repo_id > 0),
    full_name text NOT NULL CHECK (full_name ~ '^[^/[:space:]]+/[^/[:space:]]+$'),
    default_branch text NOT NULL DEFAULT 'main' CHECK (length(default_branch) BETWEEN 1 AND 200),
    installation_id text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, full_name),
    UNIQUE (workspace_id, github_repo_id)
);

CREATE TABLE project_repo (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, repo_id),
    UNIQUE (workspace_id, project_id, repo_id),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE CASCADE
);

CREATE INDEX project_repo_project_idx ON project_repo (workspace_id, project_id);

CREATE TABLE release (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 128),
    version text NOT NULL UNIQUE CHECK (length(version) BETWEEN 1 AND 128),
    channel text NOT NULL CHECK (channel IN ('canary', 'stable')),
    manifest_sha256 text NOT NULL CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    opencode_image text NOT NULL,
    worker_version text NOT NULL,
    min_compatible_version text,
    changelog text,
    signature text,
    published_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE server (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 128),
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    status text NOT NULL DEFAULT 'offline'
        CHECK (status IN ('ready', 'offline', 'draining', 'error', 'needs_attention')),
    channel text NOT NULL DEFAULT 'stable' CHECK (channel IN ('canary', 'stable')),
    delivery_mode text NOT NULL DEFAULT 'automatic'
        CHECK (delivery_mode IN ('automatic', 'approve')),
    worker_version text,
    opencode_image text,
    current_release_id text REFERENCES release (id),
    previous_release_id text REFERENCES release (id),
    current_version text,
    previous_version text,
    total_slots integer NOT NULL DEFAULT 1 CHECK (total_slots >= 0),
    leased_slots integer NOT NULL DEFAULT 0 CHECK (leased_slots >= 0),
    reserved_slots integer NOT NULL DEFAULT 0 CHECK (reserved_slots >= 0),
    last_heartbeat_at timestamptz,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, name)
);

CREATE TABLE server_release (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    server_id text NOT NULL,
    release_id text NOT NULL REFERENCES release (id) ON DELETE RESTRICT,
    channel text NOT NULL CHECK (channel IN ('canary', 'stable')),
    delivery_mode text NOT NULL CHECK (delivery_mode IN ('automatic', 'approve')),
    status text NOT NULL
        CHECK (status IN ('pending', 'offered', 'staged', 'active', 'previous', 'failed', 'rolled_back')),
    current_version text,
    previous_version text,
    offered_at timestamptz,
    staged_at timestamptz,
    activated_at timestamptz,
    failed_at timestamptz,
    error_class text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, server_id) REFERENCES server (workspace_id, id) ON DELETE CASCADE
);

CREATE INDEX server_release_server_idx ON server_release (workspace_id, server_id, created_at DESC);
CREATE UNIQUE INDEX server_release_one_active_idx ON server_release (workspace_id, server_id) WHERE status = 'active';

CREATE TABLE job (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 128),
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    job_key text NOT NULL CHECK (length(job_key) BETWEEN 1 AND 1024),
    kind text NOT NULL CHECK (kind IN ('issue', 'pr', 'schedule')),
    number integer CHECK (number IS NULL OR number >= 1),
    stage text NOT NULL CHECK (length(stage) BETWEEN 1 AND 128),
    head_sha text CHECK (head_sha IS NULL OR head_sha ~ '^[0-9a-f]{40}$'),
    schedule_slot text CHECK (schedule_slot IS NULL OR length(schedule_slot) BETWEEN 1 AND 128),
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'leased', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'skipped', 'environment_failed')),
    priority text NOT NULL DEFAULT 'normal' CHECK (priority IN ('normal', 'urgent')),
    hold boolean NOT NULL DEFAULT false,
    delivery_id text CHECK (delivery_id IS NULL OR length(delivery_id) BETWEEN 1 AND 512),
    release_version text,
    model text,
    provider text,
    error_class text,
    failover_count integer NOT NULL DEFAULT 0 CHECK (failover_count >= 0),
    requeue_count integer NOT NULL DEFAULT 0 CHECK (requeue_count BETWEEN 0 AND 1),
    max_tokens integer CHECK (max_tokens IS NULL OR max_tokens > 0),
    max_time_seconds integer CHECK (max_time_seconds IS NULL OR max_time_seconds > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    queued_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, project_id, id),
    UNIQUE (workspace_id, project_id, repo_id, id),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE RESTRICT,
    CHECK (
        (kind IN ('issue', 'pr') AND number IS NOT NULL)
        OR (kind = 'schedule' AND number IS NULL AND schedule_slot IS NOT NULL)
    ),
    CHECK (kind <> 'pr' OR head_sha IS NOT NULL)
);

CREATE UNIQUE INDEX job_one_active_per_key_idx ON job (workspace_id, job_key) WHERE state IN ('queued', 'leased', 'running');
CREATE INDEX job_workspace_project_state_idx ON job (workspace_id, project_id, state);
CREATE INDEX job_issue_order_idx ON job (workspace_id, repo_id, kind, number, created_at, id) WHERE kind IN ('issue', 'pr');
CREATE INDEX job_delivery_idx ON job (workspace_id, delivery_id) WHERE delivery_id IS NOT NULL;
CREATE INDEX job_repo_state_idx ON job (workspace_id, repo_id, state);

-- New repo-scoped rows must name the repository's current owning project.
-- Rows bound to a historical job (job_id IS NOT NULL) keep the job's captured
-- project after a repo move; the composite job FK validates their scope.
-- FOR SHARE serializes a concurrent project_repo move against this check.
CREATE FUNCTION require_current_project_repo_mapping() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_workspace text := to_jsonb(NEW)->>'workspace_id';
    v_project text := to_jsonb(NEW)->>'project_id';
    v_repo text := to_jsonb(NEW)->>TG_ARGV[0];
    v_job text := NULL;
BEGIN
    IF TG_NARGS > 1 THEN
        v_job := to_jsonb(NEW)->>TG_ARGV[1];
    END IF;
    IF v_job IS NOT NULL THEN
        RETURN NEW;
    END IF;
    IF v_workspace IS NULL OR v_project IS NULL OR v_repo IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM 1 FROM project_repo pr
    WHERE pr.workspace_id = v_workspace
      AND pr.project_id = v_project
      AND pr.repo_id = v_repo
    FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'project % does not currently own repo % in workspace %',
            v_project, v_repo, v_workspace
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER job_require_current_project_repo_trg
BEFORE INSERT OR UPDATE OF workspace_id, project_id, repo_id ON job
FOR EACH ROW EXECUTE FUNCTION require_current_project_repo_mapping('repo_id');

CREATE TABLE delivery (
    delivery_id text NOT NULL CHECK (length(delivery_id) BETWEEN 1 AND 512),
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    project_id text,
    repository_id text,
    source text NOT NULL CHECK (source IN ('github', 'posthog', 'cron', 'manual')),
    event_kind text,
    event_key text,
    payload_sha256 text CHECK (payload_sha256 IS NULL OR payload_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL DEFAULT 'received'
        CHECK (status IN ('received', 'processed', 'ignored', 'rejected')),
    job_id text,
    received_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz,
    PRIMARY KEY (workspace_id, delivery_id),
    CHECK (repository_id IS NULL OR project_id IS NOT NULL),
    CHECK (job_id IS NULL OR (project_id IS NOT NULL AND repository_id IS NOT NULL)),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, repository_id) REFERENCES repository (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, project_id, repository_id, job_id)
        REFERENCES job (workspace_id, project_id, repo_id, id)
        ON DELETE SET NULL (job_id)
);

CREATE INDEX delivery_workspace_received_idx ON delivery (workspace_id, received_at DESC);
CREATE INDEX delivery_job_idx ON delivery (job_id) WHERE job_id IS NOT NULL;

CREATE TRIGGER delivery_require_current_project_repo_trg
BEFORE INSERT OR UPDATE OF workspace_id, project_id, repository_id, job_id ON delivery
FOR EACH ROW EXECUTE FUNCTION require_current_project_repo_mapping('repository_id', 'job_id');

CREATE TABLE job_attempt (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    job_id text NOT NULL,
    attempt integer NOT NULL CHECK (attempt >= 1),
    state text NOT NULL
        CHECK (state IN ('leased', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled', 'skipped', 'environment_failed')),
    server_id text,
    worker_id text,
    provider text,
    model text,
    release_version text,
    error_class text,
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_id, attempt),
    FOREIGN KEY (workspace_id, project_id, repo_id, job_id)
        REFERENCES job (workspace_id, project_id, repo_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (workspace_id, server_id) REFERENCES server (workspace_id, id) ON DELETE RESTRICT
);

CREATE INDEX job_attempt_job_idx ON job_attempt (job_id, attempt);
CREATE INDEX job_attempt_workspace_state_idx ON job_attempt (workspace_id, state);

CREATE TABLE job_usage (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL,
    attempt integer NOT NULL CHECK (attempt >= 1),
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    stage text NOT NULL CHECK (length(stage) BETWEEN 1 AND 128),
    model text NOT NULL CHECK (length(model) BETWEEN 1 AND 256),
    input_tokens bigint NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    cached_tokens bigint NOT NULL DEFAULT 0 CHECK (cached_tokens >= 0),
    output_tokens bigint NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    est_cost_micro_usd bigint NOT NULL DEFAULT 0 CHECK (est_cost_micro_usd >= 0),
    billing_kind text NOT NULL CHECK (billing_kind IN ('api', 'subscription', 'gateway', 'local_cli', 'free', 'estimated')),
    price_table_version text NOT NULL CHECK (length(price_table_version) BETWEEN 1 AND 128),
    estimated boolean NOT NULL DEFAULT false,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, attempt, model),
    FOREIGN KEY (workspace_id, project_id, repo_id, run_id)
        REFERENCES job (workspace_id, project_id, repo_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE RESTRICT,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE RESTRICT
);

CREATE INDEX job_usage_project_time_idx ON job_usage (workspace_id, project_id, recorded_at DESC);

CREATE TABLE lease (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    job_id text NOT NULL,
    attempt integer NOT NULL CHECK (attempt >= 1),
    server_id text NOT NULL,
    worker_id text,
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'released', 'expired')),
    acquired_at timestamptz NOT NULL DEFAULT now(),
    heartbeat_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    released_at timestamptz,
    expired_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (expires_at > acquired_at),
    CHECK (
        (state = 'active' AND released_at IS NULL AND expired_at IS NULL)
        OR (state = 'released' AND released_at IS NOT NULL AND expired_at IS NULL)
        OR (state = 'expired' AND expired_at IS NOT NULL AND released_at IS NULL)
    ),
    FOREIGN KEY (workspace_id, project_id, job_id)
        REFERENCES job (workspace_id, project_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, server_id) REFERENCES server (workspace_id, id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX lease_one_active_per_job_idx ON lease (workspace_id, job_id) WHERE state = 'active';
CREATE INDEX lease_server_active_idx ON lease (workspace_id, server_id, state);
CREATE INDEX lease_expiry_idx ON lease (state, expires_at) WHERE state = 'active';

CREATE TABLE outbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    project_id text,
    aggregate_type text NOT NULL CHECK (length(aggregate_type) BETWEEN 1 AND 64),
    aggregate_id text NOT NULL CHECK (length(aggregate_id) BETWEEN 1 AND 128),
    event_type text NOT NULL CHECK (length(event_type) BETWEEN 1 AND 128),
    event_key text UNIQUE,
    ordering_key text,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    dispatched_at timestamptz,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error_class text,
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE
);

CREATE INDEX outbox_pending_order_idx ON outbox (ordering_key, id) WHERE dispatched_at IS NULL;
CREATE INDEX outbox_workspace_pending_idx ON outbox (workspace_id, created_at) WHERE dispatched_at IS NULL;

CREATE TABLE failover_event (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    job_id text NOT NULL,
    attempt integer NOT NULL CHECK (attempt >= 1),
    from_provider text,
    from_model text,
    to_provider text,
    to_model text,
    reason_class text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, project_id, job_id)
        REFERENCES job (workspace_id, project_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE
);

CREATE INDEX failover_event_job_idx ON failover_event (job_id, created_at);

CREATE TABLE provider_cooldown (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    provider text NOT NULL CHECK (length(provider) BETWEEN 1 AND 128),
    model text,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'active', 'cleared')),
    reason_class text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    ends_at timestamptz NOT NULL,
    probe_claimed_at timestamptz,
    cleared_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (ends_at > started_at),
    CHECK (state <> 'cleared' OR cleared_at IS NOT NULL),
    UNIQUE NULLS NOT DISTINCT (workspace_id, provider, model)
);

CREATE INDEX provider_cooldown_active_idx ON provider_cooldown (workspace_id, state, ends_at);

CREATE TABLE job_checkpoint_meta (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    job_id text NOT NULL,
    attempt integer NOT NULL CHECK (attempt >= 1),
    checkpoint_seq integer NOT NULL DEFAULT 1 CHECK (checkpoint_seq >= 1),
    server_id text,
    location_ref text NOT NULL CHECK (length(location_ref) BETWEEN 1 AND 512),
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_id, attempt, checkpoint_seq),
    FOREIGN KEY (workspace_id, project_id, job_id)
        REFERENCES job (workspace_id, project_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, server_id) REFERENCES server (workspace_id, id) ON DELETE RESTRICT
);

CREATE TABLE posthog_project_mapping (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    posthog_host text NOT NULL,
    posthog_project_id text NOT NULL,
    api_key_ref text,
    webhook_secret_ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, posthog_project_id),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE
);

CREATE INDEX posthog_project_mapping_lookup_idx ON posthog_project_mapping (workspace_id, posthog_project_id);

CREATE TABLE posthog_issue_mapping (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    mapping_key text NOT NULL CHECK (length(mapping_key) BETWEEN 1 AND 512),
    posthog_issue_id text NOT NULL,
    github_issue_number integer CHECK (github_issue_number IS NULL OR github_issue_number >= 1),
    delivery_id text,
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'batched', 'closed', 'reverted')),
    last_github_update_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, project_id, mapping_key),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE CASCADE
);

CREATE INDEX posthog_issue_mapping_issue_idx
    ON posthog_issue_mapping (workspace_id, repo_id, github_issue_number)
    WHERE github_issue_number IS NOT NULL;

CREATE TRIGGER posthog_issue_mapping_require_current_project_repo_trg
BEFORE INSERT OR UPDATE OF workspace_id, project_id, repo_id ON posthog_issue_mapping
FOR EACH ROW EXECUTE FUNCTION require_current_project_repo_mapping('repo_id');

CREATE TABLE repo_environment_meta (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    profile_hash text CHECK (profile_hash IS NULL OR profile_hash ~ '^[0-9a-f]{64}$'),
    profile_version text,
    last_test_status text
        CHECK (last_test_status IS NULL OR last_test_status IN ('passed', 'failed', 'running', 'not_tested')),
    last_test_at timestamptz,
    error_class text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, repo_id),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE CASCADE
);

CREATE TRIGGER repo_environment_meta_require_current_project_repo_trg
BEFORE INSERT OR UPDATE OF workspace_id, project_id, repo_id ON repo_environment_meta
FOR EACH ROW EXECUTE FUNCTION require_current_project_repo_mapping('repo_id');

CREATE TABLE setup_run_meta (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    job_id text,
    server_id text,
    attempt integer CHECK (attempt IS NULL OR attempt >= 1),
    purpose text NOT NULL DEFAULT 'setup'
        CHECK (purpose IN ('setup', 'startup', 'healthcheck', 'environment_test')),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'timed_out', 'cancelled')),
    exit_code integer,
    error_class text,
    duration_ms bigint CHECK (duration_ms IS NULL OR duration_ms >= 0),
    profile_hash text CHECK (profile_hash IS NULL OR profile_hash ~ '^[0-9a-f]{64}$'),
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, project_id, repo_id, job_id)
        REFERENCES job (workspace_id, project_id, repo_id, id)
        ON DELETE SET NULL (job_id),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, server_id) REFERENCES server (workspace_id, id) ON DELETE RESTRICT
);

CREATE INDEX setup_run_meta_repo_idx ON setup_run_meta (workspace_id, repo_id, created_at DESC);

CREATE TRIGGER setup_run_meta_require_current_project_repo_trg
BEFORE INSERT OR UPDATE OF workspace_id, project_id, repo_id, job_id ON setup_run_meta
FOR EACH ROW EXECUTE FUNCTION require_current_project_repo_mapping('repo_id', 'job_id');

COMMIT;
