---
id: TRD-03
status: active
summary: Webhook intake, cron, label rules, Postgres queue, dedupe, job states, leases and metadata-only console.
requirements: [PRD-4, PRD-5, PRD-10, PRD-29, PRD-24]
depends_on: [ADR-0001, ADR-0009, TRD-11]
---

# TRD: Control plane

The control plane is first-party Blood code with a Postgres database (`ADR-0009`). It stores **metadata only** (`ADR-0001`): no transcripts, diffs, logs, prompts-with-source, session content or secret values.

## Intake and scheduling

- GitHub label/webhook triggers use `Weftsh/opencode-github-triggers` (`ADR-0013`) wrapped by a thin job hook: the plugin polls labels, applies label/stop rules and its optional signed webhook listener only wakes the poller (`X-Hub-Signature-256` raw-body verification, 401 on bad signature, 5 MB cap 413, `ping` 200, `issues`/`pull_request` 202, other events/repos 202 ignored). In `jobHook` mode a matched rule POSTs a metadata-only trigger (deterministic delivery id, Authorization Bearer env secret) to the control-plane job hook, which idempotently creates/reuses one metadata-only Postgres job for the normal lease/budget/slot/sandbox path instead of starting an OpenCode session directly; retryable hook failures are retried on later polls with the same delivery id; a worker is started only from a leased job. The Blood control-plane job-hook receiver contract/state layer (`src/job_hook.blood`, `INV-JOB-4`) and its verified tests are implemented; the HTTP endpoint and Postgres persistence are still to be built. Webhook content is never trusted beyond signature and repository; polling recovers missed deliveries. Do not build a second GitHub label poller, label-rule engine or webhook wake path. Verify PostHog webhooks per `trd/10-posthog.md`. Slack session notifications use the one-way `opencode-slack-notify` plugin (`ADR-0013`) from a host-side notifier outside job sandboxes, with its incoming webhook URL only in that host environment; workers tag factory sessions with metadata `{ source: "opencode-github-triggers", repo, kind, number, sha }` so the source filter matches. Slack callbacks/interactive replies are not part of v1 and need a separate Slack app/bot.
- Map `labeled` events to stage jobs using the rules in `docs/setup.md` from `software-factory`.
- Cron: Coordinator hourly and after merges; Releaser, Release watcher, Gardener and Questions hourly; Error fixer hourly or by PostHog webhook; Scoreboard each morning. Cron lives in the control plane.
- A labeled filter sees all labels on the item, so the old state comes off first and the new one goes on last; filters keep their does-not-have parts.
- `stop-all` stops new work except Deploy watcher, Questions and Scoreboard; `hold` is skipped; `urgent` goes first.
- The coordinator keeps its pace of at most 10 issue starts an hour unless the owner raises it. The cap is visible in the dashboard and alerts when hit; never silent.
- Deterministic script stages are not model-routed; only model callers have chains (`ADR-0004`).

## Queue and dedupe

Postgres tables (metadata): `workspace`, `project`, `project_repo`, `repository`, `server`, `job`, `job_attempt`, `job_usage`, `delivery`, `lease`, `outbox`, `failover_event`, `provider_cooldown`, `job_checkpoint_meta`, `posthog_*` mappings, `release`, `server_release`, `repo_environment_meta`. Queue transport may use pg-boss or `SELECT … FOR UPDATE SKIP LOCKED`; only Postgres.

```
job_key = repo + ":" + kind(issue|pr|schedule) + ":" + number + ":" + stage + ":" + head_sha_or_schedule_slot
```

- Delivery IDs are stored and repeats ignored.
- A second job with the same `job_key` while one is queued or running is dropped.
- Job states: `queued`, `leased`, `running`, `succeeded`, `failed`, `timed_out`, `cancelled`, `skipped`, `environment_failed`.
- Job transitions and dispatch outbox rows commit in one transaction; dashboards are notified after commit. Ordering is preserved per GitHub issue.
- Leases expire if heartbeat stops (worker offline after 90 seconds); an expired lease returns the job to `queued` once, then the coordinator sweep catches the rest.

## Postgres schema prototype

`db/migrations/0001_control_plane.sql` defines the metadata-only schema (ADR-0001, ADR-0009) for the listed tables plus `posthog_project_mapping`, `posthog_issue_mapping` and `setup_run_meta`: tenant-scoped foreign keys (`workspace_id`, authorized `project_id`), unique `project_repo (workspace_id, repo_id)`, a partial unique index for one queued/leased/running job per `job_key`, `delivery` primary key on `delivery_id`, unique `job_usage (run_id, attempt, model)`, partial unique indexes for one active lease per job and one active server release per server, and transactional `outbox` rows. Money is `bigint` micro-USD; timestamps are `timestamptz`; token fields are configured booleans and secret-store refs only (no values); there are no transcript/diff/log/prompt/session-content columns. Migrations use expand/contract (TRD-09).

The local integration harness `scripts/testing/postgres_schema.py` requires `WEFT_TEST_DATABASE_URL`, creates a unique temporary schema, applies all migrations, verifies the table/column/metadata-only contract, partial indexes, idempotency, tenant foreign keys, lease rules and transactional job+outbox commit/rollback, then drops the temporary schema. It is not wired into `scripts/gates.sh` or CI yet because CI has no Postgres service; the live Postgres store/service layer and HTTP persistence remain pending. Run locally with `WEFT_TEST_DATABASE_URL` set to a disposable local Postgres connection URL: `python3 scripts/testing/postgres_schema.py`. The filename intentionally avoids the `test_*.py` gate-naming convention while the Postgres CI service is pending (R-06).

## Metadata-only console contract

- Console API returns metadata: project, repo, issue/PR, stage, model, provider, tokens, cost, durations, state, timestamps, error class, release version, failover events.
- Transcript, diff, log tail and session views are fetched through a live authenticated request proxied to the owning worker over its outbound connection. The control plane does not write the response body to disk, memory caches beyond the request, logs, analytics or error reports; it sets `Cache-Control: no-store`.
- If the worker is offline, the console shows metadata plus “source unavailable.”
- `job_checkpoint_meta` stores only location/size/hash on worker, never checkpoint contents.
- Acceptance test scans Postgres, API schemas, logs, backups and fixtures for transcript/diff/log/session content fields (`INV-META-1`).

## Data retention

Retention periods are metadata only and configurable; raw webhook bodies are not retained beyond request processing (event IDs and mapping keys are stored). Hosted fair-use retention limits are published before launch (`PRD-02`).

## Security boundaries

- Every query filters by `workspace_id`; every project-scoped query also filters by authorized `project_id`.
- Tokens are minted only for a leased job's repo, role and TTL; a worker cannot request a token for another repo, role or tenant.
- No endpoint accepts, stores, relays or refreshes consumer subscription tokens (`INV-SEC-4`).
