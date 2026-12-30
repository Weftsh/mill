#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Postgres control-plane schema and constraint integration test.

Requires WEFT_TEST_DATABASE_URL to point at a local Postgres database. The
script creates a unique temporary schema, applies every SQL migration from
db/migrations/ inside it, verifies the metadata-only schema contract and
Postgres constraints/transactions, then drops only that temporary schema.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_schema.py

Set PSQL to override the psql binary path if it is not on PATH. No credential
is stored in this repository; use a disposable local database.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = ROOT / "db" / "migrations"

REQUIRED_TABLES = {
    "workspace",
    "project",
    "project_repo",
    "repository",
    "server",
    "server_release",
    "release",
    "job",
    "job_attempt",
    "job_usage",
    "delivery",
    "lease",
    "outbox",
    "failover_event",
    "provider_cooldown",
    "job_checkpoint_meta",
    "posthog_project_mapping",
    "posthog_issue_mapping",
    "repo_environment_meta",
    "setup_run_meta",
}

REQUIRED_COLUMNS = {
    "workspace": {
        "id", "name", "slug", "plan", "review_token_configured", "review_token_ref",
        "qa_token_configured", "qa_token_ref", "build_token_configured", "build_token_ref",
        "merge_token_configured", "merge_token_ref", "ops_token_configured", "ops_token_ref",
        "created_at", "updated_at",
    },
    "project": {
        "id", "workspace_id", "name", "daily_soft_micro_usd", "daily_hard_micro_usd",
        "monthly_soft_micro_usd", "monthly_hard_micro_usd", "timezone", "model_credentials",
        "hard_cap_backstop_mode", "hard_cap_backstop_ref", "slack_channel",
        "posthog_connection_id", "scoreboard_daily", "scoreboard_weekly", "created_at", "updated_at",
    },
    "project_repo": {"workspace_id", "project_id", "repo_id", "created_at"},
    "repository": {"id", "workspace_id", "github_repo_id", "full_name", "default_branch", "installation_id"},
    "server": {
        "id", "workspace_id", "name", "status", "channel", "delivery_mode", "current_release_id",
        "previous_release_id", "current_version", "previous_version", "total_slots", "leased_slots",
        "reserved_slots", "last_heartbeat_at", "metadata",
    },
    "release": {
        "id", "version", "channel", "manifest_sha256", "opencode_image", "worker_version",
        "min_compatible_version", "changelog", "signature", "published_at",
    },
    "server_release": {
        "id", "workspace_id", "server_id", "release_id", "channel", "delivery_mode", "status",
        "offered_at", "staged_at", "activated_at", "failed_at", "error_class",
    },
    "job": {
        "id", "workspace_id", "project_id", "repo_id", "job_key", "kind", "number", "stage",
        "head_sha", "schedule_slot", "state", "priority", "hold", "delivery_id",
        "release_version", "model", "provider", "error_class", "failover_count", "requeue_count",
        "max_tokens", "max_time_seconds", "created_at", "updated_at", "queued_at", "started_at",
        "finished_at",
    },
    "job_attempt": {
        "id", "workspace_id", "project_id", "repo_id", "job_id", "attempt", "state",
        "server_id", "worker_id", "provider", "model", "release_version", "error_class",
        "started_at", "finished_at",
    },
    "job_usage": {
        "id", "run_id", "attempt", "workspace_id", "project_id", "repo_id", "stage", "model",
        "input_tokens", "cached_tokens", "output_tokens", "est_cost_micro_usd", "billing_kind",
        "price_table_version", "estimated", "recorded_at",
    },
    "delivery": {
        "delivery_id", "workspace_id", "project_id", "repository_id", "source", "event_kind",
        "event_key", "payload_sha256", "status", "job_id", "received_at", "processed_at",
    },
    "lease": {
        "id", "workspace_id", "project_id", "job_id", "attempt", "server_id", "worker_id",
        "state", "acquired_at", "heartbeat_at", "expires_at", "released_at", "expired_at",
    },
    "outbox": {
        "id", "workspace_id", "project_id", "aggregate_type", "aggregate_id", "event_type",
        "event_key", "ordering_key", "payload", "created_at", "dispatched_at", "attempts",
        "last_error_class",
    },
    "failover_event": {
        "id", "workspace_id", "project_id", "job_id", "attempt", "from_provider", "from_model",
        "to_provider", "to_model", "reason_class", "created_at",
    },
    "provider_cooldown": {
        "id", "workspace_id", "provider", "model", "state", "reason_class", "started_at",
        "ends_at", "probe_claimed_at", "cleared_at", "updated_at",
    },
    "job_checkpoint_meta": {
        "id", "workspace_id", "project_id", "job_id", "attempt", "checkpoint_seq", "server_id",
        "location_ref", "size_bytes", "sha256", "created_at",
    },
    "posthog_project_mapping": {
        "workspace_id", "project_id", "posthog_host", "posthog_project_id", "api_key_ref",
        "webhook_secret_ref", "created_at", "updated_at",
    },
    "posthog_issue_mapping": {
        "id", "workspace_id", "project_id", "repo_id", "mapping_key", "posthog_issue_id",
        "github_issue_number", "delivery_id", "state", "last_github_update_at",
    },
    "repo_environment_meta": {
        "workspace_id", "project_id", "repo_id", "profile_hash", "profile_version",
        "last_test_status", "last_test_at", "error_class", "metadata", "updated_at",
    },
    "setup_run_meta": {
        "id", "workspace_id", "project_id", "repo_id", "job_id", "server_id", "attempt",
        "purpose", "status", "exit_code", "error_class", "duration_ms", "profile_hash",
        "started_at", "finished_at", "created_at",
    },
}

