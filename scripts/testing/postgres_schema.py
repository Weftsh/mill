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
from urllib.parse import parse_qs, unquote

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = ROOT / "db" / "migrations"

REQUIRED_TABLES = {
    "workspace",
    "project",
    "project_repo",
    "repository",
    "server",
    "server_capability",
    "server_release",
    "release",
    "job",
    "job_model_chain",
    "job_attempt",
    "job_usage",
    "budget_period",
    "budget_reservation",
    "delivery",
    "lease",
    "outbox",
    "failover_event",
    "provider_cooldown",
    "job_checkpoint_meta",
    "posthog_project_mapping",
    "posthog_issue_mapping",
    "repo_environment_meta",
    "repo_environment_secret_ref",
    "setup_run_meta",
    "workspace_billing",
    "stripe_webhook_event",
    "console_user",
    "console_login_nonce",
    "console_login_session",
    "workspace_member",
    "github_role_app",
    "github_app_install_state",
    "github_app_grant_issue",
    "job_intake_config",
    "job_intake_model",
    "open_artifacts_connection",
}

REQUIRED_COLUMNS = {
    "open_artifacts_connection": {
        "connection_id", "workspace_id", "github_user_id", "status",
        "control_plane_enabled", "local_enrollment_present", "created_at", "updated_at",
        "enabled_at", "disabled_at", "revoked_at",
    },
    "job_intake_config": {
        "workspace_id", "project_id", "repo_id", "stage", "budget_reserve_micro_usd", "max_tokens",
        "max_time_seconds", "environment_name", "codex_first", "updated_at",
    },
    "job_intake_model": {
        "workspace_id", "project_id", "repo_id", "tier", "position", "provider", "model",
        "image_input", "updated_at",
    },
    "github_app_grant_issue": {
        "workspace_id", "project_id", "job_id", "lease_id", "attempt", "server_id", "worker_id",
        "role", "app_id", "installation_id", "repo_full_name", "permissions", "issued_at", "expires_at",
    },
    "workspace": {
        "id", "name", "slug", "plan", "review_token_configured", "review_token_ref",
        "qa_token_configured", "qa_token_ref", "build_token_configured", "build_token_ref",
        "merge_token_configured", "merge_token_ref", "ops_token_configured", "ops_token_ref",
        "created_at", "updated_at",
    },
    "project": {
        "id", "workspace_id", "name", "daily_soft_micro_usd", "daily_hard_micro_usd",
        "monthly_soft_micro_usd", "monthly_hard_micro_usd", "timezone", "model_credential_refs",
        "hard_cap_backstop_mode", "hard_cap_backstop_ref", "slack_channel",
        "posthog_connection_id", "scoreboard_daily", "scoreboard_weekly", "created_at", "updated_at",
        "budget_margin_micro_usd", "hard_cap_backstop_cap_micro_usd",
    },
    "project_repo": {"workspace_id", "project_id", "repo_id", "created_at"},
    "repository": {"id", "workspace_id", "github_repo_id", "full_name", "default_branch", "installation_id"},
    "server": {
        "id", "workspace_id", "name", "status", "channel", "delivery_mode", "current_release_id",
        "previous_release_id", "current_version", "previous_version", "total_slots", "leased_slots",
        "reserved_slots", "last_heartbeat_at", "metadata",
        "connect_digest", "connect_digest_issued_at", "connect_revoked_at", "connection_epoch",
        "runtime_supported", "reported_cores", "reported_mem_gb", "reported_disk_gb",
    },
    "server_capability": {
        "workspace_id", "server_id", "kind", "name", "status", "reported_at",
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
        "finished_at", "slot_weight", "environment_name", "budget_reserve_micro_usd",
        "pr_from_fork", "pr_from_fork_head_sha",
    },
    "job_model_chain": {
        "workspace_id", "project_id", "job_id", "position", "provider", "model",
    },
    "job_attempt": {
        "id", "workspace_id", "project_id", "repo_id", "job_id", "attempt", "state",
        "server_id", "worker_id", "provider", "model", "release_version", "error_class",
        "started_at", "finished_at",
    },
    "job_usage": {
        "id", "run_id", "attempt", "workspace_id", "project_id", "repo_id", "stage", "model",
        "input_tokens", "cached_tokens", "output_tokens", "est_cost_micro_usd", "billing_kind",
        "price_table_version", "estimated", "recorded_at", "report_seq",
        "input_rate_per_million", "cached_rate_per_million", "output_rate_per_million",
    },
    "budget_period": {
        "workspace_id", "project_id", "window_kind", "period_start", "soft_cap_micro_usd",
        "hard_cap_micro_usd", "reserved_micro_usd", "spent_micro_usd", "overrun_micro_usd",
        "has_estimated", "hard_stop", "gate", "created_at", "updated_at",
    },
    "budget_reservation": {
        "id", "workspace_id", "project_id", "job_id", "amount_micro_usd", "remaining_micro_usd",
        "recorded_micro_usd", "state", "estimated", "closed_at", "created_at", "updated_at",
    },
    "delivery": {
        "delivery_id", "workspace_id", "project_id", "repository_id", "source", "event_kind",
        "event_key", "payload_sha256", "status", "job_id", "received_at", "processed_at",
    },
    "lease": {
        "id", "workspace_id", "project_id", "job_id", "attempt", "server_id", "worker_id",
        "state", "acquired_at", "heartbeat_at", "expires_at", "released_at", "expired_at",
        "slot_weight", "acked_at", "budget_reservation_id",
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
        "profile_id", "profile_source", "source_commit", "trusted", "approval_sha",
        "cache_key",
    },
    "repo_environment_secret_ref": {
        "workspace_id", "project_id", "repo_id", "position", "ref_name",
    },
    "setup_run_meta": {
        "id", "workspace_id", "project_id", "repo_id", "job_id", "server_id", "attempt",
        "purpose", "status", "exit_code", "error_class", "duration_ms", "profile_hash",
        "started_at", "finished_at", "created_at",
    },
    "workspace_billing": {
        "workspace_id", "stripe_customer_id", "stripe_subscription_id", "plan",
        "server_quantity", "status", "current_period_end", "cancel_at_period_end",
        "last_event_created", "updated_at",
    },
    "stripe_webhook_event": {
        "event_id", "type", "workspace_id", "stripe_customer_id", "stripe_subscription_id",
        "object_id", "status", "event_created", "processed_at",
    },
    "console_user": {
        "github_user_id", "login", "created_at", "updated_at",
    },
    "console_login_nonce": {
        "nonce_digest", "created_at", "expires_at", "consumed_at",
    },
    "console_login_session": {
        "session_digest", "github_user_id", "created_at", "expires_at", "revoked_at",
        "last_seen_at",
    },
    "workspace_member": {
        "workspace_id", "github_user_id", "role", "created_at",
    },
    "github_role_app": {
        "workspace_id", "role", "source", "app_id", "app_slug", "installation_id",
        "pending_installation_id", "installation_status", "signing_key_ref",
        "webhook_secret_ref", "pending_claimed_at", "configured_at", "installed_at",
        "updated_at",
    },
    "github_app_install_state": {
        "state_digest", "workspace_id", "github_user_id", "role", "source", "created_at",
        "expires_at", "consumed_at",
    },
}

MONEY_COLUMNS = {
    "project": (
        "daily_soft_micro_usd",
        "daily_hard_micro_usd",
        "monthly_soft_micro_usd",
        "monthly_hard_micro_usd",
    ),
    "job": ("budget_reserve_micro_usd",),
    "job_usage": (
        "est_cost_micro_usd", "input_rate_per_million", "cached_rate_per_million",
        "output_rate_per_million",
    ),
    "budget_period": (
        "soft_cap_micro_usd", "hard_cap_micro_usd", "reserved_micro_usd",
        "spent_micro_usd", "overrun_micro_usd",
    ),
    "budget_reservation": ("amount_micro_usd", "remaining_micro_usd", "recorded_micro_usd"),
}

FORBIDDEN_CONTENT_COLUMN = re.compile(
    r"(?:^|_)(?:transcript|transcripts|diff|diffs|log|logs|log_tail|prompt|prompts|"
    r"content|contents|stdout|stderr|raw_body|body|body_text|session_content|session_data)(?:_|$)",
    re.IGNORECASE,
)

# Raw secret/credential value columns are forbidden. Explicit secret-store
# references (`*_ref`), configured-status booleans (`*_configured`) and token
# usage counters (`input_tokens`, `cached_tokens`, `output_tokens`) are allowed.
FORBIDDEN_SECRET_COLUMN = re.compile(
    r"(?:^|_)(?:password|passwd|pwd|passphrase|secret|secrets|token|api_key|apikey|"
    r"private_key|access_key|secret_key|client_key|signing_key|credential|credentials|"
    r"cookie|cookies|bearer|auth|authorization|auth_token|webhook_secret|client_secret)(?:_|$)",
    re.IGNORECASE,
)
ALLOWED_SECRET_METADATA_SUFFIXES = ("_ref", "_refs", "_configured")

ALLOWED_QUERY_ENV = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "application_name": "PGAPPNAME",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
    "channel_binding": "PGCHANNELBINDING",
}


class CheckFailure(Exception):
    pass


def is_forbidden_secret_column(column_name: str) -> bool:
    lowered = column_name.lower()
    if lowered.endswith(ALLOWED_SECRET_METADATA_SUFFIXES):
        return False
    return bool(FORBIDDEN_SECRET_COLUMN.search(lowered))


def redact_secrets(text: str, secret_values: list[str]) -> str:
    if not text:
        return ""
    out = text
    for value in sorted({s for s in secret_values if s}, key=len, reverse=True):
        out = out.replace(value, "<redacted>")
    return re.sub(r"postgres(?:ql)?://\S+", "<redacted-database-url>", out, flags=re.IGNORECASE)


def url_redaction_hints(url: str) -> list[str]:
    """Collect the URL, userinfo and password fragments for redaction."""
    hints = [url]
    match = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://([^/]*)", url)
    if match:
        authority = match.group(1)
        if "@" in authority:
            userinfo = authority.rsplit("@", 1)[0]
            hints.append(userinfo)
            if ":" in userinfo:
                password_part = userinfo.split(":", 1)[1]
                hints.extend([password_part, unquote(password_part)])
    return [hint for hint in hints if hint]


def parse_database_url(url: str) -> tuple[dict[str, str], list[str]]:
    """Parse the local test URL into libpq env vars without echoing URL pieces."""
    scheme_match = re.match(r"^(postgres|postgresql)://", url)
    if not scheme_match:
        raise CheckFailure("WEFT_TEST_DATABASE_URL must use a Postgres URL scheme")
    rest = url[scheme_match.end():]
    slash = rest.find("/")
    if slash == -1:
        authority = rest
        path_and_query = ""
    else:
        authority = rest[:slash]
        path_and_query = rest[slash + 1:]
    if "@" in authority:
        userinfo, hostport = authority.rsplit("@", 1)
    else:
        userinfo, hostport = "", authority
    if slash == -1 and "?" in hostport:
        hostport, query_part = hostport.split("?", 1)
        database_part = ""
    elif "?" in path_and_query:
        database_part, query_part = path_and_query.split("?", 1)
    else:
        database_part, query_part = path_and_query, ""
    if userinfo:
        if ":" in userinfo:
            user_part, password_part = userinfo.split(":", 1)
        else:
            user_part, password_part = userinfo, None
        username = unquote(user_part) if user_part else None
        password = unquote(password_part) if password_part is not None else None
    else:
        username = None
        password = None
    if not hostport or any(ch.isspace() for ch in hostport) or "?" in hostport or "@" in hostport:
        raise CheckFailure("WEFT_TEST_DATABASE_URL has an invalid host or port")
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1:
            raise CheckFailure("WEFT_TEST_DATABASE_URL has an invalid host or port")
        host = hostport[1:end]
        suffix = hostport[end + 1:]
        if suffix.startswith(":"):
            port_part = suffix[1:]
        elif suffix == "":
            port_part = None
        else:
            raise CheckFailure("WEFT_TEST_DATABASE_URL has an invalid host or port")
    else:
        if hostport.count(":") > 1:
            raise CheckFailure("WEFT_TEST_DATABASE_URL has an invalid host or port")
        if ":" in hostport:
            host, port_part = hostport.rsplit(":", 1)
        else:
            host, port_part = hostport, None
    if not host:
        raise CheckFailure("WEFT_TEST_DATABASE_URL must include a host")
    query = parse_qs(query_part, keep_blank_values=True) if query_part else {}
    conn_env: dict[str, str] = {}
    for key, values in query.items():
        lowered = key.lower()
        if lowered == "options":
            raise CheckFailure(
                "WEFT_TEST_DATABASE_URL must not set libpq `options`; the harness sets search_path per session"
            )
        if lowered not in ALLOWED_QUERY_ENV:
            raise CheckFailure("WEFT_TEST_DATABASE_URL contains an unsupported query parameter")
        if len(values) != 1:
            raise CheckFailure("WEFT_TEST_DATABASE_URL contains a duplicate query parameter")
        conn_env[ALLOWED_QUERY_ENV[lowered]] = values[0]
    conn_env["PGHOST"] = host
    if port_part is not None:
        if not port_part.isdigit():
            raise CheckFailure("WEFT_TEST_DATABASE_URL has an invalid host or port")
        port = int(port_part)
        if not 1 <= port <= 65535:
            raise CheckFailure("WEFT_TEST_DATABASE_URL has an invalid host or port")
        conn_env["PGPORT"] = str(port)
    if username is not None:
        conn_env["PGUSER"] = username
    if password is not None:
        conn_env["PGPASSWORD"] = password
    database = unquote(database_part)
    if database:
        conn_env["PGDATABASE"] = database
    return conn_env, url_redaction_hints(url)


