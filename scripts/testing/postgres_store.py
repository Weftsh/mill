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
    ('ws_a', 'Workspace A'),
    ('ws_b', 'Workspace B'),
    ('ws_c', 'Workspace C'),
    ('ws_d', 'Workspace D'),
    ('ws_e', 'Workspace E');
INSERT INTO project (id, workspace_id, name) VALUES
    ('proj_a', 'ws_a', 'Project A'),
    ('proj_a2', 'ws_a', 'Project A2'),
    ('proj_b', 'ws_b', 'Project B'),
    ('proj_c', 'ws_c', 'Project C'),
    ('proj_d', 'ws_d', 'Project D'),
    ('proj_e', 'ws_e', 'Project E');
INSERT INTO repository (id, workspace_id, full_name) VALUES
    ('repo_a', 'ws_a', 'Weftsh/mill'),
    ('repo_move', 'ws_a', 'Weftsh/move'),
    ('repo_b', 'ws_b', 'Weftsh/mill'),
    ('repo_c', 'ws_c', 'Weftsh/c'),
    ('repo_d', 'ws_d', 'Weftsh/d'),
    ('repo_e', 'ws_e', 'Weftsh/stress');
INSERT INTO project_repo (workspace_id, project_id, repo_id) VALUES
    ('ws_a', 'proj_a', 'repo_a'),
    ('ws_a', 'proj_a', 'repo_move'),
    ('ws_b', 'proj_b', 'repo_b'),
    ('ws_c', 'proj_c', 'repo_c'),
    ('ws_d', 'proj_d', 'repo_d'),
    ('ws_e', 'proj_e', 'repo_e');
INSERT INTO server (id, workspace_id, name) VALUES
    ('srv_a', 'ws_a', 'server-a'),
    ('srv_b', 'ws_b', 'server-b'),
    ('srv_c', 'ws_c', 'server-c'),
    ('srv_d', 'ws_d', 'server-d'),
    ('srv_e', 'ws_e', 'server-e');
CREATE TABLE store_it_dispatch_log (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id text NOT NULL,
    outbox_id bigint NOT NULL,
    aggregate_id text NOT NULL,
    event_type text NOT NULL,
    already_dispatched boolean NOT NULL,
    marked_ok boolean NOT NULL
);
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
    env["WEFT_STORE_SCENARIO"] = scenario
    if extra:
        env.update(extra)
    return env


