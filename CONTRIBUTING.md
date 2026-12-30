# Contributing

Weft Factory (`Weftsh/mill`) is source-available under `FSL-1.1-ALv2`.

Before contributing, read:

1. [`AGENTS.md`](AGENTS.md)
2. [`docs/INDEX.md`](docs/INDEX.md)
3. The context packet for the area you are changing in [`docs/context/`](docs/context/README.md)

## Pull requests

- Keep changes scoped to one context packet and its invariants.
- Update the canonical doc, invariant catalog and traceability table in the same PR when behavior changes.
- Add or update the Blood `pkg/verify` model or property tests for any changed invariant.
- Update `docs/STATUS.md` when a milestone or open question changes.
- Do not claim a proof or test passed unless you ran it and the verdict was `.Proved` or the test passed.
- By contributing, you agree your contribution is licensed under `FSL-1.1-ALv2`. Preserve third-party license notices for imported code.

## Security

Do not open a public issue for a vulnerability. Follow [`SECURITY.md`](SECURITY.md).
