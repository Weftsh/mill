---
id: INV-SECURITY
status: active
summary: Sandbox, secret, token, consumer-subscription and gate-file-approval invariants.
requirements: [PRD-11, PRD-12, PRD-18, PRD-30, PRD-34]
depends_on: [ADR-0002, ADR-0008, TRD-04, TRD-08]
---

# Security invariants

| ID | Invariant | Kind | Target | Status |
|---|---|---|---|---|
| INV-SEC-1 | Every stage run, tool call, setup/startup script and local CLI executes inside a fresh per-job sandbox with no host credential files, no host container socket, no cloud metadata route and an egress allowlist; destroying the sandbox destroys its per-job credentials. | M + T | sandbox lifecycle model; container escape/credential-read tests | planned |
| INV-SEC-2 | Model keys, wallet/API secrets and local CLI credentials never exist in the sandbox environment or filesystem except as broker-issued per-job tokens; the broker forwards only providers/models on the leased job's chain and meters every call. | M + T | broker scope model; secret-scan tests | planned |
| INV-SEC-3 | The control plane mints a GitHub token only for `(leased job, repo, role)` within TTL; a worker cannot obtain a token for another repo, role, workspace or tenant; role identities are distinct apps. | M + T | token-broker model; adversarial API tests | planned |
| INV-SEC-4 | No control-plane endpoint, DB field, API schema, log or UI accepts, stores, relays or refreshes consumer OAuth tokens; no consumer OAuth flow is exposed. | T | acceptance scan over DB/API/logs/UI | planned |
| INV-GATE-1 | `merge.py` refuses to merge a PR touching any protected gate path unless the current head has an approving review from a non-bot collaborator with write access; bot approvals and stale approvals on earlier commits do not count; new commits dismiss approval. | M + T | merge-gate model; GitHub fixture tests | core decision model proved in `src/gate_verify.blood`; GitHub fixture tests and `merge.py` wiring pending |

## Notes

- Protected paths listed in `trd/08-identity-and-security.md`. The protected-path list and approval parser are Blood with property tests.
- Scrubbers are defense in depth; the model checks that secrets are never placed in persisted fields, not that arbitrary user scripts cannot print what they are given.
- A plain HTTP 403 for missing permission is a credential-health failure, not a quota cooldown (see `INV-ROUTE-3`).
