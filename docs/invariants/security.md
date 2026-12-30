---
id: INV-SECURITY
status: active
summary: Sandbox, secret, token, optional review/QA token, consumer-subscription and gate-file-approval invariants.
requirements: [PRD-11, PRD-12, PRD-18, PRD-30, PRD-34, PRD-36]
depends_on: [ADR-0002, ADR-0008, TRD-04, TRD-08]
---

# Security invariants

| ID | Invariant | Kind | Target | Status |
|---|---|---|---|---|
| INV-SEC-1 | Every stage run, tool call, setup/startup script and local CLI executes inside a fresh per-job sandbox with no host credential files, no host container socket, no cloud metadata route and an egress allowlist; destroying the sandbox destroys its per-job credentials. | M + T | sandbox lifecycle model; container escape/credential-read tests | planned |
| INV-SEC-2 | Model keys, wallet/API secrets and local CLI credentials never exist in the sandbox environment or filesystem except as broker-issued per-job tokens; the broker forwards only providers/models on the leased job's chain and meters every call. | M + T | broker scope model; secret-scan tests | planned |
| INV-SEC-3 | The control plane mints a GitHub token only for `(leased job, repo, role)` within TTL; a worker cannot obtain a token for another repo, role, workspace or tenant; role identities are distinct apps. | M + T | token-broker model; adversarial API tests | core mint broker model proved in `src/broker_verify.blood`; control-plane HTTP mint endpoint, worker transport and adversarial API tests pending |
| INV-SEC-4 | No control-plane endpoint, DB field, API schema, log or UI accepts, stores, relays or refreshes consumer OAuth tokens; no consumer OAuth flow is exposed. | T | acceptance scan over DB/API/logs/UI | planned |
| INV-SEC-5 | Optional `REVIEW_TOKEN`/`QA_TOKEN` values stay only in the worker secret store and worker-side review/comment broker: control plane stores configured status/secret refs, never values; raw tokens never enter sandboxes, job payloads, prompts, logs or git; broker posts only matching review/QA stage reviews/comments via a scoped grant; GitHub identity IDs are distinct from each other and owner/merge; configured token identities are non-human for gate approval (control plane keeps a non-secret current/rotated identity registry and fails closed if unavailable); absent tokens use role apps; invalid/expired configured tokens fail closed without owner fallback. | T | worker secret/config scan + broker contract tests + gate identity fixture | core token and identity-registry models proved in `src/broker_verify.blood`; worker secret-store/KMS persistence, GitHub identity validation and HTTP broker transport, merge-gate adapter wiring, adversarial scans and GitHub identity fixture tests pending |
| INV-GATE-1 | `merge.py` refuses to merge a PR touching any protected gate path unless the current head has an approving review from a non-bot collaborator with write access; bot approvals and stale approvals on earlier commits do not count; new commits dismiss approval; configured `REVIEW_TOKEN`/`QA_TOKEN` identities are treated as non-human. | M + T | merge-gate model; GitHub fixture tests | core decision model proved in `src/gate_verify.blood`; GitHub fixture tests and `merge.py` wiring pending |

## Notes

- Protected paths listed in `trd/08-identity-and-security.md`. The protected-path list and approval parser are Blood with property tests.
- Scrubbers are defense in depth; the model checks that secrets are never placed in persisted fields, not that arbitrary user scripts cannot print what they are given.
- A plain HTTP 403 for missing permission is a credential-health failure, not a quota cooldown (see `INV-ROUTE-3`).
