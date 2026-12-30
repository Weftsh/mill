#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-ALv2
"""Self-tests for check_rules.py: the clean fixture passes and each rule can fail."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_rules  # noqa: E402

SPDX = "// SPDX-License-Identifier: FSL-1.1-ALv2\n"

MINIMAL_FILES = {
    ".blood-version": "0.0.28\n",
    "README.md": (
        "# Weft Factory\n\nSource-available under FSL-1.1-ALv2. Weft Factory is not open source. "
        "Never describe this repository as open source.\n"
    ),
    "LICENSE.md": "FSL-1.1-ALv2\n",
    "RULES.md": "# Rules\n\nR-01 source-available, not open source.\n",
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
        + "    verify.assert_all_break([verify.breaks(\"m\", .Proved { .. })])\n"
        + "}\n"
    ),
    ".github/workflows/ci.yml": (
        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
        "name: CI\n"
        "on:\n"
        "  pull_request:\n"
        "  push:\n"
        "    branches: [main]\n"
        "permissions:\n"
        "  contents: read\n"
        "jobs:\n"
        "  blood:\n"
        "    name: blood\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: |\n"
        "          version=$(cat .blood-version)\n"
        "          ./scripts/gates-blood.sh\n"
        "  rules:\n"
        "    name: rules\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: ./scripts/gates-rules.sh\n"
    ),
    "scripts/gates-blood.sh": (
        "#!/usr/bin/env bash\n"
        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
        "set -euo pipefail\n"
        "blood check\n"
        "blood lint\n"
        "blood test --frozen\n"
    ),
    "scripts/gates-rules.sh": (
        "#!/usr/bin/env bash\n"
        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
        "set -euo pipefail\n"
        "python3 scripts/ci/check_rules.py\n"
    ),
    "scripts/agents/merge_pr.py": (
        "# SPDX-License-Identifier: FSL-1.1-ALv2\n"
        'REQUIRED_CHECKS = ("blood", "rules")\n'
    ),
    "scripts/agents/test_merge_pr.py": "# SPDX-License-Identifier: FSL-1.1-ALv2\n",
    ".opencode/agents/reviewer.md": (
        "---\n"
        "description: Reviews pull requests\n"
        "mode: subagent\n"
        "model: console-anthropic/claude-sonnet-5-6\n"
        "---\n"
    ),
    ".opencode/agents/qa.md": (
        "---\n"
        "description: Tests pull requests\n"
        "mode: subagent\n"
        "model: console-anthropic/claude-sonnet-5-6\n"
        "---\n"
    ),
    ".opencode/agents/merger.md": (
        "---\n"
        "description: Merges pull requests\n"
        "mode: subagent\n"
        "model: console-anthropic/claude-sonnet-5-6\n"
        "---\n"
    ),
    "docs/process/agent-workflow.md": "# Agent workflow\n",
    "docs/process/lessons.md": "# Lessons\n",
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


def rule_ids(overrides: dict[str, str | None] | None = None) -> set[str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        write_repo(root, overrides)
        return {v.rule for v in check_rules.run_checks(root)}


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

    def test_r04_bad_blood_version_is_rejected(self) -> None:
        self.assertIn("R-04", rule_ids({".blood-version": "latest\n"}))

    def test_r04_non_blood_source_is_rejected(self) -> None:
        self.assertIn("R-04", rule_ids({"src/logic.py": "# SPDX-License-Identifier: FSL-1.1-ALv2\n"}))

    def test_r04_missing_verify_lock_is_rejected(self) -> None:
        self.assertIn("R-04", rule_ids({"package.lock": None}))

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

    def test_r06_weakened_workflow_is_rejected(self) -> None:
        workflow = MINIMAL_FILES[".github/workflows/ci.yml"] + "    continue-on-error: true\n"
        self.assertIn("R-06", rule_ids({".github/workflows/ci.yml": workflow}))

    def test_r07_write_permissions_and_secrets_are_rejected(self) -> None:
        write = MINIMAL_FILES[".github/workflows/ci.yml"].replace(
            "contents: read", "contents: write"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": write}))
        with_secret = MINIMAL_FILES[".github/workflows/ci.yml"].replace(
            "./scripts/gates-rules.sh", "./scripts/gates-rules.sh ${{ secrets.TOKEN }}"
        )
        self.assertIn("R-07", rule_ids({".github/workflows/ci.yml": with_secret}))

    def test_r08_missing_verify_file_is_rejected(self) -> None:
        self.assertIn("R-08", rule_ids({"src/slots_verify.blood": None}))

    def test_r09_assert_ok_on_verdict_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace(
            "let assert verify.Proof.Proved { .. } = sp.try_explore(.{ name: \"x\" }).verdict",
            "sp.try_explore(.{ name: \"x\" }).verdict.assert_ok()",
        )
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_missing_reach_tracker_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace("ReachTracker", "Nothing")
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r09_missing_mutation_is_rejected(self) -> None:
        text = MINIMAL_FILES["src/slots_verify.blood"].replace(
            "verify.assert_all_break([verify.breaks(\"m\", .Proved { .. })])", ""
        )
        self.assertIn("R-09", rule_ids({"src/slots_verify.blood": text}))

    def test_r10_agent_model_is_pinned(self) -> None:
        wrong = MINIMAL_FILES[".opencode/agents/reviewer.md"].replace(
            "console-anthropic/claude-sonnet-5-6", "opencode/free"
        )
        self.assertIn("R-10", rule_ids({".opencode/agents/reviewer.md": wrong}))

    def test_r10_missing_merge_guard_is_rejected(self) -> None:
        self.assertIn("R-10", rule_ids({"scripts/agents/merge_pr.py": None}))


if __name__ == "__main__":
    unittest.main()
