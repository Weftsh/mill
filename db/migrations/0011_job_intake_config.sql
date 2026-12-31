-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Server-side job intake configuration (ADR-0028, TRD-06, TRD-11).
--
-- Metadata only: caps, an estimate, an environment name and provider/model names. No secret
-- values, payload content or defaults. A repo/stage without a row gets no job payload, so the
-- job stays fail-closed at claim. Value constraints match `job` and `job_model_chain` so a
-- stored configuration can never make the intake transaction fail on insert.

BEGIN;

CREATE TABLE job_intake_config (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    stage text NOT NULL CHECK (length(stage) BETWEEN 1 AND 128),
    budget_reserve_micro_usd bigint NOT NULL CHECK (budget_reserve_micro_usd > 0),
    max_tokens integer NOT NULL CHECK (max_tokens > 0),
    max_time_seconds integer NOT NULL CHECK (max_time_seconds > 0),
    environment_name text
        CHECK (environment_name IS NULL OR (length(environment_name) BETWEEN 1 AND 200 AND environment_name !~ '[[:cntrl:]]')),
    codex_first boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, repo_id, stage),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE CASCADE
);

CREATE TRIGGER job_intake_config_require_current_project_repo_trg
BEFORE INSERT OR UPDATE OF workspace_id, project_id, repo_id ON job_intake_config
FOR EACH ROW EXECUTE FUNCTION require_current_project_repo_mapping('repo_id');

-- The repo's selected models per routing tier, in preference order. `mill.routing` turns these
-- rows into the stage's failover chain.
CREATE TABLE job_intake_model (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    tier text NOT NULL CHECK (tier IN ('ops', 'build', 'judgment')),
    position smallint NOT NULL CHECK (position BETWEEN 0 AND 63),
    provider text NOT NULL CHECK (provider IN
        ('vercel', 'openrouter', 'opencode_go', 'anthropic', 'openai', 'xai', 'claude_cli', 'codex_cli')),
    model text NOT NULL CHECK (length(model) BETWEEN 1 AND 256 AND model !~ '[[:cntrl:]]'),
    image_input boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, repo_id, tier, position),
    FOREIGN KEY (workspace_id, project_id) REFERENCES project (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, repo_id) REFERENCES repository (workspace_id, id) ON DELETE CASCADE
);

CREATE TRIGGER job_intake_model_require_current_project_repo_trg
BEFORE INSERT OR UPDATE OF workspace_id, project_id, repo_id ON job_intake_model
FOR EACH ROW EXECUTE FUNCTION require_current_project_repo_mapping('repo_id');

COMMIT;
