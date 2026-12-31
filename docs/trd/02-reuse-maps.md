---
id: TRD-02
status: active
summary: OpenCode reuse map, software-factory reuse map and T3 Code patterns borrowed.
requirements: [PRD-1, PRD-15, PRD-16]
depends_on: [TRD-01]
---

# TRD: Reuse maps and borrowed patterns

## OpenCode reuse map

Checked against `anomalyco/opencode` v2.7.0 and OpenCode docs; `sst/opencode` redirects there. Pin by image digest.

The worker adapter (`ADR-0030`) pins the v2.7.0 release binary by SHA-256 in `sandbox/Dockerfile` and calls `opencode serve` on sandbox loopback with `docker exec` and `curl`; it does not use `@opencode/client`.

| Need | OpenCode piece | Use in Weft Factory |
|---|---|---|
| Headless server | `opencode serve`; image `ghcr.io/anomalyco/opencode:<digest>` | One process per worker on localhost; per-worker random password, never a fixed shared password |
| Health | `GET /api/info` | Readiness and version check |
| Job checkout | `GET`, `POST`, `DELETE /api/worktree`; `POST /api/worktree/refresh`; `opencode run --worktree` | One worktree per job, removed at end |
| Sessions | `POST /api/session`, `/prompt`, `/model`, `/agent`, `/interrupt`; `POST /api/experimental/session/{id}/wait` | Start a stage with its prompt and model, wait, interrupt on timeout |
| Live output | `GET /api/event`; `GET /api/session/{id}/message`; session log | Live proxy to console; never persisted by control plane |
| Diffs | `GET /api/session/{id}/diff`; `GET /api/vcs/diff` | Live proxy only; show what a run changed |
| Headless permissions | permission rules: allow, deny, ask (unmatched means ask) | Only allow or deny in factory configs, so runs never wait. Not a security boundary |
| Hard denies | policies: binary, never prompt, only tighten | Deny pushes to main, secret files, unapproved providers; defense in depth |
| Providers and keys | `GET /api/provider`, `GET /api/model`, integration connect/key, `/api/credential` | Worker-side credential broker owns keys; sandbox never sees raw keys |
| Clients | `@opencode/client` (fetch), `@opencode/sdk` (in-process) | Worker calls the server through `@opencode/client` from imported bridge or Blood `http` |
| UI | Web UI served by the server; `@opencode/ui` components | Hosted metadata views are server-rendered HTML in Blood with a small vanilla JS asset (`ADR-0020`, `pkg/html`); reuse `@opencode/ui` only for future live-proxied transcript/diff source views |
| Extensions | `@opencode/plugin` | Factory plugin for stage context, start marks, guardrails |
| Schedules | `/api/experimental/automation` | Not used in v1; control plane owns cron |

## OpenCode webhook plugin reuse map

| Plugin (MIT, pin by commit) | Reuse | Do not rebuild |
|---|---|---|
| `Weftsh/opencode-github-triggers` v0.2.0 (`ed0ffbdbd35fc5b0fffaa3a46767d14405daa35b`) | GitHub label/`without`/stop rules, polling, optional signed webhook wake, run bookkeeping, worktree concurrency | GitHub label poller, label-rule engine, stop-label/bookkeeping, webhook wake listener (`ADR-0013`) |
| `Weftsh/opencode-slack-notify` v0.1.0 (`cf178e14a61a62fe3f9bbee6f8e8be7498df5612`) | Slack incoming-webhook session notifications, project/source filtering, per-webhook queue with spacing, bounded retry, URL redaction, Slack escaping/truncation | Slack session notifier queue/formatting/retry/redaction (`ADR-0013`) |

The plugin's built-in `jobHook` mode emits metadata-only triggers (deterministic delivery id, bearer env secret, retried on transient failures) to a Weft Factory control-plane hook that creates/reuses a Postgres job instead of starting a session directly, so leases/budgets/slots/sandbox still apply. Outbound Slack session notifications use `opencode-slack-notify`; it is one-way and does not send control-plane digests. `zenibako/opencode-webhooks` is V1-only and not adopted.

## software-factory reuse map

| Piece | Role |
|---|---|
| `agents/*.md` | The 16 stage prompts, unchanged in meaning |
| `render.py` and `factory.json` | Render prompts per repository; `factory.json` gains `stages`, `integrations.posthog`, `limits` and `environment` blocks read by the control plane as data, never substituted into prompt text |
| `scripts/labels.sh` | Seed labels on app and board repositories |
| `scripts/coordinator.py` | Decides what starts; one job per module; dry run without `--apply` |
| `scripts/merge.py` | Sole merge decision; refuses when in doubt; enforces gate-file approval rule (`ADR-0008`) |
| `claim.py`, `start-mark.sh`, `progress.sh`, `scorecard.py` | Claims, start marks, progress, scoreboard numbers |
| `examples/github/factory.yml` and `factory-check.sh` | Factory check requiring QA and Reviewer verdicts on the current head |

## Patterns borrowed from T3 Code

`pingdotgg/t3code` (MIT) gives one interface for coding agents on the user's own machines. These are design references; OpenCode remains the execution and UI foundation.

| Verified T3 Code pattern | Application in Weft Factory |
|---|---|
| Provider adapters: generic ACP plus dedicated `ProviderAdapter`s; providers report `usage_limit` with reset time; credentials isolated per provider instance | Put OpenCode, local Claude and local Codex behind one worker adapter interface: start, stream, cancel, usage, normalized errors. Isolate credentials per job and advertise capabilities such as image input |
| Durable orchestration: intent, events, projections, receipts and transactional outbox committed before notifying clients; per-thread ordering; hung provider cannot block stop/cleanup; state persisted | Commit job transitions and dispatch outbox rows together; notify dashboards after commit; preserve ordering per GitHub issue; keep cancellation and cleanup independent of a hung model process. State in Postgres (control plane), not SQLite |
| Worktrees and checkpoints: new worktree for isolation, checkpoints off the user's branch, diff by turn or against base | Save a job-local checkpoint before failover or cleanup, preserve unpushed work when a job fails, show run diffs by attempt and against base. One worktree per factory job |
| Thread navigation: search by title, branch, PR or message; active vs settled work | Group Runs by project; search by issue, branch, PR; active and needs-a-person first |

Weft Factory diverges from T3 Code: it is a headless 24/7 orchestrator driven by GitHub labels across multiple servers, with per-project budgets, plan limits and independent review/merge gates. T3 Code is primarily an interactive workspace, so Weft Factory keeps its own control-plane queue and non-interactive policies.
