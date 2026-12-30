---
id: CTX-README
status: active
summary: How to use one-page task packets to keep context small.
requirements: []
depends_on: [AGENTS]
---

# Context packets

Read [`AGENTS.md`](../../AGENTS.md), then pick **one** packet for your task. Each packet lists only the docs, invariants and constraints you need. Do not load the whole repo.

| Packet | Use when |
|---|---|
| [`control-plane.md`](control-plane.md) | Webhooks, queue, cron, labels, leases, dedupe, console metadata API |
| [`worker.md`](worker.md) | Worker connection, sandbox, credential broker, OpenCode/CLI adapters |
| [`routing-and-budgets.md`](routing-and-budgets.md) | Provider picker, routing, failover, spend ledger, budgets, slot sizing |
| [`security.md`](security.md) | GitHub App roles, tokens, secrets, gate files, PostHog signing, consumer boundary |
| [`environment-profiles.md`](environment-profiles.md) | prepare/start/healthcheck, env injection, caching, profile UI |
| [`updates.md`](updates.md) | Signed releases, canary/stable, delivery, rollback, migrations |
| [`verification.md`](verification.md) | Writing Blood, `pkg/verify` models, property tests, proof evidence |

If a task spans two packets, make two small commits/PRs rather than reading everything.