class Psql:
    def __init__(self, url: str, schema: str | None = None):
        self.schema = schema
        self._conn_env, self._secrets = parse_database_url(url)
        self.binary = find_psql()
        self.command = [self.binary, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-At", "-f", "-"]

    def redact(self, text: str) -> str:
        return redact_secrets(text, self._secrets)

    def _env(self, use_schema: bool) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
        env.update(self._conn_env)
        if use_schema and self.schema:
            env["PGOPTIONS"] = f"-c search_path={self.schema}"
        return env

    def run(self, sql: str, *, use_schema: bool = True, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        payload = sql
        if use_schema and self.schema:
            payload = f'SET search_path TO "{self.schema}";\n{sql}'
        try:
            proc = subprocess.run(
                self.command,
                input=payload,
                text=True,
                capture_output=True,
                env=self._env(use_schema),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise CheckFailure(f"psql timed out after {timeout}s") from None
        except OSError as exc:
            raise CheckFailure(f"could not run psql: {self.redact(str(exc))}") from None
        if check and proc.returncode != 0:
            detail = self.redact((proc.stderr or proc.stdout or "").strip())
            raise CheckFailure(f"psql exited {proc.returncode}: {detail}")
        return proc

    def scalar(self, sql: str) -> str:
        return self.run(sql).stdout.strip()

    def rows(self, sql: str) -> list[str]:
        out = self.run(sql).stdout.strip()
        return out.splitlines() if out else []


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

    def harness_safety_self_checks() -> str:
        scheme = "postgres" + "ql"
        fake_pw = "fake-" + "cred" + "-value"
        fake_url = f"{scheme}://user:{fake_pw}@127.0.0.1:1/db"
        probe = Psql(fake_url)
        argv = " ".join(probe.command)
        if fake_pw in argv or fake_url in argv:
            raise CheckFailure("database URL or password appeared in psql argv")
        probe_env = probe._env(True)
        if probe_env.get("PGPASSWORD") != fake_pw:
            raise CheckFailure("password was not passed through PGPASSWORD env")
        redacted = probe.redact(f"failed for {fake_url} using {fake_pw}")
        if fake_pw in redacted or fake_url in redacted:
            raise CheckFailure("redaction left credentials in output")
        question_secret = "FAKEpw" + "?TAILSECRET"
        question_url = f"{scheme}://user:{question_secret}@127.0.0.1:1/db"
        question_probe = Psql(question_url)
        if question_probe._conn_env.get("PGPASSWORD") != question_secret:
            raise CheckFailure("password containing unencoded ? was not parsed into PG env")
        if "FAKEpw" in " ".join(question_probe.command) or "TAILSECRET" in " ".join(question_probe.command):
            raise CheckFailure("password fragment appeared in psql argv")
        question_redacted = question_probe.redact(f"failed for {question_url} using {question_secret}")
        if "FAKEpw" in question_redacted or "TAILSECRET" in question_redacted:
            raise CheckFailure("redaction left question-mark password fragment in output")
        for bad_url, secret_fragment in (
            (fake_url + "?options=-csearch_path%3Dpublic", "options"),
            (fake_url + "?unsupported=TAILSECRET", "TAILSECRET"),
            (question_url + "?unsupported=TAILSECRET", "TAILSECRET"),
            (fake_url + "?sslmode=require&sslmode=disable", "require"),
            (question_url + "?sslmode=require&sslmode=disable", "require"),
        ):
            try:
                Psql(bad_url)
            except CheckFailure as exc:
                message = str(exc)
                if secret_fragment in message and secret_fragment != "options":
                    raise CheckFailure("parse error echoed URL/password fragment")
                if "options" not in message and secret_fragment == "options":
                    raise CheckFailure("options rejection message unclear")
                if fake_pw in message or "FAKEpw" in message or "TAILSECRET" in message:
                    raise CheckFailure("parse error echoed URL/password fragment")
            else:
                raise CheckFailure("disallowed URL parameter was accepted")
        timeout_probe = Psql(fake_url)
        timeout_probe.command = [sys.executable, "-c", "import time; time.sleep(5)"]
        try:
            timeout_probe.run("SELECT 1;", timeout=1)
        except CheckFailure as exc:
            if "timed out" not in str(exc) or fake_pw in str(exc) or fake_url in str(exc):
                raise CheckFailure(f"timeout message was not safely redacted: {exc}")
        else:
            raise CheckFailure("timeout self-check did not time out")
        for allowed in (
            "review_token_ref",
            "qa_token_ref",
            "review_token_configured",
            "qa_token_configured",
            "input_tokens",
            "api_key_ref",
            "webhook_secret_ref",
            "model_credential_refs",
            "auth_ref",
            "authorization_ref",
            "authorization_configured",
        ):
            if is_forbidden_secret_column(allowed):
                raise CheckFailure(f"allowed metadata column flagged: {allowed}")
        for forbidden in (
            "review_token",
            "api_key",
            "webhook_secret",
            "client_secret",
            "password",
            "secret",
            "token",
            "credential",
            "credentials",
            "cookie",
            "bearer",
            "passphrase",
            "client_key",
            "signing_key",
            "auth",
            "authorization",
        ):
            if not is_forbidden_secret_column(forbidden):
                raise CheckFailure(f"forbidden secret-like column missed: {forbidden}")
        return "env-only auth, redacted errors/timeouts, unencoded-? password safe, options/query rejection, secret-name rules"

    checks.record("harness secret/schema safety self-checks", harness_safety_self_checks)

    def apply_migrations() -> str:
        current = psql.scalar("SELECT current_schema();")
        if current != psql.schema:
            raise CheckFailure(f"session schema is {current!r}, expected {psql.schema!r}")
        for path in migration_files:
            if path.name == "0009_environment_profile_metadata.sql":
                # Upgrade path: a pre-0009 database may already contain repo_environment_meta
                # rows with profile_version/profile_hash and no new metadata columns. Insert
                # coherent and incoherent legacy rows, then prove 0009 applies cleanly and
                # backfills them untrusted without aborting on the new constraints.
                psql.run(
                    """
INSERT INTO workspace (id, name, slug) VALUES ('ws_legacy', 'Legacy Workspace', 'legacy-workspace');
INSERT INTO project (id, workspace_id, name) VALUES ('proj_legacy', 'ws_legacy', 'Legacy Project');
INSERT INTO repository (id, workspace_id, github_repo_id, full_name) VALUES
    ('repo_legacy_both', 'ws_legacy', 1001, 'Weftsh/legacy-both'),
    ('repo_legacy_version', 'ws_legacy', 1002, 'Weftsh/legacy-version'),
    ('repo_legacy_hash', 'ws_legacy', 1003, 'Weftsh/legacy-hash');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_legacy', 'proj_legacy', 'repo_legacy_both'),
    ('ws_legacy', 'proj_legacy', 'repo_legacy_version'),
    ('ws_legacy', 'proj_legacy', 'repo_legacy_hash');
INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_version, profile_hash)
VALUES
    ('ws_legacy', 'proj_legacy', 'repo_legacy_both', 'legacy-v1', repeat('a', 64)),
    ('ws_legacy', 'proj_legacy', 'repo_legacy_version', 'legacy-v2', NULL),
    ('ws_legacy', 'proj_legacy', 'repo_legacy_hash', NULL, repeat('b', 64));
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, head_sha)
VALUES ('job_legacy_pr', 'ws_legacy', 'proj_legacy', 'repo_legacy_both', 'key:legacy_pr', 'pr', 1,
        'reviewer', repeat('c', 40));
"""
                )
            psql.run(path.read_text(encoding="utf-8"))
            if path.name == "0009_environment_profile_metadata.sql":
                legacy_both = psql.scalar(
                    "SELECT coalesce(profile_version, '') || ':' || coalesce(profile_hash, '') || ':' || "
                    "coalesce(profile_source, '') || ':' || trusted "
                    "FROM repo_environment_meta WHERE workspace_id = 'ws_legacy' AND repo_id = 'repo_legacy_both';"
                )
                if legacy_both != f"legacy-v1:{'a' * 64}:default_branch:false":
                    raise CheckFailure(f"legacy coherent profile row not backfilled untrusted: {legacy_both}")
                legacy_bad = psql.scalar(
                    "SELECT count(*) FROM repo_environment_meta WHERE workspace_id = 'ws_legacy' "
                    "AND repo_id IN ('repo_legacy_version', 'repo_legacy_hash') "
                    "AND profile_version IS NULL AND profile_hash IS NULL AND profile_source IS NULL "
                    "AND NOT trusted;"
                )
                if legacy_bad != "2":
                    raise CheckFailure(f"legacy incoherent profile rows not normalized to empty untrusted: {legacy_bad}")
                legacy_job = psql.scalar(
                    "SELECT count(*) FROM job WHERE id = 'job_legacy_pr' "
                    "AND pr_from_fork IS NULL AND pr_from_fork_head_sha IS NULL;"
                )
                if legacy_job != "1":
                    raise CheckFailure("legacy PR job is not left unclassified by 0009")
                psql.run("DELETE FROM job WHERE id = 'job_legacy_pr'; DELETE FROM workspace WHERE id = 'ws_legacy';")
        current_after = psql.scalar("SELECT current_schema();")
        if current_after != psql.schema:
            raise CheckFailure(f"post-migration schema is {current_after!r}, expected {psql.schema!r}")
        return ", ".join(path.name for path in migration_files)

    checks.record("apply migrations inside temporary schema", apply_migrations)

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

    def forbidden_content_and_secret_name_scan() -> str:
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
            if is_forbidden_secret_column(ref.split(".", 1)[1])
        ]
        if bad_content:
            raise CheckFailure(f"forbidden content column names: {', '.join(sorted(bad_content))}")
        if bad_secret:
            raise CheckFailure(f"forbidden secret-value column names: {', '.join(sorted(bad_secret))}")
        psql.run(
            "CREATE TABLE negative_secret_fixture ("
            "review_token text, api_key text, webhook_secret text, "
            "client_secret text, password text, token text, secret text, "
            "credential text, credentials text, cookie text, bearer text, "
            "passphrase text, client_key text, signing_key text, auth text, \"authorization\" text);"
        )
        try:
            fixture_rows = psql.rows(
                "SELECT table_name || '.' || column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'negative_secret_fixture';"
            )
            caught = {
                ref.split(".", 1)[1]
                for ref in fixture_rows
                if is_forbidden_secret_column(ref.split(".", 1)[1])
            }
            expected = {
                "review_token", "api_key", "webhook_secret", "client_secret",
                "password", "token", "secret", "credential", "credentials",
                "cookie", "bearer", "passphrase", "client_key", "signing_key",
                "auth", "authorization",
            }
            if not expected.issubset(caught):
                raise CheckFailure(
                    f"negative secret fixture missed: {', '.join(sorted(expected - caught))}"
                )
        finally:
            psql.run("DROP TABLE negative_secret_fixture;")
        return f"scanned {len(rows)} column names; negative secret fixture caught {len(expected)} forbidden columns"

    checks.record("column-name guard (content + secret-like names, negative fixture)", forbidden_content_and_secret_name_scan)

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
            if not lowered.startswith(f"create unique index {name} "):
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
            fragments=("workspace_id", "job_key", "queued", "leased", "running"),
        )
        require_unique_partial(
            "lease_one_active_per_job_idx",
            table="lease",
            fragments=("workspace_id", "job_id", "active"),
        )
        require_unique_partial(
            "server_release_one_active_idx",
            table="server_release",
            fragments=("workspace_id", "server_id", "active"),
        )
        require_unique_partial(
            "lease_budget_reservation_unique_idx",
            table="lease",
            fragments=("workspace_id", "project_id", "budget_reservation_id", "not null"),
        )
        require_unique_partial(
            "budget_reservation_one_open_per_job_idx",
            table="budget_reservation",
            fragments=("workspace_id", "project_id", "job_id", "state = 'open'", "job_id is not null"),
        )
        require_unique_partial(
            "github_role_app_installation_unique_idx",
            table="github_role_app",
            fragments=("installation_id", "not null"),
        )

        constraints = psql.rows(
            "SELECT conrelid::regclass || ' :: ' || conname || ' :: ' || pg_get_constraintdef(oid) "
            "FROM pg_constraint WHERE connamespace = current_schema()::regnamespace;"
        )
        defs = [row.lower() for row in constraints]

        def require_constraint(table: str, needles: tuple[str, ...]) -> None:
            if not any(
                re.search(rf"(?:^|\.){re.escape(table)}\b", row) and all(needle in row for needle in needles)
                for row in defs
            ):
                raise CheckFailure(f"missing constraint on {table}: {'; '.join(needles)}")

        require_constraint("job_usage", ("unique (run_id, attempt, model)",))
        require_constraint("delivery", ("primary key (workspace_id, scope_repo_id, delivery_id)",))
        require_constraint("project_repo", ("primary key (workspace_id, repo_id)",))
        require_constraint("job", ("foreign key (workspace_id, project_id)", "references project("))
        require_constraint("job", ("foreign key (workspace_id, repo_id)", "references repository("))
        require_constraint(
            "job_usage",
            ("foreign key (workspace_id, project_id, repo_id, run_id)", "references job(workspace_id, project_id, repo_id, id)"),
        )
        require_constraint(
            "lease",
            ("foreign key (workspace_id, project_id, job_id)", "references job(workspace_id, project_id, id)"),
        )
        require_constraint(
            "job_attempt",
            ("foreign key (workspace_id, project_id, repo_id, job_id)", "references job(workspace_id, project_id, repo_id, id)"),
        )
        require_constraint(
            "delivery",
            ("foreign key (workspace_id, project_id, repository_id, job_id)", "references job(workspace_id, project_id, repo_id, id)"),
        )
        require_constraint(
            "failover_event",
            ("foreign key (workspace_id, project_id, job_id)", "references job(workspace_id, project_id, id)"),
        )
        require_constraint(
            "job_checkpoint_meta",
            ("foreign key (workspace_id, project_id, job_id)", "references job(workspace_id, project_id, id)"),
        )
        require_constraint(
            "setup_run_meta",
            ("foreign key (workspace_id, project_id, repo_id, job_id)", "references job(workspace_id, project_id, repo_id, id)"),
        )
        require_constraint(
            "job_model_chain",
            ('primary key (workspace_id, project_id, job_id, "position")',),
        )
        require_constraint(
            "job_model_chain",
            ("foreign key (workspace_id, project_id, job_id)", "references job(workspace_id, project_id, id) on delete cascade"),
        )
        require_constraint(
            "lease",
            ("foreign key (workspace_id, project_id, budget_reservation_id)", "references budget_reservation(workspace_id, project_id, id) on delete restrict"),
        )
        fk_count = sum(1 for row in constraints if " :: " in row and "foreign key" in row.lower())
        if fk_count < 30:
            raise CheckFailure(f"expected composite FK coverage, found {fk_count}")
        return f"workspace-scoped partial indexes, composite tenant FKs, {fk_count} foreign keys"

    checks.record("partial unique indexes and tenant-scoped constraints", partial_unique_indexes)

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
        psql.run(expect_failure_block(
            """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_dup_active', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:1:build:abc', 'issue', 1, 'build')
""",
            "unique_violation",
            "duplicate active job was accepted",
        ))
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
        psql.run(expect_failure_block(
            """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_dup_leased', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:1:build:abc', 'issue', 1, 'build')
""",
            "unique_violation",
            "duplicate active job was accepted after terminal re-arm",
        ))
        states = psql.scalar(
            "SELECT string_agg(id || '=' || state, ',' ORDER BY id) FROM job "
            "WHERE job_key = 'example/repo:issue:1:build:abc' AND workspace_id = 'ws_test';"
        )
        if states != "job_1=succeeded,job_2=queued":
            raise CheckFailure(f"unexpected job states: {states}")
        return "one active per workspace+job_key; terminal re-arm allowed"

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
) ON CONFLICT (workspace_id, scope_repo_id, delivery_id) DO NOTHING;
"""
        )
        psql.run(expect_failure_block(
            """