MONEY_COLUMNS = {
    "project": (
        "daily_soft_micro_usd",
        "daily_hard_micro_usd",
        "monthly_soft_micro_usd",
        "monthly_hard_micro_usd",
    ),
    "job_usage": ("est_cost_micro_usd",),
}

FORBIDDEN_CONTENT_COLUMN = re.compile(
    r"(?:^|_)(?:transcript|transcripts|diff|diffs|log|logs|log_tail|prompt|prompts|"
    r"content|contents|stdout|stderr|raw_body|body|body_text|session_content|session_data)(?:_|$)",
    re.IGNORECASE,
)

FORBIDDEN_SECRET_COLUMN = re.compile(
    r"^(?:token|access_token|refresh_token|oauth_token|subscription_token|"
    r"consumer_token|private_key|secret_value|password|authorization)$",
    re.IGNORECASE,
)


class CheckFailure(Exception):
    pass


class Psql:
    def __init__(self, url: str, schema: str | None = None):
        self.url = url
        self.schema = schema
        self.binary = find_psql()

    def _env(self, use_schema: bool) -> dict[str, str]:
        env = os.environ.copy()
        if use_schema and self.schema:
            env["PGOPTIONS"] = f"-c search_path={self.schema}"
        else:
            env.pop("PGOPTIONS", None)
        return env

    def run(self, sql: str, *, use_schema: bool = True, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [
            self.binary,
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-At",
            "-d",
            self.url,
            "-f",
            "-",
        ]
        proc = subprocess.run(
            cmd,
            input=sql,
            text=True,
            capture_output=True,
            env=self._env(use_schema),
            timeout=120,
        )
        if check and proc.returncode != 0:
            raise CheckFailure(
                f"psql exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc

    def scalar(self, sql: str) -> str:
        return self.run(sql).stdout.strip()

    def rows(self, sql: str) -> list[str]:
        out = self.run(sql).stdout.strip()
        return out.splitlines() if out else []

    def expect_sqlstate(self, sql: str, expected: str) -> None:
        """Run a DO block that asserts `sql` fails with the expected SQLSTATE.

        The caller wraps SQL in a PL/pgSQL subtransaction. On unexpected
        success the block raises a non-caught error so psql exits non-zero.
        """
        self.run(sql)


def find_psql() -> str:
    override = os.environ.get("PSQL")
    if override:
        return override
    found = shutil.which("psql")
    if found:
        return found
    homebrew = Path("/opt/homebrew/bin/psql")
    if homebrew.exists():
        return str(homebrew)
    raise CheckFailure("psql was not found; put psql on PATH or set PSQL")


def expect_failure_block(statement: str, sqlstate_name: str, message: str) -> str:
    return f"""
DO $$
BEGIN
    BEGIN
        {statement};
        RAISE EXCEPTION '{message}';
    EXCEPTION WHEN {sqlstate_name} THEN
        NULL;
    END;
END
$$;
"""


class Checks:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def record(self, name: str, fn) -> None:
        try:
            detail = fn()
        except Exception as exc:  # noqa: BLE001 - report every failure clearly
            self.failed += 1
            print(f"FAIL {name}: {exc}")
        else:
            self.passed += 1
            suffix = f" ({detail})" if detail else ""
            print(f"PASS {name}{suffix}")


def run_checks(psql: Psql) -> int:
    checks = Checks()

    migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not migration_files:
        raise CheckFailure(f"no migrations found in {MIGRATIONS_DIR}")

    def apply_migrations() -> str:
        for path in migration_files:
            psql.run(path.read_text(encoding="utf-8"))
        return ", ".join(path.name for path in migration_files)

    checks.record("apply migrations", apply_migrations)

    def required_tables() -> str:
        actual = set(psql.rows(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE';"
        ))
        missing = sorted(REQUIRED_TABLES - actual)
        if missing:
            raise CheckFailure(f"missing tables: {', '.join(missing)}")
        return f"{len(REQUIRED_TABLES)} tables"

    checks.record("required metadata tables", required_tables)

    def required_columns() -> str:
        rows = psql.rows(
            "SELECT table_name || '.' || column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema();"
        )
        actual: dict[str, set[str]] = {}
        for row in rows:
            table, column = row.split(".", 1)
            actual.setdefault(table, set()).add(column)
        missing = []
        for table, columns in sorted(REQUIRED_COLUMNS.items()):
            for column in sorted(columns - actual.get(table, set())):
                missing.append(f"{table}.{column}")
        if missing:
            raise CheckFailure(f"missing columns: {', '.join(missing)}")
        total = sum(len(cols) for cols in REQUIRED_COLUMNS.values())
        return f"{total} required columns"

    checks.record("required columns", required_columns)

    def metadata_only_columns() -> str:
        rows = psql.rows(
            "SELECT table_name || '.' || column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema();"
        )
        bad_content = [
            ref for ref in rows
            if FORBIDDEN_CONTENT_COLUMN.search(ref.split(".", 1)[1])
        ]
        bad_secret = [
            ref for ref in rows
            if FORBIDDEN_SECRET_COLUMN.search(ref.split(".", 1)[1])
        ]
        if bad_content:
            raise CheckFailure(f"forbidden content columns: {', '.join(sorted(bad_content))}")
        if bad_secret:
            raise CheckFailure(f"forbidden secret-value columns: {', '.join(sorted(bad_secret))}")
        return f"scanned {len(rows)} columns"

    checks.record("metadata-only forbidden column scan", metadata_only_columns)

    def money_types() -> str:
        rows = psql.rows(
            "SELECT table_name || '.' || column_name || ':' || data_type "
            "FROM information_schema.columns WHERE table_schema = current_schema();"
        )
        types = {}
        for row in rows:
            ref, data_type = row.rsplit(":", 1)
            types[ref] = data_type
        wrong = []
        for table, columns in MONEY_COLUMNS.items():
            for column in columns:
                ref = f"{table}.{column}"
                if types.get(ref) != "bigint":
                    wrong.append(f"{ref}={types.get(ref)}")
        floats = [row for row in rows if row.rsplit(":", 1)[1] in ("real", "double precision")]
        if wrong:
            raise CheckFailure(f"money columns must be bigint: {', '.join(wrong)}")
        if floats:
            raise CheckFailure(f"floating-point columns forbidden: {', '.join(floats)}")
        count = sum(len(cols) for cols in MONEY_COLUMNS.values())
        return f"{count} bigint micro-USD columns, no float columns"

    checks.record("integer micro-USD money columns", money_types)

    def partial_unique_indexes() -> str:
        rows = psql.rows(
            "SELECT indexname || ' :: ' || indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema();"
        )
        indexes = {row.split(" :: ", 1)[0]: row.split(" :: ", 1)[1] for row in rows}

        def require_unique_partial(name: str, *, table: str, fragments: tuple[str, ...]) -> None:
            definition = indexes.get(name)
            if not definition:
                raise CheckFailure(f"missing index {name}")
            lowered = definition.lower()
            if "unique index" not in lowered or not lowered.startswith(f"create unique index {name} "):
                raise CheckFailure(f"{name} is not a unique index: {definition}")
            if not re.search(rf"\bon (?:[a-z0-9_]+\.)?{re.escape(table)}\b", lowered):
                raise CheckFailure(f"{name} is not on {table}: {definition}")
            if " where " not in lowered:
                raise CheckFailure(f"{name} is not partial: {definition}")
            for fragment in fragments:
                if fragment.lower() not in lowered:
                    raise CheckFailure(f"{name} missing `{fragment}`: {definition}")

        require_unique_partial(
            "job_one_active_per_key_idx",
            table="job",
            fragments=("job_key", "queued", "leased", "running"),
        )
        require_unique_partial(
            "lease_one_active_per_job_idx",
            table="lease",
            fragments=("job_id", "active"),
        )
        require_unique_partial(
            "server_release_one_active_idx",
            table="server_release",
            fragments=("workspace_id", "server_id", "active"),
        )

        constraints = psql.rows(
            "SELECT conrelid::regclass || ' :: ' || conname || ' :: ' || pg_get_constraintdef(oid) "
            "FROM pg_constraint WHERE connamespace = current_schema()::regnamespace;"
        )
        defs = [row.lower() for row in constraints]
        if not any("job_usage" in row and "unique (run_id, attempt, model)" in row for row in defs):
            raise CheckFailure("missing UNIQUE (run_id, attempt, model) on job_usage")
        if not any("delivery" in row and "primary key (delivery_id)" in row for row in defs):
            raise CheckFailure("missing PRIMARY KEY (delivery_id) on delivery")
        if not any("project_repo" in row and "primary key (workspace_id, repo_id)" in row for row in defs):
            raise CheckFailure("missing PRIMARY KEY (workspace_id, repo_id) on project_repo")
        if not any(
            "job" in row and "foreign key (workspace_id, project_id, repo_id)" in row
            and "project_repo" in row
            for row in defs
        ):
            raise CheckFailure("missing tenant-scoped job -> project_repo foreign key")
        fk_count = sum(1 for row in constraints if " :: " in row and "foreign key" in row.lower())
        if fk_count < 15:
            raise CheckFailure(f"expected broad FK coverage, found {fk_count}")
        return f"partial indexes, usage/delivery uniqueness, {fk_count} foreign keys"

    checks.record("unique partial indexes and key constraints", partial_unique_indexes)

    def seed_rows() -> str:
        psql.run(
            """
INSERT INTO workspace (id, name, slug)
VALUES ('ws_test', 'Test Workspace', 'test-workspace');
UPDATE workspace
SET review_token_configured = true,
    review_token_ref = 'secret-ref://workspace/review',
    qa_token_configured = true,
    qa_token_ref = 'secret-ref://workspace/qa'
WHERE id = 'ws_test';
INSERT INTO project (
    id, workspace_id, name,
    daily_soft_micro_usd, daily_hard_micro_usd,
    monthly_soft_micro_usd, monthly_hard_micro_usd,
    hard_cap_backstop_mode, hard_cap_backstop_ref
) VALUES (
    'proj_test', 'ws_test', 'Test Project',
    15000000, 20000000, 240000000, 300000000,
    'provider_cap', 'provider-cap-ref'
);
INSERT INTO repository (id, workspace_id, github_repo_id, full_name)
VALUES ('repo_test', 'ws_test', 12345, 'example/repo');
INSERT INTO project_repo (workspace_id, project_id, repo_id)
VALUES ('ws_test', 'proj_test', 'repo_test');
INSERT INTO release (
    id, version, channel, manifest_sha256, opencode_image, worker_version,
    min_compatible_version, changelog, signature
) VALUES (
    'rel_test', '2027.1.0', 'canary', repeat('a', 64),
    'ghcr.io/example/opencode@sha256:' || repeat('b', 64),
    '2027.1.0', '2026.12.0', 'release metadata', 'manifest-signature'
);
INSERT INTO server (id, workspace_id, name, status, worker_version)
VALUES ('srv_test', 'ws_test', 'server-1', 'ready', '2027.1.0');
INSERT INTO server_release (workspace_id, server_id, release_id, channel, delivery_mode, status)
VALUES ('ws_test', 'srv_test', 'rel_test', 'canary', 'automatic', 'active');
"""
        )
        row = psql.scalar(
            "SELECT review_token_configured || ':' || qa_token_configured || ':' || "
            "review_token_ref || ':' || qa_token_ref FROM workspace WHERE id = 'ws_test';"
        )
        if row != "true:true:secret-ref://workspace/review:secret-ref://workspace/qa":
            raise CheckFailure(f"workspace token status/refs not stored as metadata: {row}")
        return "workspace/project/repo/server/release rows"

    checks.record("seed metadata and token status refs", seed_rows)

    def active_job_uniqueness() -> str:
        psql.run(
            """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_1', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:1:build:abc', 'issue', 1, 'build');
"""
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_dup_active', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:1:build:abc', 'issue', 1, 'build')
""",
                "unique_violation",
                "duplicate active job was accepted",
            ),
            "unique_violation",
        )
        psql.run(
            """
UPDATE job SET state = 'succeeded', finished_at = now() WHERE id = 'job_1';
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_2', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:1:build:abc', 'issue', 1, 'build');
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_3', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:2:build:def', 'issue', 2, 'build');
"""
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_dup_leased', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:1:build:abc', 'issue', 1, 'build')
""",
                "unique_violation",
                "duplicate active job was accepted after terminal re-arm",
            ),
            "unique_violation",
        )
        states = psql.scalar(
            "SELECT string_agg(id || '=' || state, ',' ORDER BY id) FROM job "
            "WHERE job_key = 'example/repo:issue:1:build:abc';"
        )
        if states != "job_1=succeeded,job_2=queued":
            raise CheckFailure(f"unexpected job states: {states}")
        return "one active per job_key; terminal re-arm allowed"

    checks.record("active job_key partial uniqueness", active_job_uniqueness)

    def delivery_idempotency() -> str:
        psql.run(
            """
INSERT INTO delivery (
    delivery_id, workspace_id, project_id, repository_id, source,
    event_kind, event_key, payload_sha256, status, job_id
) VALUES (
    'delivery_1', 'ws_test', 'proj_test', 'repo_test', 'github',
    'issues', 'issues:1', repeat('c', 64), 'processed', 'job_2'
);
INSERT INTO delivery (
    delivery_id, workspace_id, project_id, repository_id, source,
    event_kind, event_key, payload_sha256, status, job_id
) VALUES (
    'delivery_1', 'ws_test', 'proj_test', 'repo_test', 'github',
    'issues', 'issues:1', repeat('c', 64), 'processed', 'job_2'
) ON CONFLICT (delivery_id) DO NOTHING;
"""
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO delivery (delivery_id, workspace_id, source)
VALUES ('delivery_1', 'ws_test', 'github')
""",
                "unique_violation",
                "duplicate delivery_id was accepted",
            ),
            "unique_violation",
        )
        count = psql.scalar(
            "SELECT count(*) FROM delivery WHERE delivery_id = 'delivery_1';"
        )
        if count != "1":
            raise CheckFailure(f"expected one delivery row, found {count}")
        return "delivery_id primary key + idempotent insert"

    checks.record("delivery idempotency", delivery_idempotency)

    def usage_uniqueness() -> str:
        psql.run(
            """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd,
    billing_kind, price_table_version, estimated
) VALUES (
    'job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    100, 25, 40, 1234567, 'api', 'price-v1', false
);
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd,
    billing_kind, price_table_version, estimated
) VALUES (
    'job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    100, 25, 40, 1234567, 'api', 'price-v1', false
) ON CONFLICT (run_id, attempt, model) DO NOTHING;
"""
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    est_cost_micro_usd, billing_kind, price_table_version
) VALUES (
    'job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    1, 'api', 'price-v1'
)
""",
                "unique_violation",
                "duplicate usage (run, attempt, model) was accepted",
            ),
            "unique_violation",
        )
        psql.run(
            """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd,
    billing_kind, price_table_version, estimated
) VALUES
    ('job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-b',
     10, 0, 5, 800, 'api', 'price-v1', false),
    ('job_1', 2, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
     0, 0, 0, 500, 'estimated', 'price-v1', true);
"""
        )
        summary = psql.scalar(
            "SELECT count(*) || ':' || sum(est_cost_micro_usd) FROM job_usage "
            "WHERE run_id = 'job_1';"
        )
        if summary != "3:1235867":
            raise CheckFailure(f"usage rows/costs wrong: {summary}")
        return "unique (run_id, attempt, model); per-attempt/model attribution"

    checks.record("usage idempotency and attribution", usage_uniqueness)

    def lease_constraints() -> str:
        psql.run(
            """
INSERT INTO lease (
    workspace_id, project_id, job_id, attempt, server_id, worker_id,
    expires_at
) VALUES (
    'ws_test', 'proj_test', 'job_2', 1, 'srv_test', 'worker-1',
    now() + interval '90 seconds'
);
"""
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO lease (
    workspace_id, project_id, job_id, attempt, server_id, expires_at
) VALUES (
    'ws_test', 'proj_test', 'job_2', 2, 'srv_test', now() + interval '90 seconds'
)
""",
                "unique_violation",
                "second active lease for one job was accepted",
            ),
            "unique_violation",
        )
        psql.run(
            """
UPDATE lease SET state = 'released', released_at = now()
WHERE job_id = 'job_2' AND state = 'active';
INSERT INTO lease (
    workspace_id, project_id, job_id, attempt, server_id, worker_id,
    expires_at
) VALUES (
    'ws_test', 'proj_test', 'job_2', 2, 'srv_test', 'worker-2',
    now() + interval '90 seconds'
);
"""
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO lease (
    workspace_id, project_id, job_id, attempt, server_id, acquired_at, expires_at
) VALUES (
    'ws_test', 'proj_test', 'job_3', 1, 'srv_test', now(), now() - interval '1 second'
)
""",
                "check_violation",
                "lease with expires_at <= acquired_at was accepted",
            ),
            "check_violation",
        )
        active = psql.scalar(
            "SELECT count(*) FROM lease WHERE job_id = 'job_2' AND state = 'active';"
        )
        if active != "1":
            raise CheckFailure(f"expected one active lease after release/reacquire, found {active}")
        return "one active lease per job; expiry check enforced"

    checks.record("lease uniqueness and validity constraints", lease_constraints)

    def tenant_and_fk_constraints() -> str:
        psql.run(
            """
INSERT INTO workspace (id, name) VALUES ('ws_other', 'Other Workspace');
INSERT INTO project (id, workspace_id, name)
VALUES ('proj_other', 'ws_other', 'Other Project');
INSERT INTO repository (id, workspace_id, full_name)
VALUES ('repo_other', 'ws_other', 'other/repo');
INSERT INTO project (id, workspace_id, name)
VALUES ('proj_test2', 'ws_test', 'Second Test Project');
"""
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO project_repo (workspace_id, project_id, repo_id)
VALUES ('ws_test', 'proj_test2', 'repo_test')
""",
                "unique_violation",
                "one repository was mapped to a second project in the workspace",
            ),
            "unique_violation",
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO project_repo (workspace_id, project_id, repo_id)
VALUES ('ws_test', 'proj_other', 'repo_other')
""",
                "foreign_key_violation",
                "cross-workspace project_repo row was accepted",
            ),
            "foreign_key_violation",
        )
        psql.expect_sqlstate(
            expect_failure_block(
                """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_bad_fk', 'ws_test', 'proj_test', 'repo_missing',
        'example/repo:issue:99:build:missing', 'issue', 99, 'build')
""",
                "foreign_key_violation",
                "job with missing repository was accepted",
            ),
            "foreign_key_violation",
        )
        return "repository belongs to one project per workspace; tenant FKs enforced"

    checks.record("tenant scoping and foreign keys", tenant_and_fk_constraints)

    def outbox_transaction() -> str:
        psql.run(
            """
BEGIN;
UPDATE job SET state = 'leased', updated_at = now() WHERE id = 'job_2' AND state = 'queued';
INSERT INTO outbox (
    workspace_id, project_id, aggregate_type, aggregate_id, event_type,
    event_key, ordering_key, payload
) VALUES (
    'ws_test', 'proj_test', 'job', 'job_2', 'job.leased',
    'job_2:leased', 'example/repo:issue:1', '{"state":"leased"}'::jsonb
);
ROLLBACK;
"""
        )
        after_rollback = psql.scalar(
            "SELECT (SELECT state FROM job WHERE id = 'job_2') || ':' || "
            "(SELECT count(*) FROM outbox WHERE workspace_id = 'ws_test');"
        )
        if after_rollback != "queued:0":
            raise CheckFailure(f"rollback did not revert job+outbox: {after_rollback}")
        psql.run(
            """
BEGIN;
UPDATE job SET state = 'leased', updated_at = now() WHERE id = 'job_2' AND state = 'queued';
INSERT INTO outbox (
    workspace_id, project_id, aggregate_type, aggregate_id, event_type,
    event_key, ordering_key, payload
) VALUES (
    'ws_test', 'proj_test', 'job', 'job_2', 'job.leased',
    'job_2:leased', 'example/repo:issue:1', '{"state":"leased"}'::jsonb
);
COMMIT;
"""
        )
        after_commit = psql.scalar(
            "SELECT (SELECT state FROM job WHERE id = 'job_2') || ':' || "
            "(SELECT count(*) FROM outbox WHERE workspace_id = 'ws_test' AND event_key = 'job_2:leased') || ':' || "
            "(SELECT payload->>'state' FROM outbox WHERE event_key = 'job_2:leased');"
        )
        if after_commit != "leased:1:leased":
            raise CheckFailure(f"commit did not persist job+outbox atomically: {after_commit}")
        return "rollback reverts and commit persists job transition + outbox"

    checks.record("transactional job transition + outbox", outbox_transaction)

    print(f"SUMMARY: {checks.passed} passed, {checks.failed} failed")
    return 0 if checks.failed == 0 else 1


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL to its connection URL,\n"
            "for example a local OrbStack container; never commit the URL or its password.\n"
            "Then rerun: python3 scripts/testing/postgres_schema.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_test_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_test_[a-z0-9_]{1,64}", schema):
        print(f"internal error: unsafe schema name {schema!r}", file=sys.stderr)
        return 1

    psql = Psql(url)
    created = False
    try:
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        psql.schema = schema
        code = run_checks(psql)
    except Exception as exc:  # noqa: BLE001 - fail with clear message
        print(f"FAIL setup: {exc}")
        code = 1
    finally:
        if created:
            cleanup = psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False)
            if cleanup.returncode == 0:
                print(f"PASS cleanup temporary schema {schema}")
            else:
                print(f"FAIL cleanup temporary schema {schema}: {cleanup.stderr.strip()}")
                code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
