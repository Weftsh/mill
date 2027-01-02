# AGENTS.md — mandatory first read

This repository is the canonical home of the Weft Factory plan and, in time, its implementation. Product name: **Weft Factory**. Repo: `Weftsh/mill`.

## Context budget

Do **not** read the whole repository. Work from small, linked documents:

1. Read this file and [`RULES.md`](RULES.md).
2. Open the one context packet in [`docs/context/`](docs/context/README.md) that matches your task.
3. Follow only the canonical docs and invariants that packet links to.
4. Use [`docs/INDEX.md`](docs/INDEX.md) when you need to find another document.

Every doc has YAML front matter with an `id`, `summary`, `requirements`, and `depends_on`. Prefer `rg`/grep by ID (`PRD-`, `TRD-`, `ADR-`, `INV-`) over broad reading.

## Source of truth

| Topic | Canonical location |
|---|---|
| Requirements | `docs/prd/09-requirements.md` |
| Product behavior | `docs/prd/` |
| Technical design | `docs/trd/` |
| Decisions | `docs/adr/` |
| Invariants and proof targets | `docs/invariants/` |
| Traceability | `docs/TRACEABILITY.md` |
| Current state | `docs/STATUS.md` |
| Task packets | `docs/context/` |

When documents disagree, the requirement ID and the latest ADR win. Fix the stale document in the same change.

## Non-negotiable rules

- **Source-available, not open source.** Weft Factory is licensed `FSL-1.1-ALv2` (see [`LICENSE.md`](LICENSE.md)). Never describe this repository or Weft Factory as “open source” or “MIT.” Only imported dependencies (for example `Weftsh/software-factory`, OpenCode, T3 Code) are described as MIT open source.
- **SPDX header** on new first-party source files: `SPDX-License-Identifier: FSL-1.1-ALv2`.
- **Console stores metadata only.** Transcripts, diffs, logs and session content are proxied live from the worker and are never persisted, cached, logged or sent to analytics. See `ADR-0001`.
- **Whole-runtime sandbox.** The entire stage runtime — OpenCode, local CLIs and every tool call — runs in a per-job sandbox. No host credential files. Model calls go through a worker-side credential broker. See `ADR-0002`, `INV-SEC-*`.
- **Postgres only.** No SQLite path, no second queue backend. See `ADR-0009`.
- **No hand-written cryptography or TLS.** Use `crypto.awslc` / `tls.awslc` (audited AWS-LC wrappers) or terminate TLS at Caddy/nginx/Cloudflare. Blood's pure-Blood crypto/TLS is unaudited and test-only.
- **No secret values** in git, control-plane storage, job payloads, logs, prompts, docs or test fixtures. Secrets stay on the worker and are referenced by name.
- **Gate files require human approval.** See `ADR-0008` and `INV-GATE-1`.
- **Environment profiles are untrusted code.** PR-head changes to setup/startup scripts never receive repo secrets until a human approves. See `ADR-0011`.
- **Budget and failover guarantees are not bypassable.** See `INV-BUDGET-*`.
- **Glue first: do not rebuild what exists.** Use MIT `Weftsh/opencode-github-triggers` (pinned) with a thin job hook for inbound GitHub label/webhook triggers; check for an existing MIT library/plugin before custom infrastructure and pin its version (`R-15`, `ADR-0013`). Outbound Slack session notifications use MIT `Weftsh/opencode-slack-notify` (pinned, incoming webhook URL from env); do not build a duplicate delivery stack. A custom component needs a written reason an existing package does not fit.

## Language and verification

- All first-party logic is written in **Blood**, pinned to an exact compiler version, with `package.lock` committed. Check `blood pkg search` and `blood map` before writing a helper.
- Imported SDKs that have no clean Blood package stay behind a **thin stateless bridge with no domain logic**. If state or policy appears in a bridge, move it into Blood or give it a machine-checked spec (TLA+/Alloy) plus conformance tests.
- State machines, budget math, routing, slot accounting, dedupe, environment resolution and redaction need a `pkg/verify` model or property tests as listed in `docs/invariants/`.
- Critical invariants must reach `.Proved`. `.Bounded`, `.Sampled` and `.Unknown` do not pass.
- `requires`/`ensures` are runtime checks, not proofs. Do not call them proofs.
- Anti-vacuity and mutation checks are required (`ReachTracker`, `verify.breaks`).
- Full policy: [`docs/trd/13-verification-policy.md`](docs/trd/13-verification-policy.md).

## Commands

Implementation has started (Blood `0.0.28`, slot core in `src/slots.blood`). The required finish gates are defined in `scripts/gates.sh` and run in CI (`blood`, `rules`):

```sh
./scripts/gates.sh
# equivalent to: blood check; blood lint; blood test --frozen; rule + tooling checks
```

Pull requests follow [`docs/process/agent-workflow.md`](docs/process/agent-workflow.md): The separate reviewer (`opencode-go/muse-ember-1.1`), QA (`opencode-go/hy4-flash`) and merger (`opencode-go/deepseek-v4.1-flash`) agents post verdicts naming the head commit; only `scripts/agents/merge_pr.py --merge` may merge, and only after required CI checks are green. Lessons that become rules go in [`RULES.md`](RULES.md) and [`docs/process/lessons.md`](docs/process/lessons.md).

Never weaken, skip or delete a verification gate to make a change pass. Do not report a proof as passing unless the command ran and the verdict was `.Proved`.

## Changing docs

- Keep files short enough to read in a small context window (target under roughly 250 lines).
- One canonical home per topic; link instead of duplicating.
- Update `docs/INDEX.md`, `docs/TRACEABILITY.md` and `docs/STATUS.md` when you add a doc, requirement, invariant or decision.
- New significant decision: add an ADR in `docs/adr/` using `NNNN-title.md`.
- New requirement: add a `PRD-n` row to `docs/prd/09-requirements.md`.
- New invariant: add an `INV-*` row to the right file in `docs/invariants/` and its target test/model in `docs/TRACEABILITY.md`.
