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
- `scripts/agents/merge_pr.py` deterministically enforces the rule for this repository. Its compile-time `PROTECTED_PATH_PATTERNS` covers `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**`, `factory.json`, `RULES.md`, `.opencode/agents/**`, `scripts/ci/**`, `scripts/agents/**` (including `merge_pr.py` itself), `scripts/testing/**` (the required `postgres` suites), `scripts/gates*.sh`, `src/gate.blood`, `src/gate_verify.blood`, and owner-marked label/release config (`labels.yml`, `.github/labels.yml`, `release/**`, `release-manifest.json`). The `changedFiles` count is required; PR files come from all paginated GitHub API pages; renames match current and `previous_filename`, deletes count, duplicate/missing/inconsistent counts fail closed, and unavailable/malformed/truncated lists fail closed.
- Approval on the exact current head is either a GitHub `APPROVED` review from a trusted non-bot `OWNER`/`MEMBER`/`COLLABORATOR` with collaborator write/admin/maintain permission, or, because GitHub blocks owner self-approval when the PR author is owner `hkd987`, an unedited comment whose first non-empty line at column 0 is exactly `Owner approval for the protected gate-file change on \`<full 40-hex head SHA>\`` with only an optional single trailing period (explanations go on later lines; refusal/negation/withheld/revoked/do-not-merge text, indentation, quoting and any other suffix fail closed). Comments are fetched from the paginated GitHub REST issue-comments endpoint (`GET /repos/{owner}/{repo}/issues/{n}/comments?per_page=100`), which supplies real `created_at`/`updated_at`, `user` login/type and `author_association` (so `updated_at == created_at` succeeds and `updated_at > created_at` fails closed; `gh pr view --json comments` lacks `updated_at` and is not used). Collaborator permission is verified through GitHub (`/repos/{owner}/{repo}/collaborators/{login}/permission`) and lookup failures/403 fail closed; the merger/guard must run with a token that can read collaborator permissions (push/admin, e.g. owner `hkd987`), not the pull-only `weftybot` token. A stale approval comment blocks every later head until the owner deletes that comment. Logins ending `[bot]` or marked bot, `weftybot`/configured automation identities, untrusted authors, edited approval comments (`updatedAt`/`updated_at` differs from `createdAt`/`created_at` or `includesCreatedEdit`), PR-author self-approval by comment/review except `OWNER`, malformed/quoted/mid-text comments, stale heads (any stale approval comment blocks even alongside a current-head approval review), duplicate current-head approvals and conflicting current-head `CHANGES_REQUESTED` reviews fail closed. `scripts/agents/test_merge_pr.py` (111 tests) covers these cases; `scripts/ci/check_rules.py` enforces the markers and required regression tests. A PR weakening the guard is itself a protected change requiring owner approval.

## Consequences

- Humans must review gate changes; routine Builder PRs merge unchanged.
- `merge.py` needs a machine-checkable list of protected paths and an approval parser that excludes bots, configured review/QA automation identities and stale approvals. The control plane keeps a non-secret registry of current and rotated Review/QA identity IDs; if the registry or identity lookup is unavailable, the gate fails closed.
- Invariant `INV-GATE-1` is model-checked: no merge of protected-path change without a valid human approval on current head. The repository guard adapter is regression-tested; the control-plane identity-registry/`merge.py` factory adapter remains pending.
- Branch rules requiring CI and the factory check plus CODEOWNERS are still recommended defense in depth.
