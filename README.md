# Weft Factory

**Repository: `Weftsh/mill`** · Product: **Weft Factory**

Weft Factory turns the 16-agent factory that builds Weft into a reusable product. A team installs the GitHub App, picks repositories, connects a server it owns, chooses model providers and subscriptions, and switches stages on. The factory then carries issues through to merged, deployed and released code, and asks a person only when stuck.

- **Promise:** Pick the repos and turn it on.
- **Hosted price:** $5/month, 2 servers included, $3/month per extra server (prorated). Self-host is free.
- **Build rule:** Glue first — import proven open-source packages and write the minimum possible code.
- **Engine:** OpenCode 2.7.0 (MIT), reused and reskinned to Weft's visual craft.
- **Process:** The 16-agent label state machine from `Weftsh/software-factory` (MIT).
- **First-party logic:** Blood, with the verification standard in [`docs/trd/13-verification-policy.md`](docs/trd/13-verification-policy.md).

## Status

Documentation baseline. No implementation code yet. See [`docs/STATUS.md`](docs/STATUS.md).

## Read this first

| Need | Read |
|---|---|
| Map of every document | [`docs/INDEX.md`](docs/INDEX.md) |
| Working rules for agents and contributors | [`AGENTS.md`](AGENTS.md) |
| Product requirements | [`docs/prd/`](docs/prd/01-summary-and-goals.md) |
| Technical design | [`docs/trd/01-architecture.md`](docs/trd/01-architecture.md) |
| Agreed decisions | [`docs/adr/`](docs/adr/0001-metadata-only-console.md) |
| Invariants and verification targets | [`docs/invariants/README.md`](docs/invariants/README.md) |
| One-page task packets | [`docs/context/README.md`](docs/context/README.md) |

## Licensing

Weft Factory is **source-available** under the Functional Source License 1.1, ALv2 future license (`FSL-1.1-ALv2`), the same license as the larger Weft codebase. It is not OSI-certified open source; each release converts to Apache 2.0 two years after release. Imported components remain under their own licenses; see [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md).

Weft is not made by or affiliated with the OpenCode team.
