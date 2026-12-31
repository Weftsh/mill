#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Deterministic merge guard for Weft Factory pull requests.

A pull request may merge only when:
- it is open, not a draft, targets `main`, and is mergeable;
- every CI check passed and the required checks `blood`, `rules` and `postgres` are present;
- labels `review-pass` and `qa-pass` are set;
- the `needs-fix` label is absent;
- the newest reviewer verdict and newest QA verdict on the PR are trusted-author
  comments signed `— Reviewer` / `— QA` whose first non-empty line is a parseable
  PASS verdict and whose `Commit \\`<sha>\\`` line matches the current head commit;
- the newest reviewer verdict includes a non-empty `Rules impact:` line;
- when any protected gate file changed, the current head has a valid human owner
  approval: either a real GitHub APPROVED review on the current head or a comment
  whose first non-empty line starts with
  `Owner approval for the protected gate-file change on \\`<full 40-hex head SHA>\\``
  from a trusted `OWNER`/`MEMBER`/`COLLABORATOR` human (never a bot or `weftybot`).

A signed comment whose first non-empty line is not a valid verdict is malformed and
blocks the merge. Untrusted authors cannot approve a pull request. Protected-path
detection reads every page of the PR file list, treats renames by their previous path,
and fails closed when the list is unavailable, malformed or truncated.

Usage:
  python3 scripts/agents/merge_pr.py <number>          # dry run
  python3 scripts/agents/merge_pr.py <number> --merge  # squash-merge if allowed
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from typing import Any

REQUIRED_CHECKS = ("blood", "rules", "postgres")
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

# Protected gate files (ADR-0008, INV-GATE-1, R-14, TRD-08). Changing any of these
# requires a human owner approval on the exact current head. Entries ending in `/**`
# protect every file below that directory; other entries are fnmatch patterns.
# This list is compile-time and tested: weakening the guard itself is a gate change.
PROTECTED_PATH_PATTERNS = (
    ".github/workflows/**",
    ".github/actions/**",
    ".github/CODEOWNERS",
    "tools/factory/**",
    "factory.json",
    "RULES.md",
    ".opencode/agents/**",
    "scripts/ci/**",
    "scripts/agents/**",
    "scripts/gates*.sh",
    "src/gate.blood",
    "src/gate_verify.blood",
    # Owner-marked label/workflow config and release manifest files (TRD-08).
    ".github/labels.yml",
    ".github/labels.yaml",
    "labels.yml",
    "labels.yaml",
    "release/**",
    "release-manifest.json",
)

