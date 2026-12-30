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


def review(verdict: str, sha: str = HEAD, signed: bool = True) -> dict[str, str]:
    body = f"VERDICT: {verdict}\nCommit `{sha}`\n\nReviewed.\n" + ("— Reviewer" if signed else "")
    return {"body": body}


def qa(verdict: str, sha: str = HEAD, signed: bool = True) -> dict[str, str]:
    body = f"TEST VERDICT: {verdict}\nCommit `{sha}`\n\nTested.\n" + ("— QA" if signed else "")
    return {"body": body}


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
        bad = {"body": "VERDICT: PASS\n\nNo sha.\n— Reviewer"}
        self.assert_blocked(good_pr(), good_checks(), [bad, qa("PASS")])

    def test_new_pass_after_block_on_new_head_is_allowed(self) -> None:
        comments = [review("BLOCK", OLD), qa("FAIL", OLD), review("PASS"), qa("PASS")]
        self.assertEqual([], merge_pr.evaluate(good_pr(), good_checks(), comments))


if __name__ == "__main__":
    unittest.main()
