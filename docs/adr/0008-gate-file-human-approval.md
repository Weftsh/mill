# ADR-0008: Gate files require human approval on the current head

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-11, PRD-34
- **Invariants:** INV-GATE-1

## Context

A Builder opens PRs. If a PR can change `.github/workflows`, `merge.py`, `factory-check.sh`, CODEOWNERS or gate command config, the factory could weaken its own review/merge/security checks and then merge with bot verdicts. Branch protection alone does not catch a check script edited by the same automated workflow.

## Decision

Merger refuses to merge a PR that changes any protected gate path without an approving review from a human collaborator with write access on the **current head**. Bot approvals (including Weft agents, configured optional `REVIEW_TOKEN`/`QA_TOKEN` automation identities and owner automations) never count; the adapter marks those configured identity IDs as non-human (`is_bot`). New commits dismiss approval. Protected paths: `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**` (including `merge.py`, `factory-check.sh`, `render.py`), security/gate commands in `factory.json` (`GATES`, `STACK_UP`, `WALK` gates), label/workflow config, release manifest files and owner-marked paths. The rule is enforced in `merge.py`; a PR weakening the rule is itself a gate-file change. Environment profile files also follow ADR-0011 (no secrets to unapproved PR heads).

## Implementation status (Weftsh/mill)

- `src/gate.blood` / `src/gate_verify.blood` provide the proved decision core (`INV-GATE-1` finite model with `ReachTracker` and `verify.breaks` mutants; no new `.Proved` model is claimed for the adapter).
- `scripts/agents/merge_pr.py` deterministically enforces the rule for this repository. Its compile-time `PROTECTED_PATH_PATTERNS` covers `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**`, `factory.json`, `RULES.md`, `.opencode/agents/**`, `scripts/ci/**`, `scripts/agents/**` (including `merge_pr.py` itself), `scripts/gates*.sh`, `src/gate.blood`, `src/gate_verify.blood`, and owner-marked label/release config (`labels.yml`, `.github/labels.yml`, `release/**`, `release-manifest.json`). PR files come from all paginated GitHub API pages; renames match current and `previous_filename`, deletes count, and unavailable/malformed/truncated lists fail closed.
- Approval on the exact current head is either a GitHub `APPROVED` review from a trusted non-bot `OWNER`/`MEMBER`/`COLLABORATOR` or, because GitHub blocks owner self-approval when the PR author is owner `hkd987`, a comment whose first non-empty line is `Owner approval for the protected gate-file change on \`<full 40-hex head SHA>\`` (optional trailing period or short explanation). Logins ending `[bot]` or marked bot, `weftybot`/configured automation identities, untrusted authors, malformed/quoted/mid-text comments, stale heads, duplicate current-head approvals and conflicting newer stale approvals or current-head `CHANGES_REQUESTED` reviews fail closed. `scripts/agents/test_merge_pr.py` covers these cases; `scripts/ci/check_rules.py` enforces the markers and required regression tests. A PR weakening the guard is itself a protected change requiring owner approval.

## Consequences

- Humans must review gate changes; routine Builder PRs merge unchanged.
- `merge.py` needs a machine-checkable list of protected paths and an approval parser that excludes bots, configured review/QA automation identities and stale approvals. The control plane keeps a non-secret registry of current and rotated Review/QA identity IDs; if the registry or identity lookup is unavailable, the gate fails closed.
- Invariant `INV-GATE-1` is model-checked: no merge of protected-path change without a valid human approval on current head. The repository guard adapter is regression-tested; the control-plane identity-registry/`merge.py` factory adapter remains pending.
- Branch rules requiring CI and the factory check plus CODEOWNERS are still recommended defense in depth.
