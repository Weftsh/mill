# Contributing

Weft Factory (`Weftsh/mill`) is source-available under `FSL-1.1-ALv2`.

Before contributing, read:

1. [`AGENTS.md`](AGENTS.md) and [`RULES.md`](RULES.md)
2. [`docs/INDEX.md`](docs/INDEX.md)
3. The context packet for the area you are changing in [`docs/context/`](docs/context/README.md)
4. [`docs/process/agent-workflow.md`](docs/process/agent-workflow.md)

## Pull requests

- Branch from `main`, commit early and in small scoped commits, and never push directly to `main`.
- Keep changes scoped to one context packet and its invariants.
- Update the canonical doc, invariant catalog and traceability table in the same PR when behavior changes.
- Add or update the Blood `pkg/verify` model or property tests for any changed invariant.
- Update `docs/STATUS.md` when a milestone or open question changes.
- Run `./scripts/gates.sh`; do not claim a proof or test passed unless you ran it and the verdict was `.Proved` or the test passed.
- A Muse Ember 1.1 reviewer and a separate Hy4.1 flash QA agent check the PR; a separate merger agent lands it only through `scripts/agents/merge_pr.py --merge` after CI is green and both PASS verdicts match the head commit.
- When a correction repeats or a mistake takes more than two tries to solve, add a lesson to [`docs/process/lessons.md`](docs/process/lessons.md) and a rule/check to [`RULES.md`](RULES.md).
- By contributing, you agree your contribution is licensed under `FSL-1.1-ALv2`. Preserve third-party license notices for imported code.

## Security

Do not open a public issue for a vulnerability. Follow [`SECURITY.md`](SECURITY.md).
