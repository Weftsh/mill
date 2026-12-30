#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Deterministic merge guard for Weft Factory pull requests.

A pull request may merge only when:
- it is open, not a draft, targets `main`, and is mergeable;
- every CI check passed and the required checks `blood` and `rules` are present;
- labels `review-pass` and `qa-pass` are set;
- the `needs-fix` label is absent;
- the newest reviewer verdict and newest QA verdict on the PR are trusted-author
  comments signed `— Reviewer` / `— QA` whose first non-empty line is a parseable
  PASS verdict and whose `Commit \\`<sha>\\`` line matches the current head commit;
- the newest reviewer verdict includes a non-empty `Rules impact:` line.

A signed comment whose first non-empty line is not a valid verdict is malformed and
blocks the merge. Untrusted authors cannot approve a pull request.

Usage:
  python3 scripts/agents/merge_pr.py <number>          # dry run
  python3 scripts/agents/merge_pr.py <number> --merge  # squash-merge if allowed
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any

REQUIRED_CHECKS = ("blood", "rules")
REQUIRED_LABELS = ("review-pass", "qa-pass")
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
REVIEW_VERDICT = re.compile(r"^VERDICT:\s*(PASS|BLOCK)\s*$")
QA_VERDICT = re.compile(r"^TEST VERDICT:\s*(PASS|FAIL)\s*$")
COMMIT_LINE = re.compile(r"(?m)^Commit\s+`([0-9a-f]{40})`\s*$")
RULES_IMPACT = re.compile(r"(?m)^Rules impact:[ \t]*\S.*$")
SIG_REVIEWER = "— Reviewer"
SIG_QA = "— QA"
VERDICT_SHAPE = re.compile(r"(?i)(?<![A-Za-z0-9])VERDICT(?![A-Za-z0-9])")
PASS_BUCKET = "pass"
BLOCKING_LABELS = ("needs-fix",)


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


def _signed_by(body: str, signature: str) -> bool:
    return any(line.strip() == signature for line in body.splitlines())


def _verdict_shaped(text: str) -> bool:
    return bool(VERDICT_SHAPE.search(text))


def _latest_verdict(
    comments: list[Any],
    *,
    verdict_re: re.Pattern[str],
    signature: str,
    other_signature: str,
    other_verdict_re: re.Pattern[str],
) -> tuple[str, str | None, str, bool, bool, str | None] | None:
    """Return the newest verdict-shaped or signed comment for this role.

    Tuple: (verdict, commit sha, body, has_exact_signature, trusted_author, login).
    Unsigned or wrongly-signed verdict-shaped comments, and verdicts from
    untrusted authors, are returned flagged so evaluation fails closed.
    """
    latest: tuple[str, str | None, str, bool, bool] | None = None
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body", "")
        first = next((line.strip() for line in body.splitlines() if line.strip()), "")
        signed = _signed_by(body, signature)
        if (
            not signed
            and _signed_by(body, other_signature)
            and other_verdict_re.match(first) is not None
        ):
            continue
        if not signed and not _verdict_shaped(body):
            continue
        association = comment.get("authorAssociation")
        trusted = association in TRUSTED_ASSOCIATIONS
        author = comment.get("author")
        login = author.get("login") if isinstance(author, dict) else None
        commit = COMMIT_LINE.search(body)
        sha = commit.group(1) if commit else None
        parsed = verdict_re.match(first)
        verdict = parsed.group(1) if parsed else "MALFORMED"
        latest = (verdict, sha, body, signed, trusted, login)
    return latest


def evaluate(
    pr: dict[str, Any],
    checks: list[dict[str, Any]],
    comments: list[Any],
    review_login: str | None = None,
) -> list[str]:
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
    for label in BLOCKING_LABELS:
        if label in names:
            reasons.append(f"blocking label `{label}` is set")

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

    review = _latest_verdict(
        comments,
        verdict_re=REVIEW_VERDICT,
        signature=SIG_REVIEWER,
        other_signature=SIG_QA,
        other_verdict_re=QA_VERDICT,
    )
    if review is None:
        reasons.append("missing trusted reviewer verdict signed — Reviewer")
    else:
        verdict, sha, body, signed, trusted, login = review
        if not signed:
            reasons.append("newest reviewer verdict is not signed — Reviewer")
        if not trusted:
            reasons.append("newest reviewer verdict author is not OWNER/MEMBER/COLLABORATOR")
        if review_login is not None and login != review_login:
            reasons.append(
                f"newest reviewer verdict author login is {login!r}, expected dedicated review account {review_login!r}"
            )
        if verdict == "MALFORMED":
            reasons.append("newest reviewer verdict is malformed (first line is not VERDICT: PASS|BLOCK)")
        elif verdict != "PASS":
            reasons.append(f"newest reviewer verdict is {verdict}, expected PASS")
        if sha is None:
            reasons.append("newest reviewer verdict has no valid Commit line")
        elif sha != head:
            reasons.append(f"newest reviewer verdict is for {sha}, current head is {head}")
        if not RULES_IMPACT.search(body):
            reasons.append("newest reviewer verdict has no non-empty `Rules impact:` line")

    qa = _latest_verdict(
        comments,
        verdict_re=QA_VERDICT,
        signature=SIG_QA,
        other_signature=SIG_REVIEWER,
        other_verdict_re=REVIEW_VERDICT,
    )
    if qa is None:
        reasons.append("missing trusted QA verdict signed — QA")
    else:
        verdict, sha, _body, signed, trusted, login = qa
        if not signed:
            reasons.append("newest QA verdict is not signed — QA")
        if not trusted:
            reasons.append("newest QA verdict author is not OWNER/MEMBER/COLLABORATOR")
        if review_login is not None and login != review_login:
            reasons.append(
                f"newest QA verdict author login is {login!r}, expected dedicated review account {review_login!r}"
            )
        if verdict == "MALFORMED":
            reasons.append("newest QA verdict is malformed (first line is not TEST VERDICT: PASS|FAIL)")
        elif verdict != "PASS":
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

    review_login = os.environ.get("WEFT_REVIEW_LOGIN", "").strip()
    if not review_login:
        print(
            "blocked: WEFT_REVIEW_LOGIN is not set; configure the dedicated reviewer/QA GitHub account login",
            file=sys.stderr,
        )
        return 1
    reasons = evaluate(pr, checks, pr.get("comments", []), review_login=review_login)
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
