# ADR-0010: First-party code in Blood with formal verification gates

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-35
- **Invariants:** INV-VERIFY-1

## Context

We want unusual confidence in the control plane's state machines, budget enforcement, dedupe, routing and security rules. Blood (`anomalyco/blood`, MIT) offers typed effects, ownership memory safety, property tests and `pkg/verify` model checking. It is early pre-alpha, has known ownership-checker gaps, no backward compatibility before 1.0, and its pure-Blood crypto/TLS is unaudited.

## Decision

- All first-party logic is Blood, pinned to an exact compiler version with committed `package.lock`. Upgrades are separate PRs rerunning the full verification suite.
- Imported packages are preferred; non-Blood code is limited to stateless SDK bridges with no domain logic. A stateful or policy-bearing bridge must either move to Blood or receive a machine-checked TLA+/Alloy spec plus conformance tests.
- No hand-written crypto/TLS: use `crypto.awslc` / `tls.awslc` (AWS-LC wrappers) or terminate TLS at Caddy/nginx/Cloudflare; pure-Blood crypto is test-only.
- Critical invariants in `docs/invariants/` need `pkg/verify` models reaching `.Proved`, `ReachTracker` anti-vacuity, `verify.breaks` mutation checks and conformance to code. `.Bounded`/`.Sampled`/`.Unknown` do not pass. Property tests cover pure functions. Contracts are runtime checks, not proofs.
- CI gates: `blood check`, `blood lint`, `blood test --frozen` plus proofs, mutation and seeded properties.
- The OS sandbox remains the security boundary; Blood memory safety is defense in depth and imported native libraries are trusted.

## Consequences

- Blood pre-alpha risk is contained by pinning, a small verified core, an M0 spike and clear bridge boundaries.
- Contributors must write Blood and update invariant/proof evidence with behavior changes.
- Verification effort is concentrated on high-value invariants, not every line.
