---
id: CTX-CONTROL-PLANE
status: active
summary: Task packet for control-plane work.
requirements: [PRD-4, PRD-5, PRD-7, PRD-10, PRD-29]
depends_on: [TRD-03, INV-CONTROL-PLANE]
---

# Context: control plane

## Read

1. [`AGENTS.md`](../../AGENTS.md)
2. [`docs/trd/03-control-plane.md`](../trd/03-control-plane.md)
3. [`docs/invariants/control-plane.md`](../invariants/control-plane.md)
4. Relevant requirement rows in [`docs/prd/09-requirements.md`](../prd/09-requirements.md)

## Non-negotiables

- Postgres only (`ADR-0009`); no SQLite path.
- Metadata only (`ADR-0001`): no transcript/diff/log/session content in Postgres, API responses, logs or analytics. Source views are live proxied with `no-store`.
- Job transitions + outbox commit in one transaction; dashboards notified after commit.
- `stop-all` exact rules, `hold` skipped, `urgent` first; script stages are not model-routed.
- Every query filters by `workspace_id`; project queries filter by authorized `project_id`.
- Blood only; proof/model evidence for INV-JOB-*, INV-META-*, INV-USAGE-* changes.

## Surface

- Tables and migrations: `workspace`, `project`, `project_repo`, `repository`, `server`, `job`, `job_attempt`, `delivery`, `lease`, `outbox`, `job_usage`, `failover_event`, `provider_cooldown`, `posthog_*`, `release`, `server_release`, `repo_environment_meta`, `setup_run_meta`, `workspace_billing`, `stripe_webhook_event`, and auth metadata `console_user`, `console_login_nonce`, `console_login_session`, `workspace_member`.
- Endpoints: webhooks (GitHub/PostHog/Slack), GitHub OAuth console auth (`/auth/github/*`, `/auth/logout`), metadata-only console API (`/api/me`, `/api/workspaces`, `/api/workspaces/{id}/projects|jobs|servers|usage|overview|billing|members`; owner-only member `PATCH`/`DELETE`; owner/admin `PUT` `.../intake/stage|models`), hosted Blood-rendered console pages (`/`, `/workspaces`, `/w/{id}/...`, `/billing*`, `/assets/console.*`; `ADR-0020`), live source proxy, worker WebSocket/leases, admin controls.

## Commands

```sh
./scripts/gates.sh   # runs blood check, blood lint, blood test --frozen and the rule checks
```

## Done when

- Changed invariants have models/properties that pass (`.Proved` where required) and mutation checks catch mutants.
- Acceptance scan for metadata-only passes.
- `docs/INDEX.md`, `docs/STATUS.md` and `docs/TRACEABILITY.md` updated if scope changed.
