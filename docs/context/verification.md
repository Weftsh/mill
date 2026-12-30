---
id: CTX-VERIFICATION
status: active
summary: Task packet for Blood implementation, pkg/verify models, property tests and proof evidence.
requirements: [PRD-35]
depends_on: [TRD-13, ADR-0010, INV-README]
---

# Context: Blood and verification

## Read

1. [`AGENTS.md`](../../AGENTS.md)
2. [`docs/trd/13-verification-policy.md`](../trd/13-verification-policy.md)
3. [`docs/invariants/README.md`](../invariants/README.md) and the invariant file for your area
4. [`docs/adr/0010-blood-and-formal-verification.md`](../adr/0010-blood-and-formal-verification.md)

## Non-negotiables

- First-party logic in Blood; pin compiler version and `package.lock`; check `blood pkg search` / `blood map` before writing helpers.
- Non-Blood code only as stateless imported SDK bridge with no domain logic; otherwise Blood or machine-checked TLA+/Alloy spec plus conformance tests.
- No hand-written crypto/TLS; use `crypto.awslc` / `tls.awslc` or external TLS termination.
- Critical invariants: `pkg/verify` model → `.Proved`; `ReachTracker` anti-vacuity; `verify.breaks` mutation caught; conformance ties model to code.
- `.Bounded`, `.Sampled`, `.Unknown` do not pass. Contracts (`requires`/`ensures`) are runtime checks, not proofs.
- Pure functions: property tests with shrinking and `replay:` / `regress:` tokens.
- Domain structure: `needs {}` pure functions, effects injected; typed IDs; enums; integer/decimal money; `std.SecureMap` for untrusted keys.
- Never weaken or skip a gate.

## Workflow

1. Read invariant row and its requirement link.
2. Write/adjust the pure transition or function in Blood.
3. Update `pkg/verify` model, ReachTracker expectations and a mutant.
4. Add/refresh property and contract tests.
5. Run the gates; record command + verdict in the PR verification matrix.
6. Update invariant status, `TRACEABILITY.md`, `STATUS.md` if needed.

## Commands

```sh
./scripts/gates.sh   # runs blood check, blood lint, blood test --frozen and the rule checks
```

## Done when

- Required proofs reach `.Proved` with mutation checks, properties pass with stored replay tokens, and the verification matrix is complete.
