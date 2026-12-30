#!/usr/bin/env bash
# SPDX-License-Identifier: FSL-1.1-ALv2
set -euo pipefail

if [ -z "${WEFT_REVIEW_GH_TOKEN:-}" ]; then
    echo "WEFT_REVIEW_GH_TOKEN is not set; reviewer/QA must use the dedicated agent GitHub account token" >&2
    exit 1
fi
GH_TOKEN="$WEFT_REVIEW_GH_TOKEN" exec gh "$@"
