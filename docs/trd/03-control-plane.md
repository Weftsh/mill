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

- GitHub label/webhook triggers use `Weftsh/opencode-github-triggers` (`ADR-0013`) wrapped by a thin job hook: the plugin polls labels, applies label/stop rules and its optional signed webhook listener only wakes the poller (`X-Hub-Signature-256` raw-body verification, 401 on bad signature, 5 MB cap 413, `ping` 200, `issues`/`pull_request` 202, other events/repos 202 ignored). In `jobHook` mode a matched rule POSTs a metadata-only trigger (deterministic delivery id, Authorization Bearer env secret) to the control-plane job hook, which idempotently creates/reuses one metadata-only Postgres job for the normal lease/budget/slot/sandbox path instead of starting an OpenCode session directly; retryable hook failures are retried on later polls with the same delivery id; a worker is started only from a leased job. The Blood control-plane job-hook receiver contract/state layer (`src/job_hook.blood`, `INV-JOB-4`), its verified tests and the transactional Postgres job/delivery/lease/outbox persistence slice (`src/store.blood`, see below) are implemented; the HTTP endpoint is still to be built. Webhook content is never trusted beyond signature and repository; polling recovers missed deliveries. Do not build a second GitHub label poller, label-rule engine or webhook wake path. Verify PostHog webhooks per `trd/10-posthog.md`. Slack session notifications use the one-way `opencode-slack-notify` plugin (`ADR-0013`) from a host-side notifier outside job sandboxes, with its incoming webhook URL only in that host environment; workers tag factory sessions with metadata `{ source: "opencode-github-triggers", repo, kind, number, sha }` so the source filter matches. Slack callbacks/interactive replies are not part of v1 and need a separate Slack app/bot.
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

`db/migrations/0001_control_plane.sql` defines the metadata-only schema (ADR-0001, ADR-0009) for the listed tables plus `posthog_project_mapping`, `posthog_issue_mapping` and `setup_run_meta`:

- Tenant isolation is enforced by composite `(workspace_id, ...)` foreign keys on tenant-scoped tables: `project_repo` to `(workspace_id, project_id)`/`(workspace_id, repo_id)`, job-linked rows (job attempts, usage ledger, leases, delivery links, failover events, checkpoints, setup runs) to the job's captured workspace/project/repo, and server references to `(workspace_id, server_id)`.
- Project ownership of a repository is enforced on new repo-scoped rows (`job`, `posthog_issue_mapping`, `repo_environment_meta`, `delivery`, and `setup_run_meta` without a job) by an insert/update trigger that requires the repository's current `project_repo` mapping and locks it `FOR SHARE` against a concurrent move. Rows bound to a historical job through `job_id` are exempt from the current-mapping check and validated by the composite job FK instead; deliveries with a repository require a project id.
- A repository can move projects by updating `project_repo.project_id`: existing `job`, `job_usage` and job-bound rows keep their captured `project_id` (historical attribution stable, `INV-USAGE-2`), while new repo-scoped rows must use the new mapping. Repository metadata rows (`repo_environment_meta`, `posthog_issue_mapping`, `setup_run_meta`) and job history are not cascade-deleted when a mapping row is removed.
- Uniqueness and queue constraints: partial unique index for one queued/leased/running job per `(workspace_id, job_key)`; `delivery` primary key `(workspace_id, delivery_id)` for idempotent intake; unique `job_usage (run_id, attempt, model)`; partial unique indexes for one active lease per job and one active server release per server; transactional `outbox` rows.
- Server capacity columns allow `leased_slots > total_slots` after a capacity drop (`INV-SLOT-2`); lease admission is an application/slot-policy check, not a database check, so existing jobs are not killed.
- Money is `bigint` micro-USD; timestamps are `timestamptz`; token fields are configured booleans and secret-store refs only (`*_ref`/`*_configured`), never token values; `model_credential_refs` holds refs metadata only.

The schema's column-name guard scans for transcript/diff/log/prompt/session-content column names and raw secret/credential value names (token, password, secret, api_key, webhook_secret, client_secret, credential(s), cookie, bearer, passphrase, client_key, signing_key, auth/authorization, etc.), allowing explicit `*_ref`/`*_refs`/`*_configured` metadata and token counters; a negative fixture proves detection. It is a naming guard, **not** a proof that no content or secret values are stored: JSONB fields such as `model_credential_refs`, `settings`, `metadata` and `payload` can hold arbitrary values, so the store layer must validate/allowlist JSONB metadata and reject secret values; a full data/API/log acceptance scan remains pending (`INV-META-1`).

