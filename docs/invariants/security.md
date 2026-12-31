---
id: INV-SECURITY
status: active
summary: Sandbox, secret, token, optional review/QA token, consumer-subscription and gate-file-approval invariants.
requirements: [PRD-11, PRD-12, PRD-18, PRD-30, PRD-34, PRD-36, PRD-38]
depends_on: [ADR-0002, ADR-0008, ADR-0015, TRD-04, TRD-08]
---

# Security invariants

| ID | Invariant | Kind | Target | Status |
|---|---|---|---|---|
| INV-SEC-1 | Every stage run, tool call, setup/startup script and local CLI executes inside a fresh per-job sandbox with no host credential files, no host container socket, no cloud metadata route and an egress allowlist; destroying the sandbox destroys its per-job credentials. | M + T | sandbox lifecycle model; container escape/credential-read tests | planned |
| INV-SEC-2 | Model keys, wallet/API secrets and local CLI credentials never exist in the sandbox environment or filesystem except as broker-issued per-job tokens; the broker forwards only providers/models on the leased job's chain and meters every call. | M + T | broker scope model; secret-scan tests | planned |
| INV-SEC-3 | The control plane mints a GitHub token only for `(leased job, repo, role)` within TTL; a worker cannot obtain a token for another repo, role, workspace or tenant; role identities are distinct apps. | M + T | token-broker model; adversarial API tests | core mint broker model proved in `src/broker_verify.blood` (stage→role and authenticated lease-holder binding); control-plane HTTP mint endpoint, worker credential transport, role-app→bot-account identity mapping and adversarial API tests pending |
| INV-SEC-4 | No control-plane endpoint, DB field, API schema, log or UI accepts, stores, relays or refreshes consumer OAuth tokens; no consumer OAuth flow is exposed. | T | acceptance scan over DB/API/logs/UI | partial: hosted console auth is GitHub OAuth App login only (`read:user`) with metadata-only digest/session tables and no consumer OAuth fields (`scripts/testing/postgres_auth.py`, `src/auth_verify.blood`, `src/auth_store_verify.blood`); session-authenticated metadata-only console read API (`src/console_read.blood`, `src/console_read_store.blood`, `scripts/testing/postgres_console_read.py` 54 checks) exposes no consumer OAuth flow/token fields; full UI/API/log acceptance scan and web UI/live source proxy pending |
| INV-SEC-5 | Optional `REVIEW_TOKEN`/`QA_TOKEN` values stay only in the worker secret store and worker-side review/comment broker: control plane stores configured status/secret refs, never values; raw tokens never enter sandboxes, job payloads, prompts, logs or git; broker posts only matching review/QA stage reviews/comments via a scoped grant; GitHub identity IDs are distinct from each other and owner/merge; configured token identities are non-human for gate approval (control plane keeps a non-secret current/rotated identity registry and fails closed if unavailable); absent tokens use role apps; invalid/expired configured tokens fail closed without owner fallback. | T | worker secret/config scan + broker contract tests + gate identity fixture | core token, scoped-grant (comment/review/label) and identity-registry models proved in `src/broker_verify.blood`; raw-token non-exposure and package-readable `SecretStore` caveat are enforced by types + direct tests, not model-proved; worker secret-store package/process isolation, GitHub identity/permission validation, role-app→bot-account mapping, registry persistence, HTTP transport and merge-gate adapter wiring pending |
| INV-GATE-1 | `merge.py` refuses to merge a PR touching any protected gate path unless the current head has an approving review from a non-bot collaborator with write access; bot approvals and stale approvals on earlier commits do not count; new commits dismiss approval; configured `REVIEW_TOKEN`/`QA_TOKEN` identities are treated as non-human. | M + T | merge-gate model; GitHub fixture tests | core decision model proved in `src/gate_verify.blood`; GitHub fixture tests and `merge.py` wiring pending |

## Notes

- Hosted console auth (`ADR-0015`) is GitHub OAuth App login only (no Claude/ChatGPT consumer OAuth): raw OAuth state/session tokens stay in HttpOnly cookies, Postgres stores only domain-separated HMAC-SHA256 digests (`console_login_nonce`, `console_login_session`), OAuth access tokens are transient for `/user` only and never stored/logged, and workspace APIs are membership-scoped metadata only. Contract/integration tests cover config/CSRF/replay/rotation/tenant isolation/metadata-only scans; no `.Proved` model is claimed and rate limiting, invites/member UI, SSO and account deletion remain pending.

- Protected paths listed in `trd/08-identity-and-security.md`. The protected-path list and approval parser are Blood with property tests.
- Scrubbers are defense in depth; the model checks that secrets are never placed in persisted fields, not that arbitrary user scripts cannot print what they are given.
- A plain HTTP 403 for missing permission is a credential-health failure, not a quota cooldown (see `INV-ROUTE-3`).
