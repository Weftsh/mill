#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Tests for the merge guard decision logic."""

from __future__ import annotations

import os
import sys
import unittest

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
    login: str | None = "review-agent",
) -> dict[str, str]:
    rules = "Rules impact: sound\n" if rules_impact else ""
    body = (
        f"VERDICT: {verdict}\nCommit `{sha}`\n\nReviewed.\n"
        + rules
        + ("— Reviewer" if signed else "")
    )
    out = {"body": body, "authorAssociation": association}
    if login is not None:
        out["author"] = {"login": login}
    return out


def qa(
    verdict: str,
    sha: str = HEAD,
    signed: bool = True,
    association: str = "MEMBER",
    login: str | None = "review-agent",
) -> dict[str, str]:
    body = f"TEST VERDICT: {verdict}\nCommit `{sha}`\n\nTested.\n" + ("— QA" if signed else "")
    out = {"body": body, "authorAssociation": association}
    if login is not None:
        out["author"] = {"login": login}
    return out


def good_pr(**overrides: object) -> dict[str, object]:
    pr: dict[str, object] = {
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "labels": [{"name": "review-pass"}, {"name": "qa-pass"}],
    }
    pr.update(overrides)
    return pr


def good_checks() -> list[dict[str, str]]:
    return [
        {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
        {"name": "rules", "state": "SUCCESS", "bucket": "pass"},
    ]


def good_comments() -> list[dict[str, str]]:
    return [review("PASS"), qa("PASS")]


class MergeGuardTests(unittest.TestCase):
    def assert_blocked(self, pr, checks, comments) -> None:
        self.assertNotEqual([], merge_pr.evaluate(pr, checks, comments))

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
        ]
        self.assert_blocked(good_pr(), checks, good_comments())

    def test_failed_check_is_blocked(self) -> None:
        checks = [
            {"name": "blood", "state": "SUCCESS", "bucket": "pass"},
            {"name": "rules", "state": "FAILURE", "bucket": "fail"},
        ]
        self.assert_blocked(good_pr(), checks, good_comments())

    def test_missing_required_check_is_blocked(self) -> None:
        self.assert_blocked(good_pr(), [good_checks()[0]], good_comments())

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

    def test_matching_review_login_allows_merge(self) -> None:
        self.assertEqual(
            [],
            merge_pr.evaluate(
                good_pr(), good_checks(), good_comments(), review_login="review-agent"
            ),
        )

    def test_reviewer_verdict_from_other_login_blocks_merge(self) -> None:
        reasons = merge_pr.evaluate(
            good_pr(),
            good_checks(),
            [review("PASS", login="main-owner"), qa("PASS")],
            review_login="review-agent",
        )
        self.assertTrue(any("reviewer verdict author login" in r for r in reasons))

    def test_qa_verdict_from_other_login_blocks_merge(self) -> None:
        reasons = merge_pr.evaluate(
            good_pr(),
            good_checks(),
            [review("PASS"), qa("PASS", login="main-owner")],
            review_login="review-agent",
        )
        self.assertTrue(any("QA verdict author login" in r for r in reasons))

    def test_verdict_with_no_author_login_blocks_when_account_enforced(self) -> None:
        reasons = merge_pr.evaluate(
            good_pr(),
            good_checks(),
            [review("PASS", login=None), qa("PASS")],
            review_login="review-agent",
        )
        self.assertTrue(any("reviewer verdict author login" in r for r in reasons))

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


if __name__ == "__main__":
    unittest.main()