def run_scenario(probe: Path, base_env: dict[str, str], scenario: str, psql: Psql, timeout: int = 60) -> str:
    proc = subprocess.run(
        [str(probe)],
        cwd=str(ROOT),
        env=scenario_env(base_env, scenario),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    output = psql.redact("\n".join(part for part in (proc.stdout, proc.stderr) if part).strip())
    if proc.returncode != 0:
        raise CheckFailure(f"scenario {scenario} exited {proc.returncode}: {output}")
    return output


def start_scenario(probe: Path, base_env: dict[str, str], scenario: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [str(probe)],
        cwd=str(ROOT),
        env=scenario_env(base_env, scenario),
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

    # Heartbeat/sweep race: renew commits a fresh heartbeat while the sweep waits on its row
    # lock; the sweep must recheck expiry under the lock and leave the live lease alone.
    renew_proc: subprocess.Popen[str] | None = None
    sweep_proc: subprocess.Popen[str] | None = None
    try:
        setup = run_scenario(probe, base_env, "race_setup", psql)
        match = re.search(r"RACE_SETUP epoch=(\d+)", setup)
        if not match:
            raise CheckFailure(f"race setup output missing epoch: {setup}")
        epoch = match.group(1)
        renew_env = scenario_env(base_env, "race_renew", {"WEFT_RACE_EPOCH": epoch})
        renew_proc = subprocess.Popen(
            [str(probe)],
            cwd=str(ROOT),
            env=renew_env,
            text=True,
            bufsize=1,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        ready_line, renew_lines = read_marker(renew_proc, "RACE_RENEW_READY", 15, psql)
        if "ok=true" not in ready_line:
            raise CheckFailure(f"race renew did not update the live lease: {ready_line}")
        # The lease was acquired with a 2s TTL. Keep the renew transaction open until the old
        # expiry has passed, then start the sweep so it observes the due candidate and blocks.
        time.sleep(2.2)
        sweep_proc = start_scenario(probe, base_env, "race_sweep")
        _, sweep_lines = read_marker(sweep_proc, "RACE_SWEEP_STARTED", 15, psql)
        time.sleep(0.5)
        signal_proc(renew_proc)
        rc_renew, out_renew = finish_scenario(renew_proc, renew_lines, 20, psql)
        rc_sweep, out_sweep = finish_scenario(sweep_proc, sweep_lines, 20, psql)
        sweep_match = re.search(r"RACE_SWEEP swept=(\d+) job=(\w+) active=(\d+)", out_sweep)
        ok = (
            rc_renew == 0
            and rc_sweep == 0
            and "RACE_RENEW_COMMITTED ok=true" in out_renew
            and sweep_match is not None
            and sweep_match.group(1) == "0"
            and sweep_match.group(2) == "leased"
            and sweep_match.group(3) == "1"
        )
        record(ok, "heartbeat/sweep race: fresh heartbeat is never expired", sweep_match.group(0) if sweep_match else psql.redact(out_sweep))
    except Exception as exc:  # noqa: BLE001 - report each concurrency check
        record(False, "heartbeat/sweep race: fresh heartbeat is never expired", psql.redact(str(exc)))
    finally:
        kill_proc(renew_proc)
        kill_proc(sweep_proc)

    try:
        setup = run_scenario(probe, base_env, "stale_setup", psql)
        if "STALE_SETUP epoch=" not in setup:
            raise CheckFailure(f"stale setup output missing epoch: {setup}")
        time.sleep(1.2)
        out = run_scenario(probe, base_env, "stale_sweep", psql)
        match = re.search(r"STALE_SWEEP first=(\d+) second=(\d+) job=(\w+) expired=(\d+)", out)
        ok = match is not None and tuple(match.groups()) == ("1", "0", "queued", "1")
        record(ok, "stale lease expires once, requeues, and a repeat sweep is a no-op", match.group(0) if match else out)
    except Exception as exc:  # noqa: BLE001
        record(False, "stale lease expires once, requeues, and a repeat sweep is a no-op", psql.redact(str(exc)))

    # Two dispatchers: dispatcher A holds the first event of an issue in an open transaction;
    # dispatcher B must skip that locked issue head, not claim the next event of the same issue.
    hold_proc: subprocess.Popen[str] | None = None
    try:
        setup = run_scenario(probe, base_env, "claim_setup", psql)
        if "CLAIM_SETUP ok" not in setup:
            raise CheckFailure(f"claim setup failed: {setup}")
        hold_proc = start_scenario(probe, base_env, "claim_hold")
        ready_line, hold_lines = read_marker(hold_proc, "CLAIM_HOLD_READY", 15, psql)
        hold_match = re.search(r"rows=(\d+) event=(\S+)", ready_line)
        hold_ok = hold_match is not None and hold_match.group(1) == "1" and hold_match.group(2) == "job_claim_a:job.queued"
        probe_out = run_scenario(probe, base_env, "claim_probe", psql)
        probe_match = re.search(r"CLAIM_PROBE count=(\d+) events=(\S*)", probe_out)
        probe_ok = probe_match is not None and probe_match.group(1) == "1" and probe_match.group(2) == "job_claim_b:job.queued"
        signal_proc(hold_proc)
        rc_hold, out_hold = finish_scenario(hold_proc, hold_lines, 20, psql)
        commit_ok = rc_hold == 0 and "CLAIM_HOLD_COMMITTED ok=true" in out_hold
        record(
            hold_ok and probe_ok and commit_ok,
            "two dispatchers: locked issue head prevents skipping to a later same-issue event",
            probe_match.group(0) if probe_match else psql.redact(probe_out),
        )
    except Exception as exc:  # noqa: BLE001
        record(False, "two dispatchers: locked issue head prevents skipping to a later same-issue event", psql.redact(str(exc)))
    finally:
        kill_proc(hold_proc)

    try:
        after = run_scenario(probe, base_env, "claim_after", psql)
        match = re.search(r"CLAIM_AFTER count=(\d+) events=(\S*)", after)
        events = match.group(2).split(",") if match else []
        ok = (
            match is not None
            and "job_claim_a:job.queued" not in events
            and "job_claim_a:job.leased" in events
        )
        record(ok, "claim after head dispatch advances FIFO to the next event", match.group(0) if match else after)
    except Exception as exc:  # noqa: BLE001
        record(False, "claim after head dispatch advances FIFO to the next event", psql.redact(str(exc)))

    # Multi-dispatcher concurrent claim/dispatch stress: 12 workers hammer 96 events across
    # three ordering groups, each claim + mark committed in one transaction. A claimed row
    # must never already be dispatched, and each issue's events must dispatch in FIFO order.
    first_recorded = False
    second_recorded = False
    workers: list[subprocess.Popen[str]] = []
    try:
        setup = run_scenario(probe, base_env, "stress_setup", psql, timeout=120)
        match = re.search(r"STRESS_SETUP jobs=(\d+) events=(\d+)", setup)
        if not match or match.group(1) != "24" or match.group(2) != "96":
            raise CheckFailure(f"stress setup output unexpected: {setup}")
        for _ in range(12):
            workers.append(
                subprocess.Popen(
                    [str(probe)],
                    cwd=str(ROOT),
                    env=scenario_env(base_env, "dispatch_worker"),
                    text=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            )
        worker_outputs: list[str] = []
        for worker in workers:
            try:
                out, err = worker.communicate(timeout=90)
            except subprocess.TimeoutExpired:
                worker.kill()
                out, err = worker.communicate()
                raise CheckFailure(f"dispatch worker timed out: {psql.redact((out or '') + (err or ''))}") from None
            text = psql.redact((out or "") + (err or ""))
            if worker.returncode != 0:
                raise CheckFailure(f"dispatch worker exited {worker.returncode}: {text}")
            worker_outputs.append(text)
        processed_sum = sum(
            int(value)
            for value in re.findall(r"DISPATCH_WORKER processed=(\d+)", "\n".join(worker_outputs))
        )
        summary = psql.scalar(
            "SELECT count(*) || ':' || count(*) FILTER (WHERE already_dispatched) || ':' || "
            "count(*) FILTER (WHERE NOT marked_ok) || ':' || count(DISTINCT outbox_id) "
            "FROM store_it_dispatch_log WHERE workspace_id = 'ws_e';"
        )
        record(
            summary == "96:0:0:96" and processed_sum == 96,
            "multi-dispatcher claim/dispatch stress: no already-dispatched event returned",
            f"log={summary} processed={processed_sum}",
        )
        first_recorded = True
        rows = psql.rows(
            "SELECT o.ordering_key || '|' || l.aggregate_id || ':' || l.event_type "
            "FROM store_it_dispatch_log l JOIN outbox o ON o.id = l.outbox_id "
            "WHERE l.workspace_id = 'ws_e' ORDER BY l.seq;"
        )
        by_group: dict[str, list[str]] = {}
        for line in rows:
            key, label = line.split("|", 1)
            by_group.setdefault(key, []).append(label)
        expected: dict[str, list[str]] = {}
        for issue_i in range(3):
            number = 301 + issue_i
            key = f"repo_e:issue:{number}"
            labels: list[str] = []
            for stage_i in range(8):
                job = f"job_stress_{issue_i}_{stage_i}"
                for event_type in ("job.queued", "job.leased", "job.running", "job.succeeded"):
                    labels.append(f"{job}:{event_type}")
            expected[key] = labels
        record(
            by_group == expected,
            "multi-dispatcher claim/dispatch stress: per-issue FIFO and no starvation",
            f"groups={len(by_group)} rows={len(rows)}",
        )
        second_recorded = True
    except Exception as exc:  # noqa: BLE001
        detail = psql.redact(str(exc))
        if not first_recorded:
            record(False, "multi-dispatcher claim/dispatch stress: no already-dispatched event returned", detail)
        if not second_recorded:
            record(False, "multi-dispatcher claim/dispatch stress: per-issue FIFO and no starvation", detail)
    finally:
        for worker in workers:
            kill_proc(worker)

    return passed, failed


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
