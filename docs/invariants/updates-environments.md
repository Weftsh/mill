---
id: INV-UPDATES-ENVIRONMENTS
status: active
summary: Update verification/rollback, environment profile lifecycle/trust/cache and verification-policy invariants.
requirements: [PRD-15, PRD-19, PRD-31, PRD-32, PRD-35]
depends_on: [TRD-05, TRD-09, ADR-0011]
---

# Update, environment and verification invariants

| ID | Invariant | Kind | Target | Status |
|---|---|---|---|---|
| INV-UPD-1 | No job starts on a release whose signature, file checksums, image digest or dry-run render did not verify; a failed health check restores the previous release and stops rollout; a server never jumps across an incompatible `min_compatible_version`. | M + T | release lifecycle model; signed-manifest tests | planned |
| INV-UPD-2 | Rollback drains the server, restores the previous worker/image/prompts/scripts/gates atomically and holds the server on it until the owner resumes; overrides and user credentials are unchanged; rollback is code-only (no destructive migration dependency). | M + T | rollback model; migration contract tests | planned |
| INV-ENV-1 | A job enters `running` only after its resolved profile's prepare, services and healthcheck succeed; profile failure yields `environment_failed` with no model call and no retry loop. | M | `src/env_verify.blood` (environment lifecycle model) | core model proved + implementation transition equivalence; 6 mutants caught; cancellation during setup has `Cancelled`/cleanup transition; worker/sandbox wiring pending |
| INV-ENV-2 | Every job has an explicit resolved profile (possibly empty); every referenced secret resolves or the job fails closed before lease/run; only secrets in the job's injection plan are present. | M + P | `src/env_verify.blood` (resolver/injection model + env expansion/redaction properties) | core model proved + implementation transition equivalence including exhaustive lease/run over every explored state for `resolve_state`/`lease_resolution`/`run_resolution` and `profile.secrets` injection gate; 5 mutants caught; property tests pass; worker secret store wiring pending |
| INV-ENV-3 | An unapproved PR-head profile change cannot resolve repo secrets, cannot write the shared prepare cache and cannot mutate default-branch state; effective trusted profile comes from the default branch until a human approves the change on the current head. | M | `src/env_verify.blood` (trust-gate model) | core model proved + implementation transition equivalence; 11 mutants caught including fork repo-secret, shared-cache, default-state and head-effective denial; state check uses independent human-review history ghost, never mutant flags; same-SHA flag-change regression test; GitHub approval adapter and worker enforcement pending |
| INV-ENV-4 | A prepare cache hit requires matching repo, tenant/workspace, profile hash, lockfile/base hash, architecture and worker image digest; job output never seeds a shared cache; no cross-tenant reuse. | M + P | `src/env_verify.blood` (cache-key model + cache-key property) | core model proved + implementation transition equivalence; 8 mutants caught; mismatch checks are unconditional over state; property test passes; cache persistence/worker wiring pending (`base_hash` must be full checked-out source-tree digest for the prepared tree, not just merge base) |
| INV-VERIFY-1 | Every critical invariant in this catalog has a `pkg/verify` model reaching `.Proved`, a reachability check that rejects vacuity, a mutant caught by the model, and a CI command recorded; `.Bounded`/`.Unknown` fail the gate. | T (meta) | CI verifier-suite check | planned |

## Notes

- Environment profile schema parsing, trust-gate decision, cache key and redaction are first-party Blood with models/property tests (`ADR-0010`, `ADR-0011`).
- Release verification wraps AWS-LC signature/HMAC primitives; tests use fixed vectors. Never hand-write crypto.
- Update signing key custody and canary promotion criteria remain open (`docs/STATUS.md`).