INSERT INTO delivery (delivery_id, workspace_id, project_id, repository_id, source)
VALUES ('delivery_1', 'ws_test', 'proj_test', 'repo_test', 'github')
""",
            "unique_violation",
            "duplicate delivery_id was accepted in one workspace+repo",
        ))
        count = psql.scalar(
            "SELECT count(*) FROM delivery WHERE workspace_id = 'ws_test' AND delivery_id = 'delivery_1' "
            "AND scope_repo_id = 'repo_test';"
        )
        if count != "1":
            raise CheckFailure(f"expected one repo-scoped delivery row, found {count}")
        return "repo-scoped delivery primary key (workspace, scope_repo_id, delivery_id) + idempotent insert"

    checks.record("delivery idempotency", delivery_idempotency)

    def usage_uniqueness() -> str:
        psql.run(
            """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd,
    billing_kind, price_table_version, estimated, report_seq,
    input_rate_per_million, cached_rate_per_million, output_rate_per_million
) VALUES (
    'job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    100, 25, 40, 1234567, 'api', 'price-v1', false, 1,
    1000000, 100000, 2000000
);
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd,
    billing_kind, price_table_version, estimated, report_seq,
    input_rate_per_million, cached_rate_per_million, output_rate_per_million
) VALUES (
    'job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    100, 25, 40, 1234567, 'api', 'price-v1', false, 1,
    1000000, 100000, 2000000
) ON CONFLICT (run_id, attempt, model) DO NOTHING;
"""
        )
        psql.run(expect_failure_block(
            """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    est_cost_micro_usd, billing_kind, price_table_version, report_seq, estimated
) VALUES (
    'job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    1, 'api', 'price-v1', 1, false
)
""",
            "unique_violation",
            "duplicate usage (run, attempt, model) was accepted",
        ))
        psql.run(
            """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, cached_tokens, output_tokens, est_cost_micro_usd,
    billing_kind, price_table_version, estimated, report_seq,
    input_rate_per_million, cached_rate_per_million, output_rate_per_million
) VALUES
    ('job_1', 1, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-b',
     10, 0, 5, 800, 'api', 'price-v1', false, 1,
     1000000, 0, 2000000),
    ('job_1', 2, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
     0, 0, 0, 500, 'estimated', 'price-v1', true, 0, 0, 0, 0);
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

    def billing_metadata_constraints() -> str:
        expected_billing = (
            "cancel_at_period_end,current_period_end,last_event_created,plan,server_quantity,"
            "status,stripe_customer_id,stripe_subscription_id,updated_at,workspace_id"
        )
        expected_events = (
            "event_created,event_id,object_id,processed_at,status,stripe_customer_id,"
            "stripe_subscription_id,type,workspace_id"
        )
        billing_cols = psql.scalar(
            "SELECT string_agg(column_name, ',' ORDER BY column_name) "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'workspace_billing';"
        )
        event_cols = psql.scalar(
            "SELECT string_agg(column_name, ',' ORDER BY column_name) "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'stripe_webhook_event';"
        )
        if billing_cols != expected_billing:
            raise CheckFailure(f"workspace_billing columns are not metadata-only: {billing_cols}")
        if event_cols != expected_events:
            raise CheckFailure(f"stripe_webhook_event columns are not metadata-only: {event_cols}")
        psql.run(
            """
INSERT INTO workspace_billing (
    workspace_id, stripe_customer_id, stripe_subscription_id, plan, server_quantity,
    status, current_period_end, cancel_at_period_end, last_event_created
) VALUES (
    'ws_test', 'cus_test', 'sub_test', 'hosted', 3, 'active',
    to_timestamp(1800000000), false, 1700000000
);
INSERT INTO stripe_webhook_event (
    event_id, type, workspace_id, stripe_customer_id, stripe_subscription_id,
    object_id, status, event_created
) VALUES (
    'evt_test', 'customer.subscription.updated', 'ws_test', 'cus_test', 'sub_test',
    'sub_test', 'active', 1700000000
);
INSERT INTO stripe_webhook_event (
    event_id, type, workspace_id, stripe_customer_id, stripe_subscription_id,
    object_id, status, event_created
) VALUES (
    'evt_test', 'customer.subscription.updated', 'ws_test', 'cus_test', 'sub_test',
    'sub_test', 'active', 1700000000
) ON CONFLICT (event_id) DO NOTHING;
"""
        )
        psql.run(expect_failure_block(
            """
INSERT INTO workspace_billing (workspace_id, stripe_customer_id, last_event_created)
VALUES ('ws_other', 'cus_test', 1)
""",
            "unique_violation",
            "duplicate stripe_customer_id accepted across workspaces",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO workspace_billing (workspace_id, stripe_subscription_id, last_event_created)
VALUES ('ws_other', 'sub_test', 1)
""",
            "unique_violation",
            "duplicate stripe_subscription_id accepted across workspaces",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO workspace_billing (workspace_id, status, last_event_created)
VALUES ('ws_other', 'bogus', 1)
""",
            "check_violation",
            "invalid billing status accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO workspace_billing (workspace_id, server_quantity, last_event_created)
VALUES ('ws_other', 0, 1)
""",
            "check_violation",
            "zero server_quantity accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO workspace_billing (workspace_id, last_event_created)
VALUES ('ws_missing', 1)
""",
            "foreign_key_violation",
            "billing row without workspace accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO stripe_webhook_event (
    event_id, type, workspace_id, object_id, status, event_created
) VALUES ('evt_test', 'invoice.paid', 'ws_test', 'in_1', 'active', 1)
""",
            "unique_violation",
            "duplicate stripe event id accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO stripe_webhook_event (
    event_id, type, workspace_id, object_id, status, event_created
) VALUES ('evt_bad_status', 'invoice.paid', 'ws_test', 'in_1', 'bogus', 1)
""",
            "check_violation",
            "invalid event status accepted",
        ))
        summary = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM workspace_billing WHERE workspace_id = 'ws_test' AND "
            " stripe_customer_id = 'cus_test' AND stripe_subscription_id = 'sub_test' AND "
            " plan = 'hosted' AND server_quantity = 3 AND status = 'active' AND "
            " last_event_created = 1700000000) || ':' || "
            "(SELECT count(*) FROM stripe_webhook_event WHERE event_id = 'evt_test');"
        )
        if summary != "1:1":
            raise CheckFailure(f"billing metadata rows not stored idempotently: {summary}")
        return "32-table metadata schema; hosted billing columns enforced with no card/PII/raw-payload fields"

    checks.record("billing metadata and webhook idempotency constraints", billing_metadata_constraints)

    def console_auth_constraints() -> str:
        expected = {
            "console_user": "created_at,github_user_id,login,updated_at",
            "console_login_nonce": "consumed_at,created_at,expires_at,nonce_digest",
            "console_login_session": (
                "created_at,expires_at,github_user_id,last_seen_at,revoked_at,session_digest"
            ),
            "workspace_member": "created_at,github_user_id,role,workspace_id",
        }
        for table, columns in sorted(expected.items()):
            actual = psql.scalar(
                "SELECT string_agg(column_name, ',' ORDER BY column_name) "
                "FROM information_schema.columns "
                f"WHERE table_schema = current_schema() AND table_name = '{table}';"
            )
            if actual != columns:
                raise CheckFailure(f"{table} columns are not metadata-only: {actual}")
        psql.run(
            """
INSERT INTO workspace (id, name, plan) VALUES ('ws_console', 'Console Workspace', 'hosted');
INSERT INTO console_user (github_user_id, login) VALUES (4242, 'octocat');
INSERT INTO console_login_session (session_digest, github_user_id, expires_at)
VALUES (repeat('a', 64), 4242, now() + interval '1 hour');
INSERT INTO console_login_nonce (nonce_digest, expires_at)
VALUES (repeat('b', 64), now() + interval '10 minutes');
INSERT INTO workspace_member (workspace_id, github_user_id, role)
VALUES ('ws_console', 4242, 'owner');
"""
        )
        psql.run(expect_failure_block(
            "INSERT INTO console_user (github_user_id, login) VALUES (0, 'octocat')",
            "check_violation",
            "zero github_user_id accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO console_user (github_user_id, login) VALUES (4243, '-bad')",
            "check_violation",
            "invalid GitHub login accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO console_user (github_user_id, login) VALUES (4242, 'octocat')",
            "unique_violation",
            "duplicate console_user PK accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO console_login_session (session_digest, github_user_id, expires_at) "
            "VALUES (repeat('c', 63), 4242, now() + interval '1 hour')",
            "check_violation",
            "short session digest accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO console_login_session (session_digest, github_user_id, expires_at) "
            "VALUES (upper(repeat('c', 64)), 4242, now() + interval '1 hour')",
            "check_violation",
            "non-lowercase session digest accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO console_login_session (session_digest, github_user_id, expires_at) "
            "VALUES (repeat('d', 64), 9999, now() + interval '1 hour')",
            "foreign_key_violation",
            "session for missing console_user accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO console_login_session (session_digest, github_user_id, created_at, expires_at) "
            "VALUES (repeat('e', 64), 4242, now(), now())",
            "check_violation",
            "session with non-positive expiry accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO console_login_nonce (nonce_digest, expires_at) "
            "VALUES (repeat('f', 63), now() + interval '10 minutes')",
            "check_violation",
            "short nonce digest accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO workspace_member (workspace_id, github_user_id, role) "
            "VALUES ('ws_console', 4242, 'member')",
            "unique_violation",
            "duplicate workspace_member accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO workspace_member (workspace_id, github_user_id, role) "
            "VALUES ('ws_console', 4242, 'bogus')",
            "check_violation",
            "invalid workspace_member role accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO workspace_member (workspace_id, github_user_id, role) "
            "VALUES ('ws_missing', 4242, 'member')",
            "foreign_key_violation",
            "workspace_member for missing workspace accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO workspace_member (workspace_id, github_user_id, role) "
            "VALUES ('ws_console', 9999, 'member')",
            "foreign_key_violation",
            "workspace_member for missing console_user accepted",
        ))
        summary = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM console_user WHERE github_user_id = 4242 AND login = 'octocat') || ':' || "
            "(SELECT count(*) FROM console_login_session WHERE session_digest = repeat('a', 64) AND github_user_id = 4242) || ':' || "
            "(SELECT count(*) FROM console_login_nonce WHERE nonce_digest = repeat('b', 64)) || ':' || "
            "(SELECT count(*) FROM workspace_member WHERE workspace_id = 'ws_console' AND github_user_id = 4242 AND role = 'owner');"
        )
        if summary != "1:1:1:1":
            raise CheckFailure(f"console auth metadata rows not stored as expected: {summary}")
        return "32-table metadata schema; console auth digest/session/membership constraints enforced with no email/avatar/OAuth-token/cookie columns"

    checks.record("console auth metadata and membership constraints", console_auth_constraints)

    def open_artifacts_connection_constraints() -> str:
        expected = (
            "connection_id,control_plane_enabled,created_at,disabled_at,enabled_at,"
            "github_user_id,local_enrollment_present,revoked_at,status,updated_at,workspace_id"
        )
        actual = psql.scalar(
            "SELECT string_agg(column_name, ',' ORDER BY column_name) "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'open_artifacts_connection';"
        )
        if actual != expected:
            raise CheckFailure(f"open_artifacts_connection columns are not metadata-only: {actual}")
        psql.run(
            """
INSERT INTO workspace (id, name) VALUES
    ('ws_artifacts', 'Artifacts Workspace'),
    ('ws_artifacts_other', 'Other Artifacts Workspace'),
    ('ws_artifacts_del', 'Deleted Artifacts Workspace');
INSERT INTO console_user (github_user_id, login) VALUES
    (5301, 'artifact-owner'),
    (5302, 'artifact-outsider'),
    (5303, 'artifact-member'),
    (5304, 'artifact-delete');
INSERT INTO workspace_member (workspace_id, github_user_id, role) VALUES
    ('ws_artifacts', 5301, 'owner'),
    ('ws_artifacts', 5303, 'member'),
    ('ws_artifacts_other', 5302, 'owner'),
    ('ws_artifacts_del', 5304, 'owner');
INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id)
VALUES ('conn_default', 'ws_artifacts', 5301);
"""
        )
        default_row = psql.scalar(
            "SELECT status || ':' || control_plane_enabled || ':' || local_enrollment_present || ':' || "
            "(enabled_at IS NULL) || ':' || (disabled_at IS NULL) || ':' || (revoked_at IS NULL) "
            "FROM open_artifacts_connection WHERE connection_id = 'conn_default' "
            "AND workspace_id = 'ws_artifacts' AND github_user_id = 5301;"
        )
        if default_row != "not_connected:false:false:true:true:true":
            raise CheckFailure(f"default connection is not default-off: {default_row}")
        negatives = [
            (
                "duplicate connection_id",
                "INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id) "
                "VALUES ('conn_default', 'ws_artifacts', 5301)",
                "unique_violation",
            ),
            (
                "non-member user",
                "INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id) "
                "VALUES ('conn_outsider', 'ws_artifacts', 5302)",
                "foreign_key_violation",
            ),
            (
                "cross-workspace member mismatch",
                "INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id) "
                "VALUES ('conn_cross', 'ws_artifacts_other', 5301)",
                "foreign_key_violation",
            ),
            (
                "invalid connection id",
                "INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id) "
                "VALUES ('conn..bad', 'ws_artifacts', 5301)",
                "check_violation",
            ),
            (
                "invalid status",
                "INSERT INTO open_artifacts_connection "
                "(connection_id, workspace_id, github_user_id, status) "
                "VALUES ('conn_status', 'ws_artifacts', 5301, 'bogus')",
                "check_violation",
            ),
            (
                "enabled without two keys",
                "INSERT INTO open_artifacts_connection "
                "(connection_id, workspace_id, github_user_id, status, enabled_at) "
                "VALUES ('conn_enabled_bad', 'ws_artifacts', 5301, 'enabled', now())",
                "check_violation",
            ),
            (
                "enabled without enabled_at",
                "INSERT INTO open_artifacts_connection "
                "(connection_id, workspace_id, github_user_id, status, control_plane_enabled, "
                "local_enrollment_present) "
                "VALUES ('conn_enabled_ts', 'ws_artifacts', 5301, 'enabled', true, true)",
                "check_violation",
            ),
            (
                "host_ready with control-plane key",
                "INSERT INTO open_artifacts_connection "
                "(connection_id, workspace_id, github_user_id, status, control_plane_enabled, "
                "local_enrollment_present) "
                "VALUES ('conn_host_bad', 'ws_artifacts', 5301, 'host_ready', true, true)",
                "check_violation",
            ),
            (
                "disabled without timestamps",
                "INSERT INTO open_artifacts_connection "
                "(connection_id, workspace_id, github_user_id, status, local_enrollment_present) "
                "VALUES ('conn_disabled_bad', 'ws_artifacts', 5301, 'disabled', true)",
                "check_violation",
            ),
            (
                "revoked without revoked_at",
                "INSERT INTO open_artifacts_connection "
                "(connection_id, workspace_id, github_user_id, status) "
                "VALUES ('conn_revoked_bad', 'ws_artifacts', 5301, 'revoked')",
                "check_violation",
            ),
            (
                "not_connected with control-plane key",
                "UPDATE open_artifacts_connection SET control_plane_enabled = true "
                "WHERE connection_id = 'conn_default'",
                "check_violation",
            ),
        ]
        for label, statement, sqlstate in negatives:
            psql.run(expect_failure_block(statement, sqlstate, f"{label} was accepted"))
        psql.run(
            """
UPDATE open_artifacts_connection
SET status = 'host_ready', local_enrollment_present = true, updated_at = now()
WHERE connection_id = 'conn_default' AND workspace_id = 'ws_artifacts' AND github_user_id = 5301;
UPDATE open_artifacts_connection
SET status = 'enabled', control_plane_enabled = true, enabled_at = now(),
    disabled_at = NULL, revoked_at = NULL, updated_at = now()
WHERE connection_id = 'conn_default' AND workspace_id = 'ws_artifacts' AND github_user_id = 5301;
UPDATE open_artifacts_connection
SET status = 'disabled', control_plane_enabled = false, disabled_at = now(), updated_at = now()
WHERE connection_id = 'conn_default' AND workspace_id = 'ws_artifacts' AND github_user_id = 5301;
UPDATE open_artifacts_connection
SET status = 'enabled', control_plane_enabled = true, enabled_at = now(),
    disabled_at = NULL, updated_at = now()
WHERE connection_id = 'conn_default' AND workspace_id = 'ws_artifacts' AND github_user_id = 5301;
UPDATE open_artifacts_connection
SET status = 'revoked', control_plane_enabled = false, local_enrollment_present = false,
    enabled_at = NULL, disabled_at = NULL, revoked_at = now(), updated_at = now()
WHERE connection_id = 'conn_default' AND workspace_id = 'ws_artifacts' AND github_user_id = 5301;
INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id)
VALUES ('conn_identity', 'ws_artifacts', 5301);
INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id)
VALUES ('conn_member', 'ws_artifacts', 5303);
INSERT INTO open_artifacts_connection (connection_id, workspace_id, github_user_id)
VALUES ('conn_workspace', 'ws_artifacts_del', 5304);
DELETE FROM workspace_member WHERE workspace_id = 'ws_artifacts' AND github_user_id = 5303;
DELETE FROM workspace WHERE id = 'ws_artifacts_del';
"""
        )
        life = psql.scalar(
            "SELECT status || ':' || control_plane_enabled || ':' || local_enrollment_present || ':' || "
            "(enabled_at IS NULL) || ':' || (disabled_at IS NULL) || ':' || (revoked_at IS NOT NULL) "
            "FROM open_artifacts_connection WHERE connection_id = 'conn_default';"
        )
        if life != "revoked:false:false:true:true:true":
            raise CheckFailure(f"connection lifecycle did not end revoked/fail-closed: {life}")
        cascade = psql.scalar(
            "SELECT (SELECT count(*) FROM open_artifacts_connection WHERE connection_id = 'conn_member') || ':' || "
            "(SELECT count(*) FROM open_artifacts_connection WHERE connection_id = 'conn_workspace');"
        )
        if cascade != "0:0":
            raise CheckFailure(f"connection metadata was not removed with member/workspace: {cascade}")
        terminal_negatives = [
            (
                "revoked connection update",
                "UPDATE open_artifacts_connection SET updated_at = now() WHERE connection_id = 'conn_default'",
                "check_violation",
            ),
            (
                "revoked connection re-enable",
                "UPDATE open_artifacts_connection SET status = 'enabled', control_plane_enabled = true, "
                "local_enrollment_present = true, enabled_at = now(), revoked_at = NULL, updated_at = now() "
                "WHERE connection_id = 'conn_default'",
                "check_violation",
            ),
            (
                "connection identity change",
                "UPDATE open_artifacts_connection SET connection_id = 'conn_renamed' "
                "WHERE connection_id = 'conn_identity'",
                "check_violation",
            ),
            (
                "connection tenant move",
                "UPDATE open_artifacts_connection SET workspace_id = 'ws_artifacts_other' "
                "WHERE connection_id = 'conn_identity'",
                "check_violation",
            ),
        ]
        for label, statement, sqlstate in terminal_negatives:
            psql.run(expect_failure_block(statement, sqlstate, f"{label} was accepted"))
        return "metadata-only default-off connection, two-key/status checks, membership FK, terminal revocation trigger and member/workspace cascade"

    checks.record("Open Artifacts connection metadata and lifecycle constraints", open_artifacts_connection_constraints)

    def github_apps_constraints() -> str:
        expected = {
            "github_role_app": (
                "app_id,app_slug,configured_at,installation_id,installation_status,installed_at,"
                "pending_claimed_at,pending_installation_id,role,signing_key_ref,source,updated_at,"
                "webhook_secret_ref,workspace_id"
            ),
            "github_app_install_state": (
                "consumed_at,created_at,expires_at,github_user_id,role,source,state_digest,workspace_id"
            ),
        }
        for table, columns in sorted(expected.items()):
            actual = psql.scalar(
                "SELECT string_agg(column_name, ',' ORDER BY column_name) "
                "FROM information_schema.columns "
                f"WHERE table_schema = current_schema() AND table_name = '{table}';"
            )
            if actual != columns:
                raise CheckFailure(f"{table} columns are not metadata-only: {actual}")
        app_idx = psql.scalar(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = 'github_role_app_workspace_app_unique_idx';"
        )
        if "CREATE UNIQUE INDEX" not in app_idx.upper() or "workspace_id, app_id" not in app_idx.lower():
            raise CheckFailure(f"github_role_app workspace/app unique index is missing or not unique: {app_idx}")
        psql.run(
            """
INSERT INTO github_role_app (
    workspace_id, role, source, app_id, app_slug, installation_id,
    installation_status, signing_key_ref, webhook_secret_ref, installed_at
) VALUES (
    'ws_console', 'build', 'hosted', 101, 'weft-factory-build', 777,
    'installed', 'kms://weft/build', 'secret-ref://weft/webhook', now()
);
INSERT INTO github_role_app (
    workspace_id, role, source, app_id, app_slug, signing_key_ref
) VALUES (
    'ws_console', 'qa', 'self_host', 102, 'weft-factory-qa', 'secret-ref://weft/qa'
);
"""
        )
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review')",
            "check_violation",
            "self-host role app without signing_key_ref accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'bogus', 'self_host', 103, 'weft-factory-review', 'kms://weft/review')",
            "check_violation",
            "invalid GitHub app role accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'other', 103, 'weft-factory-review', 'kms://weft/review')",
            "check_violation",
            "invalid GitHub app source accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 0, 'weft-factory-review', 'kms://weft/review')",
            "check_violation",
            "zero GitHub app id accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'Bad/Slug', 'kms://weft/review')",
            "check_violation",
            "invalid GitHub app slug accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 'https://example.test/key')",
            "check_violation",
            "non-secret-ref signing_key_ref accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 'kms://weft/review key')",
            "check_violation",
            "whitespace signing_key_ref accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref, webhook_secret_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 'kms://weft/review', 'plain-secret')",
            "check_violation",
            "non-ref webhook_secret_ref accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, installation_id, installation_status, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 0, 'installed', 'kms://weft/review')",
            "check_violation",
            "zero installation_id accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, installation_status, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 'bogus', 'kms://weft/review')",
            "check_violation",
            "invalid installation_status accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 101, 'weft-factory-review', 'kms://weft/review')",
            "unique_violation",
            "duplicate (workspace_id, app_id) accepted across roles",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, installation_status, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 'pending_verification', 'kms://weft/review')",
            "check_violation",
            "pending_verification without pending_installation_id accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, installation_id, pending_installation_id, installation_status, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 777, 778, 'pending_verification', 'kms://weft/review')",
            "check_violation",
            "pending_verification with active installation_id accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, installation_status, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 'installed', 'kms://weft/review')",
            "check_violation",
            "installed status without installation_id accepted",
        ))
        for bad_ref in (
            "secret-ref://ghp_placeholder",
            "kms://eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
            "kms://-----BEGINPRIVATEKEY-----",
            "kms://arn:aws:kms:us-east-1:123456789012:key/abc",
            "kms://weft/../build",
        ):
            psql.run(expect_failure_block(
                "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
                f"VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', '{bad_ref}')",
                "check_violation",
                f"secret-shaped signing_key_ref accepted: {bad_ref}",
            ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, installation_id, installation_status, signing_key_ref) "
            "VALUES ('ws_console', 'review', 'self_host', 103, 'weft-factory-review', 777, 'installed', 'kms://weft/review')",
            "unique_violation",
            "duplicate installation_id accepted across roles/workspaces",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_console', 'build', 'hosted', 104, 'weft-factory-build-2', 'kms://weft/build')",
            "unique_violation",
            "duplicate (workspace_id, role) role app accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref) "
            "VALUES ('ws_missing', 'build', 'self_host', 105, 'weft-factory-build', 'kms://weft/build')",
            "foreign_key_violation",
            "GitHub role app for missing workspace accepted",
        ))
        psql.run(
            """
INSERT INTO github_app_install_state (
    state_digest, workspace_id, github_user_id, role, source, expires_at
) VALUES (
    repeat('c', 64), 'ws_console', 4242, 'build', 'hosted', now() + interval '10 minutes'
);
"""
        )
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at) "
            "VALUES (repeat('c', 64), 'ws_console', 4242, 'qa', 'self_host', now() + interval '10 minutes')",
            "unique_violation",
            "duplicate install state digest accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at) "
            "VALUES (repeat('C', 64), 'ws_console', 4242, 'qa', 'self_host', now() + interval '10 minutes')",
            "check_violation",
            "uppercase install state digest accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at) "
            "VALUES (repeat('d', 63), 'ws_console', 4242, 'qa', 'self_host', now() + interval '10 minutes')",
            "check_violation",
            "short install state digest accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, created_at, expires_at) "
            "VALUES (repeat('d', 64), 'ws_console', 4242, 'qa', 'self_host', now(), now())",
            "check_violation",
            "install state with non-positive expiry accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at) "
            "VALUES (repeat('d', 64), 'ws_missing', 4242, 'qa', 'self_host', now() + interval '10 minutes')",
            "foreign_key_violation",
            "install state for missing workspace accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at) "
            "VALUES (repeat('d', 64), 'ws_console', 9999, 'qa', 'self_host', now() + interval '10 minutes')",
            "foreign_key_violation",
            "install state for missing console_user accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at) "
            "VALUES (repeat('d', 64), 'ws_console', 4242, 'bogus', 'self_host', now() + interval '10 minutes')",
            "check_violation",
            "install state with invalid role accepted",
        ))
        psql.run(expect_failure_block(
            "INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at) "
            "VALUES (repeat('d', 64), 'ws_console', 4242, 'qa', 'other', now() + interval '10 minutes')",
            "check_violation",
            "install state with invalid source accepted",
        ))
        psql.run(
            """
INSERT INTO workspace (id, name, plan) VALUES ('ws_github_cascade', 'Cascade Workspace', 'self_host');
INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, signing_key_ref)
VALUES ('ws_github_cascade', 'ops', 'self_host', 201, 'weft-factory-ops', 'kms://weft/ops');
INSERT INTO github_role_app (workspace_id, role, source, app_id, app_slug, pending_installation_id, installation_status, signing_key_ref, pending_claimed_at)
VALUES ('ws_github_cascade', 'build', 'self_host', 101, 'weft-factory-build', 888, 'pending_verification', 'kms://weft/build', now());
INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at)
VALUES (repeat('e', 64), 'ws_github_cascade', 4242, 'ops', 'self_host', now() + interval '10 minutes');
DELETE FROM workspace WHERE id = 'ws_github_cascade';
INSERT INTO console_user (github_user_id, login) VALUES (4999, 'cascade-user');
INSERT INTO workspace (id, name, plan) VALUES ('ws_github_cascade2', 'Cascade User Workspace', 'hosted');
INSERT INTO github_app_install_state (state_digest, workspace_id, github_user_id, role, source, expires_at)
VALUES (repeat('f', 64), 'ws_github_cascade2', 4999, 'ops', 'hosted', now() + interval '10 minutes');
DELETE FROM console_user WHERE github_user_id = 4999;
"""
        )
        summary = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM github_role_app WHERE workspace_id = 'ws_console' AND role = 'build' "
            " AND app_id = 101 AND app_slug = 'weft-factory-build' AND installation_id = 777 "
            " AND installation_status = 'installed' AND signing_key_ref = 'kms://weft/build' "
            " AND webhook_secret_ref = 'secret-ref://weft/webhook') || ':' || "
            "(SELECT count(*) FROM github_role_app WHERE workspace_id = 'ws_console' AND role = 'qa' "
            " AND source = 'self_host' AND installation_id IS NULL AND signing_key_ref = 'secret-ref://weft/qa') || ':' || "
            "(SELECT count(*) FROM github_app_install_state WHERE state_digest = repeat('c', 64) "
            " AND workspace_id = 'ws_console' AND github_user_id = 4242 AND consumed_at IS NULL) || ':' || "
            "(SELECT count(*) FROM github_role_app WHERE workspace_id = 'ws_github_cascade') || ':' || "
            "(SELECT count(*) FROM github_app_install_state WHERE state_digest IN (repeat('e', 64), repeat('f', 64)));"
        )
        if summary != "1:1:1:0:0":
            raise CheckFailure(f"GitHub app registry/install state rows wrong: {summary}")
        return "32-table metadata schema; GitHub app registry/install state pending-vs-active semantics, strict refs, unique app ids/installation id and cascades enforced"


    checks.record("GitHub app registry and install state metadata constraints", github_apps_constraints)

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
        psql.run(expect_failure_block(
            """
INSERT INTO lease (
    workspace_id, project_id, job_id, attempt, server_id, expires_at
) VALUES (
    'ws_test', 'proj_test', 'job_2', 2, 'srv_test', now() + interval '90 seconds'
)
""",
            "unique_violation",
            "second active lease for one job was accepted",
        ))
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
        psql.run(expect_failure_block(
            """
INSERT INTO lease (
    workspace_id, project_id, job_id, attempt, server_id, acquired_at, expires_at
) VALUES (
    'ws_test', 'proj_test', 'job_3', 1, 'srv_test', now(), now() - interval '1 second'
)
""",
            "check_violation",
            "lease with expires_at <= acquired_at was accepted",
        ))
        active = psql.scalar(
            "SELECT count(*) FROM lease WHERE job_id = 'job_2' AND state = 'active';"
        )
        if active != "1":
            raise CheckFailure(f"expected one active lease after release/reacquire, found {active}")
        return "one active lease per job; expiry check enforced"

    checks.record("lease uniqueness and validity constraints", lease_constraints)

    def grant_issue_constraints() -> str:
        def insert(job: str, lease: str, lifetime: str, role: str = "build") -> str:
            return (
                "INSERT INTO github_app_grant_issue (workspace_id, project_id, job_id, lease_id, attempt, "
                "server_id, worker_id, role, app_id, installation_id, repo_full_name, permissions, issued_at, "
                f"expires_at) VALUES ('ws_test', 'proj_test', '{job}', {lease}, 2, 'srv_test', 'worker-2', "
                f"'{role}', 1, 2, 'Weftsh/mill', 'metadata:read', now(), now() + interval '{lifetime}')"
            )

        lease_id = psql.scalar("SELECT id FROM lease WHERE job_id = 'job_2' AND state = 'active';")
        for statement, violation, message in (
            (insert("job_2", lease_id, "61 minutes"), "check_violation", "ceiling above one hour was accepted"),
            (insert("job_2", lease_id, "0 seconds"), "check_violation", "empty grant lifetime was accepted"),
            (insert("job_2", lease_id, "5 minutes", "admin"), "check_violation", "unknown role was accepted"),
            (insert("job_3", lease_id, "5 minutes"), "foreign_key_violation", "lease of another job was accepted"),
        ):
            psql.run(expect_failure_block(statement, violation, message))
        psql.run(insert("job_2", lease_id, "1 hour") + ";")
        psql.run(expect_failure_block(
            insert("job_2", lease_id, "5 minutes"), "unique_violation", "second issue for one lease was accepted"
        ))
        psql.run("DELETE FROM github_app_grant_issue WHERE workspace_id = 'ws_test';")
        return "one issue per lease; role, one-hour ceiling and lease/job binding enforced"

    checks.record("lease grant ledger constraints", grant_issue_constraints)

    def worker_runtime_constraints() -> str:
        psql.run(
            """
UPDATE server
SET connect_digest = repeat('a', 64),
    connect_digest_issued_at = now(),
    runtime_supported = true,
    reported_cores = 8,
    reported_mem_gb = 16,
    reported_disk_gb = 80
WHERE id = 'srv_test';
INSERT INTO server_capability (workspace_id, server_id, kind, name, status)
VALUES
    ('ws_test', 'srv_test', 'provider', 'anthropic', 'ready'),
    ('ws_test', 'srv_test', 'model', 'claude-sonnet', 'rate_limited'),
    ('ws_test', 'srv_test', 'runtime', 'cgroup-v2', 'ready');
"""
        )
        psql.run(expect_failure_block(
            "UPDATE server SET connect_digest = repeat('A', 64) WHERE id = 'srv_test'",
            "check_violation",
            "uppercase connect digest accepted",
        ))
        psql.run(expect_failure_block(
            "UPDATE server SET connect_digest = repeat('a', 63) WHERE id = 'srv_test'",
            "check_violation",
            "short connect digest accepted",
        ))
        psql.run(expect_failure_block(
            "UPDATE server SET connection_epoch = -1 WHERE id = 'srv_test'",
            "check_violation",
            "negative connection epoch accepted",
        ))
        psql.run(expect_failure_block(
            "UPDATE server SET reported_cores = -1 WHERE id = 'srv_test'",
            "check_violation",
            "negative reported cores accepted",
        ))
        psql.run(expect_failure_block(
            "UPDATE job SET slot_weight = 0 WHERE id = 'job_2'",
            "check_violation",
            "zero job slot weight accepted",
        ))
        psql.run(expect_failure_block(
            "UPDATE job SET slot_weight = 1025 WHERE id = 'job_2'",
            "check_violation",
            "oversized job slot weight accepted",
        ))
        psql.run(expect_failure_block(
            "UPDATE lease SET slot_weight = 0 WHERE job_id = 'job_2' AND state = 'active'",
            "check_violation",
            "zero lease slot weight accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO server_capability (workspace_id, server_id, kind, name, status)
VALUES ('ws_test', 'srv_test', 'secret', 'x', 'ready')
""",
            "check_violation",
            "invalid capability kind accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO server_capability (workspace_id, server_id, kind, name, status)
VALUES ('ws_test', 'srv_test', 'provider', 'bad', 'bogus')
""",
            "check_violation",
            "invalid capability status accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO server_capability (workspace_id, server_id, kind, name, status)
VALUES ('ws_test', 'srv_test', 'provider', '', 'ready')
""",
            "check_violation",
            "empty capability name accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO server_capability (workspace_id, server_id, kind, name, status)
VALUES ('ws_test', 'srv_test', 'provider', E'bad\nname', 'ready')
""",
            "check_violation",
            "control character capability name accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO server_capability (workspace_id, server_id, kind, name, status)
VALUES ('ws_test', 'srv_test', 'provider', 'anthropic', 'ready')
""",
            "unique_violation",
            "duplicate capability PK accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO server_capability (workspace_id, server_id, kind, name, status)
VALUES ('ws_other', 'srv_test', 'provider', 'cross', 'ready')
""",
            "foreign_key_violation",
            "cross-tenant capability accepted",
        ))
        psql.run(expect_failure_block(
            """
UPDATE server_capability SET name = 'bad\u0001name'
WHERE workspace_id = 'ws_test' AND server_id = 'srv_test' AND kind = 'provider' AND name = 'anthropic'
""",
            "check_violation",
            "control character capability update accepted",
        ))
        summary = psql.scalar(
            "SELECT "
            "(SELECT connection_epoch FROM server WHERE id = 'srv_test') || ':' || "
            "(SELECT runtime_supported FROM server WHERE id = 'srv_test') || ':' || "
            "(SELECT count(*) FROM server_capability WHERE workspace_id = 'ws_test' AND server_id = 'srv_test') || ':' || "
            "(SELECT count(*) FROM server_capability WHERE status = 'ready') || ':' || "
            "(SELECT slot_weight FROM job WHERE id = 'job_2') || ':' || "
            "(SELECT slot_weight FROM lease WHERE job_id = 'job_2' AND state = 'active');"
        )
        if summary != "0:true:3:2:1:1":
            raise CheckFailure(f"worker runtime metadata rows wrong: {summary}")
        return "server digest/epoch/capacity, capability PK/kind/status/name and job/lease slot weight constraints enforced"

    checks.record("worker runtime metadata and capability constraints", worker_runtime_constraints)

    def worker_job_payload_constraints() -> str:
        psql.run(
            """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage,
                 environment_name, budget_reserve_micro_usd, max_tokens, max_time_seconds)
VALUES ('job_chain_tmp', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:50:builder:chain', 'issue', 50, 'builder',
        'node-22', 500, 100000, 600);
INSERT INTO project (id, workspace_id, name) VALUES ('proj_chain_other', 'ws_test', 'Chain Other Project');
INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model)
VALUES
    ('ws_test', 'proj_test', 'job_chain_tmp', 0, 'anthropic', 'claude-sonnet'),
    ('ws_test', 'proj_test', 'job_chain_tmp', 1, 'openai', 'gpt-5');
"""
        )
        for statement, code in [
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 0, 'dup', 'dup')",
                "unique_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 64, 'p', 'm')",
                "check_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', -1, 'p', 'm')",
                "check_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 2, '', 'm')",
                "check_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 2, 'p', '')",
                "check_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 2, E'bad\nprovider', 'm')",
                "check_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 2, repeat('p', 129), 'm')",
                "check_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 2, 'p', repeat('m', 257))",
                "check_violation",
            ),
            (
                "INSERT INTO job_model_chain (workspace_id, project_id, job_id, position, provider, model) "
                "VALUES ('ws_other', 'proj_other', 'job_chain_tmp', 0, 'p', 'm')",
                "foreign_key_violation",
            ),
            (
                "UPDATE job SET environment_name = '' WHERE id = 'job_chain_tmp'",
                "check_violation",
            ),
            (
                "UPDATE job SET environment_name = E'bad\u0001name' WHERE id = 'job_chain_tmp'",
                "check_violation",
            ),
            (
                "UPDATE job SET environment_name = repeat('e', 201) WHERE id = 'job_chain_tmp'",
                "check_violation",
            ),
            (
                "UPDATE job SET budget_reserve_micro_usd = 0 WHERE id = 'job_chain_tmp'",
                "check_violation",
            ),
            (
                "UPDATE job SET budget_reserve_micro_usd = -1 WHERE id = 'job_chain_tmp'",
                "check_violation",
            ),
            (
                "UPDATE job SET budget_reserve_micro_usd = 9223372036854775808 WHERE id = 'job_chain_tmp'",
                "numeric_value_out_of_range",
            ),
        ]:
            psql.run(expect_failure_block(statement, code, "invalid job payload row accepted"))
        psql.run(
            """
UPDATE job SET budget_reserve_micro_usd = 9223372036854775807 WHERE id = 'job_chain_tmp';
INSERT INTO budget_reservation (
    workspace_id, project_id, job_id, amount_micro_usd, remaining_micro_usd, recorded_micro_usd, state
) VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 500, 500, 0, 'open');
INSERT INTO budget_reservation (
    workspace_id, project_id, job_id, amount_micro_usd, remaining_micro_usd, recorded_micro_usd, state, closed_at
) VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 100, 0, 0, 'closed', now());
INSERT INTO budget_reservation (
    workspace_id, project_id, job_id, amount_micro_usd, remaining_micro_usd, recorded_micro_usd, state
) VALUES ('ws_test', 'proj_test', NULL, 100, 100, 0, 'open'),
         ('ws_test', 'proj_test', NULL, 100, 100, 0, 'open'),
         ('ws_test', 'proj_chain_other', NULL, 100, 100, 0, 'open');
UPDATE lease SET budget_reservation_id = (
    SELECT id FROM budget_reservation
    WHERE workspace_id = 'ws_test' AND project_id = 'proj_test'
      AND job_id = 'job_chain_tmp' AND state = 'open'
)
WHERE workspace_id = 'ws_test' AND project_id = 'proj_test'
  AND job_id = 'job_2' AND state = 'active';
"""
        )
        for statement, code in [
            (
                "INSERT INTO budget_reservation (workspace_id, project_id, job_id, amount_micro_usd, remaining_micro_usd) "
                "VALUES ('ws_test', 'proj_test', 'job_chain_tmp', 10, 10)",
                "unique_violation",
            ),
            (
                "INSERT INTO lease (workspace_id, project_id, job_id, attempt, server_id, expires_at, budget_reservation_id) "
                "VALUES ('ws_test', 'proj_test', 'job_3', 1, 'srv_test', now() + interval '90 seconds', "
                "(SELECT id FROM budget_reservation WHERE workspace_id = 'ws_test' AND project_id = 'proj_test' "
                " AND job_id = 'job_chain_tmp' AND state = 'open'))",
                "unique_violation",
            ),
            (
                "UPDATE lease SET budget_reservation_id = "
                "(SELECT id FROM budget_reservation WHERE workspace_id = 'ws_test' AND project_id = 'proj_chain_other' "
                " AND job_id IS NULL LIMIT 1) "
                "WHERE workspace_id = 'ws_test' AND project_id = 'proj_test' AND job_id = 'job_2' AND state = 'active'",
                "foreign_key_violation",
            ),
            (
                "DELETE FROM budget_reservation WHERE workspace_id = 'ws_test' AND project_id = 'proj_test' "
                "AND job_id = 'job_chain_tmp' AND state = 'open'",
                "foreign_key_violation",
            ),
        ]:
            psql.run(expect_failure_block(statement, code, "invalid lease budget link accepted"))
        psql.run(
            """
UPDATE lease SET budget_reservation_id = NULL WHERE workspace_id = 'ws_test' AND job_id = 'job_2';
DELETE FROM budget_reservation WHERE workspace_id = 'ws_test' AND project_id IN ('proj_test', 'proj_chain_other');
DELETE FROM project WHERE id = 'proj_chain_other' AND workspace_id = 'ws_test';
DELETE FROM job WHERE id = 'job_chain_tmp';
"""
        )
        summary = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM job_model_chain WHERE workspace_id = 'ws_test' AND job_id = 'job_chain_tmp') || ':' || "
            "(SELECT count(*) FROM job WHERE id = 'job_chain_tmp') || ':' || "
            "(SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_test' AND project_id IN ('proj_test', 'proj_chain_other'));"
        )
        if summary != "0:0:0":
            raise CheckFailure(f"worker job payload cleanup wrong: {summary}")
        return "job model chain PK/FK/cascade/bounds, job env/budget checks, lease budget FK/restrict/unique and one-open-reservation index enforced"

    checks.record("worker job payload metadata and budget reservation link constraints", worker_job_payload_constraints)

    def environment_profile_metadata_constraints() -> str:
        psql.run(
            """
INSERT INTO repo_environment_meta (
    workspace_id, project_id, repo_id, profile_id, profile_version, profile_hash,
    profile_source, source_commit, trusted, approval_sha, cache_key
) VALUES (
    'ws_test', 'proj_test', 'repo_test', 'node-ts', 'v9',
    repeat('d', 64), 'default_branch', repeat('1', 40), true, NULL, repeat('e', 64)
);
INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name)
VALUES
    ('ws_test', 'proj_test', 'repo_test', 0, 'kms://weft/node-build'),
    ('ws_test', 'proj_test', 'repo_test', 1, 'secret-ref://workspace/database-url'),
    ('ws_test', 'proj_test', 'repo_test', 2, 'worker:projects/app/token');
"""
        )
        for statement, code, label in [
            (
                "UPDATE repo_environment_meta SET profile_hash = NULL WHERE repo_id = 'repo_test'",
                "check_violation",
                "profile version without hash accepted",
            ),
            (
                "UPDATE repo_environment_meta SET profile_source = NULL WHERE repo_id = 'repo_test'",
                "check_violation",
                "profile version without source accepted",
            ),
            (
                "UPDATE repo_environment_meta SET profile_source = 'other' WHERE repo_id = 'repo_test'",
                "check_violation",
                "invalid profile source accepted",
            ),
            (
                "UPDATE repo_environment_meta SET source_commit = 'ABC' WHERE repo_id = 'repo_test'",
                "check_violation",
                "short/non-hex source commit accepted",
            ),
            (
                "UPDATE repo_environment_meta SET cache_key = repeat('a', 63) WHERE repo_id = 'repo_test'",
                "check_violation",
                "short cache key accepted",
            ),
            (
                "UPDATE repo_environment_meta SET profile_source = 'pr_head', trusted = true, approval_sha = NULL WHERE repo_id = 'repo_test'",
                "check_violation",
                "trusted PR head without approval_sha accepted",
            ),
            (
                "UPDATE repo_environment_meta SET trusted = false, approval_sha = repeat('2', 40) WHERE repo_id = 'repo_test'",
                "check_violation",
                "untrusted profile with approval_sha accepted",
            ),
            (
                "UPDATE repo_environment_meta SET approval_sha = repeat('2', 40) WHERE repo_id = 'repo_test' AND profile_source = 'default_branch'",
                "check_violation",
                "default-branch profile with PR approval_sha accepted",
            ),
            (
                "INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_version, profile_hash, profile_source, trusted) "
                "VALUES ('ws_test', 'proj_test', 'repo_test', 'v9', repeat('d', 64), 'default_branch', true)",
                "unique_violation",
                "duplicate repo environment metadata accepted",
            ),
            (
                "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, head_sha, "
                "pr_from_fork, pr_from_fork_head_sha) VALUES ('job_fork_nohead', 'ws_test', 'proj_test', 'repo_test', "
                "'key:job_fork_nohead', 'pr', 1, 'reviewer', repeat('e', 40), false, NULL)",
                "check_violation",
                "fork status without a classified head SHA accepted",
            ),
            (
                "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, head_sha, "
                "pr_from_fork, pr_from_fork_head_sha) VALUES ('job_fork_nostatus', 'ws_test', 'proj_test', 'repo_test', "
                "'key:job_fork_nostatus', 'pr', 1, 'reviewer', repeat('e', 40), NULL, repeat('e', 40))",
                "check_violation",
                "classified head SHA without fork status accepted",
            ),
            (
                "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, head_sha, "
                "pr_from_fork, pr_from_fork_head_sha) VALUES ('job_fork_issue', 'ws_test', 'proj_test', 'repo_test', "
                "'key:job_fork_issue', 'issue', 1, 'reviewer', repeat('e', 40), false, repeat('e', 40))",
                "check_violation",
                "fork status on a non-PR job accepted",
            ),
            (
                "INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage, head_sha, "
                "pr_from_fork, pr_from_fork_head_sha) VALUES ('job_fork_badsha', 'ws_test', 'proj_test', 'repo_test', "
                "'key:job_fork_badsha', 'pr', 1, 'reviewer', repeat('e', 40), false, 'not-a-sha')",
                "check_violation",
                "malformed classified head SHA accepted",
            ),
            (
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                "VALUES ('ws_test', 'proj_test', 'repo_test', 3, 'worker:ghp_placeholder')",
                "check_violation",
                "secret-shaped reference name accepted",
            ),
            (
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                "VALUES ('ws_test', 'proj_test', 'repo_test', 3, 'worker:../escape')",
                "check_violation",
                "traversal reference name accepted",
            ),
            (
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                "VALUES ('ws_test', 'proj_test', 'repo_test', 0, 'kms://weft/other')",
                "unique_violation",
                "duplicate secret ref position accepted",
            ),
            (
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                "VALUES ('ws_test', 'proj_test', 'repo_test', 1, 'kms://weft/node-build')",
                "unique_violation",
                "duplicate secret ref name accepted",
            ),
            (
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                "VALUES ('ws_test', 'proj_test', 'repo_test', 64, 'kms://weft/over-cap')",
                "check_violation",
                "out-of-range secret ref position accepted",
            ),
            (
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                "VALUES ('ws_test', 'proj_test2', 'repo_test', 3, 'kms://weft/wrong-project')",
                "foreign_key_violation",
                "secret ref through mismatched project accepted",
            ),
            (
                "INSERT INTO repo_environment_secret_ref (workspace_id, project_id, repo_id, position, ref_name) "
                "VALUES ('ws_other', 'proj_other', 'repo_test', 3, 'kms://weft/cross')",
                "foreign_key_violation",
                "cross-tenant secret ref accepted",
            ),
        ]:
            psql.run(expect_failure_block(statement, code, label))
        # A trusted PR-head profile requires approval_sha; untrusted PR head must be empty.
        psql.run(
            "UPDATE repo_environment_meta SET profile_source = 'pr_head', approval_sha = repeat('1', 40) "
            "WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test';"
        )
        psql.run(expect_failure_block(
            "UPDATE repo_environment_meta SET trusted = false WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test'",
            "check_violation",
            "untrusted PR head with approval_sha accepted",
        ))
        state = psql.scalar(
            "SELECT trusted || ':' || profile_source || ':' || coalesce(approval_sha, '') FROM repo_environment_meta "
            "WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test';"
        )
        if state != f"true:pr_head:{'1' * 40}":
            raise CheckFailure(f"PR-head metadata update state wrong: {state}")
        # Delete meta row cascades secret refs.
        psql.run(
            "DELETE FROM repo_environment_meta WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test';"
        )
        refs_left = psql.scalar(
            "SELECT count(*) FROM repo_environment_secret_ref WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test';"
        )
        if refs_left != "0":
            raise CheckFailure(f"secret refs survived metadata delete: {refs_left}")
        return "environment profile metadata coherence/trust/approval checks, ordered bounded strict secret refs, composite FKs and cascade enforced"

    checks.record("environment profile metadata and secret-reference constraints", environment_profile_metadata_constraints)

    def capacity_drop() -> str:
        psql.run(
            """
UPDATE server SET total_slots = 4, leased_slots = 3 WHERE id = 'srv_test';
UPDATE server SET total_slots = 1 WHERE id = 'srv_test';
"""
        )
        state = psql.scalar(
            "SELECT total_slots || ':' || leased_slots FROM server WHERE id = 'srv_test';"
        )
        if state != "1:3":
            raise CheckFailure(f"capacity drop state wrong: {state}")
        active = psql.scalar(
            "SELECT count(*) FROM lease WHERE workspace_id = 'ws_test' AND server_id = 'srv_test' AND state = 'active';"
        )
        if active != "1":
            raise CheckFailure(f"existing active lease lost on capacity drop: {active}")
        checks_defs = psql.rows(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'server'::regclass AND contype = 'c';"
        )
        if any("leased_slots" in d and "total_slots" in d for d in checks_defs):
            raise CheckFailure("server still has a check blocking capacity drop below leased occupancy")
        return "total_slots=1 with leased_slots=3 stored; active lease preserved; lease admission is app policy"

    checks.record("server capacity drop below leased occupancy", capacity_drop)

    def tenant_and_fk_constraints() -> str:
        psql.run(
            """
INSERT INTO workspace (id, name) VALUES ('ws_other', 'Other Workspace');
INSERT INTO project (id, workspace_id, name)
VALUES ('proj_other', 'ws_other', 'Other Project');
INSERT INTO repository (id, workspace_id, full_name)
VALUES ('repo_other', 'ws_other', 'example/repo');
INSERT INTO project (id, workspace_id, name)
VALUES ('proj_test2', 'ws_test', 'Second Test Project');
"""
        )
        psql.run(expect_failure_block(
            """
INSERT INTO project_repo (workspace_id, project_id, repo_id)
VALUES ('ws_test', 'proj_test2', 'repo_test')
""",
            "unique_violation",
            "one repository was mapped to a second project in the workspace",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO project_repo (workspace_id, project_id, repo_id)
VALUES ('ws_test', 'proj_other', 'repo_other')
""",
            "foreign_key_violation",
            "cross-workspace project_repo row was accepted",
        ))
        psql.run(expect_failure_block(
            """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_bad_fk', 'ws_test', 'proj_test', 'repo_missing',
        'example/repo:issue:99:build:missing', 'issue', 99, 'build')
""",
            "foreign_key_violation",
            "job with missing repository was accepted",
        ))
        return "repository belongs to one project per workspace; direct tenant FKs enforced"

    checks.record("tenant scoping and direct foreign keys", tenant_and_fk_constraints)

    def project_scoping_for_repo_records() -> str:
        psql.run(
            """
INSERT INTO posthog_issue_mapping (
    workspace_id, project_id, repo_id, mapping_key, posthog_issue_id
) VALUES ('ws_test', 'proj_test', 'repo_test', 'scoped-map-ok', 'ph-scoped-ok');
INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_version, profile_hash, profile_source, trusted)
VALUES ('ws_test', 'proj_test', 'repo_test', 'profile-scoped-ok', repeat('a', 64), 'default_branch', true);
INSERT INTO setup_run_meta (workspace_id, project_id, repo_id, purpose, status)
VALUES ('ws_test', 'proj_test', 'repo_test', 'setup', 'succeeded');
INSERT INTO delivery (delivery_id, workspace_id, project_id, repository_id, source)
VALUES ('delivery_scoped_ok', 'ws_test', 'proj_test', 'repo_test', 'github');
"""
        )
        negatives = [
            (
                "posthog_issue_mapping names non-owning project",
                """
