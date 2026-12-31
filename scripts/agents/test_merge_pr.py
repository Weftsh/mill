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


def review(
    verdict: str,
    sha: str = HEAD,
    signed: bool = True,
    association: str = "MEMBER",
    rules_impact: bool = True,
) -> dict[str, str]:
    rules = "Rules impact: sound\n" if rules_impact else ""
    body = (
        f"VERDICT: {verdict}\nCommit `{sha}`\n\nReviewed.\n"
        + rules
        + ("— Reviewer" if signed else "")
    )
    return {"body": body, "authorAssociation": association}


def qa(
    verdict: str,
    sha: str = HEAD,
    signed: bool = True,
    association: str = "MEMBER",
) -> dict[str, str]:
    body = f"TEST VERDICT: {verdict}\nCommit `{sha}`\n\nTested.\n" + ("— QA" if signed else "")
    return {"body": body, "authorAssociation": association}


def good_pr(**overrides: object) -> dict[str, object]:
    pr: dict[str, object] = {
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "labels": [{"name": "review-pass"}, {"name": "qa-pass"}],
        "changedFiles": 0,
    }
    pr.update(overrides)
    return pr


def good_checks() -> list[dict[str, str]]:
    return [
        {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
        {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
        {"name": "postgres", "state": "SUCCESS", "bucket": "pass"},
    ]


def good_comments() -> list[dict[str, str]]:
    return [review("PASS"), qa("PASS")]


def owner_approval(
    sha: str = HEAD,
    association: str = "MEMBER",
    login: str = "hkd987",
    suffix: str = "",
) -> dict[str, object]:
    return {
        "body": (
            f"Owner approval for the protected gate-file change on `{sha}`{suffix}\n\n"
            "Approved for the current head.\n"
        ),
        "authorAssociation": association,
        "author": {"login": login},
    }


def changed_pr(files: list[dict[str, object]], **overrides: object) -> dict[str, object]:
    return good_pr(changedFiles=len(files), **overrides)


class MergeGuardTests(unittest.TestCase):
    def assert_blocked(self, pr, checks, comments, *args, **kwargs) -> None:
        self.assertNotEqual([], merge_pr.evaluate(pr, checks, comments, *args, **kwargs))

    def test_happy_path_allows_merge(self) -> None:
        self.assertEqual([], merge_pr.evaluate(good_pr(), good_checks(), good_comments()))

    def test_draft_is_blocked(self) -> None:
        self.assert_blocked(good_pr(isDraft=True), good_checks(), good_comments())

    def test_non_main_base_is_blocked(self) -> None:
        self.assert_blocked(good_pr(baseRefName="develop"), good_checks(), good_comments())

    def test_conflict_is_blocked(self) -> None:
        self.assert_blocked(good_pr(mergeable="CONFLICTING"), good_checks(), good_comments())

    def test_pending_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "PENDING", "bucket": "pending"},
            {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
            {"name": "postgres", "state": "SUCCESS", "bucket": "pass"},
        ]
        self.assert_blocked(good_pr(), checks, good_comments())

    def test_failed_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
            {"name": "rules", "state": "FAILURE", "bucket": "fail"},
            {"name": "postgres", "state": "SUCCESS", "bucket": "pass"},
        ]
        self.assert_blocked(good_pr(), checks, good_comments())

    def test_missing_required_check_is_blocked(self) -> None:
        self.assert_blocked(good_pr(), [good_checks()[0]], good_comments())

    def test_missing_postgres_check_is_blocked(self) -> None:
        checks = [c for c in good_checks() if c["name"] != "postgres"]
        reasons = merge_pr.evaluate(good_pr(), checks, good_comments())
        self.assertIn("missing required check `postgres`", reasons)

    def test_pending_postgres_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
            {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
            {"name": "postgres", "state": "PENDING", "bucket": "pending"},
        ]
        reasons = merge_pr.evaluate(good_pr(), checks, good_comments())
        self.assertIn("check `postgres` is pending, expected pass", reasons)

    def test_failed_postgres_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
            {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
            {"name": "postgres", "state": "FAILURE", "bucket": "fail"},
        ]
        reasons = merge_pr.evaluate(good_pr(), checks, good_comments())
        self.assertIn("check `postgres` is fail, expected pass", reasons)

    def test_no_checks_is_blocked(self) -> None:
        self.assert_blocked(good_pr(), [], good_comments())

    def test_missing_label_is_blocked(self) -> None:
        self.assert_blocked(
            good_pr(labels=[{"name": "review-pass"}]), good_checks(), good_comments()
        )

    def test_stale_review_verdict_is_blocked(self) -> None:
        self.assert_blocked(good_pr(), good_checks(), [review("PASS", OLD), qa("PASS")])

    def test_stale_qa_verdict_is_blocked(self) -> None:
        self.assert_blocked(good_pr(), good_checks(), [review("PASS"), qa("PASS", OLD)])

    def test_block_verdict_is_blocked(self) -> None:
        self.assert_blocked(good_pr(), good_checks(), [review("BLOCK"), qa("PASS")])

    def test_block_after_pass_is_blocked(self) -> None:
        comments = [review("PASS"), qa("PASS"), review("BLOCK")]
        self.assert_blocked(good_pr(), good_checks(), comments)

    def test_signed_verdict_is_required(self) -> None:
        self.assert_blocked(good_pr(), good_checks(), [review("PASS", signed=False), qa("PASS")])

    def test_missing_commit_line_is_blocked(self) -> None:
        bad = {
            "body": "VERDICT: PASS\n\nRules impact: sound\nNo sha.\n— Reviewer",
            "authorAssociation": "MEMBER",
        }
        self.assert_blocked(good_pr(), good_checks(), [bad, qa("PASS")])

    def test_untrusted_reviewer_verdict_is_ignored(self) -> None:
        forged = review("PASS", association="NONE")
        self.assert_blocked(good_pr(), good_checks(), [forged, qa("PASS")])

    def test_contributor_reviewer_verdict_is_ignored(self) -> None:
        forged = review("PASS", association="CONTRIBUTOR")
        self.assert_blocked(good_pr(), good_checks(), [forged, qa("PASS")])

    def test_untrusted_qa_verdict_is_ignored(self) -> None:
        forged = qa("PASS", association="NONE")
        self.assert_blocked(good_pr(), good_checks(), [review("PASS"), forged])

    def test_block_quoting_pass_line_is_blocked(self) -> None:
        body = (
            "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\n"
            "A quoted line:\nVERDICT: PASS\nRules impact: sound\n— Reviewer"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(good_pr(), good_checks(), [comment, qa("PASS")])

    def test_qa_fail_quoting_pass_line_is_blocked(self) -> None:
        body = (
            "TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\n"
            "Quoted:\nTEST VERDICT: PASS\n— QA"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(good_pr(), good_checks(), [review("PASS"), comment])

    def test_malformed_newer_review_verdict_is_blocked(self) -> None:
        malformed = {
            "body": "VERDICT mostly PASS\nCommit `" + HEAD + "`\nRules impact: sound\n— Reviewer",
            "authorAssociation": "MEMBER",
        }
        self.assert_blocked(good_pr(), good_checks(), [review("PASS"), qa("PASS"), malformed])

    def test_malformed_newer_qa_verdict_is_blocked(self) -> None:
        malformed = {
            "body": "TEST VERDICT PASS\nCommit `" + HEAD + "`\n— QA",
            "authorAssociation": "MEMBER",
        }
        self.assert_blocked(good_pr(), good_checks(), [review("PASS"), qa("PASS"), malformed])

    def test_needs_fix_label_blocks_merge(self) -> None:
        pr = good_pr(
            labels=[{"name": "review-pass"}, {"name": "qa-pass"}, {"name": "needs-fix"}]
        )
        self.assert_blocked(pr, good_checks(), good_comments())

    def test_missing_rules_impact_blocks_merge(self) -> None:
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS", rules_impact=False), qa("PASS")]
        )

    def test_empty_rules_impact_line_blocks_merge(self) -> None:
        body = (
            "VERDICT: PASS\nCommit `" + HEAD + "`\n\nRules impact:\n\n— Reviewer"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(good_pr(), good_checks(), [comment, qa("PASS")])

    def test_rules_impact_blank_line_then_text_blocks_merge(self) -> None:
        body = (
            "VERDICT: PASS\nCommit `" + HEAD + "`\n\nRules impact:\n\nSound.\n— Reviewer"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(good_pr(), good_checks(), [comment, qa("PASS")])

    def test_unsigned_newer_block_blocks_merge(self) -> None:
        body = "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_bolded_block_blocks_merge(self) -> None:
        body = "**VERDICT: BLOCK**\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_bolded_pass_verdict_is_malformed_and_blocks(self) -> None:
        body = (
            "**VERDICT: PASS**\nCommit `" + HEAD + "`\n\nRules impact: sound\n— Reviewer"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(good_pr(), good_checks(), [comment, qa("PASS")])

    def test_unsigned_dash_list_block_blocks_merge(self) -> None:
        body = "- VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_lowercase_block_blocks_merge(self) -> None:
        body = "verdict: block\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_emoji_prefixed_block_blocks_merge(self) -> None:
        body = "🚫 VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_dash_list_qa_fail_blocks_merge(self) -> None:
        body = "- TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_numbered_block_blocks_merge(self) -> None:
        body = "1. VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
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
                comment = {"body": body, "authorAssociation": "MEMBER"}
                self.assert_blocked(
                    good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
                )

    def test_unsigned_checkbox_block_blocks_merge(self) -> None:
        body = "- [x] VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_html_bold_block_blocks_merge(self) -> None:
        body = "<b>VERDICT: BLOCK</b>\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_numbered_qa_fail_blocks_merge(self) -> None:
        body = "1. TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_underscore_wrapped_block_blocks_merge(self) -> None:
        for wrapped in ("__VERDICT: BLOCK__", "_VERDICT: BLOCK_"):
            with self.subTest(wrapped=wrapped):
                body = wrapped + "\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
                comment = {"body": body, "authorAssociation": "MEMBER"}
                self.assert_blocked(
                    good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
                )

    def test_unsigned_underscore_wrapped_qa_fail_is_qa_verdict(self) -> None:
        for wrapped in ("__TEST VERDICT: FAIL__", "_TEST VERDICT: FAIL_"):
            with self.subTest(wrapped=wrapped):
                body = wrapped + "\nCommit `" + HEAD + "`\n\nBroken.\n"
                comment = {"body": body, "authorAssociation": "MEMBER"}
                self.assert_blocked(
                    good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
                )

    def test_underscore_wrapped_qa_fail_not_cleared_by_later_review_pass(self) -> None:
        body = "__TEST VERDICT: FAIL__\nCommit `" + HEAD + "`\n\nBroken.\n"
        fail = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [qa("PASS"), fail, review("PASS")]
        )

    def test_unsigned_test_underscore_verdict_is_qa_not_reviewer(self) -> None:
        body = "TEST_VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [qa("PASS"), comment, review("PASS")]
        )

    def test_unsigned_markup_test_verdict_is_qa_not_reviewer(self) -> None:
        body = "**TEST** VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [qa("PASS"), comment, review("PASS")]
        )

    def test_unsigned_verdict_after_html_comment_blocks_merge(self) -> None:
        body = "<!-- hidden -->\nVERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_unsigned_word_before_verdict_is_reviewer_not_qa(self) -> None:
        for body_start in ("Unit test - VERDICT: BLOCK", "After re-test, VERDICT: BLOCK"):
            with self.subTest(body_start=body_start):
                body = body_start + "\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
                comment = {"body": body, "authorAssociation": "MEMBER"}
                self.assert_blocked(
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
                comment = {"body": body, "authorAssociation": "MEMBER"}
                self.assert_blocked(
                    good_pr(),
                    good_checks(),
                    [qa("PASS"), comment, review("PASS")],
                )

    def test_test_prefixed_reviewer_block_blocks_both_roles(self) -> None:
        for first in ("Test - VERDICT: BLOCK", "Test: VERDICT: BLOCK", "test_VERDICT: BLOCK"):
            with self.subTest(first=first):
                body = first + "\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
                comment = {"body": body, "authorAssociation": "MEMBER"}
                self.assert_blocked(
                    good_pr(),
                    good_checks(),
                    [review("PASS"), qa("PASS"), comment, qa("PASS")],
                )

    def test_reviewer_block_quoting_qa_signature_blocks(self) -> None:
        body = (
            "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n"
            "Quoted footer: `— QA`"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment, qa("PASS")]
        )

    def test_qa_fail_quoting_reviewer_signature_blocks(self) -> None:
        body = (
            "TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
            "Quoted footer: `— Reviewer`"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment, review("PASS")]
        )

    def test_changed_signature_newer_block_blocks_merge(self) -> None:
        body = (
            "VERDICT: BLOCK\nCommit `" + HEAD + "`\n\nRules impact: issue\n— Reviewer (rerun)"
        )
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_untrusted_newer_pass_blocks_merge(self) -> None:
        forged = review("PASS", association="NONE")
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), forged]
        )

    def test_unsigned_newer_qa_fail_blocks_merge(self) -> None:
        body = "TEST VERDICT: FAIL\nCommit `" + HEAD + "`\n\nBroken.\n"
        comment = {"body": body, "authorAssociation": "MEMBER"}
        self.assert_blocked(
            good_pr(), good_checks(), [review("PASS"), qa("PASS"), comment]
        )

    def test_new_pass_after_block_on_new_head_is_allowed(self) -> None:
        comments = [review("BLOCK", OLD), qa("FAIL", OLD), review("PASS"), qa("PASS")]
        self.assertEqual([], merge_pr.evaluate(good_pr(), good_checks(), comments))

    def test_no_protected_files_allows_merge(self) -> None:
        files = [{"filename": "src/slots.blood"}, {"filename": "docs/STATUS.md"}]
        self.assertEqual(
            [],
            merge_pr.evaluate(changed_pr(files), good_checks(), good_comments(), files),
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
        self.assert_blocked(changed_pr(files), good_checks(), good_comments())
        self.assertEqual(
            [],
            merge_pr.evaluate(
                changed_pr(files),
                good_checks(),
                good_comments() + [owner_approval()],
                files,
            ),
        )

    def test_protected_file_without_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        reasons = merge_pr.evaluate(changed_pr(files), good_checks(), good_comments(), files)
        self.assertTrue(any("owner approval" in reason for reason in reasons))

    def test_owner_approval_on_current_head_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        for association in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(association=association):
                comments = good_comments() + [
                    owner_approval(association=association, login="human-collab")
                ]
                self.assertEqual(
                    [],
                    merge_pr.evaluate(changed_pr(files), good_checks(), comments, files),
                )

    def test_pr_author_owner_comment_approval_passes(self) -> None:
        files = [{"filename": "scripts/agents/merge_pr.py"}]
        comments = good_comments() + [
            owner_approval(association="OWNER", login="hkd987")
        ]
        self.assertEqual(
            [],
            merge_pr.evaluate(changed_pr(files), good_checks(), comments, files),
        )

    def test_owner_approval_trailing_period_and_explanation_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        for suffix in (".", " - reviewed gate change", " explanation"):
            with self.subTest(suffix=suffix):
                comments = good_comments() + [owner_approval(suffix=suffix)]
                self.assertEqual(
                    [],
                    merge_pr.evaluate(changed_pr(files), good_checks(), comments, files),
                )

    def test_stale_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        comments = good_comments() + [owner_approval(sha=OLD)]
        reasons = merge_pr.evaluate(changed_pr(files), good_checks(), comments, files)
        self.assertTrue(any("stale head" in reason for reason in reasons))

    def test_short_sha_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        comments = good_comments() + [owner_approval(sha="a" * 12)]
        self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_malformed_owner_approval_trailing_junk_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for suffix in ("!", "x", "; ok"):
            with self.subTest(suffix=suffix):
                comments = good_comments() + [owner_approval(suffix=suffix)]
                self.assert_blocked(changed_pr(files), good_checks(), comments)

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
            with self.subTest(body=body.splitlines()[0]):
                forged = {
                    "body": body,
                    "authorAssociation": "MEMBER",
                    "author": {"login": "hkd987"},
                }
                comments = good_comments() + [forged]
                self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_owner_approval_from_bot_login_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for login in ("weftybot[bot]", "dependabot[bot]", "github-actions[bot]"):
            with self.subTest(login=login):
                comments = good_comments() + [
                    owner_approval(association="MEMBER", login=login)
                ]
                self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_owner_approval_from_weftybot_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for login in ("weftybot", "WeftyBot"):
            with self.subTest(login=login):
                comments = good_comments() + [
                    owner_approval(association="OWNER", login=login)
                ]
                self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_owner_approval_from_untrusted_author_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for association in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"):
            with self.subTest(association=association):
                comments = good_comments() + [
                    owner_approval(association=association)
                ]
                self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_owner_approval_missing_author_login_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        comment = owner_approval()
        comment.pop("author")
        comments = good_comments() + [comment]
        self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_untrusted_owner_approval_blocks_even_with_valid_approval(self) -> None:
        files = [{"filename": "RULES.md"}]
        comments = good_comments() + [
            owner_approval(),
            owner_approval(association="NONE", login="outsider"),
        ]
        self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_conflicting_later_stale_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        comments = good_comments() + [owner_approval(), owner_approval(sha=OLD)]
        self.assert_blocked(changed_pr(files), good_checks(), comments)

    def test_stale_approval_then_current_approval_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        comments = good_comments() + [
            owner_approval(sha=OLD),
            owner_approval(),
        ]
        self.assertEqual(
            [],
            merge_pr.evaluate(changed_pr(files), good_checks(), comments, files),
        )

    def test_multiple_protected_files_and_rename_delete(self) -> None:
        multi = [
            {"filename": "RULES.md"},
            {"filename": "scripts/ci/check_rules.py"},
        ]
        self.assert_blocked(changed_pr(multi), good_checks(), good_comments())
        renamed = [
            {"filename": "docs/gate.md", "previous_filename": "RULES.md"}
        ]
        self.assert_blocked(changed_pr(renamed), good_checks(), good_comments())
        renamed_to = [
            {"filename": ".github/actions/check/action.yml", "previous_filename": "docs/action.md"}
        ]
        self.assert_blocked(changed_pr(renamed_to), good_checks(), good_comments())
        deleted = [{"filename": "scripts/agents/merge_pr.py", "status": "removed"}]
        self.assert_blocked(changed_pr(deleted), good_checks(), good_comments())

    def test_truncated_file_list_fails_closed(self) -> None:
        files = [{"filename": "src/slots.blood"}]
        pr = good_pr(changedFiles=2)
        reasons = merge_pr.evaluate(pr, good_checks(), good_comments(), files)
        self.assertTrue(any("truncated or inconsistent" in reason for reason in reasons))

    def test_unavailable_file_list_fails_closed(self) -> None:
        reasons = merge_pr.evaluate(
            good_pr(changedFiles=1), good_checks(), good_comments(), None
        )
        self.assertTrue(any("unavailable" in reason for reason in reasons))
        reasons2 = merge_pr.evaluate(
            good_pr(changedFiles=1), good_checks(), good_comments(), [{"filename": "src/x"}],
            files_complete=False,
        )
        self.assertTrue(any("incomplete/truncated" in reason for reason in reasons2))

    def test_missing_changed_files_count_fails_closed(self) -> None:
        pr = good_pr()
        pr.pop("changedFiles")
        self.assert_blocked(pr, good_checks(), good_comments())

    def test_malformed_file_entry_fails_closed(self) -> None:
        cases = [
            [{}],
            [{"filename": "../RULES.md"}],
            [{"filename": "/RULES.md"}],
            [{"filename": "scripts\\agents\\merge_pr.py"}],
            [{"filename": 7}],
            [{"filename": "RULES.md", "previous_filename": "/x"}],
            "RULES.md",
        ]
        for files in cases:
            with self.subTest(files=files):
                pr = good_pr(changedFiles=len(files) if isinstance(files, list) else 1)
                self.assert_blocked(pr, good_checks(), good_comments(), files)

    def test_review_approval_on_current_head_passes(self) -> None:
        files = [{"filename": "RULES.md"}]
        reviews = [
            {
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "hkd987"},
                "author_association": "OWNER",
            }
        ]
        self.assertEqual(
            [],
            merge_pr.evaluate(changed_pr(files), good_checks(), good_comments(), files, reviews),
        )

    def test_review_approval_stale_or_superseded_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        stale = [
            {
                "state": "APPROVED",
                "commit_id": OLD,
                "user": {"login": "hkd987"},
                "author_association": "OWNER",
            }
        ]
        self.assert_blocked(changed_pr(files), good_checks(), good_comments(), files, stale)
        superseded = [
            {
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "hkd987"},
                "author_association": "OWNER",
            },
            {
                "state": "CHANGES_REQUESTED",
                "commit_id": HEAD,
                "user": {"login": "hkd987"},
                "author_association": "OWNER",
            },
        ]
        self.assert_blocked(changed_pr(files), good_checks(), good_comments(), files, superseded)

    def test_review_approval_from_bot_or_untrusted_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        bot = [
            {
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "weftybot[bot]"},
                "author_association": "MEMBER",
            }
        ]
        untrusted = [
            {
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "outsider"},
                "author_association": "NONE",
            }
        ]
        self.assert_blocked(changed_pr(files), good_checks(), good_comments(), files, bot)
        self.assert_blocked(changed_pr(files), good_checks(), good_comments(), files, untrusted)

    def test_owner_approval_does_not_bypass_other_guard_rules(self) -> None:
        files = [{"filename": "RULES.md"}]
        pr = changed_pr(files, labels=[{"name": "review-pass"}])
        comments = good_comments() + [owner_approval()]
        self.assert_blocked(pr, good_checks(), comments, files)

    def test_malformed_owner_approval_missing_backtick_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        bodies = (
            f"Owner approval for the protected gate-file change on {HEAD}",
            f"Owner approval for the protected gate-file change on `{HEAD}`!",
            f"Owner approval for the protected gate-file change on `{HEAD.upper()}`",
        )
        for body in bodies:
            with self.subTest(body=body):
                comment = {
                    "body": body + "\n",
                    "authorAssociation": "OWNER",
                    "author": {"login": "hkd987"},
                }
                comments = good_comments() + [owner_approval(), comment]
                self.assert_blocked(changed_pr(files), good_checks(), comments, files)

    def test_duplicate_current_head_owner_approval_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        comments = good_comments() + [owner_approval(), owner_approval()]
        reasons = merge_pr.evaluate(changed_pr(files), good_checks(), comments, files)
        self.assertTrue(any("duplicate owner-approval" in reason for reason in reasons))

    def test_owner_approval_from_bot_metadata_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        for metadata in (
            {"is_bot": True, "type": "User"},
            {"isBot": True},
            {"type": "Bot"},
        ):
            with self.subTest(metadata=metadata):
                comment = owner_approval(association="OWNER", login="human-owner")
                comment["author"] = {"login": "human-owner", **metadata}
                comments = good_comments() + [comment]
                self.assert_blocked(changed_pr(files), good_checks(), comments, files)

    def test_conflicting_changes_requested_review_blocks(self) -> None:
        files = [{"filename": "RULES.md"}]
        reviews = [
            {
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "hkd987"},
                "author_association": "OWNER",
            },
            {
                "state": "CHANGES_REQUESTED",
                "commit_id": HEAD,
                "user": {"login": "other-human"},
                "author_association": "MEMBER",
            },
        ]
        reasons = merge_pr.evaluate(changed_pr(files), good_checks(), good_comments(), files, reviews)
        self.assertTrue(any("CHANGES_REQUESTED" in reason for reason in reasons))
        stale_conflict = [reviews[0], {**reviews[1], "commit_id": OLD}]
        self.assertEqual(
            [],
            merge_pr.evaluate(
                changed_pr(files), good_checks(), good_comments(), files, stale_conflict
            ),
        )

    def test_fetch_state_reads_all_file_pages_and_reviews(self) -> None:
        view = {
            "url": "https://github.com/Weftsh/mill/pull/42",
            "changedFiles": 2,
        }
        files_page1 = [{"filename": "RULES.md", "previous_filename": "docs/RULES.md"}]
        files_page2 = [{"filename": "src/slots.blood"}]
        reviews_page = [
            {
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "hkd987"},
                "author_association": "OWNER",
            }
        ]
        responses = [
            mock.Mock(returncode=0, stdout=json.dumps(view), stderr=""),
            mock.Mock(returncode=0, stdout="[]", stderr=""),
            mock.Mock(
                returncode=0,
                stdout=json.dumps([files_page1, files_page2]),
                stderr="",
            ),
            mock.Mock(returncode=0, stdout=json.dumps([reviews_page]), stderr=""),
        ]
        with mock.patch.object(merge_pr, "_run", side_effect=responses) as run:
            pr, checks, files, reviews = merge_pr.fetch_state(42)
        self.assertEqual(2, len(files))
        self.assertEqual("docs/RULES.md", files[0]["previous_filename"])
        self.assertEqual(reviews_page, reviews)
        self.assertEqual(4, run.call_count)
        self.assertIn("--paginate", run.call_args_list[2].args[0])
        self.assertIn("--slurp", run.call_args_list[2].args[0])

    def test_fetch_state_file_page_failure_fails_closed(self) -> None:
        view = {
            "url": "https://github.com/Weftsh/mill/pull/42",
            "changedFiles": 1,
        }
        responses = [
            mock.Mock(returncode=0, stdout=json.dumps(view), stderr=""),
            mock.Mock(returncode=0, stdout="[]", stderr=""),
            mock.Mock(returncode=1, stdout="", stderr="HTTP 500"),
        ]
        with mock.patch.object(merge_pr, "_run", side_effect=responses):
            with self.assertRaises(RuntimeError):
                merge_pr.fetch_state(42)

    def test_main_blocks_when_fetch_fails(self) -> None:
        with mock.patch.object(
            merge_pr, "fetch_state", side_effect=RuntimeError("files unavailable")
        ):
            with mock.patch("sys.stderr"):
                self.assertEqual(1, merge_pr.main(["42", "--merge"]))


if __name__ == "__main__":
    unittest.main()
