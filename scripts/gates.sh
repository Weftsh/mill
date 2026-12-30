#!/usr/bin/env bash
# SPDX-License-Identifier: FSL-1.1-ALv2
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
"$here/gates-blood.sh"
"$here/gates-rules.sh"