INSERT INTO posthog_issue_mapping (
    workspace_id, project_id, repo_id, mapping_key, posthog_issue_id
) VALUES ('ws_test', 'proj_test2', 'repo_test', 'scoped-map-bad', 'ph-bad')
""",
            ),
            (
                "repo_environment_meta names non-owning project",
                """
INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_version, profile_hash, profile_source)
VALUES ('ws_test', 'proj_test2', 'repo_test', 'profile-bad', repeat('b', 64), 'default_branch')
""",
            ),
            (
                "setup_run_meta without job names non-owning project",
                """
INSERT INTO setup_run_meta (workspace_id, project_id, repo_id, purpose, status)
VALUES ('ws_test', 'proj_test2', 'repo_test', 'setup', 'queued')
""",
            ),
            (
                "delivery names non-owning project",
                """
INSERT INTO delivery (delivery_id, workspace_id, project_id, repository_id, source)
VALUES ('delivery_scoped_bad', 'ws_test', 'proj_test2', 'repo_test', 'github')
""",
            ),
            (
                "posthog_issue_mapping update names non-owning project",
                """
UPDATE posthog_issue_mapping
SET project_id = 'proj_test2'
WHERE workspace_id = 'ws_test' AND mapping_key = 'scoped-map-ok'
""",
            ),
        ]
        for label, statement in negatives:
            psql.run(expect_failure_block(statement, "foreign_key_violation", f"{label} was accepted"))
        psql.run(expect_failure_block(
            """
