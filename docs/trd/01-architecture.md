---
id: TRD-01
status: active
summary: Glue-first constraint, import/reuse versus thin glue, component map and data flow.
requirements: [PRD-14, PRD-30, PRD-35]
depends_on: [ADR-0001, ADR-0002, ADR-0009, ADR-0010]
---

# TRD: Architecture and glue-first constraint

## Hard constraint: glue first

Always import and compose proven open-source packages instead of writing custom infrastructure. Weft Factory should be thin glue, and we write the minimum possible code.

Before writing custom infrastructure, check for a maintained library or an existing OpenCode or `software-factory` component. Any new custom component needs a written reason in its pull request explaining why an existing package does not fit. Check each dependency's license and pin its version. Anything first-party that is not imported is written in Blood (`ADR-0010`).

| Area | Import / reuse | Thin glue we write (Blood unless noted) |
|---|---|---|
| Agent runtime, worktrees, permissions, policies, SSE, transcript/diff UI | `anomalyco/opencode`: `opencode serve`, `@opencode/client`, `@opencode/ui`, `@opencode/plugin` | Glue 1: control plane — metadata, dedupe, job queue, leases, budgets, routing; hosted metadata console is Blood-rendered HTML + minimal JS (`ADR-0020`, `pkg/html`), with `@opencode/ui` deferred for live source views |
| 16 agent prompts, label state machine, coordinator and merge gates | `Weftsh/software-factory`: `agents/*.md`, `render.py`, `scripts/coordinator.py`, `scripts/merge.py`, `scripts/labels.sh`, `factory-check.sh` | Glue 2: routing — provider selection → routing matrix and fallback chains |
| GitHub App auth, short-lived tokens, webhook verification, GitHub triggers | `@octokit/app`, `@octokit/webhooks` (stateless SDK bridge); `Weftsh/opencode-github-triggers` v0.2.0 (MIT, commit `ed0ffbd`) for GitHub label poll, label rules and signed webhook wake (`ADR-0013`) | Glue 3: worker shim — outbound connection, slot sizing, sandbox lifecycle, `opencode serve` driver, local CLI adapters; thin job hook turns matched triggers into leased control-plane jobs instead of direct OpenCode sessions |
| Queue, cron, billing, PostHog, UI primitives | pg-boss on Postgres; Stripe SDK; PostHog SDK; `@opencode/ui`; shadcn/Tailwind only where `@opencode/ui` has no component; `Weftsh/opencode-slack-notify` v0.1.0 (MIT, commit `cf178e1`) for session-event Slack notifications (`ADR-0013`) | Glue 4: updates — signed bundles, delivery, rollback, override merge; metadata-only outbound payload filters |
| Crypto, TLS, verification | Blood `crypto.awslc` / `tls.awslc`, `pkg/verify`, `http`, `jwt`, `pg` | Glue 5: environment profiles — schema, resolver, trust gate, cache key, redaction |
| State machines and invariants | Blood `pkg/verify` | Glue 6: verification models and property tests |

Non-Blood code is limited to stateless SDK bridges with no domain logic. Secrets, state, routing, budgets and policy never live in a bridge.

## Component map

```
GitHub triggers (opencode-github-triggers + job hook)                         PostHog (errors, feedback, surveys)        Slack
        │ webhooks / API                         │ signed webhooks / API              ▲
        ▼                                        ▼                                   │
┌──────────────────────────────────────────────────────────────────────────────────┴──┐
│ Control plane (Blood; Postgres only)                                                  │
│ webhooks → dedupe → Postgres queue → leases     cron (coordinator, releaser, etc.)    │
│ metadata + config + usage + budgets + routing   console (metadata only; live proxy) │
│ release manifests + canary/stable records       KMS-backed role-app signing          │
└───────────────────────────────▲──────────────────────────────────────────────────────┘
                                │ outbound TLS WebSocket (worker-initiated)
┌───────────────────────────────┴──────────────────────────────────────────────────────┐
│ Worker on customer server (Blood shim + imported container runtime/OpenCode)         │
│ slot accounting · credential broker · environment profiles · release staging          │
│ per-job sandbox: OpenCode serve / local Claude CLI / local Codex CLI / tools         │
│ Postgres not required on worker; local state is durable (SQLite or files)             │
└──────────────────────────────────────────────────────────────────────────────────────┘
```

## Data flow

1. GitHub/PostHog webhook or cron creates a deduplicated job in Postgres.
2. A connected worker leases a job only if it fits free slots and provider/environment needs.
3. Control plane returns a job-scoped plan: stage prompt version, model chain, environment profile refs, secret references — never secret values.
4. Worker launches a per-job sandbox, runs `prepare`/`start`/healthcheck, then the stage through OpenCode or a local CLI adapter.
5. Worker streams metadata/events and usage to the control plane. Source views (transcript, diff, logs) are available only through a live worker proxy.
6. Worker reports outcome, usage and labels; control plane records usage, failover events, release version and next state.

## Boundaries

- Control plane holds no customer source code, transcripts, diffs, logs, model keys, consumer subscription tokens or secret values.
- Postgres is the only control-plane datastore and queue backend (`ADR-0009`). Self-host ships Postgres via Docker Compose.
- Worker local state must survive restart: cooldowns, staged releases, persisted checkpoints and job checkpoints.
- All agent execution happens on customer servers in per-job sandboxes (`ADR-0002`).
