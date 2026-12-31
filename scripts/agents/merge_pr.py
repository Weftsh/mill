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
  approval: either a real GitHub APPROVED review on the current head or an unedited
  comment whose first non-empty line (at column 0) is exactly
  `Owner approval for the protected gate-file change on \\`<full 40-hex head SHA>\\``
  with only an optional single trailing period, from a trusted `OWNER`/`MEMBER`/
  `COLLABORATOR` human (never a bot or `weftybot`) with collaborator write access
  (admin/write/maintain). A PR author may self-approve only when they are a pinned
  repo owner login (`hkd987`) with collaborator `admin` permission; org repos report
  the owner as `MEMBER`, so `OWNER` association is neither required nor sufficient.

A signed comment whose first non-empty line is not a valid verdict is malformed and
blocks the merge. Untrusted authors cannot approve a pull request. Protected-path
detection requires the `changedFiles` count, reads every page of the PR file list,
treats renames by their previous path, rejects edited/stale/conflicting approval
comments, and fails closed when the list or collaborator permission is unavailable,
malformed or truncated. PR comments are read from the paginated REST issue-comments
endpoint (which carries `created_at`/`updated_at`, `user` and `author_association`);
a stale approval comment blocks every later head until it is deleted. The guard
token needs collaborator-permission read access (push/admin; a pull-only token gets
403 and the guard fails closed).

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
from datetime import datetime
from typing import Any
from urllib.parse import quote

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
    "scripts/testing/**",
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
    r"^Owner approval for the protected gate-file change on `([0-9a-f]{40})`\.?$"
)
WRITE_PERMISSIONS = frozenset({"admin", "write", "maintain"})
OWNER_LOGINS = frozenset({"hkd987"})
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


def _comment_association(comment: dict[str, Any]) -> Any:
    if "authorAssociation" in comment:
        return comment.get("authorAssociation")
    return comment.get("author_association")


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
        association = _comment_association(comment)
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
    declared = pr.get("changedFiles")
    if not isinstance(declared, int) or isinstance(declared, bool) or declared < 0:
        return [], [
            f"PR changedFiles count {declared!r} is missing or invalid; cannot verify "
            "protected gate paths (failing closed)"
        ]
    if files_complete is not True:
        return [], [
            "PR changed-file list is incomplete/truncated; cannot verify protected gate paths (failing closed)"
        ]
    if files is None:
        return [], [
            "PR changed-file list is unavailable; cannot verify protected gate paths (failing closed)"
        ]
    if not isinstance(files, list):
        return [], [
            "PR changed-file list is malformed; cannot verify protected gate paths (failing closed)"
        ]
    if len(files) != declared:
        return [], [
            f"PR changed-file list has {len(files)} entries but changedFiles is {declared} "
            "(truncated or inconsistent; failing closed)"
        ]
    pairs: list[tuple[str, str | None]] = []
    seen: set[str] = set()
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
        if filename in seen:
            reasons.append(
                f"PR changed-file list has duplicate entry {filename!r}; failing closed"
            )
            continue
        seen.add(filename)
        if previous is not None and (
            not isinstance(previous, str) or not _valid_repo_path(previous)
        ):
            reasons.append(f"PR changed-file entry {index} has an invalid previous filename")
            continue
        pairs.append((filename, previous))
    if reasons:
        return [], reasons
    if len(pairs) < declared:
        return [], [
            f"PR changed-file list covers {len(pairs)} unique files but changedFiles is "
            f"{declared} (truncated or inconsistent; failing closed)"
        ]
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


def _permission_entry(permissions: Any, login: str | None) -> Any:
    if not isinstance(permissions, dict) or login is None:
        return None
    lowered = login.lower()
    for key, value in permissions.items():
        if isinstance(key, str) and key.lower() == lowered:
            return value
    return None


