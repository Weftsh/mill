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

Implementation has started (Blood `0.0.28`). See [`docs/STATUS.md`](docs/STATUS.md) for the current slices and pending work.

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

## Verification

Run the local gates (Blood check/lint/test/build smoke plus rule and tooling checks; no local Postgres required):

```sh
./scripts/gates.sh
```

CI runs the `blood`, `rules` and `postgres` jobs on every pull request and push to `main`. The `postgres` job uses an ephemeral `postgres:16` service container with CI-only trust auth (no production secrets) and runs all five integration suites against it:

```sh
WEFT_TEST_DATABASE_URL='<local-postgres-url>' python3 scripts/testing/postgres_schema.py
WEFT_TEST_DATABASE_URL='<local-postgres-url>' python3 scripts/testing/postgres_store.py
WEFT_TEST_DATABASE_URL='<local-postgres-url>' python3 scripts/testing/postgres_http.py
WEFT_TEST_DATABASE_URL='<local-postgres-url>' python3 scripts/testing/postgres_budget_usage.py
WEFT_TEST_DATABASE_URL='<local-postgres-url>' python3 scripts/testing/postgres_stripe_webhook.py
```

Each script creates and drops its own temporary schema; credentials stay in the environment and output is redacted.

## Local control-plane HTTP service

The minimal Blood control-plane HTTP service slice (`mill.http_service.main`) exposes `GET /healthz`, authenticated `POST /api/job-hook` (configurable via `WEFT_HOOK_PATH`, default `/api/job-hook`) and authenticated metadata-only `GET /api/jobs`. It binds `127.0.0.1` only, accepts only loopback Postgres hosts (`localhost`/`127.0.0.1`/`::1`; non-loopback URLs fail closed), and is local/dev HTTP; terminate TLS at Caddy/nginx/Cloudflare in production (no hand-written TLS). Configure it with env only (`FACTORY_HOOK_TOKEN`, `WEFT_HOOK_WORKSPACE_ID`, `WEFT_HOOK_PROJECT_ID`, `WEFT_HOOK_REPO_ID`, `WEFT_HOOK_REPO`, `WEFT_DATABASE_URL`, optional `WEFT_DATABASE_SCHEMA`, `WEFT_HTTP_PORT` default `8787`):

```sh
WEFT_DATABASE_URL='<local-postgres-url>' FACTORY_HOOK_TOKEN='<test-token>' \
WEFT_HOOK_WORKSPACE_ID=ws_a WEFT_HOOK_PROJECT_ID=proj_a \
WEFT_HOOK_REPO_ID=repo_a WEFT_HOOK_REPO=Weftsh/mill \
blood run mill.http_service.main
```

Local integration test (needs a disposable local Postgres; credentials stay in env and output is redacted):

```sh
WEFT_TEST_DATABASE_URL='<local-postgres-url>' python3 scripts/testing/postgres_http.py
```

See [`docs/trd/03-control-plane.md`](docs/trd/03-control-plane.md) for the security boundary, routes, status mapping and pending production hardening.

## Local budget/usage persistence test

The transactional budget/usage Postgres slice (`src/ledger_store.blood`, migration `db/migrations/0003_budget_usage.sql`) persists budget periods/reservations and the usage ledger matching `src/usage.blood` semantics. Local integration test (needs a disposable local Postgres; credentials stay in env and output is redacted):

```sh
WEFT_TEST_DATABASE_URL='<local-postgres-url>' python3 scripts/testing/postgres_budget_usage.py
```

See [`docs/trd/11-projects-usage-budgets.md`](docs/trd/11-projects-usage-budgets.md) for the table/pure-contract mapping.

## Licensing

Weft Factory is **source-available** under the Functional Source License 1.1, ALv2 future license (`FSL-1.1-ALv2`), the same license as the larger Weft codebase. It is not OSI-certified open source; each release converts to Apache 2.0 two years after release. Imported components remain under their own licenses; see [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md).

Weft is not made by or affiliated with the OpenCode team.