The local integration harness `scripts/testing/postgres_schema.py` requires `WEFT_TEST_DATABASE_URL`, parses credentials into libpq `PG*` environment variables only (including passwords with unencoded `?`), never echoes URL/userinfo/query fragments or passwords in parse errors/errors/timeouts, rejects URL `options` and unsupported query parameters, sets `search_path` per session and asserts `current_schema()`, creates a unique temporary schema, applies all migrations, verifies the table/column/name-guard contract, composite tenant FKs with adversarial cross-workspace linkage, project ownership for repo-scoped rows (including repo-move historical exemption), partial indexes, idempotency, lease rules, capacity drop, repo-move history and transactional job+outbox commit/rollback, then drops the temporary schema. It is not wired into `scripts/gates.sh` or CI yet because CI has no Postgres service; budget reservation/reconciliation tables, JSONB value validation/redaction for other tables, the HTTP endpoint/service layer and CI Postgres service integration remain pending. Run locally with `WEFT_TEST_DATABASE_URL` set to a disposable local Postgres connection URL: `python3 scripts/testing/postgres_schema.py`. The filename intentionally avoids the `test_*.py` gate-naming convention while the Postgres CI service is pending (R-06).

## Postgres store slice (jobs, deliveries, leases, outbox)

`src/store.blood` implements the first transactional Postgres store slice over the `pkg/pg` Blood client (pinned to the Blood `v0.0.28` release in `package.lock`, with direct `crypto`/`tls` Blood dependencies for the `pg` connection service signature). `src/store_verify.blood` has offline tests for pure state/SQL-plan helpers, trigger/lease validation, typed outbox payload/ordering keys, schema-identifier validation and the invariant that every tenant SQL statement is a compile-time constant with positional parameters (`$n`) and a `workspace_id` filter; `src/store_it_verify.blood` keeps the integration driver testable under R-08 without a database.

- `connect`/`use_schema` parse the URL through `pg.Config.from_url`, connect with caller-provided crypto/TLS services, and select a validated schema via parameterized `set_config`; every mutating operation uses `pg.Conn.tx` (one transaction per operation) and `accept_trigger_in_tx` is exposed for callers/tests that already own a transaction.
- `accept_trigger` validates the metadata-only trigger and atomically resolves delivery dedupe and active `job_key` uniqueness to `Created` / `Existing` / `Conflict` / `Rejected`, recording the delivery and (only on creation) inserting the `job` and `job.queued` outbox row in the same transaction. A workspace-scoped advisory transaction lock serializes duplicate delivery IDs; the partial unique active-job index plus `ON CONFLICT DO NOTHING` resolves concurrent different-delivery conflicts. Every query filters by `workspace_id`/`project_id` and accepts parameters only.
- `acquire_lease`, `start_lease`, `renew_lease`, `complete_lease`, `expire_lease` and `expire_due_leases` enforce one active lease per job and one active queued/leased/running job per `(workspace_id, job_key)`. The fence is the growing `lease.attempt` epoch (computed across all leases for the job's `job_key`); stale epochs cannot start, renew, complete or expire. First expiry requeues once (`requeue_count = 1`) and a second expiry moves to `timed_out`; renew refuses expired leases. Job transitions and their outbox rows commit together.
- Outbox payloads are constructed only from typed job state names and integer epochs (`{"state":"...","attempt":N}`), never free-form JSONB or content fields. `poll_outbox`/`claim_outbox` order by `ordering_key NULLS FIRST, id` (per-issue ordering key preserved), `claim_outbox` uses `FOR UPDATE SKIP LOCKED` and increments attempts, and `mark_outbox_dispatched` is workspace-scoped and one-way.
- `scripts/testing/postgres_store.py` requires `WEFT_TEST_DATABASE_URL`, creates a unique temporary schema, applies all migrations, seeds two workspaces/projects/repos/servers, builds `mill.store_it.main` and runs it against that schema, checks the driver's 33 integration checks (trigger/dedupe/conflict, cross-tenant rejection with no partial writes, fenced lease transitions, requeue-once/timed_out, due sweep, transaction rollback/commit, hostile-string parameterization, outbox rollback/commit/poll/claim/dispatch and metadata-only payloads), verifies the summary, redacts credentials from output and drops only the temporary schema. The local integration driver supplies the test-only unaudited `crypto.Unaudited`/`tls.Disabled` layers for plaintext local Postgres; production callers must provide audited crypto/TLS or terminate TLS at the proxy (R-13). This script is not wired into `scripts/gates.sh` or CI yet, matching the schema harness; JSONB validation/redaction for other tables, budget reservation/usage persistence, heartbeat timing, the coordinator sweep service, the HTTP endpoint and the worker lease consumer remain pending.

Why a custom stdlib + `psql` harness and hand-applied SQL files instead of an existing migration/test tool: no Postgres migration library or test client is pinned in this repository's Blood/package dependencies yet, `psql` is already required for the local Postgres dev container, and the harness is a deterministic, dependency-free contract check over plain SQL that keeps the migration files portable to the future Blood Postgres/migration layer; no external runner dependency is added while the control-plane store layer is still being designed.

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
