#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Tests for the merge guard decision logic."""

from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import merge_pr  # noqa: E402

HEAD = "a" * 40
OLD = "b" * 40
_OMIT = object()
CREATED = "2026-12-31T10:00:00Z"
UPDATED_LATER = "2026-12-31T10:05:00Z"


def review(
    verdict: str,
    sha: str = HEAD,
    signed: bool = True,
    association: str = "MEMBER",
    rules_impact: bool = True,
) -> dict[str, object]:
    rules = "Rules impact: sound\n" if rules_impact else ""
    body = (
        f"VERDICT: {verdict}\nCommit `{sha}`\n\nReviewed.\n"
        + rules
        + ("— Reviewer" if signed else "")
    )
    return {
        "body": body,
        "authorAssociation": association,
        "author": {"login": "reviewer-1"},
    }


def qa(
    verdict: str,
    sha: str = HEAD,
    signed: bool = True,
    association: str = "MEMBER",
) -> dict[str, object]:
    body = (
        f"TEST VERDICT: {verdict}\nCommit `{sha}`\n\nTested.\n"
        + ("— QA" if signed else "")
    )
    return {
        "body": body,
        "authorAssociation": association,
        "author": {"login": "qa-1"},
    }


def good_pr(**overrides: object) -> dict[str, object]:
    pr: dict[str, object] = {
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "labels": [{"name": "review-pass"}, {"name": "qa-pass"}],
        "changedFiles": 0,
        "author": {"login": "pr-author"},
    }
    pr.update(overrides)
    return pr