INSERT INTO delivery (delivery_id, workspace_id, repository_id, source)
VALUES ('delivery_no_project', 'ws_test', 'repo_test', 'github')
""",
            "check_violation",
            "delivery named a repository without a project",
        ))
        counts = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM posthog_issue_mapping WHERE mapping_key = 'scoped-map-ok') || ':' || "
            "(SELECT count(*) FROM repo_environment_meta WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test' AND project_id = 'proj_test') || ':' || "
            "(SELECT count(*) FROM setup_run_meta WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test' AND job_id IS NULL AND project_id = 'proj_test') || ':' || "
            "(SELECT count(*) FROM delivery WHERE delivery_id = 'delivery_scoped_ok');"
        )
        if counts != "1:1:1:1":
            raise CheckFailure(f"valid owning-project rows not stored: {counts}")
        return "non-owning same-workspace project rejected for posthog/env/setup/delivery; owning project accepted"

    checks.record("repository project ownership on new repo-scoped rows", project_scoping_for_repo_records)

    def cross_tenant_isolation() -> str:
        psql.run(
            """
INSERT INTO project_repo (workspace_id, project_id, repo_id)
VALUES ('ws_other', 'proj_other', 'repo_other');
INSERT INTO server (id, workspace_id, name)
VALUES ('srv_other', 'ws_other', 'other-server');
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_other', 'ws_other', 'proj_other', 'repo_other',
        'example/repo:issue:1:build:abc', 'issue', 1, 'build');
