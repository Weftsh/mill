---
id: TRD-13
status: active
summary: Blood language boundary, formal verification standard, anti-vacuity, mutation checks and CI gates.
requirements: [PRD-35]
depends_on: [ADR-0010]
---

# TRD: Verification and language policy

Blood is early pre-alpha, has known ownership-checker gaps, has no backward compatibility before 1.0, and its pure-Blood crypto/TLS is unaudited. The policy therefore pins it, bounds it, and does not rely on it as the sandbox.

## Language boundary

- **All first-party logic is Blood.** Pin the exact compiler version and commit `package.lock`; upgrades are separate PRs that rerun the full verification suite. Check `blood pkg search` / `blood map` before writing helpers; import a proven package when one fits.
- **Non-Blood code** is allowed only for stateless imported SDK bridges with no domain logic (for example Stripe, PostHog, Slack, GitHub SDK wiring) and for imported runtime/container/plugin tooling (OpenCode, `Weftsh/opencode-github-triggers` as a pinned external trigger engine, `Weftsh/opencode-slack-notify` as a pinned session-notification plugin). A first-party bridge that gains state, policy, pricing, routing, retry logic or approval rules must move into Blood or receive a machine-checked spec (TLA+/Alloy) plus conformance tests. Weft Factory's queue, lease, budget, slot, routing, dedupe and secret policy stay in Blood/control plane; imported plugin bookkeeping and HTTP listener behavior are external assumptions covered by contract tests. Document each dependency in `THIRD-PARTY-NOTICES.md` and an ADR if significant.
- **Crypto/TLS:** never hand-write. Use `crypto.awslc` / `tls.awslc` (audited AWS-LC wrappers) or terminate TLS at Caddy/nginx/Cloudflare. Blood's pure-Blood crypto/TLS is test-only. Verify signatures/HMAC via the audited backend.
- **HTML/rendering boundary:** hosted metadata views are server-rendered HTML in Blood using the pure pinned `pkg/html` package directly (`html.strict` templates/escapers, `html.Attrs`, `html.Url.parse_local`, sealed `html.Css`/`html.Js`), with only fixed program-controlled CSS/JS assets and no Node/Vite/React build chain (`ADR-0020`). Database/API metadata is never passed to raw-trusted HTML sinks and is sanitized/escaped in strict contexts; rendering tests are contract/integration tests (escaping, CSP/headers, owner-only controls, asset/JS API constraints) and do not claim a `.Proved` model.
- **Blood safety is defense in depth.** The per-job OS sandbox, cgroups, namespaces, egress allowlist and credential broker are the security boundary (`ADR-0002`). Imported native code (`allow_ffi`, container runtime, AWS-LC) is trusted and outside Blood's checks.

## Verification standard

1. **Invariant catalog first.** Every critical behavior has an `INV-*` entry in `docs/invariants/`. Every requirement maps to design and invariants in `docs/TRACEABILITY.md`.
2. **Model checking with `pkg/verify`.** State machines and concurrent protocols get finite-state `Model<S, A>` specs with `explore`, `liveness`, `conform`/`linearizable` where applicable. Critical invariants must reach `.Proved`. `.Bounded`, `.Sampled` and `.Unknown` do not pass a gate.
3. **Anti-vacuity.** Use `verify.ReachTracker` expectations (`.Always`, `.Sometimes`, `.Reachable`) and fail if expected states/actions are unreachable.
4. **Mutation checks.** Use `verify.breaks` / `verify.assert_all_break` (or equivalent) with deliberately broken mutants for each critical invariant so the proof is shown to catch violations. Record mutants alongside the spec.
5. **Property-based tests.** Pure functions use seed-based `verify.property` / `verify.check` with shrinking and stored `replay:` / `regress:` tokens: routing, cost math, price tables, slot math, dedupe keys, redaction, env expansion, config merge, cache key, checksum/signature verification wrappers.
6. **Contracts are not proofs.** `requires`/`ensures` are runtime checks; never describe them as proofs.
7. **Conformance.** Each proof model is tied to implementation by `conform` or explicit trace tests; code and model change in the same PR.
8. **Structure for verification.** Pure domain functions with `needs {}`; effects injected via `provide`; typed IDs (`WorkspaceId`, `ProjectId`, `RepoId`); enums for states; integer micro-USD or decimal money (no floats); `std.SecureMap` for untrusted keys; explicit transition functions.

## Required models (initial)

- Job/lease lifecycle, dedupe and idempotent transitions (`invariants/control-plane.md`).
- Budget reservation/reconcile with concurrent jobs, soft/hard pauses, retries and failover; invariant that no path dispatches past a hard cap beyond bounded in-flight reservations.
- Slot accounting: capacity from totals minus reserves, occupancy conservation, lease/expire/complete, capacity drop no-kill.
- Routing determinism and override preservation; failover tries each chain entry once; spillover opt-in.
- Environment lifecycle: no `running` before prepare/healthcheck; unapproved PR-head profile never gets secrets; cache isolation.
- Update rollback and server hold; merge gate approval rule.
- Evidence rules: gate files require human approval on current head; bot approvals ignored.

## External boundaries

GitHub, PostHog, Stripe, Slack, OpenCode and local CLIs are external. Model *our* assumptions: at-least-once webhooks, duplicate deliveries, worker crash mid-lease, stale heartbeats, partition during failover, provider 429/403 quota. Back them with contract tests against fakes and sandboxed live tests. Do not claim proofs about vendor behavior.

## CI finish gates

Run and keep current (`scripts/gates.sh` is canonical and each context packet repeats it):

```sh
./scripts/gates.sh   # blood check, blood lint, blood test --frozen, rule + tooling checks
```

CI must also run proof targets, mutation checks, seeded property runs and contract tests. A PR includes a short verification matrix: changed invariant → spec/model → command run → verdict. Never weaken, skip or delete a gate to pass. Report `.Proved` only when the command ran and returned it.

## Toolchain and upgrade risk

Pin Blood by exact version; pin imported packages by lockfile/hash. Before adopting a compiler upgrade or new native dependency, run the full proof, mutation and contract suite in a dedicated PR. Track Blood's ownership gaps; if safe code crashes or corrupts memory, report privately and add a regression test.
