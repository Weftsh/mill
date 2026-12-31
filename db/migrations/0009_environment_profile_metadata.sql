-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Environment profile metadata and ordered secret-reference names (ADR-0026, TRD-05).
--
-- Metadata only by schema contract: no profile script content, setup/start logs, transcript,
-- diff, prompt or secret-value columns. `ref_name` stores worker secret-reference names only
-- (ordered 0..63, max 64 per repo meta row) using the same strict canonical grammar as
-- `mill.worker_job.secret_ref_ok` (`kms://`, `secret-ref://`, `worker:`); values stay in the
-- worker secret store. The existing free-form `metadata` JSONB contract is intentionally not
-- expanded.

BEGIN;

-- `repo_environment_secret_ref` needs a composite FK to the owning meta row; this unique
-- constraint also keeps project_id consistent with the profile metadata row.
ALTER TABLE repo_environment_meta
    ADD CONSTRAINT repo_environment_meta_workspace_project_repo_unique
        UNIQUE (workspace_id, project_id, repo_id);

ALTER TABLE repo_environment_meta
    ADD COLUMN profile_id text
        CHECK (profile_id IS NULL OR (length(profile_id) BETWEEN 1 AND 200 AND profile_id !~ '[[:cntrl:]]')),
    ADD COLUMN profile_source text
        CHECK (profile_source IS NULL OR profile_source IN ('default_branch', 'pr_head')),
    ADD COLUMN source_commit text
        CHECK (source_commit IS NULL OR source_commit ~ '^[0-9a-f]{40}$'),
    ADD COLUMN trusted boolean NOT NULL DEFAULT false,
    ADD COLUMN approval_sha text
        CHECK (approval_sha IS NULL OR approval_sha ~ '^[0-9a-f]{40}$'),
    ADD COLUMN cache_key text
        CHECK (cache_key IS NULL OR cache_key ~ '^[0-9a-f]{64}$');

-- Fork status is a fact about one pull request at one head, never about a repository. It lives
-- on the job and is bound to the classified head SHA: claim honors it only while that SHA equals
-- `job.head_sha`, so unknown (NULL, including every pre-0009 job) and stale classifications are
-- treated as forks.
ALTER TABLE job
    ADD COLUMN pr_from_fork boolean,
    ADD COLUMN pr_from_fork_head_sha text
        CHECK (pr_from_fork_head_sha IS NULL OR pr_from_fork_head_sha ~ '^[0-9a-f]{40}$'),
    ADD CONSTRAINT job_pr_from_fork_bound_to_head
        CHECK ((pr_from_fork IS NULL) = (pr_from_fork_head_sha IS NULL)),
    ADD CONSTRAINT job_pr_from_fork_only_pr
        CHECK (pr_from_fork IS NULL OR kind = 'pr');

-- Upgrade safety for pre-0009 rows: legacy rows are untrusted by default (trusted=false). A
-- legacy row with both profile_version and profile_hash keeps both with source default_branch; a
-- row with only one of version/hash is normalized to no profile (all three cleared) so the
-- coherence constraints below can be added without aborting on existing data.
UPDATE repo_environment_meta
SET profile_version = CASE
        WHEN profile_version IS NOT NULL AND profile_hash IS NOT NULL THEN profile_version
        ELSE NULL
    END,
    profile_hash = CASE
        WHEN profile_version IS NOT NULL AND profile_hash IS NOT NULL THEN profile_hash
        ELSE NULL
    END,
    profile_source = CASE
        WHEN profile_version IS NOT NULL AND profile_hash IS NOT NULL THEN COALESCE(profile_source, 'default_branch')
        ELSE NULL
    END;

-- Coherence backstops: a present profile has a hash, version and source together; trust is
-- only meaningful for a present profile; a trusted PR-head profile carries its human approval
-- SHA and any untrusted profile carries no approval SHA (approval is bound to the exact head).
ALTER TABLE repo_environment_meta
    ADD CONSTRAINT repo_environment_meta_profile_version_hash_coherent
        CHECK ((profile_version IS NULL) = (profile_hash IS NULL)),
    ADD CONSTRAINT repo_environment_meta_profile_source_coherent
        CHECK ((profile_version IS NULL) = (profile_source IS NULL)),
    ADD CONSTRAINT repo_environment_meta_trusted_requires_profile
        CHECK (NOT trusted OR profile_version IS NOT NULL),
    ADD CONSTRAINT repo_environment_meta_approval_trusted
        CHECK ((profile_source = 'pr_head' AND trusted) = (approval_sha IS NOT NULL));

CREATE TABLE repo_environment_secret_ref (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repo_id text NOT NULL,
    position smallint NOT NULL CHECK (position BETWEEN 0 AND 63),
    ref_name text NOT NULL CHECK (
        length(ref_name) BETWEEN 1 AND 256
        AND ref_name ~ '^(kms://|secret-ref://|worker:)[A-Za-z0-9._/-]+$'
        AND left(
            CASE
                WHEN ref_name LIKE 'kms://%' THEN substring(ref_name from 7)
                WHEN ref_name LIKE 'secret-ref://%' THEN substring(ref_name from 14)
                ELSE substring(ref_name from 8)
            END, 1
        ) NOT IN ('/', '.')
        AND right(ref_name, 1) NOT IN ('/', '.')
        AND position('//' in
            CASE
                WHEN ref_name LIKE 'kms://%' THEN substring(ref_name from 7)
                WHEN ref_name LIKE 'secret-ref://%' THEN substring(ref_name from 14)
                ELSE substring(ref_name from 8)
            END) = 0
        AND position('..' in ref_name) = 0
        AND position('/./' in ref_name) = 0
        AND position('/../' in ref_name) = 0
        AND lower(ref_name) !~ '(-----begin|-----end|eyj|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|sk_live_|sk_test_|rk_live_|rk_test_|sk-ant-|whsec_|xoxb-|xoxp-|xoxa-|xoxr-|xoxs-)'
        AND ref_name !~ '(^|[^A-Za-z0-9])(AKIA|ASIA)[A-Z0-9]{16}([^A-Za-z0-9]|$)'
    ),
    PRIMARY KEY (workspace_id, project_id, repo_id, position),
    UNIQUE (workspace_id, project_id, repo_id, ref_name),
    FOREIGN KEY (workspace_id, project_id, repo_id)
        REFERENCES repo_environment_meta (workspace_id, project_id, repo_id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, project_id)
        REFERENCES project (workspace_id, id) ON DELETE CASCADE
);

COMMIT;
