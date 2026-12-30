#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Deterministic merge guard for Weft Factory pull requests.

A pull request may merge only when:
- it is open, not a draft, targets `main`, and is mergeable;
- every CI check passed and the required checks `blood` and `rules` are present;
- labels `review-pass` and `qa-pass` are set;
- the newest reviewer verdict and newest QA verdict on the PR are PASS comments
  signed `— Reviewer` / `— QA` whose `Commit \\`<sha>\\`` line matches the current
  head commit.

Usage:
  python3 scripts/agents/merge_pr.py <number>          # dry run
  python3 scripts/agents/merge_pr.py <number> --merge  # squash-merge if allowed
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Any

REQUIRED_CHECKS = ("blood", "rules")
REQUIRED_LABELS = ("review-pass", "qa-pass")
REVIEW_VERDICT = re.compile(r"(?m)^VERDICT:\s*(PASS|BLOCK)\s*$")
QA_VERDICT = re.compile(r"(?m)^TEST VERDICT:\s*(PASS|FAIL)\s*$")
COMMIT_LINE = re.compile(r"(?m)^Commit\s+`([0-9a-f]{40})`\s*$")
SIG_REVIEWER = "— Reviewer"
SIG_QA = "— QA"
PASS_BUCKET = "pass"


def _label_names(labels: Any) -> set[str]:
    names: set[str] = set()
    for label in labels or []:
        if isinstance(label, str):
            names.add(label)
        elif isinstance(label, dict) and isinstance(label.get("name"), str):
            names.add(label["name"])
    return names


def _bucket(check: dict[str, Any]) -> str:
    bucket = check.get("bucket")
    if isinstance(bucket, str) and bucket:
        return bucket.lower()
    state = str(check.get("state", "")).lower()
    return {
        "success": "pass",
        "failure": "fail",
        "error": "fail",
        "pending": "pending",
        "expected": "pending",
        "skipped": "skipping",
        "cancelled": "cancel",
    }.get(state, state or "unknown")


def _latest_verdict(
    comments: list[Any], *, verdict_re: re.Pattern[str], signature: str
) -> tuple[str, str | None] | None:
    latest: tuple[str, str | None] | None = None
    for comment in comments:
        body = comment.get("body", "") if isinstance(comment, dict) else str(comment)
        if signature not in body:
            continue
        verdicts = verdict_re.findall(body)
        if not verdicts:
            continue
        commit = COMMIT_LINE.search(body)
        latest = (verdicts[-1], commit.group(1) if commit else None)
    return latest


def evaluate(pr: dict[str, Any], checks: list[dict[str, Any]], comments: list[Any]) -> list[str]:
    reasons: list[str] = []
    if pr.get("state") != "OPEN":
        reasons.append(f"PR state is {pr.get('state')!r}, expected OPEN")
    if pr.get("isDraft"):
        reasons.append("PR is a draft")
    if pr.get("baseRefName") != "main":
        reasons.append(f"base branch is {pr.get('baseRefName')!r}, expected 'main'")
    if pr.get("mergeable") != "MERGEABLE":
        reasons.append(f"mergeable is {pr.get('mergeable')!r}, expected 'MERGEABLE'")

    head = str(pr.get("headRefOid") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        reasons.append(f"headRefOid {head!r} is not a 40-char commit SHA")

    names = _label_names(pr.get("labels"))
    for label in REQUIRED_LABELS:
        if label not in names:
            reasons.append(f"missing required label `{label}`")

    if not checks:
        reasons.append("no CI checks found")
    by_name: dict[str, list[dict[str, Any]]] = {}
    for check in checks:
        by_name.setdefault(str(check.get("name", "")), []).append(check)
        name = str(check.get("name", "?"))
        bucket = _bucket(check)
        if bucket != PASS_BUCKET:
            reasons.append(f"check `{name}` is {bucket}, expected pass")
    for name in REQUIRED_CHECKS:
        if name not in by_name:
            reasons.append(f"missing required check `{name}`")

    review = _latest_verdict(comments, verdict_re=REVIEW_VERDICT, signature=SIG_REVIEWER)
    if review is None:
        reasons.append("missing reviewer verdict signed — Reviewer")
    else:
        verdict, sha = review
        if verdict != "PASS":
            reasons.append(f"newest reviewer verdict is {verdict}, expected PASS")
        if sha is None:
            reasons.append("newest reviewer verdict has no valid Commit line")
        elif sha != head:
            reasons.append(f"newest reviewer verdict is for {sha}, current head is {head}")

    qa = _latest_verdict(comments, verdict_re=QA_VERDICT, signature=SIG_QA)
    if qa is None:
        reasons.append("missing QA verdict signed — QA")
    else:
        verdict, sha = qa
        if verdict != "PASS":
            reasons.append(f"newest QA verdict is {verdict}, expected PASS")
        if sha is None:
            reasons.append("newest QA verdict has no valid Commit line")
        elif sha != head:
            reasons.append(f"newest QA verdict is for {sha}, current head is {head}")

    return reasons


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def fetch_state(number: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    view = _run(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--json",
            "number,state,isDraft,baseRefName,headRefOid,mergeable,labels,comments",
        ]
    )
    if view.returncode != 0:
        raise RuntimeError(f"gh pr view failed: {view.stderr.strip()}")
    pr = json.loads(view.stdout)
    checks_run = _run(
        ["gh", "pr", "checks", str(number), "--json", "name,state,bucket"]
    )
    checks: list[dict[str, Any]] = []
    if checks_run.stdout.strip():
        try:
            checks = json.loads(checks_run.stdout)
        except json.JSONDecodeError:
            checks = []
    return pr, checks


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int, help="pull request number")
    parser.add_argument("--merge", action="store_true", help="merge when the guard allows")
    args = parser.parse_args(argv)

    try:
        pr, checks = fetch_state(args.number)
    except (RuntimeError, json.JSONDecodeError) as exc:
        print(f"blocked: cannot read PR #{args.number}: {exc}", file=sys.stderr)
        return 1

    reasons = evaluate(pr, checks, pr.get("comments", []))
    if reasons:
        for reason in reasons:
            print(f"blocked: {reason}", file=sys.stderr)
        return 1

    head = pr["headRefOid"]
    if not args.merge:
        print(f"mergeable: #{args.number} {head}")
        return 0

    merged = _run(
        [
            "gh",
            "pr",
            "merge",
            str(args.number),
            "--squash",
            "--delete-branch",
            "--match-head-commit",
            head,
        ]
    )
    if merged.returncode != 0:
        print(f"merge failed: {merged.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"merged: #{args.number} {head}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
