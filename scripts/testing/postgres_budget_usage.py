#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Postgres integration test for the budget/usage persistence slice.

Requires WEFT_TEST_DATABASE_URL to point at a disposable local Postgres. The script creates a
unique temporary schema, applies all db/migrations, seeds budget/usage fixtures, builds and runs
the Blood integration driver (mill.ledger_store_it.main) against that schema, orchestrates
separate-process concurrency checks (reserve against daily+monthly hard caps and duplicate usage
reports), verifies its checks passed, and drops only the temporary schema. No credential is
stored in this repository.

Usage:
  WEFT_TEST_DATABASE_URL='<local Postgres connection URL>' \
    python3 scripts/testing/postgres_budget_usage.py
"""

from __future__ import annotations

import os
import re
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import time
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
    ('ws_budget', 'Budget Workspace'),
    ('ws_usage', 'Usage Workspace'),
    ('ws_other', 'Other Workspace');
INSERT INTO repository (id, workspace_id, full_name) VALUES
    ('repo_budget', 'ws_budget', 'Weftsh/budget'),
    ('repo_usage', 'ws_usage', 'Weftsh/usage'),
    ('repo_other', 'ws_other', 'Weftsh/other');
INSERT INTO project (
    id, workspace_id, name,
    daily_soft_micro_usd, daily_hard_micro_usd,
    monthly_soft_micro_usd, monthly_hard_micro_usd, timezone,
    budget_margin_micro_usd, hard_cap_backstop_mode, hard_cap_backstop_ref
) VALUES
    ('proj_soft', 'ws_budget', 'Soft Project', 1000, 2000, 3000, 4000, 'UTC', 100, 'provider_cap', 'cap-soft'),
    ('proj_hard', 'ws_budget', 'Hard Project', 1500, 2000, 5000, 10000, 'UTC', 200, 'provider_cap', 'cap-hard'),
    ('proj_settle', 'ws_budget', 'Settle Project', 10000, 100000, 10000, 100000, 'UTC', 500, 'provider_cap', 'cap-settle'),
    ('proj_reset', 'ws_budget', 'Reset Project', 150, 100000, 200, 100000, 'UTC', 100, 'provider_cap', 'cap-reset'),
    ('proj_over', 'ws_budget', 'Overcap Project', 300, 500, 300, 500, 'UTC', 50, 'provider_cap', 'cap-over'),
    ('proj_cap', 'ws_budget', 'Concurrent Cap Project', 800, 1000, 800, 1000, 'UTC', 100, 'provider_cap', 'cap-concurrent'),
    ('proj_tz', 'ws_budget', 'Timezone Project', 1000, 2000, 3000, 4000, 'Pacific/Kiritimati', 100, 'provider_cap', 'cap-tz'),
    ('proj_nobackstop', 'ws_budget', 'No Backstop Project', 500, 1000, 500, 1000, 'UTC', 100, NULL, NULL),
    ('proj_usage', 'ws_usage', 'Usage Project', 1000000, 10000000, 1000000, 10000000, 'UTC', 1000, 'provider_cap', 'cap-usage'),
    ('proj_usage2', 'ws_usage', 'Usage Project 2', 1000000, 10000000, 1000000, 10000000, 'UTC', 1000, 'provider_cap', 'cap-usage2'),
    ('proj_other', 'ws_other', 'Other Project', 1000000, 10000000, 1000000, 10000000, 'UTC', 1000, 'provider_cap', 'cap-other');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_budget', 'proj_cap', 'repo_budget'),
    ('ws_usage', 'proj_usage', 'repo_usage'),
    ('ws_other', 'proj_other', 'repo_other');
INSERT INTO job (id, workspace_id, project_id, repo_id, job_key, kind, number, stage) VALUES
    ('job_cap', 'ws_budget', 'proj_cap', 'repo_budget', 'Weftsh/budget:issue:1:builder:cap', 'issue', 1, 'builder'),
    ('run_u1', 'ws_usage', 'proj_usage', 'repo_usage', 'Weftsh/usage:issue:1:builder:u1', 'issue', 1, 'builder'),
    ('run_u2', 'ws_usage', 'proj_usage', 'repo_usage', 'Weftsh/usage:issue:2:reviewer:u2', 'issue', 2, 'reviewer');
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


def scenario_env(base_env: dict[str, str], scenario: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = base_env.copy()
    env["WEFT_LEDGER_SCENARIO"] = scenario
    if extra:
        env.update(extra)
    return env


def start_scenario(probe: Path, base_env: dict[str, str], scenario: str, extra: dict[str, str] | None = None) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [str(probe)],
        cwd=str(ROOT),
        env=scenario_env(base_env, scenario, extra),
        text=True,
        bufsize=1,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def read_marker(proc: subprocess.Popen[str], marker: str, timeout: int, psql: Psql) -> tuple[str, list[str]]:
    lines: list[str] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        assert proc.stderr is not None
        ready, _, _ = select.select([proc.stderr], [], [], 0.2)
        if ready:
            line = proc.stderr.readline()
            if line == "":
                break
            lines.append(line)
            if marker in line:
                return line.strip(), lines
        elif proc.poll() is not None:
            break
    rest = proc.stderr.read() if proc.stderr is not None else ""
    if rest:
        lines.append(rest)
    detail = psql.redact("".join(lines))
    raise CheckFailure(f"scenario did not emit {marker} (rc={proc.poll()}): {detail}")


def signal_proc(proc: subprocess.Popen[str]) -> None:
    if proc.stdin is None or proc.stdin.closed:
        return
    try:
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.stdin.close()
    except BrokenPipeError:
        pass


def finish_scenario(
    proc: subprocess.Popen[str],
    prior_lines: list[str],
    timeout: int,
    psql: Psql,
) -> tuple[int, str]:
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise CheckFailure("scenario process timed out") from None
    rest_err = proc.stderr.read() if proc.stderr is not None else ""
    rest_out = proc.stdout.read() if proc.stdout is not None else ""
    output = psql.redact("".join(prior_lines) + rest_err + rest_out)
    return rc, output


def kill_proc(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001 - cleanup best effort
        pass


def run_concurrency_checks(probe: Path, base_env: dict[str, str], psql: Psql) -> tuple[int, int]:
    passed = 0
    failed = 0

    def record(ok: bool, name: str, detail: str = "") -> None:
        nonlocal passed, failed
        if ok:
            passed += 1
            suffix = f" ({detail})" if detail else ""
            print(f"PASS {name}{suffix}")
        else:
            failed += 1
            suffix = f": {detail}" if detail else ""
            print(f"FAIL {name}{suffix}")

    # Concurrent reserve against the same project's daily+monthly hard cap: the second process
    # blocks on the project row lock until the first commits, then must be rejected.
    hold: subprocess.Popen[str] | None = None
    contender: subprocess.Popen[str] | None = None
    try:
        hold = start_scenario(probe, base_env, "reserve_hold", {"WEFT_RESERVE_AMOUNT": "600"})
        ready_line, hold_lines = read_marker(hold, "RESERVE_HOLD_READY", 20, psql)
        holder_match = re.search(r"RESERVE_HOLD_READY id=(\d+)", ready_line)
        holder_ready = holder_match is not None and holder_match.group(1) != "none"
        contender = start_scenario(probe, base_env, "reserve_once", {"WEFT_RESERVE_AMOUNT": "600"})
        time.sleep(0.5)
        blocked = contender.poll() is None
        signal_proc(hold)
        rc_hold, out_hold = finish_scenario(hold, hold_lines, 20, psql)
        rc_cont, out_cont = finish_scenario(contender, [], 20, psql)
        cont_ok = "RESERVE_RESULT ok=false" in out_cont
        hold_ok = rc_hold == 0 and "RESERVE_HOLD_COMMITTED ok=true" in out_hold
        rows = psql.scalar(
            "SELECT "
            "(SELECT count(*) FROM budget_reservation WHERE workspace_id = 'ws_budget' AND project_id = 'proj_cap') || ':' || "
            "(SELECT reserved_micro_usd || ':' || spent_micro_usd FROM budget_period WHERE workspace_id = 'ws_budget' AND project_id = 'proj_cap' AND window_kind = 'daily') || ':' || "
            "(SELECT reserved_micro_usd || ':' || spent_micro_usd FROM budget_period WHERE workspace_id = 'ws_budget' AND project_id = 'proj_cap' AND window_kind = 'monthly');"
        )
        record(
            holder_ready and blocked and hold_ok and rc_cont == 0 and cont_ok and rows == "1:600:0:600:0",
            "concurrent reserve serializes on project row and never exceeds daily/monthly hard cap",
            f"period_rows={rows}",
        )
    except Exception as exc:  # noqa: BLE001
        record(False, "concurrent reserve serializes on project row and never exceeds daily/monthly hard cap", psql.redact(str(exc)))
    finally:
        kill_proc(hold)
        kill_proc(contender)

    # Concurrent duplicate usage reports for the same key: the second process waits on the
    # attempt advisory lock, then observes the committed first report as an idempotent duplicate.
    usage_hold: subprocess.Popen[str] | None = None
    usage_repeat: subprocess.Popen[str] | None = None
    try:
        usage_hold = start_scenario(probe, base_env, "usage_hold")
        ready_line, hold_lines = read_marker(usage_hold, "USAGE_HOLD_READY", 20, psql)
        ready_ok = "USAGE_HOLD_READY kind=Recorded cost=1000" in ready_line
        usage_repeat = start_scenario(probe, base_env, "usage_repeat")
        time.sleep(0.5)
        blocked = usage_repeat.poll() is None
        signal_proc(usage_hold)
        rc_hold, out_hold = finish_scenario(usage_hold, hold_lines, 20, psql)
        rc_rep, out_rep = finish_scenario(usage_repeat, [], 20, psql)
        hold_ok = rc_hold == 0 and "USAGE_HOLD_COMMITTED kind=Recorded cost=1000" in out_hold
        rep_ok = rc_rep == 0 and "USAGE_REPEAT kind=Duplicate cost=1000" in out_rep
        row = psql.scalar(
            "SELECT count(*) || ':' || max(est_cost_micro_usd) || ':' || max(report_seq) || ':' || max(price_table_version) "
            "FROM job_usage WHERE run_id = 'run_u1' AND attempt = 10 AND model = 'model-concurrent';"
        )
        record(
            ready_ok and blocked and hold_ok and rep_ok and row == "1:1000:1:price-v1",
            "concurrent duplicate usage report is idempotent and keeps one pinned row",
            f"row={row}",
        )
    except Exception as exc:  # noqa: BLE001
        record(False, "concurrent duplicate usage report is idempotent and keeps one pinned row", psql.redact(str(exc)))
    finally:
        kill_proc(usage_hold)
        kill_proc(usage_repeat)

    return passed, failed


def main() -> int:
    url = os.environ.get("WEFT_TEST_DATABASE_URL")
    if not url:
        print(
            "WEFT_TEST_DATABASE_URL is not set.\n"
            "Start a disposable local Postgres and export WEFT_TEST_DATABASE_URL to its connection URL;\n"
            "never commit the URL or its password. Then rerun: python3 scripts/testing/postgres_budget_usage.py",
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
        print(f"PASS setup: applied {len(migrations)} migration(s) and seeded budget/usage fixtures in temporary schema")

        blood = find_blood()
        with tempfile.TemporaryDirectory(prefix="weft-pgledger-") as tmp:
            probe = Path(tmp) / "ledger_store_it"
            run_checked(
                [blood, "pkg", "fetch", "--offline"],
                cwd=ROOT,
                env=os.environ.copy(),
                step="blood pkg fetch --offline",
                timeout=180,
                redact=psql.redact,
            )
            run_checked(
                [blood, "build", "mill.ledger_store_it.main", "-o", str(probe)],
                cwd=ROOT,
                env=os.environ.copy(),
                step="blood build mill.ledger_store_it.main",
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
                step="budget/usage integration driver",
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
            driver_passed, driver_failed = (int(value) for value in summary[0])
            if driver_failed != 0 or fail_lines != 0 or pass_lines != driver_passed or driver_passed == 0:
                raise CheckFailure(
                    f"integration driver checks failed: summary={driver_passed}/{driver_failed} "
                    f"pass_lines={pass_lines} fail_lines={fail_lines}"
                )
            conc_passed, conc_failed = run_concurrency_checks(probe, probe_env, psql)
            total_passed = driver_passed + conc_passed
            print(f"INTEGRATION: {total_passed} passed, {conc_failed} failed")
            if conc_failed != 0:
                raise CheckFailure(f"concurrency checks failed: {conc_failed} failed")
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
