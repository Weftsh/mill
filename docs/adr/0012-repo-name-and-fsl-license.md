# ADR-0012: Repository name `Weftsh/mill` and FSL-1.1-ALv2 license

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-14
- **Invariants:** —

## Context

The product is Weft Factory. `Weftsh/software-factory` already holds the MIT 16-agent prompts, so a `weft-factory` name collides with that material and with the org's one-word naming (`weft`, `skein`, `spool`, `baste`). The larger Weft codebase (`Weftsh/weft`) uses FSL-1.1-ALv2 and the user requires the same license here rather than MIT.

## Decision

Create a new public repository `Weftsh/mill` as the home of Weft Factory (product name unchanged; a mill is where the weaving happens). License it under the Functional Source License 1.1, ALv2 Future License (`FSL-1.1-ALv2`), copying `LICENSE.md` from `Weftsh/weft` (`Copyright 2026 Weft`). Describe it as source-available, never OSI open source. Keep third-party MIT notices (`software-factory`, OpenCode, T3 Code, Blood) in `THIRD-PARTY-NOTICES.md`. First-party source files carry `SPDX-License-Identifier: FSL-1.1-ALv2`.

## Consequences

- README, repo description, PRD and docs say “source-available” for Weft Factory and “open source” only for imported MIT components.
- Self-host remains free for non-competing use; the Hosted $5 service is the commercial offering; each release converts to Apache 2.0 two years after release.
- Verify license compatibility of every new dependency against FSL distribution.