INSERT INTO delivery (delivery_id, workspace_id, source)
VALUES ('delivery_1', 'ws_other', 'github');
"""
        )
        same_key = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM job WHERE job_key = 'example/repo:issue:1:build:abc' AND workspace_id = 'ws_other') || ':' || "
            "(SELECT count(*) FROM job WHERE job_key = 'example/repo:issue:1:build:abc' AND workspace_id = 'ws_test' AND state = 'queued');"
        )
        if same_key != "1:1":
            raise CheckFailure(f"workspace-scoped job_key uniqueness failed: {same_key}")
        same_delivery = psql.scalar(
            "SELECT count(*) FROM delivery WHERE delivery_id = 'delivery_1';"
        )
        if same_delivery != "2":
            raise CheckFailure(f"workspace-scoped delivery uniqueness failed: count={same_delivery}")

        negatives = [
            (
                "lease references other-workspace job",
                """
INSERT INTO lease (workspace_id, project_id, job_id, attempt, server_id, expires_at)
VALUES ('ws_other', 'proj_other', 'job_2', 1, 'srv_other', now() + interval '90 seconds')
""",
            ),
            (
                "lease references other-workspace server",
                """
INSERT INTO lease (workspace_id, project_id, job_id, attempt, server_id, expires_at)
VALUES ('ws_other', 'proj_other', 'job_other', 1, 'srv_test', now() + interval '90 seconds')
""",
            ),
            (
                "job_usage bills other-workspace job to local project",
                """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    est_cost_micro_usd, billing_kind, price_table_version, report_seq
) VALUES (
    'job_2', 7, 'ws_other', 'proj_other', 'repo_other', 'build', 'model-a',
    5, 'api', 'price-v1', 1
)
""",
            ),
            (
                "job_attempt references other-workspace job",
                """
