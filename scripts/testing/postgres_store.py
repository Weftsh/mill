#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Postgres store integration test for the job/delivery/lease/outbox slice.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies db/migrations, seeds two workspaces/projects/repos/servers,
builds and runs the Blood integration driver (mill.store_it.main) against that schema, verifies
its checks passed, and drops only the temporary schema. No credential is stored in this repo.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_store.py
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from postgres_schema import (  # noqa: E402 - reuse the redacting psql harness
    MIGRATIONS_DIR,
    CheckFailure,
    Psql,
    redact_secrets,
    url_redaction_hints,
)

SEED_SQL = """
INSERT INTO workspace (id, name) VALUES
    ('ws_a', 'Workspace A'),
    ('ws_b', 'Workspace B');
INSERT INTO project (id, workspace_id, name) VALUES
    ('proj_a', 'ws_a', 'Project A'),
    ('proj_b', 'ws_b', 'Project B');
INSERT INTO repository (id, workspace_id, full_name) VALUES
    ('repo_a', 'ws_a', 'Weftsh/mill'),
    ('repo_b', 'ws_b', 'Weftsh/mill');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_a', 'proj_a', 'repo_a'),
    ('ws_b', 'proj_b', 'repo_b');
INSERT INTO server (id, workspace_id, name) VALUES
    ('srv_a', 'ws_a', 'server-a'),
    ('srv_b', 'ws_b', 'server-b');
"""


def find_blood() -> str:
    override = os.environ.get("BLOOD")
    if override:
        return override
    found = shutil.which("blood")
    if found:
        return found
    home = Path.home() / ".blood" / "bin" / "blood"
    if home.exists():
        return str(home)
    raise CheckFailure("blood was not found; put it on PATH or set BLOOD")


def run_checked(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None,
    step: str,
    timeout: int,
    redact,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            command,
            cwd=str(cwd),
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise CheckFailure(f"{step} timed out after {timeout}s") from None
    except OSError as exc:
        raise CheckFailure(f"{step} could not start: {redact(str(exc))}") from None
    if proc.returncode != 0:
        detail = redact((proc.stderr or proc.stdout or "").strip())
        raise CheckFailure(f"{step} exited {proc.returncode}: {detail}")
    return proc


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL to its connection URL;\n"
            "never commit the URL or its password. Then rerun: python3 scripts/testing/postgres_store.py",
            file=sys.stderr,
        )
        return 1

    schema = f"weft_test_{os.getpid()}_{secrets.token_hex(6)}"
    if not re.fullmatch(r"weft_test_[a-z0-9_]{1,64}", schema):
        print("internal error: unsafe schema name", file=sys.stderr)
        return 1

    migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not migrations:
        print(f"no migrations found in {MIGRATIONS_DIR}", file=sys.stderr)
        return 1

    psql: Psql | None = None
    created = False
    code = 1
    try:
        psql = Psql(url)
        psql.schema = schema
        psql.run(f'CREATE SCHEMA "{schema}";', use_schema=False)
        created = True
        for path in migrations:
            psql.run(path.read_text(encoding="utf-8"))
        psql.run(SEED_SQL)
        print(f"PASS setup: applied {len(migrations)} migration(s) and seeded fixtures in temporary schema")

        blood = find_blood()
        with tempfile.TemporaryDirectory(prefix="weft-pgstore-") as tmp:
            probe = Path(tmp) / "store_it"
            # `blood build` may fetch absent package cache entries; keep the output redacted.
            run_checked(
                [blood, "pkg", "fetch", "--offline"],
                cwd=ROOT,
                env=os.environ.copy(),
                step="blood pkg fetch --offline",
                timeout=180,
                redact=psql.redact,
            )
            run_checked(
                [blood, "build", "mill.store_it.main", "-o", str(probe)],
                cwd=ROOT,
                env=os.environ.copy(),
                step="blood build mill.store_it.main",
                timeout=300,
                redact=psql.redact,
            )
            probe_env = os.environ.copy()
            probe_env["WEFT_TEST_DATABASE_URL"] = url
            probe_env["WEFT_TEST_SCHEMA"] = schema
            proc = run_checked(
                [str(probe)],
                cwd=ROOT,
                env=probe_env,
                step="store integration driver",
                timeout=180,
                redact=psql.redact,
            )
            output = psql.redact("\n".join(part for part in (proc.stdout, proc.stderr) if part).strip())
            if output:
                print(output)
            summary = re.findall(r"SUMMARY: (\d+) passed, (\d+) failed", output)
            pass_lines = len(re.findall(r"(?m)^PASS ", output))
            fail_lines = len(re.findall(r"(?m)^FAIL ", output))
            if len(summary) != 1:
                raise CheckFailure("integration driver did not print exactly one SUMMARY line")
            passed, failed = (int(value) for value in summary[0])
            if failed != 0 or fail_lines != 0 or pass_lines != passed or passed == 0:
                raise CheckFailure(
                    f"integration driver checks failed: summary={passed}/{failed} "
                    f"pass_lines={pass_lines} fail_lines={fail_lines}"
                )
            print(f"INTEGRATION: {passed} passed, 0 failed")
        code = 0
    except Exception as exc:  # noqa: BLE001 - fail with a clear redacted message
        message = psql.redact(str(exc)) if psql else redact_secrets(str(exc), url_redaction_hints(url))
        print(f"FAIL: {message}")
        code = 1
    finally:
        if created and psql is not None:
            try:
                cleanup = psql.run(
                    f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;',
                    use_schema=False,
                    check=False,
                    timeout=30,
                )
            except Exception as exc:  # noqa: BLE001 - never traceback with unredacted output
                print(f"FAIL cleanup temporary schema: {psql.redact(str(exc))}")
                code = 1
            else:
                if cleanup.returncode == 0:
                    print("PASS cleanup temporary schema")
                else:
                    detail = psql.redact((cleanup.stderr or cleanup.stdout or "").strip())
                    print(f"FAIL cleanup temporary schema: {detail}")
                    code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
