#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Self-tests for check_rules.py: the clean fixture passes and each rule can fail."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_rules  # noqa: E402

SPDX = "// SPDX-License-Identifier: FSL-1.1-ALv2\n"
CHECKOUT_SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
INSTALLER_SHA = "cdd8253594d966f67b63d1557c0444bbd19b5d3fd66b6fb05ff68571ceb50c7c"

REPO_ROOT = Path(__file__).resolve().parents[2]


def repo_file(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


WORKFLOW = repo_file(".github/workflows/ci.yml")

RULES_MD = "# Rules\n\n" + "\n".join(f"| R-{i:02d} | rule | checker |" for i in range(1, 16)) + "\n"

MERGER = (
    "---\n"
    "description: Merges pull requests\n"
    "mode: subagent\n"
    "model: console-anthropic/claude-sonnet-5-6\n"
    "permissions:\n"
    "  - action: read\n"
    '    resource: "*"\n'
    "    effect: allow\n"
    "  - action: shell\n"
    '    resource: "*"\n'
    "    effect: deny\n"
    '  - action: shell\n'
    '    resource: "python3 scripts/agents/merge_pr.py *"\n'
    "    effect: allow\n"
    "  - action: edit\n"
    '    resource: "*"\n'
    "    effect: deny\n"
    "  - action: subagent\n"
    '    resource: "*"\n'
    "    effect: deny\n"
    "---\n"
)

REVIEWER = (
    "---\n"
    "description: Reviews pull requests\n"
    "mode: subagent\n"
    "model: console-anthropic/claude-opus-5-6\n"
    "permissions:\n"
    "  - action: shell\n"
    '    resource: "*"\n'
    "    effect: allow\n"
    "  - action: edit\n"
    '    resource: "*"\n'
    "    effect: deny\n"
    "  - action: subagent\n"
    '    resource: "*"\n'
    "    effect: deny\n"
    "---\n"
    "You may post at most three rounds per PR, then escalate.\n"
)

QA = (
    "---\n"
    "description: Tests pull requests\n"
    "mode: subagent\n"
    "model: console-anthropic/claude-opus-5-6\n"
    "permissions:\n"
    "  - action: shell\n"
    '    resource: "*"\n'
    "    effect: allow\n"
    "  - action: edit\n"
    '    resource: "*"\n'
    "    effect: deny\n"
    "  - action: edit\n"
    '    resource: "scripts/testing/*"\n'
    "    effect: allow\n"
    "  - action: edit\n"
    '    resource: "src/*_verify.blood"\n'
    "    effect: allow\n"
    "  - action: subagent\n"
    '    resource: "*"\n'
    "    effect: deny\n"
    "---\n"
    "You may post at most three rounds per PR, then escalate.\n"
)

MINIMAL_FILES = {
    ".blood-version": "0.0.28\n",
    "README.md": (
        "# Weft Factory\n\nSource-available under FSL-1.1-ALv2. Weft Factory is not open source. "
        "Never describe this repository as open source.\n"
    ),
    "LICENSE.md": "FSL-1.1-ALv2\n",
    "RULES.md": RULES_MD,
    "package.blood": SPDX + 'Package {\n    name: "mill"\n}\n',
    "package.lock": 'Lock {\n  deps: [LockedDep { name: "verify" }]\n}\n',
    "src/main.blood": SPDX + "namespace mill\n",
    "src/slots.blood": SPDX + "namespace mill.slots\n\npub fn f() -> u64 { 1u64 }\n",
    "src/slots_verify.blood": (
        SPDX
        + 'test "proves and breaks" {\n'
        + "    let sp = verify.spec<SlotModel, u8, u8>(SlotModel {})\n"
        + "    let assert verify.Proof.Proved { .. } = sp.try_explore(.{ name: \"x\" }).verdict\n"
        + "    let rt: verify.ReachTracker = verify.ReachTracker.new()\n"
        + '    rt.expect(.Sometimes, "x")\n'
        + "    rt.assert_all()\n"
        + "    verify.assert_all_break([verify.breaks(\"m\", .Proved { .. })])\n"
        + "}\n"
    ),
    ".github/workflows/ci.yml": WORKFLOW,
    "scripts/gates.sh": repo_file("scripts/gates.sh"),
    "scripts/gates-blood.sh": repo_file("scripts/gates-blood.sh"),
    "scripts/gates-rules.sh": repo_file("scripts/gates-rules.sh"),
    "scripts/agents/merge_pr.py": (
        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
        'REQUIRED_CHECKS = ("blood", "rules", "postgres")\n'
        'BLOCKING_LABELS = ("needs-fix",)\n'
        'RULES_IMPACT = "Rules impact:"\n'
        'ASSOCIATION = "authorAssociation"\n'
        'MALFORMED = "MALFORMED"\n'
        "PROTECTED_PATH_PATTERNS = ()\n"
        'OWNER_APPROVAL_PREFIX = "Owner approval for the protected gate-file change on `"\n'
        'NON_HUMAN_LOGINS = frozenset({"weftybot"})\n'
        'PREVIOUS = "previous_filename"\n'
        'CHANGED = "changedFiles"\n'
        'TESTING = "scripts/testing/**"\n'
        'OWNER_APPROVAL_LINE = "strict"\n'
        'CREATED = "createdAt"\n'
        'UPDATED = "updatedAt"\n'
        'CREATED_SNAKE = "created_at"\n'
        'UPDATED_SNAKE = "updated_at"\n'
        'COMMENTS_API = "issues/{number}/comments"\n'
        'ASSOC_SNAKE = "author_association"\n'
        'EDITED = "includesCreatedEdit"\n'
        'PERM = "collaborators"\n'
        'OWNER_LOGINS = "hkd987"\n'
        'SELF = "cannot self-approve"\n'
        'STALE = "stale/conflicting owner-approval"\n'
    ),
    "scripts/agents/test_merge_pr.py": (
        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
        "def test_untrusted_reviewer_verdict_is_ignored(): pass\n"
        "def test_block_quoting_pass_line_is_blocked(): pass\n"
        "def test_qa_fail_quoting_pass_line_is_blocked(): pass\n"
        "def test_malformed_newer_review_verdict_is_blocked(): pass\n"
        "def test_malformed_newer_qa_verdict_is_blocked(): pass\n"
        "def test_needs_fix_label_blocks_merge(): pass\n"
        "def test_missing_rules_impact_blocks_merge(): pass\n"
        "def test_empty_rules_impact_line_blocks_merge(): pass\n"
        "def test_unsigned_newer_block_blocks_merge(): pass\n"
        "def test_changed_signature_newer_block_blocks_merge(): pass\n"
        "def test_protected_file_without_owner_approval_blocks(): pass\n"
        "def test_owner_approval_on_current_head_passes(): pass\n"
        "def test_stale_owner_approval_blocks(): pass\n"
        "def test_owner_approval_from_bot_login_blocks(): pass\n"
        "def test_owner_approval_from_untrusted_author_blocks(): pass\n"
        "def test_truncated_file_list_fails_closed(): pass\n"
        "def test_multiple_protected_files_and_rename_delete(): pass\n"
        "def test_merge_guard_itself_is_protected(): pass\n"
        "def test_owner_approval_refusal_suffixes_block(): pass\n"
        "def test_owner_approval_indented_or_quoted_blocks(): pass\n"
        "def test_edited_owner_approval_comment_blocks(): pass\n"
        "def test_owner_approval_requires_write_permission(): pass\n"
        "def test_stale_approval_with_current_review_blocks(): pass\n"
        "def test_missing_changed_files_count_fails_closed(): pass\n"
        "def test_testing_scripts_are_protected(): pass\n"
        "def test_fetch_state_permission_failure_fails_closed(): pass\n"
        "def test_fetch_state_permission_403_fails_closed(): pass\n"
        "def test_real_github_rest_comment_shape_end_to_end_allows_owner_authored_pr(): pass\n"
        "def test_real_rest_comment_edit_updated_at_later_blocks_end_to_end(): pass\n"
        "def test_stale_approval_comment_blocks_later_head_until_deleted(): pass\n"
        "def test_owner_admin_self_approval_with_member_association_end_to_end(): pass\n"
        "def test_non_owner_member_self_approval_blocks(): pass\n"
        "def test_non_admin_owner_login_self_approval_blocks(): pass\n"
        "def test_fetch_state_non_object_comment_entry_fails_closed(): pass\n"
        "def test_rest_untrusted_author_with_rest_shape_blocks(): pass\n"
    ),
    ".opencode/agents/reviewer.md": REVIEWER,
    ".opencode/agents/qa.md": QA,
    ".opencode/agents/merger.md": MERGER,
    "docs/process/agent-workflow.md": "# Agent workflow\n",
    "docs/process/lessons.md": "# Lessons\n",
    "THIRD-PARTY-NOTICES.md": (
        "# Third-Party Notices\n\n"
        "| `Weftsh/opencode-github-triggers` | MIT | GitHub label triggers |\n"
        "| `Weftsh/opencode-slack-notify` | MIT | Slack notifications |\n"
    ),
}


def write_repo(root: Path, overrides: dict[str, str | None] | None = None) -> None:
    files = dict(MINIMAL_FILES)
    if overrides:
        for key, value in overrides.items():
            if value is None:
                files.pop(key, None)
            else:
                files[key] = value
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _patched_digests(overrides: dict[str, str | None] | None) -> dict[str, str]:
    patched: dict[str, str] = {}
    for rel in check_rules.EXPECTED_GATE_DIGESTS:
        if overrides and rel in overrides and overrides[rel] is not None:
            patched[rel] = hashlib.sha256(
                str(overrides[rel]).encode("utf-8")
            ).hexdigest()
    return patched


def _run_with(overrides: dict[str, str | None] | None, patch_digests: bool):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        write_repo(root, overrides)
        if patch_digests:
            with mock.patch.dict(
                check_rules.EXPECTED_GATE_DIGESTS, _patched_digests(overrides)
            ):
                return check_rules.run_checks(root)
        return check_rules.run_checks(root)


def rule_ids(overrides: dict[str, str | None] | None = None) -> set[str]:
    """Rule IDs with pinned-file digests updated for overrides.

    This ensures negative fixtures for pinned files exercise the actual pattern
    checks instead of passing only because the exact-byte digest differs.
    """
    return {v.rule for v in _run_with(overrides, True)}


def rule_ids_raw(overrides: dict[str, str | None] | None = None) -> set[str]:
    """Rule IDs without updating pinned digests (tests digest enforcement)."""
    return {v.rule for v in _run_with(overrides, False)}


def violations(
    overrides: dict[str, str | None] | None = None, *, patch_digests: bool = True
):
    return _run_with(overrides, patch_digests)


def messages(overrides: dict[str, str | None] | None = None) -> list[str]:
    return [v.render() for v in violations(overrides)]


class CheckRulesTests(unittest.TestCase):
    def test_clean_fixture_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_repo(root)
            violations = check_rules.run_checks(root)
            self.assertEqual([], [v.render() for v in violations])

    def test_r01_open_source_claim_is_rejected(self) -> None:
        self.assertIn(
            "R-01",
            rule_ids({"README.md": "# Mill\n\nWeft Factory is open source under MIT.\n"}),
        )

    def test_r01_open_source_claim_without_mit_is_rejected(self) -> None:
        self.assertIn(
            "R-01",
            rule_ids({"README.md": "# Mill\n\nThe mill is an open-source project.\n"}),
        )

    def test_r01_negated_source_available_wording_passes(self) -> None:
        self.assertNotIn(
            "R-01",
            rule_ids(
                {
                    "README.md": (
                        "# Weft Factory\n\nWeft Factory is source-available, not open source, "
                        "under FSL-1.1-ALv2.\n"
                    )
                }
            ),
        )

    def test_r01_missing_license_is_rejected(self) -> None:
        self.assertIn("R-01", rule_ids({"LICENSE.md": "All rights reserved.\n"}))

    def test_r02_missing_spdx_is_rejected(self) -> None:
        self.assertIn(
            "R-02",
            rule_ids({"scripts/gates.sh": "#!/usr/bin/env bash\nset -euo pipefail\n"}),
        )

    def test_r03_secret_literal_is_rejected(self) -> None:
        fake_key = "sk-ant-" + "A" * 24
        self.assertIn("R-03", rule_ids({"src/slots.blood": SPDX + f'const K: str = "{fake_key}"\n'}))

    def test_r03_private_key_is_rejected(self) -> None:
        fake_pem = "-----BEGIN " + "PRIVATE KEY-----\n"
        self.assertIn("R-03", rule_ids({"docs/process/lessons.md": fake_pem}))

    def test_r03_stripe_like_key_is_rejected(self) -> None:
        fake = "sk_" + "live_" + "A" * 24
        self.assertIn("R-03", rule_ids({"docs/process/lessons.md": f"key {fake}\n"}))

    def test_r03_generic_credential_assignment_is_rejected(self) -> None:
        fake = "API_KEY = '" + "B" * 20 + "'"
        self.assertIn("R-03", rule_ids({"docs/process/lessons.md": fake + "\n"}))

    def test_r04_bad_blood_version_is_rejected(self) -> None:
        self.assertIn("R-04", rule_ids({".blood-version": "latest\n"}))

    def test_r04_non_blood_source_is_rejected(self) -> None:
        self.assertIn("R-04", rule_ids({"src/logic.py": "# SPDX-License-Identifier: FSL-1.1-ALv2\n"}))

    def test_r04_missing_verify_lock_is_rejected(self) -> None:
        self.assertIn("R-04", rule_ids({"package.lock": None}))

    def test_r04_unpinned_installer_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            f"          BLOOD_INSTALLER_SHA256: {INSTALLER_SHA}\n", ""
        )
        self.assertIn("R-04", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r04_unverified_installer_is_rejected(self) -> None:
        bad = WORKFLOW.replace('echo "$BLOOD_INSTALLER_SHA256  $installer" | sha256sum -c -\n', "")
        self.assertIn("R-04", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r04_commented_out_checksum_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            '          echo "$BLOOD_INSTALLER_SHA256  $installer" | sha256sum -c -\n',
            '          # echo "$BLOOD_INSTALLER_SHA256  $installer" | sha256sum -c -\n',
        )
        self.assertIn("R-04", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r04_piped_installer_is_rejected(self) -> None:
        bad = (
            WORKFLOW.replace(
                '          curl -fsSL https://blood-lang.org/install.sh -o "$installer"\n', ""
            ).replace('          sh "$installer" --version "$version"\n', "")
            + "      - run: curl -fsSL https://blood-lang.org/install.sh | sh\n"
        )
        self.assertIn("R-04", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r05_sqlite_is_rejected(self) -> None:
        self.assertIn(
            "R-05",
            rule_ids(
                {
                    "package.blood": (
                        SPDX + 'Package {\n    name: "mill"\n}\n// sqlite\n'
                    )
                }
            ),
        )

    def test_r06_removed_gate_command_is_rejected(self) -> None:
        self.assertIn(
            "R-06",
            rule_ids(
                {
                    "scripts/gates-blood.sh": (
                        "#!/usr/bin/env bash\n"
                        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
                        "set -euo pipefail\n"
                        "blood check\n"
                        "blood lint\n"
                    )
                }
            ),
        )

    def test_r06_changed_shebang_is_rejected_by_exact_bytes(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "#!/usr/bin/env bash\n", "#!/usr/bin/env true\n"
        )
        self.assertIn("R-06", rule_ids_raw({"scripts/gates-blood.sh": bad}))
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_changed_shebang_to_syntax_check_mode_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "#!/usr/bin/env bash\n", "#!/bin/bash -n\n"
        )
        self.assertIn("R-06", rule_ids_raw({"scripts/gates-blood.sh": bad}))
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_comment_edit_is_rejected_by_exact_bytes(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"] + "# harmless comment\n"
        self.assertIn("R-06", rule_ids_raw({"scripts/gates-blood.sh": bad}))

    def test_r06_hidden_line_separator_is_rejected(self) -> None:
        for sep in ("\u2028", "\u2029", "\x0c", "\x0b"):
            with self.subTest(sep=repr(sep)):
                bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
                    "blood test --frozen\n",
                    "# x" + sep + "blood test --frozen\n",
                )
                self.assertIn("R-06", rule_ids_raw({"scripts/gates-blood.sh": bad}))
                self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_lone_carriage_return_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood test --frozen\n",
            "# x\rblood test --frozen\n",
        )
        self.assertIn("R-06", rule_ids_raw({"scripts/gates-blood.sh": bad}))
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_workflow_indentation_change_is_rejected_by_exact_bytes(self) -> None:
        bad = WORKFLOW.replace("  push:\n    branches: [main]\n", "  pull_request:\n    push:\n      branches: [main]\n")
        # Ensure actual indentation mutation differs from original.
        bad = WORKFLOW.replace(
            "  pull_request:\n  push:\n    branches: [main]\n",
            "  pull_request:\n    push:\n      branches: [main]\n",
        )
        self.assertNotEqual(WORKFLOW, bad)
        self.assertIn("R-06", rule_ids_raw({".github/workflows/ci.yml": bad}))

    def test_r06_or_exit_zero_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "blood check || exit 0\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_build_or_exit_zero_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            'blood build -o "$tmp/mill"\n', 'blood build -o "$tmp/mill" || exit 0\n'
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_missing_pipefail_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace("set -euo pipefail\n", "")
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_unrun_test_file_is_rejected(self) -> None:
        self.assertIn(
            "R-06",
            rule_ids(
                {"scripts/ci/test_extra.py": "# SPDX-License-Identifier: FSL-1.1-ALv2\npass\n"}
            ),
        )

    def test_r06_missing_gate_self_tests_are_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-rules.sh"].replace(
            "python3 scripts/agents/test_merge_pr.py\n", ""
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-rules.sh": bad}))

    def test_r06_root_unittest_shadow_is_rejected(self) -> None:
        self.assertIn(
            "R-06",
            rule_ids({"unittest.py": "# SPDX-License-Identifier: FSL-1.1-ALv2\n"}),
        )

    def test_r06_root_unittest_package_shadow_is_rejected(self) -> None:
        self.assertIn(
            "R-06",
            rule_ids(
                {
                    "unittest/__init__.py": (
                        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
                    )
                }
            ),
        )

    def test_r06_or_operator_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "x=1 || x=2\nblood check\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_set_plus_u_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "set +u\nblood check\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_set_plus_o_errexit_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "set +o errexit\nblood check\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_true_and_exit_zero_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "true && exit 0\nblood check\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_gate_command_inside_if_false_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood test --frozen\n",
            "if false; then\n    blood test --frozen\nfi\n",
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_quoted_hash_does_not_hide_exit_zero(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "blood check\necho \" #\"; exit 0\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_backslash_continuation_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood test --frozen\n", "false && \\\nblood test --frozen\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_exec_true_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "exec true\nblood check\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_subshell_wrapped_command_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood test --frozen\n", "false && (\nblood test --frozen\n)\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_pinned_gate_lines_reject_extra_command(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "blood check\ntrue\n"
        )
        self.assertIn("R-06", rule_ids_raw({"scripts/gates-blood.sh": bad}))

    def test_r06_workflow_if_false_expression_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            "  rules:\n", "  rules:\n    if: ${{ false }}\n"
        )
        self.assertIn("R-06", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r06_workflow_quoted_if_false_expression_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            "  rules:\n", '  rules:\n    "if": ${{ false }}\n'
        )
        self.assertIn("R-06", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r06_exit_zero_with_comment_fake_exit_one_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "blood check\nexit 0 # exit 1\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_heredoc_hidden_command_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood test --frozen\n",
            "cat <<'EOF'\nblood test --frozen\nEOF\n",
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_brace_block_hidden_command_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood test --frozen\n",
            "false && {\nblood test --frozen\n}\n",
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_commented_out_gate_command_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood test --frozen", "# blood test --frozen"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_early_exit_zero_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates-blood.sh"].replace(
            "blood check\n", "blood check\nexit 0\n"
        )
        self.assertIn("R-06", rule_ids({"scripts/gates-blood.sh": bad}))

    def test_r06_gates_sh_missing_rules_gate_is_rejected(self) -> None:
        bad = MINIMAL_FILES["scripts/gates.sh"].replace('"$here/gates-rules.sh"\n', "")
        self.assertIn("R-06", rule_ids({"scripts/gates.sh": bad}))

    def test_r06_commented_out_workflow_gate_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            "        run: ./scripts/gates-rules.sh\n",
            "        run: \"# ./scripts/gates-rules.sh\"\n",
        )
        self.assertIn("R-06", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r06_weakened_workflow_is_rejected(self) -> None:
        workflow = WORKFLOW + "    continue-on-error: true\n"
        self.assertIn("R-06", rule_ids({".github/workflows/ci.yml": workflow}))

    def test_r07_write_permissions_and_secrets_are_rejected(self) -> None:
        write = WORKFLOW.replace("contents: read", "contents: write")
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": write}))
        with_secret = WORKFLOW.replace(
            "./scripts/gates-rules.sh", "./scripts/gates-rules.sh ${{ secrets.TOKEN }}"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": with_secret}))
        with_bracket_secret = WORKFLOW.replace(
            "./scripts/gates-rules.sh", "./scripts/gates-rules.sh ${{ secrets['TOKEN'] }}"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": with_bracket_secret}))

    def test_r07_job_level_permissions_are_rejected(self) -> None:
        bad = WORKFLOW.replace(
            "    runs-on: ubuntu-latest\n",
            "    runs-on: ubuntu-latest\n    permissions: write-all\n",
            1,
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r07_tojson_secrets_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            "./scripts/gates-rules.sh", "./scripts/gates-rules.sh ${{ toJSON(secrets) }}"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r07_secrets_inherit_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            "  rules:\n", "  rules:\n    secrets: inherit\n"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r07_quoted_write_permission_is_rejected(self) -> None:
        bad = WORKFLOW.replace("  contents: read\n", '  contents: read\n  actions: "write"\n')
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r07_quoted_unpinned_checkout_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            f"actions/checkout@{CHECKOUT_SHA}", '\"actions/checkout@v7\"'
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r07_pull_request_target_is_rejected(self) -> None:
        bad = WORKFLOW.replace("  pull_request:\n", "  pull_request_target:\n")
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r07_second_workflow_with_write_is_rejected(self) -> None:
        extra = (
            "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
            "name: Extra\n"
            "on: pull_request\n"
            "permissions: write-all\n"
            "jobs:\n"
            "  x:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo hi\n"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/extra.yml": extra}))

    def test_r07_unpinned_checkout_is_rejected(self) -> None:
        bad = WORKFLOW.replace(
            f"actions/checkout@{CHECKOUT_SHA}", "actions/checkout@v4"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r07_missing_persist_credentials_false_is_rejected(self) -> None:
        bad = WORKFLOW.replace("          persist-credentials: false\n", "")
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r08_missing_verify_file_is_rejected(self) -> None:
        self.assertIn("R-08", rule_ids({"src/slots_verify.blood": None}))

    def test_r09_assert_ok_on_verdict_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace(
            "let assert verify.Proof.Proved { .. } = sp.try_explore(.{ name: \"x\" }).verdict",
            "sp.try_explore(.{ name: \"x\" }).verdict.assert_ok()",
        )
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_missing_proof_proved_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace(
            "verify.Proof.Proved", "verify.Proof.Sampled"
        )
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_commented_out_proof_assertion_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace(
            "let assert verify.Proof.Proved { .. } = sp.try_explore(.{ name: \"x\" }).verdict",
            "// let assert verify.Proof.Proved { .. } = sp.try_explore(.{ name: \"x\" }).verdict\n"
            "    let _p = sp.try_explore(.{ name: \"x\" }).verdict",
        )
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_missing_reach_tracker_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace("ReachTracker", "Nothing")
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_missing_reach_expectation_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace(
            '    rt.expect(.Sometimes, "x")\n', ""
        )
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_missing_reach_assertion_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace("    rt.assert_all()\n", "")
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_missing_mutation_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace(
            "verify.assert_all_break([verify.breaks(\"m\", .Proved { .. })])", ""
        )
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r10_agent_model_is_pinned(self) -> None:
        for rel, expected in (
            (".opencode/agents/reviewer.md", "console-anthropic/claude-opus-5-6"),
            (".opencode/agents/qa.md", "console-anthropic/claude-opus-5-6"),
            (".opencode/agents/merger.md", "console-anthropic/claude-sonnet-5-6"),
        ):
            with self.subTest(rel=rel):
                wrong = MINIMAL_FILES[rel].replace(expected, "opencode/free")
                self.assertIn("R-10", rule_ids({rel: wrong}))
                if expected != "console-anthropic/claude-sonnet-5-6":
                    old = MINIMAL_FILES[rel].replace(
                        expected, "console-anthropic/claude-sonnet-5-6"
                    )
                    self.assertIn("R-10", rule_ids({rel: old}))

    def test_r10_agents_must_cap_rounds_at_three(self) -> None:
        for rel in (".opencode/agents/reviewer.md", ".opencode/agents/qa.md"):
            with self.subTest(rel=rel):
                bad = MINIMAL_FILES[rel].replace("at most three rounds", "unlimited rounds")
                self.assertIn("R-10", rule_ids({rel: bad}))

    def test_r10_missing_merge_guard_is_rejected(self) -> None:
        self.assertIn("R-10", rule_ids({"scripts/agents/merge_pr.py": None}))

    def test_r10_merger_trailing_deny_overrides_allow(self) -> None:
        swapped = MERGER.replace(
            "  - action: shell\n"
            '    resource: "*"\n'
            "    effect: deny\n"
            "  - action: shell\n"
            '    resource: "python3 scripts/agents/merge_pr.py *"\n'
            "    effect: allow\n",
            "  - action: shell\n"
            '    resource: "python3 scripts/agents/merge_pr.py *"\n'
            "    effect: allow\n"
            "  - action: shell\n"
            '    resource: "*"\n'
            "    effect: deny\n",
        )
        self.assertIn("R-10", rule_ids({".opencode/agents/merger.md": swapped}))

    def test_r10_qa_cannot_edit_production_files(self) -> None:
        bad = QA.replace(
            "  - action: edit\n"
            '    resource: "*"\n'
            "    effect: deny\n",
            "",
        ).replace(
            "---\n",
            "  - action: edit\n"
            '    resource: "*"\n'
            "    effect: deny\n"
            "---\n",
            2,
        )
        self.assertIn("R-10", rule_ids({".opencode/agents/qa.md": bad}))

    def test_r10_merge_guard_must_enforce_needs_fix_and_rules_impact(self) -> None:
        guard = MINIMAL_FILES["scripts/agents/merge_pr.py"].replace(
            'BLOCKING_LABELS = ("needs-fix",)\n', ""
        )
        self.assertIn("R-10", rule_ids({"scripts/agents/merge_pr.py": guard}))
        guard2 = MINIMAL_FILES["scripts/agents/merge_pr.py"].replace(
            'RULES_IMPACT = "Rules impact:"\n', ""
        )
        self.assertIn("R-10", rule_ids({"scripts/agents/merge_pr.py": guard2}))

    def test_r10_required_postgres_ci_job_is_enforced(self) -> None:
        bad = WORKFLOW.replace("    name: postgres\n", "")
        self.assertIn("R-10", rule_ids({".github/workflows/ci.yml": bad}))

    def test_r10_required_postgres_ci_job_runs_integration_suites(self) -> None:
        for suite in (
            "postgres_schema.py",
            "postgres_store.py",
            "postgres_http.py",
            "postgres_budget_usage.py",
            "postgres_stripe_webhook.py",
            "postgres_auth.py",
            "postgres_checkout.py",
            "postgres_billing_portal.py",
            "postgres_console_read.py",
            "postgres_worker.py",
            "postgres_github_apps.py",
            "postgres_server_register.py",
        ):
            self.assertIn(f"python3 scripts/testing/{suite}", WORKFLOW)

    def test_r10_merge_guard_must_require_postgres_check(self) -> None:
        guard = MINIMAL_FILES["scripts/agents/merge_pr.py"].replace(
            'REQUIRED_CHECKS = ("blood", "rules", "postgres")\n',
            'REQUIRED_CHECKS = ("blood", "rules")\n',
        )
        self.assertIn("R-10", rule_ids({"scripts/agents/merge_pr.py": guard}))

    def test_r10_merge_guard_needs_regression_tests(self) -> None:
        bad = MINIMAL_FILES["scripts/agents/test_merge_pr.py"].replace(
            "test_needs_fix_label_blocks_merge", "test_removed"
        )
        self.assertIn("R-10", rule_ids({"scripts/agents/test_merge_pr.py": bad}))

    def test_r10_merge_guard_must_enforce_gate_file_owner_approval(self) -> None:
        removed_markers = (
            "PROTECTED_PATH_PATTERNS",
            "scripts/testing/**",
            "Owner approval for the protected gate-file change on",
            "OWNER_APPROVAL_LINE",
            "previous_filename",
            "changedFiles",
            "weftybot",
            "createdAt",
            "updatedAt",
            "created_at",
            "updated_at",
            "issues/{number}/comments",
            "author_association",
            "includesCreatedEdit",
            "collaborators",
            "OWNER_LOGINS",
            "hkd987",
            "cannot self-approve",
            "stale/conflicting owner-approval",
        )
        for marker in removed_markers:
            with self.subTest(marker=marker):
                guard = MINIMAL_FILES["scripts/agents/merge_pr.py"].replace(marker, "removed")
                self.assertIn("R-10", rule_ids({"scripts/agents/merge_pr.py": guard}))

    def test_r10_merge_guard_needs_gate_approval_regression_tests(self) -> None:
        for test_name in (
            "test_protected_file_without_owner_approval_blocks",
            "test_owner_approval_on_current_head_passes",
            "test_stale_owner_approval_blocks",
            "test_owner_approval_from_bot_login_blocks",
            "test_owner_approval_from_untrusted_author_blocks",
            "test_truncated_file_list_fails_closed",
            "test_multiple_protected_files_and_rename_delete",
            "test_merge_guard_itself_is_protected",
            "test_owner_approval_refusal_suffixes_block",
            "test_owner_approval_indented_or_quoted_blocks",
            "test_edited_owner_approval_comment_blocks",
            "test_owner_approval_requires_write_permission",
            "test_stale_approval_with_current_review_blocks",
            "test_missing_changed_files_count_fails_closed",
            "test_testing_scripts_are_protected",
            "test_fetch_state_permission_failure_fails_closed",
            "test_fetch_state_permission_403_fails_closed",
            "test_real_github_rest_comment_shape_end_to_end_allows_owner_authored_pr",
            "test_real_rest_comment_edit_updated_at_later_blocks_end_to_end",
            "test_stale_approval_comment_blocks_later_head_until_deleted",
            "test_owner_admin_self_approval_with_member_association_end_to_end",
            "test_non_owner_member_self_approval_blocks",
            "test_non_admin_owner_login_self_approval_blocks",
            "test_fetch_state_non_object_comment_entry_fails_closed",
            "test_rest_untrusted_author_with_rest_shape_blocks",
        ):
            with self.subTest(test_name=test_name):
                bad = MINIMAL_FILES["scripts/agents/test_merge_pr.py"].replace(
                    test_name, "test_removed"
                )
                self.assertIn("R-10", rule_ids({"scripts/agents/test_merge_pr.py": bad}))

    def test_r12_rules_doc_must_define_all_rule_ids(self) -> None:
        self.assertIn("R-12", rule_ids({"RULES.md": "# Rules\n"}))

    def test_r15_notices_must_name_reused_webhook_plugins(self) -> None:
        for plugin in (
            "`Weftsh/opencode-github-triggers`",
            "`Weftsh/opencode-slack-notify`",
        ):
            with self.subTest(plugin=plugin):
                bad = MINIMAL_FILES["THIRD-PARTY-NOTICES.md"].replace(
                    plugin, "removed-plugin"
                )
                self.assertIn("R-15", rule_ids({"THIRD-PARTY-NOTICES.md": bad}))

    def test_r15_rules_row_deleted_but_mentioned_in_prose_is_rejected(self) -> None:
        bad = RULES_MD.replace("| R-15 | rule | checker |", "R-15 is mentioned in prose.")
        self.assertIn("R-12", rule_ids({"RULES.md": bad}))


if __name__ == "__main__":
    unittest.main()