def _permission_allows_write(entry: Any) -> bool:
    if isinstance(entry, str):
        return entry.strip().lower() in WRITE_PERMISSIONS
    if isinstance(entry, dict):
        for key in ("permission", "role_name", "role"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip().lower() in WRITE_PERMISSIONS:
                return True
    return False


def _permission_allows_admin(entry: Any) -> bool:
    if isinstance(entry, str):
        return entry.strip().lower() == "admin"
    if isinstance(entry, dict):
        for key in ("permission", "role_name", "role"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip().lower() == "admin":
                return True
    return False


def _self_approval_allowed(login: str, entry: Any) -> bool:
    return login.lower() in OWNER_LOGINS and _permission_allows_admin(entry)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _comment_edit_reason(comment: dict[str, Any]) -> str | None:
    if (
        comment.get("includesCreatedEdit") is True
        or comment.get("includes_created_edit") is True
    ):
        return "edited owner-approval comment is not valid; failing closed"
    created_raw = comment.get("created_at", comment.get("createdAt"))
    updated_raw = comment.get("updated_at", comment.get("updatedAt"))
    created = _parse_timestamp(created_raw)
    updated = _parse_timestamp(updated_raw)
    if created is None or updated is None:
        return (
            "owner-approval comment lacks valid created/updated timestamps; failing closed"
        )
    if updated != created:
        return "edited owner-approval comment is not valid; failing closed"
    return None


def _pr_author_login(pr: dict[str, Any]) -> str | None:
    author = pr.get("author")
    if isinstance(author, dict) and isinstance(author.get("login"), str):
        login = author["login"].strip()
        if login:
            return login
    if isinstance(author, str) and author.strip():
        return author.strip()
    return None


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


def _latest_review_approval(
    reviews: Any,
    head: str,
    permissions: Any,
    pr_author: str | None,
) -> tuple[bool, list[str]]:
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
    reasons: list[str] = []
    for review in latest.values():
        state = str(review.get("state", "")).upper()
        if state not in {"APPROVED", "CHANGES_REQUESTED"}:
            continue
        if _is_non_human_author(review):
            continue
        association = _review_association(review)
        if association not in TRUSTED_ASSOCIATIONS:
            continue
        login = _author_login(review)
        assert login is not None
        if _review_commit(review) != head:
            continue
        entry = _permission_entry(permissions, login)
        if entry is None:
            reasons.append(
                f"cannot verify write permission for reviewer {login!r}; failing closed"
            )
            continue
        if not _permission_allows_write(entry):
            continue
        if (
            pr_author is not None
            and login.lower() == pr_author.lower()
            and not _self_approval_allowed(login, entry)
        ):
            reasons.append(
                f"PR author {login!r} cannot self-approve their own protected gate-file "
                "change by review unless pinned repo owner login with admin collaborator "
                "permission; failing closed"
            )
            continue
        if state == "APPROVED":
            approved = True
        elif state == "CHANGES_REQUESTED":
            reasons.append(
                "protected gate-file change has conflicting current-head CHANGES_REQUESTED "
                "review; failing closed"
            )
    return approved, reasons


def _first_nonblank_line(body: str) -> str:
    return next((line for line in body.splitlines() if line.strip()), "")


def _owner_approval_reasons(
    comments: list[Any],
    reviews: Any,
    head: str,
    permissions: Any,
    pr_author: str | None,
) -> list[str]:
    reasons: list[str] = []
    approval_shas: list[str] = []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body", "")
        if not isinstance(body, str):
            continue
        first = _first_nonblank_line(body)
        if OWNER_APPROVAL_SHAPE.search(first) is None:
            continue
        association = _comment_association(comment)
        if _is_non_human_author(comment) or (
            association not in TRUSTED_ASSOCIATIONS
        ):
            reasons.append(
                "protected gate-file change has an owner-approval comment from an "
                "untrusted or bot author; failing closed"
            )
            continue
        edit_reason = _comment_edit_reason(comment)
        if edit_reason is not None:
            reasons.append(edit_reason)
            continue
        match = OWNER_APPROVAL_LINE.match(first)
        if match is None:
            reasons.append(
                "protected gate-file change has a malformed owner-approval comment "
                "(first line must be column-0 `Owner approval for the protected gate-file "
                "change on `<40-hex head SHA>``` with at most one trailing period)"
            )
            continue
        login = _author_login(comment)
        assert login is not None
        entry = _permission_entry(permissions, login)
        if entry is None:
            reasons.append(
                f"cannot verify write permission for approver {login!r}; failing closed"
            )
            continue
        if not _permission_allows_write(entry):
            reasons.append(
                f"approver {login!r} lacks collaborator write access; failing closed"
            )
            continue
        if (
            pr_author is not None
            and login.lower() == pr_author.lower()
            and not _self_approval_allowed(login, entry)
        ):
            reasons.append(
                f"PR author {login!r} cannot self-approve their own protected gate-file "
                "change by comment unless pinned repo owner login with admin collaborator "
                "permission; failing closed"
            )
            continue
        approval_shas.append(match.group(1))

    review_approved, review_reasons = _latest_review_approval(
        reviews, head, permissions, pr_author
    )
    reasons.extend(review_reasons)
    current_approvals = sum(1 for sha in approval_shas if sha == head)
    if current_approvals > 1:
        reasons.append(
            "protected gate-file change has duplicate owner-approval comments on the "
            "current head; failing closed"
        )
    stale_shas = sorted({sha for sha in approval_shas if sha != head})
    if stale_shas:
        reasons.append(
            "protected gate-file change has stale/conflicting owner-approval comment(s) for "
            + ", ".join(stale_shas)
            + f", current head is {head}; failing closed"
        )
    if reasons:
        return reasons
    if current_approvals == 1 or review_approved:
        return []
    return [
        f"protected gate-file change needs human owner approval on current head {head}; "
        "missing owner-approval comment whose first line is `Owner approval for the "
        "protected gate-file change on `<full 40-hex head SHA>``"
    ]


def evaluate(
    pr: dict[str, Any],
    checks: list[dict[str, Any]],
    comments: list[Any],
    files: Any = None,
    reviews: Any = None,
    *,
    files_complete: bool = True,
    permissions: Any = None,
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
                reasons.extend(
                    _owner_approval_reasons(
                        comments_list,
                        reviews,
                        head,
                        permissions,
                        _pr_author_login(pr),
                    )
                )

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


def _fetch_paginated_path(path: str, label: str) -> list[dict[str, Any]]:
    result = _run(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            path,
        ]
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise RuntimeError(f"gh api PR {label} failed: {detail}")
    return _flatten_pages(result.stdout, label)


def _fetch_paginated(repo: str, number: int, endpoint: str) -> list[dict[str, Any]]:
    return _fetch_paginated_path(
        f"repos/{repo}/pulls/{number}/{endpoint}?per_page=100", endpoint
    )


def _fetch_issue_comments(repo: str, number: int) -> list[dict[str, Any]]:
    return _fetch_paginated_path(
        f"repos/{repo}/issues/{number}/comments?per_page=100", "comments"
    )


def _fetch_collaborator_permission(repo: str, login: str) -> dict[str, str]:
    result = _run(
        [
            "gh",
            "api",
            f"repos/{repo}/collaborators/{quote(login, safe='')}/permission",
        ]
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown error"
        raise RuntimeError(
            f"gh api collaborator permission lookup for {login!r} failed: {detail}"
        )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"gh api collaborator permission lookup for {login!r} returned malformed JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"gh api collaborator permission lookup for {login!r} returned unexpected shape"
        )
    permission = data.get("permission")
    role_name = data.get("role_name", data.get("role"))
    if not isinstance(permission, str) and not isinstance(role_name, str):
        raise RuntimeError(
            f"gh api collaborator permission lookup for {login!r} returned malformed permissions"
        )
    return {
        "permission": permission if isinstance(permission, str) else "",
        "role_name": role_name if isinstance(role_name, str) else "",
    }


def _approval_candidate_logins(
    comments: list[Any], reviews: list[dict[str, Any]]
) -> list[str]:
    candidates: set[str] = set()
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = comment.get("body", "")
        if not isinstance(body, str):
            continue
        if OWNER_APPROVAL_SHAPE.search(_first_nonblank_line(body)) is None:
            continue
        login = _author_login(comment)
        if (
            login is not None
            and not _is_non_human_author(comment)
            and _comment_association(comment) in TRUSTED_ASSOCIATIONS
        ):
            candidates.add(login)
    for review in reviews:
        if not isinstance(review, dict):
            continue
        if str(review.get("state", "")).upper() not in {"APPROVED", "CHANGES_REQUESTED"}:
            continue
        login = _author_login(review)
        if (
            login is not None
            and not _is_non_human_author(review)
            and _review_association(review) in TRUSTED_ASSOCIATIONS
        ):
            candidates.add(login)
    return sorted(candidates, key=str.lower)


def fetch_state(
    number: int,
) -> tuple[
    dict[str, Any],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, dict[str, str]],
]:
    view = _run(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--json",
            "number,state,isDraft,baseRefName,headRefOid,mergeable,labels,changedFiles,url,author",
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
    comments = _fetch_issue_comments(repo, number)
    pr = dict(pr)
    pr["comments"] = comments
    permissions: dict[str, dict[str, str]] = {}
    for login in _approval_candidate_logins(comments, reviews):
        permissions[login.lower()] = _fetch_collaborator_permission(repo, login)
    return pr, checks, files, reviews, permissions


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int, help="pull request number")
    parser.add_argument("--merge", action="store_true", help="merge when the guard allows")
    args = parser.parse_args(argv)

    try:
        pr, checks, files, reviews, permissions = fetch_state(args.number)
    except (RuntimeError, json.JSONDecodeError) as exc:
        print(f"blocked: cannot read PR #{args.number}: {exc}", file=sys.stderr)
        return 1

    reasons = evaluate(
        pr,
        checks,
        pr.get("comments", []),
        files=files,
        reviews=reviews,
        permissions=permissions,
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
