-- SPDX-License-Identifier: FSL-1.1-ALv2
-- Scope delivery idempotency to the repository inside a workspace (TRD-03, INV-JOB-4).
--
-- Job-hook delivery IDs are opaque client-supplied keys; two projects/repos in one
-- workspace with separate tokens must not read or suppress each other's triggers.
-- `scope_repo_id` is the generated repository scope (empty for repo-less deliveries),
-- so the primary key allows the same delivery ID in different repos of one workspace
-- while keeping it idempotent within the same repo. Historical repo-move rows keep
-- their captured repository_id and remain scoped to that repo.

BEGIN;

ALTER TABLE delivery
    ADD COLUMN scope_repo_id text GENERATED ALWAYS AS (COALESCE(repository_id, '')) STORED;

ALTER TABLE delivery DROP CONSTRAINT delivery_pkey;
ALTER TABLE delivery ADD PRIMARY KEY (workspace_id, scope_repo_id, delivery_id);

COMMIT;