OWNER_APPROVAL_PREFIX = "Owner approval for the protected gate-file change on `"
OWNER_APPROVAL_SHAPE = re.compile(
    r"(?i)Owner\s+approval\s+for\s+the\s+protected\s+gate-file\s+change\s+on"
)
OWNER_APPROVAL_LINE = re.compile(
    r"^Owner approval for the protected gate-file change on `([0-9a-f]{40})`"
    r"(?:\.(?:[ \t]+[^\r\n]*)?|[ \t]+[^\r\n]*)?[ \t]*$"
)
NON_HUMAN_LOGINS = frozenset(
    {
        "weftybot",
        "weft-factory-build",
        "weft-factory-qa",
        "weft-factory-review",
        "weft-factory-merge",
        "weft-factory-ops",
    }
)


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
) -> tuple[str, str | None, str, bool, bool] | None:
    """Return the newest verdict-shaped or signed comment for this role.

    Tuple: (verdict, commit sha, body, has_exact_signature, trusted_author).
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
        commit = COMMIT_LINE.search(body)
        sha = commit.group(1) if commit else None
        parsed = verdict_re.match(first)
        verdict = parsed.group(1) if parsed else "MALFORMED"
        latest = (verdict, sha, body, signed, trusted)
    return latest


def is_protected_path(path: str) -> bool:
    for pattern in PROTECTED_PATH_PATTERNS:
        if pattern.endswith("/**"):
            if path.startswith(pattern[:-2]):
                return True
        elif fnmatch.fnmatchcase(path, pattern):
            return True
    return False


def _valid_repo_path(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _changed_paths(
    pr: dict[str, Any],
    files: Any,
    files_complete: bool,
) -> tuple[list[tuple[str, str | None]], list[str]]:
    """Return normalized (filename, previous_filename) pairs and failure reasons."""
    reasons: list[str] = []
    if files_complete is not True:
        return [], [
            "PR changed-file list is incomplete/truncated; cannot verify protected gate paths (failing closed)"
        ]
    declared = pr.get("changedFiles")
    if files is None:
        if declared == 0 and not isinstance(declared, bool):
            return [], []
        return [], [
            "PR changed-file list is unavailable; cannot verify protected gate paths (failing closed)"
        ]
    if not isinstance(files, list):
        return [], [
            "PR changed-file list is malformed; cannot verify protected gate paths (failing closed)"
        ]
    if declared is not None:
        if not isinstance(declared, int) or isinstance(declared, bool) or declared < 0:
            return [], [f"PR changedFiles {declared!r} is not a non-negative integer"]
        if len(files) != declared:
            return [], [
                f"PR changed-file list has {len(files)} entries but changedFiles is {declared} "
                "(truncated or inconsistent; failing closed)"
            ]
    pairs: list[tuple[str, str | None]] = []
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            reasons.append(f"PR changed-file entry {index} is malformed")
            continue
        filename = entry.get("filename")
        if filename is None:
            filename = entry.get("path")
        previous = entry.get("previous_filename")
        if previous is None:
            previous = entry.get("previousFilename")
        if previous is None:
            previous = entry.get("previous_path")
        if not isinstance(filename, str) or not _valid_repo_path(filename):
            reasons.append(f"PR changed-file entry {index} has an invalid filename")
            continue
        if previous is not None and (
            not isinstance(previous, str) or not _valid_repo_path(previous)
        ):
            reasons.append(f"PR changed-file entry {index} has an invalid previous filename")
            continue
        pairs.append((filename, previous))
    if reasons:
        return [], reasons
    return pairs, []


def _author_object(comment: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("author", "user"):
        author = comment.get(key)
        if isinstance(author, dict):
            return author
    return None


def _author_login(comment: dict[str, Any]) -> str | None:
    author = _author_object(comment)
    if author is not None and isinstance(author.get("login"), str):
        login = author["login"].strip()
        if login:
            return login
    return None


def _is_non_human_login(login: str) -> bool:
    lowered = login.lower()
    return lowered.endswith("[bot]") or lowered in NON_HUMAN_LOGINS


def _is_non_human_author(comment: dict[str, Any]) -> bool:
    author = _author_object(comment)
    if author is not None:
        if author.get("is_bot") is True or author.get("isBot") is True:
            return True
        if str(author.get("type", "")).lower() == "bot":
            return True
    login = _author_login(comment)
    if login is None:
        return True
    return _is_non_human_login(login)


def _review_association(review: dict[str, Any]) -> Any:
    if "authorAssociation" in review:
        return review.get("authorAssociation")
    return review.get("author_association")


def _review_commit(review: dict[str, Any]) -> str | None:
    commit = review.get("commit_id")
    if commit is None:
        commit = review.get("commitId")
    if isinstance(commit, dict):
        commit = commit.get("oid")
    return commit if isinstance(commit, str) else None


def _latest_review_approval(reviews: Any, head: str) -> tuple[bool, list[str]]:
    if not isinstance(reviews, list):
        return False, []
    latest: dict[str, dict[str, Any]] = {}
    for review in reviews:
        if not isinstance(review, dict):
            continue
        login = _author_login(review)
        if login is None:
            continue
        state = str(review.get("state", "")).upper()
        if state == "COMMENTED":
            continue
        latest[login.lower()] = review
    approved = False
    conflict = False
    for review in latest.values():
        state = str(review.get("state", "")).upper()
        if _is_non_human_author(review):
            continue
        if _review_association(review) not in TRUSTED_ASSOCIATIONS:
            continue
        if state == "CHANGES_REQUESTED" and _review_commit(review) == head:
            conflict = True
            continue
        if state == "APPROVED" and _review_commit(review) == head:
            approved = True
    reasons: list[str] = []
    if conflict:
        reasons.append(
            "protected gate-file change has conflicting current-head CHANGES_REQUESTED "
            "review; failing closed"
        )
    return approved, reasons


def _owner_approval_reasons(
    comments: list[Any],
    reviews: Any,
    head: str,
) -> list[str]:
    reasons: list[str] = []
    approval_shas: list[str] = []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body", "")
        if not isinstance(body, str):
            continue
        first = next((line.strip() for line in body.splitlines() if line.strip()), "")
        if OWNER_APPROVAL_SHAPE.search(first) is None:
            continue
        if not first.startswith(OWNER_APPROVAL_PREFIX) or OWNER_APPROVAL_LINE.match(first) is None:
            if _is_non_human_author(comment) or (
                comment.get("authorAssociation") not in TRUSTED_ASSOCIATIONS
            ):
                reasons.append(
                    "protected gate-file change has an owner-approval comment from an "
                    "untrusted or bot author; failing closed"
                )
            else:
                reasons.append(
                    "protected gate-file change has a malformed owner-approval comment "
                    "(first line must be `Owner approval for the protected gate-file change on "
                    "`<40-hex head SHA>``)"
                )
            continue
        if _is_non_human_author(comment) or (
            comment.get("authorAssociation") not in TRUSTED_ASSOCIATIONS
        ):
            reasons.append(
                "protected gate-file change has an owner-approval comment from an "
                "untrusted or bot author; failing closed"
            )
            continue
        match = OWNER_APPROVAL_LINE.match(first)
        assert match is not None
        approval_shas.append(match.group(1))

    review_approved, review_reasons = _latest_review_approval(reviews, head)
    reasons.extend(review_reasons)
    current_approvals = sum(1 for sha in approval_shas if sha == head)
    if current_approvals > 1:
        reasons.append(
            "protected gate-file change has duplicate owner-approval comments on the "
            "current head; failing closed"
        )
    if reasons:
        return reasons
    latest_trusted_sha = approval_shas[-1] if approval_shas else None
    if latest_trusted_sha == head or review_approved:
        return []
    if latest_trusted_sha is not None:
        return [
            f"protected gate-file change needs human owner approval on current head {head}; "
            f"newest owner approval is for stale head {latest_trusted_sha}"
        ]
    return [
        f"protected gate-file change needs human owner approval on current head {head}; "
        "missing owner-approval comment starting `Owner approval for the protected "
        "gate-file change on `<full 40-hex head SHA>``"
    ]


def evaluate(
    pr: dict[str, Any],
    checks: list[dict[str, Any]],
    comments: list[Any],
    files: Any = None,
    reviews: Any = None,
    *,
    files_complete: bool = True,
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

    if not isinstance(comments, list):
        reasons.append("PR comments are unavailable for verdict/approval checks (failing closed)")
        comments_list: list[Any] = []
    else:
        comments_list = comments

    review = _latest_verdict(
        comments_list,
        verdict_re=REVIEW_VERDICT,
        signature=SIG_REVIEWER,
        other_signature=SIG_QA,
        other_verdict_re=QA_VERDICT,
    )
    if review is None:
        reasons.append("missing trusted reviewer verdict signed — Reviewer")
    else:
        verdict, sha, body, signed, trusted = review
        if not signed:
            reasons.append("newest reviewer verdict is not signed — Reviewer")
        if not trusted:
            reasons.append("newest reviewer verdict author is not OWNER/MEMBER/COLLABORATOR")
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
        comments_list,
        verdict_re=QA_VERDICT,
        signature=SIG_QA,
        other_signature=SIG_REVIEWER,
        other_verdict_re=REVIEW_VERDICT,
    )
    if qa is None:
        reasons.append("missing trusted QA verdict signed — QA")
    else:
        verdict, sha, _body, signed, trusted = qa
        if not signed:
            reasons.append("newest QA verdict is not signed — QA")
        if not trusted:
            reasons.append("newest QA verdict author is not OWNER/MEMBER/COLLABORATOR")
        if verdict == "MALFORMED":
            reasons.append("newest QA verdict is malformed (first line is not TEST VERDICT: PASS|FAIL)")
        elif verdict != "PASS":
            reasons.append(f"newest QA verdict is {verdict}, expected PASS")
        if sha is None:
            reasons.append("newest QA verdict has no valid Commit line")
        elif sha != head:
            reasons.append(f"newest QA verdict is for {sha}, current head is {head}")

    pairs, file_reasons = _changed_paths(pr, files, files_complete)
    reasons.extend(file_reasons)
    if not file_reasons:
        protected = sorted(
            {
                path
                for filename, previous in pairs
                for path in (filename, previous)
                if path is not None and is_protected_path(path)
            }
        )
        if protected:
            if not isinstance(reviews, list) and reviews is not None:
                reasons.append("PR reviews are malformed for owner-approval lookup (failing closed)")
            else:
                reasons.extend(_owner_approval_reasons(comments_list, reviews, head))

    return reasons


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def _flatten_pages(stdout: str, label: str) -> list[dict[str, Any]]:
    try:
        pages = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api PR {label} returned malformed JSON: {exc}") from exc
    if not isinstance(pages, list):
        raise RuntimeError(f"gh api PR {label} returned unexpected JSON shape")
    if pages and all(isinstance(page, dict) for page in pages):
        items: list[Any] = pages
    else:
        items = []
        for page in pages:
            if not isinstance(page, list):
                raise RuntimeError(f"gh api PR {label} returned malformed page shape")
            items.extend(page)
    if any(not isinstance(item, dict) for item in items):
        raise RuntimeError(f"gh api PR {label} returned a malformed entry")
    return items


def _fetch_paginated(repo: str, number: int, endpoint: str) -> list[dict[str, Any]]:
    result = _run(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/pulls/{number}/{endpoint}?per_page=100",
        ]
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise RuntimeError(f"gh api PR {endpoint} failed: {detail}")
    return _flatten_pages(result.stdout, endpoint)


def fetch_state(
    number: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    view = _run(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--json",
            "number,state,isDraft,baseRefName,headRefOid,mergeable,labels,comments,changedFiles,url",
        ]
    )
    if view.returncode != 0:
        raise RuntimeError(f"gh pr view failed: {view.stderr.strip()}")
    pr = json.loads(view.stdout)
    match = re.fullmatch(
        r"https?://github\.com/([^/\s]+)/([^/\s]+)/pull/[0-9]+/?", str(pr.get("url") or "")
    )
    if match is None:
        raise RuntimeError("gh pr view did not return a GitHub pull request URL")
    repo = f"{match.group(1)}/{match.group(2)}"
    checks_run = _run(
        ["gh", "pr", "checks", str(number), "--json", "name,state,bucket"]
    )
    checks: list[dict[str, Any]] = []
    if checks_run.stdout.strip():
        try:
            checks = json.loads(checks_run.stdout)
        except json.JSONDecodeError:
            checks = []
    files = _fetch_paginated(repo, number, "files")
    reviews = _fetch_paginated(repo, number, "reviews")
    return pr, checks, files, reviews


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int, help="pull request number")
    parser.add_argument("--merge", action="store_true", help="merge when the guard allows")
    args = parser.parse_args(argv)

    try:
        pr, checks, files, reviews = fetch_state(args.number)
    except (RuntimeError, json.JSONDecodeError) as exc:
        print(f"blocked: cannot read PR #{args.number}: {exc}", file=sys.stderr)
        return 1

    reasons = evaluate(
        pr,
        checks,
        pr.get("comments", []),
        files=files,
        reviews=reviews,
    )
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
