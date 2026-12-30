---
id: CTX-SECURITY
status: active
summary: Task packet for identity, approvals, secrets and PostHog signing.
requirements: [PRD-11, PRD-12, PRD-18, PRD-20, PRD-34, PRD-36]
depends_on: [TRD-08, TRD-10, INV-SECURITY]
---

# Context: security and identity

## Read

1. [`AGENTS.md`](../../AGENTS.md)
2. [`docs/trd/08-identity-and-security.md`](../trd/08-identity-and-security.md)
3. [`docs/invariants/security.md`](../invariants/security.md)
4. [`docs/adr/0008-gate-file-human-approval.md`](../adr/0008-gate-file-human-approval.md)
5. [`docs/adr/0007-posthog-signing.md`](../adr/0007-posthog-signing.md) when touching PostHog intake

## Non-negotiables

- Five distinct GitHub role apps; hosted uses Weft-published apps, self-host uses Manifest-created apps. Private keys in KMS/envelope-encrypted storage, never workers.
- Token minting bound to leased job + repo + role + TTL. Worker cannot request arbitrary tokens.
- Gate-file PRs need human approval on current head; bot approvals and stale approvals never count; enforced in `merge.py`.
- No secret values in git, control plane, job payload, logs, prompts or tests. Worker secret store is the only holder. Optional `REVIEW_TOKEN`/`QA_TOKEN` stay broker-side in the worker secret store and post matching review/QA comments via a scoped endpoint; raw tokens never enter sandboxes or control plane, and configured token identities never count as human gate approval (`PRD-36`, `INV-SEC-5`).
- No consumer OAuth flows or token storage/proxying; acceptance scan must pass.
- PostHog receiver: verify HMAC + timestamp with AWS-LC, reject old/wrong-project/oversized, `202` without model, no raw payload persistence. Confirm HMAC support; fallback to secret header + server-side fetch.
- No hand-written crypto; use `crypto.awslc` / `tls.awslc` or external TLS termination.

## Surface

- Role app config, token broker, approval parser (`merge.py`), protected path list.
- Worker secret store, injection planner, log scrubber (defense in depth).
- PostHog webhook receiver and signing-mode config.
- Acceptance scans for consumer tokens and metadata-only console.

## Commands

```sh
./scripts/gates.sh   # runs blood check, blood lint, blood test --frozen and the rule checks
```

## Done when

- INV-SEC-*, INV-GATE-1 and INV-PH-1 have model/contract-test evidence.
- Negative tests for forged/stale webhook, bot approval, stale approval, cross-repo token request and secret-in-log pass.
