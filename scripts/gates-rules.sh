#!/usr/bin/env bash
# SPDX-License-Identifier: FSL-1.1-ALv2
set -euo pipefail

python3 scripts/ci/check_rules.py
python3 scripts/ci/test_check_rules.py
python3 scripts/agents/test_merge_pr.py