def good_checks() -> list[dict[str, str]]:
    return [
        {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
        {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
        {"name": "postgres", "state": "SUCCESS", "bucket": "pass"},
    ]


def good_comments() -> list[dict[str, object]]:
    return [review("PASS"), qa("PASS")]


def owner_approval(
    sha: str = HEAD,
    association: str = "MEMBER",
    login: str = "hkd987",
    suffix: str = "",
    created_at: str | None = CREATED,
    updated_at: str | None = CREATED,
    includes_created_edit: bool | None = None,
    line_override: str | None = None,
) -> dict[str, object]:
    line = (
        line_override
        if line_override is not None
        else f"Owner approval for the protected gate-file change on `{sha}`{suffix}"
    )
    comment: dict[str, object] = {
        "body": line + "\n\nApproved for the current head.\n",
        "authorAssociation": association,
        "author": {"login": login},
    }
    if created_at is not None:
        comment["createdAt"] = created_at
    if updated_at is not None:
        comment["updatedAt"] = updated_at
    if includes_created_edit is not None:
        comment["includesCreatedEdit"] = includes_created_edit
    return comment


def rest_comment(
    body: str,
    login: str = "hkd987",
    association: str = "OWNER",
    created_at: str = CREATED,
    updated_at: str = CREATED,
    user_type: str = "User",
) -> dict[str, object]:
    """Exact GitHub REST issue-comment shape (GET /issues/{n}/comments)."""
    return {
        "id": 123456789,
        "node_id": "IC_kwDOExample",
        "url": "https://api.github.com/repos/Weftsh/mill/issues/comments/123456789",
        "html_url": "https://github.com/Weftsh/mill/pull/38#issuecomment-123456789",
        "issue_url": "https://api.github.com/repos/Weftsh/mill/issues/38",
        "author_association": association,
        "body": body,
        "created_at": created_at,
        "updated_at": updated_at,
        "user": {
            "login": login,
            "id": 12345,
            "type": user_type,
            "site_admin": False,
            "html_url": f"https://github.com/{login}",
        },
        "reactions": {"total_count": 0, "url": "https://api.github.com/reactions"},
        "performed_via_github_app": None,
        "minimized": None,
    }


def real_gh_pr_view(
    *,
    author: str = "hkd987",
    head: str = HEAD,
    changed_files: int = 1,
    labels: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    """Exact `gh pr view --json ...` shape (no comments/updatedAt fields)."""
    return {
        "author": {
            "id": "MDQ6VXNlcjYyNTQ5NDk=",
            "is_bot": False,
            "login": author,
            "name": "Lundin Matthews",
        },
        "baseRefName": "main",
        "changedFiles": changed_files,
        "headRefOid": head,
        "isDraft": False,
        "labels": labels
        if labels is not None
        else [{"name": "review-pass"}, {"name": "qa-pass"}],
        "mergeable": "MERGEABLE",
        "number": 38,
        "state": "OPEN",
        "url": "https://github.com/Weftsh/mill/pull/38",
    }


def permissions(*logins: str, permission: str = "write") -> dict[str, dict[str, str]]:
    return {
        login.lower(): {"permission": permission, "role_name": permission}
        for login in logins
    }


def changed_pr(files: list[dict[str, object]], **overrides: object) -> dict[str, object]:
    return good_pr(changedFiles=len(files), **overrides)


def approved_review(
    login: str = "hkd987",
    state: str = "APPROVED",
    sha: str = HEAD,
    association: str = "OWNER",
) -> dict[str, object]:
    return {
        "state": state,
        "commit_id": sha,
        "user": {"login": login},
        "author_association": association,
    }


class MergeGuardTests(unittest.TestCase):
    def evaluate(
        self,
        pr: dict[str, object],
        checks: list[dict[str, object]],
        comments: list[object],
        files: object = _OMIT,
        reviews: object = None,
        *,
        permissions_map: object = None,
        **kwargs: object,
    ) -> list[str]:
        if files is _OMIT:
            if pr.get("changedFiles") != 0:
                raise AssertionError(
                    "test fixture is vacuous: pass files matching changedFiles"
                )
            files = []
        return merge_pr.evaluate(
            pr,
            checks,
            comments,
            files,
            reviews,
            permissions=permissions_map,
            **kwargs,
        )

    def assert_blocked_for(
        self,
        needle: str,
        pr: dict[str, object],
        checks: list[dict[str, object]],
        comments: list[object],
        files: object = _OMIT,
        reviews: object = None,
        *,
        permissions_map: object = None,
        **kwargs: object,
    ) -> list[str]:
        reasons = self.evaluate(
            pr,
            checks,
            comments,
            files,
            reviews,
            permissions_map=permissions_map,
            **kwargs,
        )
        self.assertTrue(reasons, f"expected blocked for {needle!r}")
        self.assertTrue(
            any(needle in reason for reason in reasons),
            f"expected reason containing {needle!r}, got {reasons!r}",
        )
        return reasons

    def assert_allowed(
        self,
        pr: dict[str, object],
        checks: list[dict[str, object]],
        comments: list[object],
        files: object = _OMIT,
        reviews: object = None,
        *,
        permissions_map: object = None,
        **kwargs: object,
    ) -> None:
        self.assertEqual(
            [],
            self.evaluate(
                pr,
                checks,
                comments,
                files,
                reviews,
                permissions_map=permissions_map,
                **kwargs,
            ),
        )

    # --- core guard rules -------------------------------------------------

    def test_happy_path_allows_merge(self) -> None:
        self.assert_allowed(good_pr(), good_checks(), good_comments())

    def test_draft_is_blocked(self) -> None:
        self.assert_blocked_for(
            "PR is a draft", good_pr(isDraft=True), good_checks(), good_comments()
        )

    def test_non_main_base_is_blocked(self) -> None:
        self.assert_blocked_for(
            "base branch is 'develop'",
            good_pr(baseRefName="develop"),
            good_checks(),
            good_comments(),
        )

    def test_conflict_is_blocked(self) -> None:
        self.assert_blocked_for(
            "mergeable is 'CONFLICTING'",
            good_pr(mergeable="CONFLICTING"),
            good_checks(),
            good_comments(),
        )

    def test_pending_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "PENDING", "bucket": "pending"},
            {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
            {"name": "postgres", "state": "SUCCESS", "bucket": "pass"},
        ]
        self.assert_blocked_for(
            "check `blood` is pending", good_pr(), checks, good_comments()
        )

    def test_failed_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
            {"name": "rules", "state": "FAILURE", "bucket": "fail"},
            {"name": "postgres", "state": "SUCCESS", "bucket": "pass"},
        ]
        self.assert_blocked_for(
            "check `rules` is fail", good_pr(), checks, good_comments()
        )

    def test_missing_required_check_is_blocked(self) -> None:
        self.assert_blocked_for(
            "missing required check `postgres`",
            good_pr(),
            [good_checks()[0]],
            good_comments(),
        )

    def test_missing_postgres_check_is_blocked(self) -> None:
        checks = [c for c in good_checks() if c["name"] != "postgres"]
        self.assert_blocked_for(
            "missing required check `postgres`", good_pr(), checks, good_comments()
        )

    def test_pending_postgres_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
            {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
            {"name": "postgres", "state": "PENDING", "bucket": "pending"},
        ]
        self.assert_blocked_for(
            "check `postgres` is pending", good_pr(), checks, good_comments()
        )

    def test_failed_postgres_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
            {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
            {"name": "postgres", "state": "FAILURE", "bucket": "fail"},
        ]
        self.assert_blocked_for(
            "check `postgres` is fail", good_pr(), checks, good_comments()
        )

    def test_no_checks_is_blocked(self) -> None:
        self.assert_blocked_for("no CI checks found", good_pr(), [], good_comments())

    def test_missing_label_is_blocked(self) -> None:
        self.assert_blocked_for(
            "missing required label `qa-pass`",
            good_pr(labels=[{"name": "review-pass"}]),
            good_checks(),
            good_comments(),
        )

    # --- verdict rules ----------------------------------------------------

    def test_stale_review_verdict_is_blocked(self) -> None:
        self.assert_blocked_for(
            f"newest reviewer verdict is for {OLD}",
            good_pr(),
            good_checks(),
            [review("PASS", OLD), qa("PASS")],
        )

    def test_stale_qa_verdict_is_blocked(self) -> None:
        self.assert_blocked_for(
            f"newest QA verdict is for {OLD}",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS", OLD)],
        )

    def test_block_verdict_is_blocked(self) -> None:
        self.assert_blocked_for(
            "newest reviewer verdict is BLOCK",
            good_pr(),
            good_checks(),
            [review("BLOCK"), qa("PASS")],
        )

    def test_block_after_pass_is_blocked(self) -> None:
        comments = [review("PASS"), qa("PASS"), review("BLOCK")]
        self.assert_blocked_for(
            "newest reviewer verdict is BLOCK", good_pr(), good_checks(), comments
        )

    def test_signed_verdict_is_required(self) -> None:
        self.assert_blocked_for(
            "newest reviewer verdict is not signed",
            good_pr(),
            good_checks(),
            [review("PASS", signed=False), qa("PASS")],
        )

    def test_missing_commit_line_is_blocked(self) -> None:
        bad = {
            "body": "VERDICT: PASS\n\nRules impact: sound\nNo sha.\n— Reviewer",
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict has no valid Commit line",
            good_pr(),
            good_checks(),
            [bad, qa("PASS")],
        )

    def test_untrusted_reviewer_verdict_is_ignored(self) -> None:
        self.assert_blocked_for(
            "newest reviewer verdict author is not OWNER/MEMBER/COLLABORATOR",
            good_pr(),
            good_checks(),
            [review("PASS", association="NONE"), qa("PASS")],
        )

    def test_contributor_reviewer_verdict_is_ignored(self) -> None:
        self.assert_blocked_for(
            "newest reviewer verdict author is not OWNER/MEMBER/COLLABORATOR",
            good_pr(),
            good_checks(),
            [review("PASS", association="CONTRIBUTOR"), qa("PASS")],
        )

    def test_untrusted_qa_verdict_is_ignored(self) -> None:
        self.assert_blocked_for(
            "newest QA verdict author is not OWNER/MEMBER/COLLABORATOR",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS", association="NONE")],
        )

    def test_block_quoting_pass_line_is_blocked(self) -> None:
        body = (
            "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\n"
            "A quoted line:\nVERDICT: PASS\nRules impact: sound\n— Reviewer"
        )
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict is BLOCK",
            good_pr(),
            good_checks(),
            [comment, qa("PASS")],
        )

    def test_qa_fail_quoting_pass_line_is_blocked(self) -> None:
        body = (
            "TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\n"
            "Quoted:\nTEST VERDICT: PASS\n— QA"
        )
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict is FAIL",
            good_pr(),
            good_checks(),
            [review("PASS"), comment],
        )

    def test_malformed_newer_review_verdict_is_blocked(self) -> None:
        malformed = {
            "body": "VERDICT mostly PASS\nCommit `" + HEAD + "`\nRules impact: sound\n— Reviewer",
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict is malformed",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), malformed],
        )

    def test_malformed_newer_qa_verdict_is_blocked(self) -> None:
        malformed = {
            "body": "TEST VERDICT PASS\nCommit `" + HEAD + "`\n— QA",
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict is malformed",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), malformed],
        )

    def test_needs_fix_label_blocks_merge(self) -> None:
        pr = good_pr(
            labels=[{"name": "review-pass"}, {"name": "qa-pass"}, {"name": "needs-fix"}]
        )
        self.assert_blocked_for(
            "blocking label `needs-fix` is set", pr, good_checks(), good_comments()
        )

    def test_missing_rules_impact_blocks_merge(self) -> None:
        self.assert_blocked_for(
            "no non-empty `Rules impact:` line",
            good_pr(),
            good_checks(),
            [review("PASS", rules_impact=False), qa("PASS")],
        )

    def test_empty_rules_impact_line_blocks_merge(self) -> None:
        body = "VERDICT: PASS\nCommit `" + HEAD + "`\n\nRules impact:\n\n— Reviewer"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "no non-empty `Rules impact:` line",
            good_pr(),
            good_checks(),
            [comment, qa("PASS")],
        )

    def test_rules_impact_blank_line_then_text_blocks_merge(self) -> None:
        body = (
            "VERDICT: PASS\nCommit `" + HEAD + "`\n\nRules impact:\n\nSound.\n— Reviewer"
        )
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "no non-empty `Rules impact:` line",
            good_pr(),
            good_checks(),
            [comment, qa("PASS")],
        )

    def test_unsigned_newer_block_blocks_merge(self) -> None:
        body = "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict is not signed",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_bolded_block_blocks_merge(self) -> None:
        body = "**VERDICT: BLOCK**\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_bolded_pass_verdict_is_malformed_and_blocks(self) -> None:
        body = (
            "**VERDICT: PASS**\nCommit `" + HEAD + "`\n\nRules impact: sound\n— Reviewer"
        )
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict is malformed",
            good_pr(),
            good_checks(),
            [comment, qa("PASS")],
        )

    def test_unsigned_dash_list_block_blocks_merge(self) -> None:
        body = "- VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_lowercase_block_blocks_merge(self) -> None:
        body = "verdict: block\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_emoji_prefixed_block_blocks_merge(self) -> None:
        body = "🚫 VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_dash_list_qa_fail_blocks_merge(self) -> None:
        body = "- TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_numbered_block_blocks_merge(self) -> None:
        body = "1. VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_word_prefixed_block_blocks_merge(self) -> None:
        for prefix in ("Final", "Reviewer", "Agent"):
            with self.subTest(prefix=prefix):
                body = (
                    prefix
                    + " VERDICT: BLOCK\nCommit `"
                    + HEAD
                    + "`\n\nRules impact: issue\n"
                )
                comment = {
                    "body": body,
                    "authorAssociation": "MEMBER",
                    "author": {"login": "reviewer-2"},
                }
                self.assert_blocked_for(
                    "newest reviewer verdict",
                    good_pr(),
                    good_checks(),
                    [review("PASS"), qa("PASS"), comment],
                )

    def test_unsigned_checkbox_block_blocks_merge(self) -> None:
        body = "- [x] VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_html_bold_block_blocks_merge(self) -> None:
        body = "<b>VERDICT: BLOCK</b>\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_numbered_qa_fail_blocks_merge(self) -> None:
        body = "1. TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_underscore_wrapped_block_blocks_merge(self) -> None:
        for wrapped in ("__VERDICT: BLOCK__", "_VERDICT: BLOCK_"):
            with self.subTest(wrapped=wrapped):
                body = wrapped + "\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
                comment = {
                    "body": body,
                    "authorAssociation": "MEMBER",
                    "author": {"login": "reviewer-2"},
                }
                self.assert_blocked_for(
                    "newest reviewer verdict",
                    good_pr(),
                    good_checks(),
                    [review("PASS"), qa("PASS"), comment],
                )

    def test_unsigned_underscore_wrapped_qa_fail_is_qa_verdict(self) -> None:
        for wrapped in ("__TEST VERDICT: FAIL__", "_TEST VERDICT: FAIL_"):
            with self.subTest(wrapped=wrapped):
                body = wrapped + "\nCommit `" + HEAD + "`\n\nBroken.\n"
                comment = {
                    "body": body,
                    "authorAssociation": "MEMBER",
                    "author": {"login": "qa-2"},
                }
                self.assert_blocked_for(
                    "newest QA verdict",
                    good_pr(),
                    good_checks(),
                    [review("PASS"), qa("PASS"), comment],
                )

    def test_underscore_wrapped_qa_fail_not_cleared_by_later_review_pass(self) -> None:
        body = "__TEST VERDICT: FAIL__\nCommit `" + HEAD + "`\n\nBroken.\n"
        fail = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict",
            good_pr(),
            good_checks(),
            [qa("PASS"), fail, review("PASS")],
        )

    def test_unsigned_test_underscore_verdict_is_qa_not_reviewer(self) -> None:
        body = "TEST_VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict",
            good_pr(),
            good_checks(),
            [qa("PASS"), comment, review("PASS")],
        )

    def test_unsigned_markup_test_verdict_is_qa_not_reviewer(self) -> None:
        body = "**TEST** VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict",
            good_pr(),
            good_checks(),
            [qa("PASS"), comment, review("PASS")],
        )

    def test_unsigned_verdict_after_html_comment_blocks_merge(self) -> None:
        body = "<!-- hidden -->\nVERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_unsigned_word_before_verdict_is_reviewer_not_qa(self) -> None:
        for body_start in ("Unit test - VERDICT: BLOCK", "After re-test, VERDICT: BLOCK"):
            with self.subTest(body_start=body_start):
                body = body_start + "\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
                comment = {
                    "body": body,
                    "authorAssociation": "MEMBER",
                    "author": {"login": "reviewer-2"},
                }
                self.assert_blocked_for(
                    "newest reviewer verdict",
                    good_pr(),
                    good_checks(),
                    [review("PASS"), qa("PASS"), comment, qa("PASS")],
                )

    def test_unsigned_prefixed_qa_fail_blocks_both_roles(self) -> None:
        for first in (
            "Final TEST VERDICT: FAIL",
            "<b>TEST VERDICT: FAIL</b>",
            "- [x] TEST VERDICT: FAIL",
            "TEST_VERDICT: FAIL",
            "**TEST** VERDICT: FAIL",
        ):
            with self.subTest(first=first):
                body = first + "\nCommit `" + HEAD + "`\n\nBroken.\n"
                comment = {
                    "body": body,
                    "authorAssociation": "MEMBER",
                    "author": {"login": "qa-2"},
                }
                self.assert_blocked_for(
                    "newest QA verdict",
                    good_pr(),
                    good_checks(),
                    [qa("PASS"), comment, review("PASS")],
                )

    def test_test_prefixed_reviewer_block_blocks_both_roles(self) -> None:
        for first in ("Test - VERDICT: BLOCK", "Test: VERDICT: BLOCK", "test_VERDICT: BLOCK"):
            with self.subTest(first=first):
                body = first + "\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
                comment = {
                    "body": body,
                    "authorAssociation": "MEMBER",
                    "author": {"login": "reviewer-2"},
                }
                self.assert_blocked_for(
                    "newest reviewer verdict",
                    good_pr(),
                    good_checks(),
                    [review("PASS"), qa("PASS"), comment, qa("PASS")],
                )

    def test_reviewer_block_quoting_qa_signature_blocks(self) -> None:
        body = (
            "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
            "Quoted footer: `— QA`"
        )
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict is BLOCK",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment, qa("PASS")],
        )

    def test_qa_fail_quoting_reviewer_signature_blocks(self) -> None:
        body = (
            "TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
            "Quoted footer: `— Reviewer`"
        )
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict is FAIL",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment, review("PASS")],
        )

    def test_changed_signature_newer_block_blocks_merge(self) -> None:
        body = (
            "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n— Reviewer (rerun)"
        )
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "reviewer-2"},
        }
        self.assert_blocked_for(
            "newest reviewer verdict",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_untrusted_newer_pass_blocks_merge(self) -> None:
        self.assert_blocked_for(
            "newest reviewer verdict author is not OWNER/MEMBER/COLLABORATOR",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), review("PASS", association="NONE")],
        )

    def test_unsigned_newer_qa_fail_blocks_merge(self) -> None:
        body = "TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {
            "body": body,
            "authorAssociation": "MEMBER",
            "author": {"login": "qa-2"},
        }
        self.assert_blocked_for(
            "newest QA verdict is not signed",
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS"), comment],
        )

    def test_new_pass_after_block_on_new_head_is_allowed(self) -> None:
        comments = [review("BLOCK", OLD), qa("FAIL", OLD), review("PASS"), qa("PASS")]
        self.assert_allowed(good_pr(), good_checks(), comments)

    # --- protected paths --------------------------------------------------

    def test_no_protected_files_allows_merge(self) -> None:
        files = [{"filename": "src/slots.blood"}, {"filename": "docs/STATUS.md"}]
        self.assert_allowed(
            changed_pr(files), good_checks(), good_comments(), files
        )

    def test_docs_status_is_not_protected(self) -> None:
        self.assertFalse(merge_pr.is_protected_path("docs/STATUS.md"))
        self.assertFalse(merge_pr.is_protected_path("docs/RULES.md"))
        self.assertFalse(merge_pr.is_protected_path("README.md"))
        self.assertFalse(merge_pr.is_protected_path(".github/workflows.md"))
        self.assertFalse(merge_pr.is_protected_path("scripts/cid/x"))
        self.assertFalse(merge_pr.is_protected_path("xfactory.json"))
        self.assertFalse(merge_pr.is_protected_path("releases/x"))

    def test_protected_path_list(self) -> None:
        protected = (
            ".github/workflows/ci.yml",
            ".github/actions/checkout/action.yml",
            ".github/CODEOWNERS",
            "tools/factory/merge.py",
            "tools/factory/factory-check.sh",
            "factory.json",
            "RULES.md",
            ".opencode/agents/merger.md",
            "scripts/ci/check_rules.py",
            "scripts/agents/merge_pr.py",
            "scripts/testing/postgres_schema.py",
            "scripts/testing/postgres_store.py",
            "scripts/gates.sh",
            "scripts/gates-blood.sh",
            "scripts/gates-rules.sh",
            "scripts/gates-extra.sh",
            "src/gate.blood",
            "src/gate_verify.blood",
            "labels.yml",
            "release/manifest.json",
        )
        for path in protected:
            with self.subTest(path=path):
                self.assertTrue(merge_pr.is_protected_path(path))

    def test_merge_guard_itself_is_protected(self) -> None:
        files = [{"filename": "scripts/agents/merge_pr.py"}]
        self.assertTrue(merge_pr.is_protected_path(files[0]["filename"]))
        pr = changed_pr(files)
        self.assert_blocked_for(
            "missing owner-approval",
            pr,
            good_checks(),
            good_comments(),
            files,
        )
        self.assert_allowed(
            pr,
            good_checks(),
            good_comments() + [owner_approval()],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_testing_scripts_are_protected(self) -> None:
        files = [{"filename": "scripts/testing/postgres_schema.py"}]
        pr = changed_pr(files)
        self.assertTrue(merge_pr.is_protected_path(files[0]["filename"]))
        self.assert_blocked_for(
            "missing owner-approval",
            pr,
            good_checks(),
            good_comments(),
            files,
        )
        self.assert_allowed(
            pr,
            good_checks(),
            good_comments() + [owner_approval()],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_protected_file_without_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        reasons = self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
        )
        self.assertTrue(any("owner approval" in reason for reason in reasons))

    def test_owner_approval_on_current_head_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        for association in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(association=association):
                self.assert_allowed(
                    changed_pr(files),
                    good_checks(),
                    good_comments()
                    + [
                        owner_approval(
                            association=association, login="human-collab"
                        )
                    ],
                    files,
                    permissions_map=permissions("human-collab"),
                )

    def test_pr_author_owner_comment_approval_passes(self) -> None:
        files = [{"filename": "scripts/agents/merge_pr.py"}]
        pr = changed_pr(files, author={"login": "hkd987"})
        self.assert_allowed(
            pr,
            good_checks(),
            good_comments()
            + [owner_approval(association="OWNER", login="hkd987")],
            files,
            permissions_map=permissions("hkd987", permission="admin"),
        )

    def test_non_admin_owner_login_self_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        pr = changed_pr(files, author={"login": "hkd987"})
        for permission in ("write", "maintain"):
            with self.subTest(permission=permission):
                self.assert_blocked_for(
                    "cannot self-approve",
                    pr,
                    good_checks(),
                    good_comments()
                    + [owner_approval(association="MEMBER", login="hkd987")],
                    files,
                    permissions_map=permissions("hkd987", permission=permission),
                )
        self.assert_blocked_for(
            "cannot self-approve",
            pr,
            good_checks(),
            good_comments(),
            files,
            [approved_review(login="hkd987", association="MEMBER")],
            permissions_map=permissions("hkd987", permission="write"),
        )

    def test_non_owner_member_self_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        pr = changed_pr(files, author={"login": "member-human"})
        self.assert_blocked_for(
            "cannot self-approve",
            pr,
            good_checks(),
            good_comments()
            + [
                owner_approval(
                    association="MEMBER", login="member-human", created_at=CREATED
                )
            ],
            files,
            permissions_map=permissions("member-human", permission="write"),
        )
        self.assert_blocked_for(
            "cannot self-approve",
            pr,
            good_checks(),
            good_comments(),
            files,
            [approved_review(login="member-human", association="MEMBER")],
            permissions_map=permissions("member-human", permission="write"),
        )

    def test_owner_admin_self_approval_with_member_association_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        pr = changed_pr(files, author={"login": "hkd987"})
        self.assert_allowed(
            pr,
            good_checks(),
            good_comments()
            + [owner_approval(association="MEMBER", login="hkd987")],
            files,
            permissions_map=permissions("hkd987", permission="admin"),
        )
        self.assert_allowed(
            pr,
            good_checks(),
            good_comments(),
            files,
            [approved_review(login="hkd987", association="MEMBER")],
            permissions_map=permissions("hkd987", permission="admin"),
        )

    def test_owner_approval_trailing_period_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_allowed(
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(suffix=".")],
            files,
            permissions_map=permissions("hkd987"),
        )
        self.assert_allowed(
            changed_pr(files),
            good_checks(),
            good_comments()
            + [owner_approval(suffix=".\n\nExplanation on a later line.")],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_owner_approval_refusal_suffixes_block(self) -> None:
        files = [{"filename": "RULES.md"}]
        suffixes = (
            " is NOT granted",
            " WITHHELD - do not merge",
            ". Do not merge.",
            " is still required before merge",
            " has been revoked",
            " - withheld pending changes",
            " quoted below",
            " explanation",
            "!",
            "x",
            "; ok",
            ".",
            "..",
        )
        for suffix in suffixes:
            with self.subTest(suffix=suffix):
                if suffix == ".":
                    self.assert_allowed(
                        changed_pr(files),
                        good_checks(),
                        good_comments() + [owner_approval(suffix=suffix)],
                        files,
                        permissions_map=permissions("hkd987"),
                    )
                    continue
                self.assert_blocked_for(
                    "malformed owner-approval",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [owner_approval(suffix=suffix)],
                    files,
                    permissions_map=permissions("hkd987"),
                )

    def test_owner_approval_indented_or_quoted_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        bodies = (
            f"    Owner approval for the protected gate-file change on `{HEAD}`",
            f"\tOwner approval for the protected gate-file change on `{HEAD}`",
            f"> Owner approval for the protected gate-file change on `{HEAD}`",
            f"Note: Owner approval for the protected gate-file change on `{HEAD}`",
            f"```\nOwner approval for the protected gate-file change on `{HEAD}`\n```",
        )
        for body in bodies:
            with self.subTest(first=body.splitlines()[0]):
                comment = owner_approval(line_override=body)
                self.assert_blocked_for(
                    "owner-approval",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [comment],
                    files,
                    permissions_map=permissions("hkd987"),
                )

    def test_stale_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        reasons = self.assert_blocked_for(
            "stale/conflicting owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(sha=OLD)],
            files,
            permissions_map=permissions("hkd987"),
        )
        self.assertTrue(any("stale head" in reason or OLD in reason for reason in reasons))

    def test_stale_approval_with_current_review_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "stale/conflicting owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(sha=OLD)],
            files,
            [approved_review()],
            permissions_map=permissions("hkd987", permission="admin"),
        )

    def test_stale_approval_comment_blocks_later_head_until_deleted(self) -> None:
        files = [{"filename": "RULES.md"}]
        stale = rest_comment(
            f"Owner approval for the protected gate-file change on `{OLD}`\n"
        )
        current = rest_comment(
            f"Owner approval for the protected gate-file change on `{HEAD}`\n"
        )
        # The stale comment blocks even with a current-head approval and review.
        self.assert_blocked_for(
            "stale/conflicting owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [stale, current],
            files,
            [approved_review()],
            permissions_map=permissions("hkd987", permission="admin"),
        )
        # Deleting the stale approval comment unblocks the same later head.
        self.assert_allowed(
            changed_pr(files),
            good_checks(),
            good_comments() + [current],
            files,
            [approved_review()],
            permissions_map=permissions("hkd987", permission="admin"),
        )

    def test_short_sha_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "malformed owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(sha="a" * 12)],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_malformed_owner_approval_missing_backtick_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        bodies = (
            f"Owner approval for the protected gate-file change on {HEAD}",
            f"Owner approval for the protected gate-file change on `{HEAD}`!",
            f"Owner approval for the protected gate-file change on `{HEAD.upper()}`",
        )
        for body in bodies:
            with self.subTest(body=body):
                comment = owner_approval(line_override=body)
                self.assert_blocked_for(
                    "malformed owner-approval",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [owner_approval(), comment],
                    files,
                    permissions_map=permissions("hkd987"),
                )

    def test_owner_approval_quoted_or_mid_text_is_not_accepted(self) -> None:
        files = [{"filename": "RULES.md"}]
        bodies = (
            f"> Owner approval for the protected gate-file change on `{HEAD}`",
            f"Note: Owner approval for the protected gate-file change on `{HEAD}`",
            f"VERDICT: PASS\nCommit `{HEAD}`\nRules impact: ok\n"
            f"Owner approval for the protected gate-file change on `{HEAD}`\n— Reviewer",
            f"Owner approval for the protected gate-file change on `{HEAD}` quoted below",
        )
        for body in bodies:
            with self.subTest(first=body.splitlines()[0]):
                forged = owner_approval(line_override=body)
                self.assert_blocked_for(
                    "owner-approval",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [forged],
                    files,
                    permissions_map=permissions("hkd987"),
                )

    def test_owner_approval_from_bot_login_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for login in ("weftybot[bot]", "dependabot[bot]", "github-actions[bot]"):
            with self.subTest(login=login):
                self.assert_blocked_for(
                    "untrusted or bot author",
                    changed_pr(files),
                    good_checks(),
                    good_comments()
                    + [
                        owner_approval(association="MEMBER", login=login),
                        owner_approval(),
                    ],
                    files,
                    permissions_map=permissions(login, "hkd987"),
                )

    def test_owner_approval_from_weftybot_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for login in ("weftybot", "WeftyBot"):
            with self.subTest(login=login):
                self.assert_blocked_for(
                    "untrusted or bot author",
                    changed_pr(files),
                    good_checks(),
                    good_comments()
                    + [
                        owner_approval(association="OWNER", login=login),
                        owner_approval(),
                    ],
                    files,
                    permissions_map=permissions(login, "hkd987"),
                )

    def test_owner_approval_from_bot_metadata_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for metadata in (
            {"is_bot": True, "type": "User"},
            {"isBot": True},
            {"type": "Bot"},
        ):
            with self.subTest(metadata=metadata):
                comment = owner_approval(
                    association="OWNER", login="human-owner"
                )
                comment["author"] = {"login": "human-owner", **metadata}
                self.assert_blocked_for(
                    "untrusted or bot author",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [owner_approval(), comment],
                    files,
                    permissions_map=permissions("human-owner", "hkd987"),
                )

    def test_owner_approval_from_untrusted_author_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for association in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"):
            with self.subTest(association=association):
                self.assert_blocked_for(
                    "untrusted or bot author",
                    changed_pr(files),
                    good_checks(),
                    good_comments()
                    + [
                        owner_approval(association=association),
                        owner_approval(association="MEMBER", login="human-collab"),
                    ],
                    files,
                    permissions_map=permissions("hkd987", "human-collab"),
                )

    def test_rest_untrusted_author_with_rest_shape_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        comment = rest_comment(
            f"Owner approval for the protected gate-file change on `{HEAD}`\n",
            login="outsider",
            association="NONE",
        )
        self.assert_blocked_for(
            "untrusted or bot author",
            changed_pr(files),
            good_checks(),
            good_comments() + [comment],
            files,
            permissions_map=permissions("outsider", permission="admin"),
        )

    def test_owner_approval_missing_author_login_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        comment = owner_approval()
        comment.pop("author")
        self.assert_blocked_for(
            "untrusted or bot author",
            changed_pr(files),
            good_checks(),
            good_comments() + [comment],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_untrusted_owner_approval_blocks_even_with_valid_approval(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "untrusted or bot author",
            changed_pr(files),
            good_checks(),
            good_comments()
            + [owner_approval(), owner_approval(association="NONE", login="outsider")],
            files,
            permissions_map=permissions("hkd987", "outsider"),
        )

    def test_edited_owner_approval_comment_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "edited owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(updated_at=UPDATED_LATER)],
            files,
            permissions_map=permissions("hkd987"),
        )
        self.assert_blocked_for(
            "edited owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments()
            + [owner_approval() , owner_approval(includes_created_edit=True)],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_owner_approval_missing_timestamps_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for kwargs in (
            {"created_at": None},
            {"updated_at": None},
            {"created_at": "not-a-date"},
        ):
            with self.subTest(kwargs=kwargs):
                self.assert_blocked_for(
                    "lacks valid created/updated timestamps",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [owner_approval(**kwargs)],
                    files,
                    permissions_map=permissions("hkd987"),
                )
        # Exact gh pr view --json comments shape has createdAt/includesCreatedEdit
        # but no updatedAt; direct evaluation must fail closed rather than accept.
        gh_view_comment = {
            "author": {"login": "hkd987"},
            "authorAssociation": "OWNER",
            "body": f"Owner approval for the protected gate-file change on `{HEAD}`\n",
            "createdAt": CREATED,
            "includesCreatedEdit": False,
        }
        self.assert_blocked_for(
            "lacks valid created/updated timestamps",
            changed_pr(files),
            good_checks(),
            good_comments() + [gh_view_comment],
            files,
            permissions_map=permissions("hkd987"),
        )
        # REST shape with updated_at == created_at is accepted.
        self.assert_allowed(
            changed_pr(files),
            good_checks(),
            good_comments()
            + [
                rest_comment(
                    f"Owner approval for the protected gate-file change on `{HEAD}`\n"
                )
            ],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_owner_approval_requires_write_permission(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "cannot verify write permission",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval()],
            files,
            permissions_map={"other-user": {"permission": "admin"}},
        )
        for denied in ("read", "triage", "none"):
            with self.subTest(permission=denied):
                self.assert_blocked_for(
                    "lacks collaborator write access",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [owner_approval()],
                    files,
                    permissions_map=permissions("hkd987", permission=denied),
                )
        self.assert_allowed(
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval()],
            files,
            permissions_map={"hkd987": {"permission": "read", "role_name": "maintain"}},
        )

    def test_permission_mapping_string_and_role_forms(self) -> None:
        files = [{"filename": "RULES.md"}]
        for entry in ("write", "maintain", {"permission": "admin"}, {"role_name": "maintain"}):
            with self.subTest(entry=entry):
                self.assert_allowed(
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [owner_approval()],
                    files,
                    permissions_map={"hkd987": entry},
                )

    def test_conflicting_later_stale_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "stale/conflicting owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(), owner_approval(sha=OLD)],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_stale_approval_then_current_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "stale/conflicting owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(sha=OLD), owner_approval()],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_duplicate_current_head_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "duplicate owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments() + [owner_approval(), owner_approval()],
            files,
            permissions_map=permissions("hkd987"),
        )

    def test_multiple_protected_files_and_rename_delete(self) -> None:
        multi = [
            {"filename": "RULES.md"},
            {"filename": "scripts/ci/check_rules.py"},
        ]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(multi),
            good_checks(),
            good_comments(),
            multi,
        )
        renamed_from = [{"filename": "docs/gate.md", "previous_filename": "RULES.md"}]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(renamed_from),
            good_checks(),
            good_comments(),
            renamed_from,
        )
        self.assert_allowed(
            changed_pr(renamed_from),
            good_checks(),
            good_comments() + [owner_approval()],
            renamed_from,
            permissions_map=permissions("hkd987"),
        )
        renamed_to = [
            {
                "filename": ".github/actions/check/action.yml",
                "previous_filename": "docs/action.md",
            }
        ]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(renamed_to),
            good_checks(),
            good_comments(),
            renamed_to,
        )
        deleted = [{"filename": "scripts/agents/merge_pr.py", "status": "removed"}]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(deleted),
            good_checks(),
            good_comments(),
            deleted,
        )
        deleted_testing = [
            {"filename": "scripts/testing/postgres_schema.py", "status": "removed"}
        ]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(deleted_testing),
            good_checks(),
            good_comments(),
            deleted_testing,
        )

    def test_truncated_file_list_fails_closed(self) -> None:
        files = [{"filename": "src/slots.blood"}]
        pr = good_pr(changedFiles=2)
        self.assert_blocked_for(
            "truncated or inconsistent", pr, good_checks(), good_comments(), files
        )
        too_many = [{"filename": "src/a"}, {"filename": "src/b"}]
        self.assert_blocked_for(
            "truncated or inconsistent",
            good_pr(changedFiles=1),
            good_checks(),
            good_comments(),
            too_many,
        )
        duplicate = [{"filename": "RULES.md"}, {"filename": "RULES.md"}]
        self.assert_blocked_for(
            "duplicate entry",
            good_pr(changedFiles=2),
            good_checks(),
            good_comments(),
            duplicate,
        )

    def test_unavailable_file_list_fails_closed(self) -> None:
        self.assert_blocked_for(
            "unavailable",
            good_pr(changedFiles=1),
            good_checks(),
            good_comments(),
            None,
        )
        self.assert_blocked_for(
            "unavailable",
            good_pr(changedFiles=0),
            good_checks(),
            good_comments(),
            None,
        )
        self.assert_blocked_for(
            "incomplete/truncated",
            good_pr(changedFiles=1),
            good_checks(),
            good_comments(),
            [{"filename": "src/x"}],
            files_complete=False,
        )

    def test_missing_changed_files_count_fails_closed(self) -> None:
        files = [{"filename": "RULES.md"}]
        pr = good_pr()
        pr.pop("changedFiles")
        self.assert_blocked_for(
            "changedFiles count", pr, good_checks(), good_comments(), files
        )
        for bad in (None, -1, "1", True, 1.0):
            with self.subTest(changedFiles=bad):
                self.assert_blocked_for(
                    "changedFiles count",
                    good_pr(changedFiles=bad),
                    good_checks(),
                    good_comments(),
                    files,
                )

    def test_malformed_file_entry_fails_closed(self) -> None:
        cases = [
            ([{}], "invalid filename"),
            ([{"filename": "../RULES.md"}], "invalid filename"),
            ([{"filename": "/RULES.md"}], "invalid filename"),
            ([{"filename": "scripts\\agents\\merge_pr.py"}], "invalid filename"),
            ([{"filename": 7}], "invalid filename"),
            ([{"filename": "RULES.md", "previous_filename": "/x"}], "invalid previous filename"),
            ("RULES.md", "malformed"),
        ]
        for files, needle in cases:
            with self.subTest(files=files):
                pr = good_pr(
                    changedFiles=len(files) if isinstance(files, list) else 1
                )
                self.assert_blocked_for(
                    needle, pr, good_checks(), good_comments(), files
                )

    # --- APPROVED reviews -------------------------------------------------

    def test_review_approval_on_current_head_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_allowed(
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            [approved_review()],
            permissions_map=permissions("hkd987", permission="admin"),
        )

    def test_review_approval_stale_or_superseded_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        stale = [approved_review(sha=OLD)]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            stale,
            permissions_map=permissions("hkd987", permission="admin"),
        )
        superseded = [
            approved_review(),
            approved_review(state="CHANGES_REQUESTED"),
        ]
        self.assert_blocked_for(
            "CHANGES_REQUESTED",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            superseded,
            permissions_map=permissions("hkd987", permission="admin"),
        )

    def test_conflicting_changes_requested_review_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        reviews = [
            approved_review(),
            approved_review(
                login="other-human", state="CHANGES_REQUESTED", association="MEMBER"
            ),
        ]
        self.assert_blocked_for(
            "CHANGES_REQUESTED",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            reviews,
            permissions_map=permissions("hkd987", "other-human", permission="admin"),
        )
        stale_conflict = [
            approved_review(),
            approved_review(
                login="other-human",
                state="CHANGES_REQUESTED",
                sha=OLD,
                association="MEMBER",
            ),
        ]
        self.assert_allowed(
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            stale_conflict,
            permissions_map=permissions("hkd987", "other-human", permission="admin"),
        )

    def test_review_approval_from_bot_or_untrusted_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        bot = [approved_review(login="weftybot[bot]", association="MEMBER")]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            bot,
            permissions_map={"weftybot[bot]": {"permission": "admin"}},
        )
        untrusted = [approved_review(login="outsider", association="NONE")]
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            untrusted,
            permissions_map=permissions("outsider", permission="admin"),
        )

    def test_review_approval_requires_write_permission(self) -> None:
        files = [{"filename": "RULES.md"}]
        self.assert_blocked_for(
            "cannot verify write permission",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            [approved_review()],
            permissions_map={"other": {"permission": "admin"}},
        )
        self.assert_blocked_for(
            "missing owner-approval",
            changed_pr(files),
            good_checks(),
            good_comments(),
            files,
            [approved_review()],
            permissions_map=permissions("hkd987", permission="read"),
        )

    def test_dismissed_or_commented_review_does_not_approve(self) -> None:
        files = [{"filename": "RULES.md"}]
        for state in ("DISMISSED", "COMMENTED", "PENDING"):
            with self.subTest(state=state):
                self.assert_blocked_for(
                    "missing owner-approval",
                    changed_pr(files),
                    good_checks(),
                    good_comments(),
                    files,
                    [approved_review(state=state)],
                    permissions_map=permissions("hkd987", permission="admin"),
                )

    def test_malformed_reviews_shape_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for bad_reviews in ("not-a-list", {"state": "APPROVED"}, 7):
            with self.subTest(bad_reviews=bad_reviews):
                self.assert_blocked_for(
                    "reviews are malformed",
                    changed_pr(files),
                    good_checks(),
                    good_comments() + [owner_approval()],
                    files,
                    bad_reviews,
                    permissions_map=permissions("hkd987"),
                )

    def test_review_self_approval_non_owner_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        pr = changed_pr(files, author={"login": "member-human"})
        self.assert_blocked_for(
            "cannot self-approve",
            pr,
            good_checks(),
            good_comments(),
            files,
            [approved_review(login="member-human", association="MEMBER")],
            permissions_map=permissions("member-human", permission="admin"),
        )

    def test_owner_approval_does_not_bypass_other_guard_rules(self) -> None:
        files = [{"filename": "RULES.md"}]
        pr = changed_pr(files, labels=[{"name": "review-pass"}])
        self.assert_blocked_for(
            "missing required label `qa-pass`",
            pr,
            good_checks(),
            good_comments() + [owner_approval()],
            files,
            permissions_map=permissions("hkd987"),
        )

    # --- fetch_state / CLI ------------------------------------------------

    def _fetch_responses(
        self,
        *,
        view: dict[str, object],
        checks: object,
        files_pages: object,
        reviews_pages: object,
        comments_pages: object,
        permission: object,
    ) -> list[mock.Mock]:
        return [
            mock.Mock(returncode=0, stdout=json.dumps(view), stderr=""),
            mock.Mock(returncode=0, stdout=json.dumps(checks), stderr=""),
            mock.Mock(returncode=0, stdout=json.dumps(files_pages), stderr=""),
            mock.Mock(returncode=0, stdout=json.dumps(reviews_pages), stderr=""),
            mock.Mock(returncode=0, stdout=json.dumps(comments_pages), stderr=""),
            mock.Mock(returncode=0, stdout=json.dumps(permission), stderr=""),
        ]

    def test_fetch_state_reads_all_file_pages_and_reviews(self) -> None:
        view = real_gh_pr_view(author="pr-author", changed_files=2)
        files_page1 = [
            {"filename": "docs/RULES.md", "previous_filename": "RULES.md"}
        ]
        files_page2 = [{"filename": "src/slots.blood"}]
        reviews_page = [approved_review(association="OWNER")]
        comments_pages = [
            [rest_comment(f"Owner approval for the protected gate-file change on `{HEAD}`\n")]
        ]
        permission = {
            "permission": "admin",
            "role_name": "admin",
            "user": {"login": "hkd987"},
        }
        responses = self._fetch_responses(
            view=view,
            checks=[],
            files_pages=[files_page1, files_page2],
            reviews_pages=[reviews_page],
            comments_pages=comments_pages,
            permission=permission,
        )
        with mock.patch.object(merge_pr, "_run", side_effect=responses) as run:
            pr, checks, files, reviews, permissions_map = merge_pr.fetch_state(42)
        self.assertEqual(2, len(files))
        self.assertEqual("RULES.md", files[0]["previous_filename"])
        self.assertEqual(reviews_page, reviews)
        self.assertEqual(comments_pages[0], pr["comments"])
        self.assertEqual(
            {"hkd987": {"permission": "admin", "role_name": "admin"}},
            permissions_map,
        )
        self.assertEqual(6, run.call_count)
        self.assertIn("--paginate", run.call_args_list[2].args[0])
        self.assertIn("--slurp", run.call_args_list[2].args[0])
        self.assertIn("--paginate", run.call_args_list[4].args[0])
        self.assertIn("--slurp", run.call_args_list[4].args[0])
        self.assertIn(
            "repos/Weftsh/mill/issues/42/comments?per_page=100",
            run.call_args_list[4].args[0],
        )
        self.assertIn("collaborators/hkd987/permission", run.call_args_list[5].args[0][2])

    def test_real_github_rest_comment_shape_end_to_end_allows_owner_authored_pr(
        self,
    ) -> None:
        files = [{"filename": "RULES.md", "status": "modified"}]
        view = real_gh_pr_view(author="hkd987", head=HEAD, changed_files=1)
        review_comment = rest_comment(
            f"VERDICT: PASS\nCommit `{HEAD}`\n\nReviewed.\nRules impact: sound\n"
            "— Reviewer",
            login="reviewer-1",
            association="MEMBER",
        )
        qa_comment = rest_comment(
            f"TEST VERDICT: PASS\nCommit `{HEAD}`\n\nTested.\n— QA",
            login="qa-1",
            association="MEMBER",
        )
        approval_comment = rest_comment(
            f"Owner approval for the protected gate-file change on `{HEAD}`\n\n"
            "Owner-authored PR exception.",
            login="hkd987",
            association="OWNER",
            created_at=CREATED,
            updated_at=CREATED,
        )
        self.assertNotIn("updatedAt", approval_comment)
        self.assertNotIn("comments", view)
        responses = self._fetch_responses(
            view=view,
            checks=good_checks(),
            files_pages=[files],
            reviews_pages=[[]],
            comments_pages=[[review_comment, qa_comment, approval_comment]],
            permission={"permission": "admin", "role_name": "admin"},
        )
        with mock.patch.object(merge_pr, "_run", side_effect=responses) as run:
            pr, checks, fetched_files, reviews, permissions_map = merge_pr.fetch_state(
                38
            )
            reasons = merge_pr.evaluate(
                pr,
                checks,
                pr["comments"],
                fetched_files,
                reviews,
                permissions=permissions_map,
            )
        self.assertEqual([], reasons)
        self.assertIsNone(merge_pr._comment_edit_reason(approval_comment))
        view_args = run.call_args_list[0].args[0]
        self.assertNotIn("comments", view_args[view_args.index("--json") + 1].split(","))
        self.assertEqual(
            "repos/Weftsh/mill/issues/38/comments?per_page=100",
            run.call_args_list[4].args[0][4],
        )

    def test_owner_admin_self_approval_with_member_association_end_to_end(
        self,
    ) -> None:
        files = [{"filename": "RULES.md", "status": "modified"}]
        view = real_gh_pr_view(author="hkd987", head=HEAD, changed_files=1)
        review_comment = rest_comment(
            f"VERDICT: PASS\nCommit `{HEAD}`\n\nReviewed.\nRules impact: sound\n"
            "— Reviewer",
            login="reviewer-1",
            association="MEMBER",
        )
        qa_comment = rest_comment(
            f"TEST VERDICT: PASS\nCommit `{HEAD}`\n\nTested.\n— QA",
            login="qa-1",
            association="MEMBER",
        )
        approval_comment = rest_comment(
            f"Owner approval for the protected gate-file change on `{HEAD}`\n",
            login="hkd987",
            association="MEMBER",
            created_at=CREATED,
            updated_at=CREATED,
        )
        responses = self._fetch_responses(
            view=view,
            checks=good_checks(),
            files_pages=[files],
            reviews_pages=[[]],
            comments_pages=[[review_comment, qa_comment, approval_comment]],
            permission={"permission": "admin", "role_name": "admin"},
        )
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            pr, checks, fetched_files, reviews, permissions_map = merge_pr.fetch_state(
                38
            )
            reasons = merge_pr.evaluate(
                pr,
                checks,
                pr["comments"],
                fetched_files,
                reviews,
                permissions=permissions_map,
            )
        self.assertEqual([], reasons)

    def test_real_rest_comment_edit_updated_at_later_blocks_end_to_end(self) -> None:
        files = [{"filename": "RULES.md", "status": "modified"}]
        view = real_gh_pr_view(author="hkd987", head=HEAD, changed_files=1)
        edited = rest_comment(
            f"Owner approval for the protected gate-file change on `{HEAD}`\n",
            login="hkd987",
            association="OWNER",
            created_at=CREATED,
            updated_at=UPDATED_LATER,
        )
        responses = self._fetch_responses(
            view=view,
            checks=good_checks(),
            files_pages=[files],
            reviews_pages=[[]],
            comments_pages=[
                [
                    rest_comment(
                        f"VERDICT: PASS\nCommit `{HEAD}`\n\nRules impact: sound\n— Reviewer",
                        login="reviewer-1",
                        association="MEMBER",
                    ),
                    rest_comment(
                        f"TEST VERDICT: PASS\nCommit `{HEAD}`\n— QA",
                        login="qa-1",
                        association="MEMBER",
                    ),
                    edited,
                ]
            ],
            permission={"permission": "admin", "role_name": "admin"},
        )
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            pr, checks, fetched_files, reviews, permissions_map = merge_pr.fetch_state(
                38
            )
            reasons = merge_pr.evaluate(
                pr,
                checks,
                pr["comments"],
                fetched_files,
                reviews,
                permissions=permissions_map,
            )
        self.assertTrue(any("edited owner-approval" in reason for reason in reasons))

    def test_fetch_state_file_page_failure_fails_closed(self) -> None:
        view = real_gh_pr_view(changed_files=1)
        responses = [
            mock.Mock(returncode=0, stdout=json.dumps(view), stderr=""),
            mock.Mock(returncode=0, stdout="[]", stderr=""),
            mock.Mock(returncode=1, stdout="", stderr="HTTP 500"),
        ]
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            with self.assertRaises(RuntimeError):
                merge_pr.fetch_state(42)

    def test_fetch_state_comment_page_failure_fails_closed(self) -> None:
        view = real_gh_pr_view(changed_files=0)
        responses = [
            mock.Mock(returncode=0, stdout=json.dumps(view), stderr=""),
            mock.Mock(returncode=0, stdout="[]", stderr=""),
            mock.Mock(returncode=0, stdout=json.dumps([[]]), stderr=""),
            mock.Mock(returncode=0, stdout=json.dumps([[]]), stderr=""),
            mock.Mock(returncode=1, stdout="", stderr="HTTP 502"),
        ]
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            with self.assertRaises(RuntimeError):
                merge_pr.fetch_state(42)

    def test_fetch_state_non_object_comment_entry_fails_closed(self) -> None:
        view = real_gh_pr_view(changed_files=0)
        for bad_entry in ("not-a-dict", 7, None, ["nested"]):
            with self.subTest(bad_entry=bad_entry):
                responses = self._fetch_responses(
                    view=view,
                    checks=[],
                    files_pages=[[]],
                    reviews_pages=[[]],
                    comments_pages=[[bad_entry]],
                    permission={},
                )
                with mock.patch.object(merge_pr, "_run", side_effect=responses):
                    with self.assertRaises(RuntimeError):
                        merge_pr.fetch_state(42)

    def test_fetch_state_permission_failure_fails_closed(self) -> None:
        view = real_gh_pr_view(changed_files=0)
        responses = self._fetch_responses(
            view=view,
            checks=[],
            files_pages=[[]],
            reviews_pages=[[]],
            comments_pages=[
                [
                    rest_comment(
                        f"Owner approval for the protected gate-file change on `{HEAD}`\n"
                    )
                ]
            ],
            permission={},
        )
        responses[5] = mock.Mock(returncode=1, stdout="", stderr="HTTP 500")
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            with self.assertRaises(RuntimeError):
                merge_pr.fetch_state(42)

    def test_fetch_state_permission_403_fails_closed(self) -> None:
        view = real_gh_pr_view(changed_files=0)
        responses = self._fetch_responses(
            view=view,
            checks=[],
            files_pages=[[]],
            reviews_pages=[[]],
            comments_pages=[
                [
                    rest_comment(
                        f"Owner approval for the protected gate-file change on `{HEAD}`\n"
                    )
                ]
            ],
            permission={},
        )
        responses[5] = mock.Mock(
            returncode=1,
            stdout="",
            stderr="gh: Resource not accessible by integration (HTTP 403)",
        )
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            with self.assertRaises(RuntimeError) as ctx:
                merge_pr.fetch_state(42)
        self.assertIn("collaborator permission", str(ctx.exception))
        self.assertIn("403", str(ctx.exception))

    def test_fetch_state_malformed_review_permission_json_fails_closed(self) -> None:
        view = real_gh_pr_view(changed_files=0)
        responses = self._fetch_responses(
            view=view,
            checks=[],
            files_pages=[[]],
            reviews_pages=[[approved_review()]],
            comments_pages=[[]],
            permission={},
        )
        responses[5] = mock.Mock(returncode=0, stdout="not-json", stderr="")
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            with self.assertRaises(RuntimeError):
                merge_pr.fetch_state(42)

    def test_main_blocks_when_fetch_fails(self) -> None:
        with mock.patch.object(
            merge_pr, "fetch_state", side_effect=RuntimeError("files unavailable")
        ):
            with mock.patch("sys.stderr"):
                self.assertEqual(1, merge_pr.main(["42", "--merge"]))

    def test_main_blocks_dry_run_and_merge_on_guard_reasons(self) -> None:
        files = [{"filename": "RULES.md"}]
        state = (
            changed_pr(files),
            good_checks(),
            files,
            [],
            {},
        )
        for argv in (["42"], ["42", "--merge"]):
            with self.subTest(argv=argv):
                with mock.patch.object(merge_pr, "fetch_state", return_value=state):
                    with mock.patch("sys.stderr"):
                        with mock.patch.object(merge_pr, "_run") as run:
                            self.assertEqual(1, merge_pr.main(argv))
                            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
