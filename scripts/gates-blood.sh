#!/usr/bin/env bash
# SPDX-License-Identifier: FSL-1.1-ALv2
set -euo pipefail

if [ -d "$HOME/.blood/bin" ]; then
    export PATH="$HOME/.blood/bin:$PATH"
fi

expected="$(tr -d '[:space:]' < .blood-version)"
if ! actual="$(blood -V 2>&1)"; then
    echo "blood is not runnable: $actual" >&2
    exit 1
fi
case "$actual" in
    *"$expected"*) ;;
    *)
        echo "blood version mismatch: expected $expected, got '$actual'" >&2
        exit 1
        ;;
esac

blood pkg fetch
blood check
blood lint
blood test --frozen

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
blood build -o "$tmp/mill"
out="$("$tmp/mill")"
want="weft-mill slots=3 sample_free_after_release=3"
if [ "$out" != "$want" ]; then
    echo "smoke failed: expected '$want', got '$out'" >&2
    exit 1
fi
echo "ok: smoke ($out)"
