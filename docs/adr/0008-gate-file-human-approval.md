# ADR-0008: Gate files require human approval on the current head

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-11, PRD-34
- **Invariants:** INV-GATE-1

## Context

A Builder opens PRs. If a PR can change `.github/workflows`, `merge.py`, `factory-check.sh`, CODEOWNERS or gate command config, the factory could weaken its own review/merge/security checks and then merge with bot verdicts. Branch protection alone does not catch a check script edited by the same automated workflow.

## Decision

Merger refuses to merge a PR that changes any protected gate path without an approving review from a human collaborator with write access on the **current head**. Bot approvals (including Weft agents, configured optional `REVIEW_TOKEN`/`QA_TOKEN` automation identities and owner automations) never count; the adapter marks those configured identity IDs as non-human (`is_bot`). New commits dismiss approval. Protected paths: `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**` (including `merge.py`, `factory-check.sh`, `render.py`), security/gate commands in `factory.json` (`GATES`, `STACK_UP`, `WALK` gates), label/workflow config, release manifest files and owner-marked paths. The rule is enforced in `merge.py`; a PR weakening the rule is itself a gate-file change. Environment profile files also follow ADR-0011 (no secrets to unapproved PR heads).

## Consequences

- Humans must review gate changes; routine Builder PRs merge unchanged.
- `merge.py` needs a machine-checkable list of protected paths and an approval parser that excludes bots, configured review/QA automation identities and stale approvals. The control plane keeps a non-secret registry of current and rotated Review/QA identity IDs; if the registry or identity lookup is unavailable, the gate fails closed.
- Invariant `INV-GATE-1` is model-checked: no merge of protected-path change without a valid human approval on current head.
- Branch rules requiring CI and the factory check plus CODEOWNERS are still recommended defense in depth.