INSERT INTO job_attempt (workspace_id, project_id, repo_id, job_id, attempt, state)
VALUES ('ws_other', 'proj_other', 'repo_other', 'job_2', 1, 'running')
""",
            ),
            (
                "job_attempt references other-workspace server",
                """
INSERT INTO job_attempt (workspace_id, project_id, repo_id, job_id, attempt, state, server_id)
VALUES ('ws_other', 'proj_other', 'repo_other', 'job_other', 1, 'running', 'srv_test')
""",
            ),
            (
                "delivery links other-workspace job",
                """
INSERT INTO delivery (
    delivery_id, workspace_id, project_id, repository_id, source, job_id
) VALUES (
    'delivery_cross_bad', 'ws_other', 'proj_other', 'repo_other', 'github', 'job_2'
)
""",
            ),
            (
                "failover_event references other-workspace job",
                """
INSERT INTO failover_event (workspace_id, project_id, job_id, attempt, reason_class)
VALUES ('ws_other', 'proj_other', 'job_2', 1, 'quota')
""",
            ),
            (
                "job_checkpoint_meta references other-workspace job",
                """
INSERT INTO job_checkpoint_meta (
    workspace_id, project_id, job_id, attempt, server_id,
    location_ref, size_bytes, sha256
) VALUES (
    'ws_other', 'proj_other', 'job_2', 1, 'srv_other',
    'worker:/tmp/checkpoint', 1, repeat('a', 64)
)
""",
            ),
            (
                "setup_run_meta references other-workspace job",
                """
INSERT INTO setup_run_meta (
    workspace_id, project_id, repo_id, job_id, server_id, purpose, status
) VALUES (
    'ws_other', 'proj_other', 'repo_other', 'job_2', 'srv_other', 'setup', 'queued'
)
""",
            ),
            (
                "server_release references other-workspace server",
                """
INSERT INTO server_release (workspace_id, server_id, release_id, channel, delivery_mode, status)
VALUES ('ws_other', 'srv_test', 'rel_test', 'canary', 'automatic', 'pending')
""",
            ),
            (
                "outbox references other-workspace project",
                """
INSERT INTO outbox (workspace_id, project_id, aggregate_type, aggregate_id, event_type)
VALUES ('ws_other', 'proj_test', 'job', 'x', 'job.queued')
""",
            ),
            (
                "posthog_project_mapping references other-workspace project",
                """
INSERT INTO posthog_project_mapping (workspace_id, project_id, posthog_host, posthog_project_id)
VALUES ('ws_other', 'proj_test', 'https://us.posthog.com', '12345')
""",
            ),
            (
                "posthog_issue_mapping references other-workspace repo",
                """
INSERT INTO posthog_issue_mapping (
    workspace_id, project_id, repo_id, mapping_key, posthog_issue_id
) VALUES (
    'ws_other', 'proj_other', 'repo_test', 'map-cross', 'ph-cross'
)
""",
            ),
            (
                "repo_environment_meta references other-workspace repo",
                """
INSERT INTO repo_environment_meta (workspace_id, project_id, repo_id, profile_version, profile_hash, profile_source)
VALUES ('ws_other', 'proj_other', 'repo_test', 'profile-v1', repeat('c', 64), 'default_branch')
""",
            ),
            (
                "job references other-workspace project",
                """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_cross_bad', 'ws_other', 'proj_test', 'repo_other',
        'example/repo:issue:9:build:bad', 'issue', 9, 'build')
""",
            ),
        ]
        for label, statement in negatives:
            psql.run(expect_failure_block(statement, "foreign_key_violation", f"{label} was accepted"))
        return f"{len(negatives)} cross-tenant references rejected; workspace-scoped keys and repo-scoped delivery ids allowed"

    checks.record("cross-tenant composite FK isolation", cross_tenant_isolation)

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

    def repo_move_preserves_history() -> str:
        psql.run(
            """
INSERT INTO posthog_issue_mapping (
    workspace_id, project_id, repo_id, mapping_key, posthog_issue_id
) VALUES (
    'ws_test', 'proj_test', 'repo_test', 'map-existing', 'ph-existing'
);
INSERT INTO setup_run_meta (workspace_id, project_id, repo_id, purpose, status)
VALUES ('ws_test', 'proj_test', 'repo_test', 'setup', 'succeeded');
UPDATE project_repo
SET project_id = 'proj_test2'
WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test';
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_move_new', 'ws_test', 'proj_test2', 'repo_test',
        'example/repo:issue:3:build:moved', 'issue', 3, 'build');
INSERT INTO setup_run_meta (workspace_id, project_id, repo_id, job_id, purpose, status)
VALUES ('ws_test', 'proj_test', 'repo_test', 'job_2', 'environment_test', 'queued');
INSERT INTO delivery (delivery_id, workspace_id, project_id, repository_id, source, job_id)
VALUES ('delivery_job_hist', 'ws_test', 'proj_test', 'repo_test', 'github', 'job_2');
"""
        )
        psql.run(expect_failure_block(
            """
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage)
VALUES ('job_move_old', 'ws_test', 'proj_test', 'repo_test',
        'example/repo:issue:4:build:old', 'issue', 4, 'build')
""",
            "foreign_key_violation",
            "new job used stale project mapping after repo move",
        ))
        state = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM job WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test' AND project_id = 'proj_test') || ':' || "
            "(SELECT count(*) FROM job WHERE id = 'job_move_new' AND project_id = 'proj_test2') || ':' || "
            "(SELECT count(*) FROM job_usage WHERE run_id = 'job_1' AND project_id = 'proj_test') || ':' || "
            "(SELECT project_id FROM project_repo WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test');"
        )
        if state != "3:1:3:proj_test2":
            raise CheckFailure(f"repo move changed historical attribution or mapping: {state}")
        psql.run(
            "DELETE FROM project_repo WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test';"
        )
        remaining = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM job WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test') || ':' || "
            "(SELECT count(*) FROM job_usage WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test') || ':' || "
            "(SELECT count(*) FROM repo_environment_meta WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test') || ':' || "
            "(SELECT count(*) FROM posthog_issue_mapping WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test') || ':' || "
            "(SELECT count(*) FROM setup_run_meta WHERE workspace_id = 'ws_test' AND repo_id = 'repo_test');"
        )
        if remaining != "4:3:1:2:3":
            raise CheckFailure(f"deleting repo mapping cascade-deleted history/metadata: {remaining}")
        return "move updates future mapping only; stale project rejected; job-bound rows keep old project; history/meta retained"

    checks.record("repo move preserves historical attribution (INV-USAGE-2)", repo_move_preserves_history)

    def budget_tables_and_constraints() -> str:
        psql.run(
            """
INSERT INTO budget_period (
    workspace_id, project_id, window_kind, period_start, soft_cap_micro_usd, hard_cap_micro_usd,
    reserved_micro_usd, spent_micro_usd, overrun_micro_usd, has_estimated, hard_stop, gate
) VALUES
    ('ws_test', 'proj_test2', 'daily', '2026-12-30', 100, 200, 50, 10, 0, false, false, 'paused'),
    ('ws_test', 'proj_test2', 'monthly', '2026-12-01', 300, 400, 50, 10, 0, true, true, 'acked');
INSERT INTO budget_reservation (
    workspace_id, project_id, job_id, amount_micro_usd, remaining_micro_usd,
    recorded_micro_usd, state, estimated
) VALUES (
    'ws_test', 'proj_test2', NULL, 100, 50, 50, 'open', false
);
"""
        )
        for label, statement, code in [
            (
                "budget_period soft above hard",
                """
INSERT INTO budget_period (workspace_id, project_id, window_kind, period_start, soft_cap_micro_usd, hard_cap_micro_usd)
VALUES ('ws_test', 'proj_test2', 'daily', '2026-12-29', 300, 200)
""",
                "check_violation",
            ),
            (
                "budget_period overrun above spent",
                """
INSERT INTO budget_period (workspace_id, project_id, window_kind, period_start, spent_micro_usd, overrun_micro_usd)
VALUES ('ws_test', 'proj_test2', 'daily', '2026-12-28', 10, 11)
""",
                "check_violation",
            ),
            (
                "budget_period cross-tenant project",
                """
INSERT INTO budget_period (workspace_id, project_id, window_kind, period_start)
VALUES ('ws_other', 'proj_test2', 'daily', '2026-12-30')
""",
                "foreign_key_violation",
            ),
            (
                "budget_reservation closed without closed_at",
                """
INSERT INTO budget_reservation (
    workspace_id, project_id, amount_micro_usd, remaining_micro_usd, recorded_micro_usd, state
) VALUES ('ws_test', 'proj_test2', 100, 0, 100, 'closed')
""",
                "check_violation",
            ),
            (
                "budget_reservation remaining above amount",
                """
INSERT INTO budget_reservation (workspace_id, project_id, amount_micro_usd, remaining_micro_usd)
VALUES ('ws_test', 'proj_test2', 100, 101)
""",
                "check_violation",
            ),
            (
                "budget_reservation zero amount",
                """
INSERT INTO budget_reservation (workspace_id, project_id, amount_micro_usd, remaining_micro_usd)
VALUES ('ws_test', 'proj_test2', 0, 0)
""",
                "check_violation",
            ),
            (
                "budget_reservation cross-tenant job ownership",
                """
INSERT INTO budget_reservation (workspace_id, project_id, job_id, amount_micro_usd, remaining_micro_usd)
VALUES ('ws_test', 'proj_test', 'job_other', 100, 100)
""",
                "foreign_key_violation",
            ),
            (
                "budget_reservation job in another project",
                """
INSERT INTO budget_reservation (workspace_id, project_id, job_id, amount_micro_usd, remaining_micro_usd)
VALUES ('ws_test', 'proj_test2', 'job_2', 100, 100)
""",
                "foreign_key_violation",
            ),
        ]:
            psql.run(expect_failure_block(statement, code, f"{label} was accepted"))
        summary = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM budget_period WHERE workspace_id = 'ws_test' AND project_id = 'proj_test2') || ':' || "
            "(SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_test' AND project_id = 'proj_test2') || ':' || "
            "(SELECT gate FROM budget_period WHERE workspace_id = 'ws_test' AND project_id = 'proj_test2' AND window_kind = 'daily');"
        )
        if summary != "2:1:paused":
            raise CheckFailure(f"budget period/reservation state wrong: {summary}")
        return "budget periods/reservations stored; check/FK constraints reject invalid caps, states and cross-project jobs"

    checks.record("budget period and reservation constraints", budget_tables_and_constraints)

    def usage_ledger_constraints() -> str:
        psql.run(
            """
UPDATE job_usage
SET report_seq = 2, input_tokens = 120, est_cost_micro_usd = 1300000,
    input_rate_per_million = 1000000, cached_rate_per_million = 100000,
    output_rate_per_million = 2000000
WHERE run_id = 'job_1' AND attempt = 1 AND model = 'model-a';
"""
        )
        for label, statement, code in [
            (
                "job_usage attribution update",
                """
UPDATE job_usage SET stage = 'other'
WHERE run_id = 'job_1' AND attempt = 1 AND model = 'model-a'
""",
                "check_violation",
            ),
            (
                "job_usage project attribution update",
                """
UPDATE job_usage SET project_id = 'proj_test2'
WHERE run_id = 'job_1' AND attempt = 1 AND model = 'model-a'
""",
                "check_violation",
            ),
            (
                "job_usage placeholder shape without estimated",
                """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    est_cost_micro_usd, billing_kind, price_table_version, report_seq, estimated
) VALUES (
    'job_1', 3, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    10, 'api', 'price-v1', 0, false
)
""",
                "check_violation",
            ),
            (
                "job_usage placeholder with tokens",
                """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    input_tokens, est_cost_micro_usd, billing_kind, price_table_version,
    report_seq, estimated
) VALUES (
    'job_1', 3, 'ws_test', 'proj_test', 'repo_test', 'build', 'model-a',
    1, 10, 'api', 'price-v1', 0, true
)
""",
                "check_violation",
            ),
            (
                "job_usage cross-tenant run attribution",
                """
INSERT INTO job_usage (
    run_id, attempt, workspace_id, project_id, repo_id, stage, model,
    est_cost_micro_usd, billing_kind, price_table_version, report_seq
) VALUES (
    'job_1', 4, 'ws_other', 'proj_other', 'repo_other', 'build', 'model-a',
    10, 'api', 'price-v1', 1
)
""",
                "foreign_key_violation",
            ),
        ]:
            psql.run(expect_failure_block(statement, code, f"{label} was accepted"))
        row = psql.scalar(
            "SELECT report_seq || ':' || input_tokens || ':' || est_cost_micro_usd || ':' || "
            "price_table_version || ':' || input_rate_per_million || ':' || project_id "
            "FROM job_usage WHERE run_id = 'job_1' AND attempt = 1 AND model = 'model-a';"
        )
        if row != "2:120:1300000:price-v1:1000000:proj_test":
            raise CheckFailure(f"usage update did not keep attribution/price: {row}")
        return "report_seq/price/rates stored; placeholder shape and immutable attribution enforced"

    checks.record("usage ledger sequence, price and immutable attribution constraints", usage_ledger_constraints)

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

    psql: Psql | None = None
    created = False
    code = 1
    try:
        psql = Psql(url)
        psql.schema = schema
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        code = run_checks(psql)
    except Exception as exc:  # noqa: BLE001 - fail with clear redacted message
        message = psql.redact(str(exc)) if psql else redact_secrets(str(exc), url_redaction_hints(url))
        print(f"FAIL setup: {message}")
        code = 1
    finally:
        if created and psql is not None:
            try:
                cleanup = psql.run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;', use_schema=False, check=False, timeout=30)
            except Exception as exc:  # noqa: BLE001 - never traceback with unredacted output
                print(f"FAIL cleanup temporary schema {schema}: {psql.redact(str(exc))}")
                code = 1
            else:
                if cleanup.returncode == 0:
                    print(f"PASS cleanup temporary schema {schema}")
                else:
                    detail = psql.redact((cleanup.stderr or cleanup.stdout or "").strip())
                    print(f"FAIL cleanup temporary schema {schema}: {detail}")
                    code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
