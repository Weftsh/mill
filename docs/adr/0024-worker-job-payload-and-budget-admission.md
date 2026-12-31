---
id: ADR-0024
status: Accepted
date: 2026-12-31
requirements: [PRD-13, PRD-25, PRD-30, PRD-33, PRD-36]
invariants: [INV-SEC-6, INV-BUDGET-1, INV-BUDGET-2, INV-BUDGET-3, INV-META-1, INV-SLOT-2, INV-JOB-2]
depends_on: [ADR-0001, ADR-0002, ADR-0006, ADR-0009, ADR-0018, TRD-04, TRD-05, TRD-11]
---

# ADR-0024: Lease-bound worker job payload and atomic budget admission

> Follow-up: `ADR-0028` adds the intake producer described as missing below, and orders jobs
> without an estimate or caps behind claimable ones.

> Follow-up: `ADR-0029` replaces the head-of-line decision below (budget-blocked candidates are
> now skipped) and the every-chain-entry capability rule.

> Follow-up: `ADR-0026` bumps the wire protocol to **v3** (v1/v2 rejected) adding
> metadata-only environment profile source/trust/approval and sorted environment-profile
> secret names, migration `0009_environment_profile_metadata.sql`, and the worker
> environment-profile lifecycle runner built on `src/env.blood`. The v2 payload/budget
> decisions below remain the foundation.

## Context

`ADR-0018` built the worker runtime v1 WebSocket protocol, gateway, store and shim, but the
`lease_granted` frame carried only job identity/slot/model fields. Workers could not receive
the metadata-only job payload required by TRD-04 (head SHA, release/repo/environment profile,
ordered model chain, budget reservation amount, per-job token/time caps and secret-reference
names/configured booleans), and claiming a job did not atomically reserve project budget.
This slice adds the lease-bound payload and atomic budget admission as a follow-up to #34.

Migration `0008_worker_job_payload.sql` follows main's `0007_github_apps.sql` (merged in
PR #41) so the migration sequence is contiguous `0001`-`0008`. The schema and integration
harnesses apply all available migrations in sorted order, preserving GitHub App onboarding
(`github_role_app`, `github_app_install_state`) alongside the worker payload tables.

## Decision

- **Protocol v2 is a breaking version bump.** `PROTOCOL_VERSION` was `2` in this slice
  (now `3` after `ADR-0026`; v1/v2 frames are rejected as `unsupported_version`). Parsers are strict
  (unknown/duplicate top-level keys rejected, bounded fields, and raw-JSON shape validation
  rejects unknown, duplicate, missing or non-string keys nested inside every `model_chain`
  entry), so additive fields to `lease_granted`
  caused v1 frames to be rejected; v1 frames now fail as `unsupported_version` (gateway close
  1002). Gateway and shim must be rolled out together (coordinated worker+gateway deploy);
  there is no v1 compatibility shim. No secret values, prompts, transcripts, diffs or logs
  are added.
- **`lease_granted` metadata-only payload:** existing identity/slot/stage/repo/kind/number/
  model/provider fields plus `head_sha: Option<str>` (40 lowercase hex; required for `pr`),
  `release_version: Option<str>`, `repo_full_name: str`, `default_branch: str`,
  `model_chain: Vec<{provider,model}>` ordered cap 64 (unique provider/model entries;
  non-empty for model-calling stages `releaser|builder|fixer|error_fixer|reviewer|qa_tester|
  planner|design_explorer|gardener`, empty for deterministic scripts
  `coordinator|merger|issue_checker|deploy_watcher|release_watcher|questions|scoreboard`;
  unknown stages fail closed), `budget_reservation_id: u64` (>0),
  `budget_amount_micro_usd: u64` (1..MAX_BIGINT), `max_tokens: u64` and
  `max_time_seconds: u64` (positive, bounded to the DB `integer` range),
  `environment_name: Option<str>`, `environment_profile_version: Option<str>`,
  `environment_profile_hash: Option<str>` (64 lowercase hex when present),
  `secret_refs: Vec<str>` (cap 64, sorted byte order, deduplicated, validated reference names
  only from project `model_credential_refs` and configured workspace token refs; accepted
  canonical prefixes are `kms://`, `secret-ref://` and legacy `worker:` names; body/path
  and secret-shape checks are shared with `mill.github_app_manifest.secret_ref_body_ok` /
  `secret_like` — bounded 256 bytes, strict `[A-Za-z0-9._/-]` body with no leading/trailing
  dot or slash and no `//`, `..` or `/./` segments, rejecting PEM markers, JWT shapes,
  GitHub/Stripe/Anthropic/Slack token prefixes (including short segment-prefixed values),
  AWS `AKIA`/`ASIA` + 16 uppercase characters, whitespace/control bytes and oversized names
  regardless of allowed prefix), and `review_token_configured`/`qa_token_configured`
  booleans. `lease_none` gains bounded `reason: "empty" | "budget_blocked"` (`empty`
  default).
- **Schema `0008` metadata only:** `job_model_chain (workspace_id, project_id, job_id,
  position 0..63, provider, model)` with composite job FK cascade, PK ordered lookup and
  bounded control-free provider (1..128)/model (1..256); `job.environment_name` nullable
  bounded 1..200 control-free; `job.budget_reserve_micro_usd` nullable `> 0` and
  `<= 9223372036854775807`; `lease.budget_reservation_id` nullable `> 0` with composite FK
  `(workspace_id, project_id, budget_reservation_id) -> budget_reservation (workspace_id,
  project_id, id) ON DELETE RESTRICT`, partial unique index on non-null
  `(workspace_id, project_id, budget_reservation_id)` (one lease per reservation), and
  partial unique index `budget_reservation (workspace_id, project_id, job_id) WHERE
  state = 'open' AND job_id IS NOT NULL` (at most one open reservation per job). No
  transcript/diff/log/prompt/secret-value columns exist; the schema column-name guard scans
  all 416 scanned column names (34 tables, 397 required columns, 27 schema checks).
- **Pure payload module:** `src/worker_job.blood` and `src/worker_job_verify.blood` (SPDX,
  4 tests) own reference grammar/sort/dedupe, stage/model-chain rules, `lease_granted` /
  `lease_none` validation and `ReservationDisposition` (`Release` on completion or unstarted
  expiry; `SettleEstimated` on expired started/running work), with hostile/bounds tests. No
  new `.Proved` model is claimed; existing `MoneyModel`/`PauseModel` `.Proved` models and
  transition equivalence are unchanged, and claim/close/settle conformance is covered by
  integration tests.
- **Atomic claim + budget admission (`src/worker_store.blood`, `src/ledger_store.blood`,
  `src/store.blood`):** `budget_close_in_tx` and `budget_settle_estimated_in_tx` are extracted
  from the existing wrappers with no behavior change to the budget/usage suite. Claim keeps
  the consistent lock order `server -> job -> project (FOR NO KEY UPDATE) / budget rows ->
  lease` (then outbox ordering lock), locks the server, selects the highest-priority eligible queued job
  (`FOR UPDATE OF j SKIP LOCKED`, ready provider/model capabilities for the job's named
  provider/model and every `job_model_chain` entry, ready environment capability when
  `environment_name` is set), locks the project (`FOR NO KEY UPDATE`, which still serializes
  concurrent budget mutations while remaining compatible with child-row FK `FOR KEY SHARE`
  checks such as late usage writes), loads metadata (repo/env profile, project
  model refs, workspace token config, chain), validates the complete payload in Blood and
  returns `lease_none` (`empty`) fail-closed with no mutation for incomplete/invalid payloads
  (missing/empty/duplicate chain, bad refs, PR without valid `head_sha`, etc.). Job budget
  fields (`budget_reserve_micro_usd`, `max_tokens`, `max_time_seconds`) are required; missing
  or invalid caps/estimate and any soft pause, hard stop, over-cap, missing backstop or
  ceiling rejection returns `lease_none` `budget_blocked`. Budget reserve runs inside a
  savepoint so a block rolls back all period-row creation/updates; no lease, slot, outbox or
  reservation mutation commits on block. After reserve succeeds the lease is acquired via
  `mill.store.acquire_lease_in_tx`, `slot_weight` and `budget_reservation_id` are attached,
  leased slots and `job_attempt` are recorded, and the payload is returned in the grant.
- **Completion/expiry budget disposition:** lease completion (`active -> released`) closes
  the linked reservation exactly once, releasing the unused remainder; idempotent completion
  replay does not close/release again. Expiry (`active -> expired`) settles the remainder as
  estimated when the job was `running` and closes/releases when only `leased`/not started;
  the lease row transition is the single winner gate so requeue/expiry never settles or
  releases twice. Leases without a reservation (existing `postgres_store` fixtures) are a
  no-op. Lock order remains consistent by taking the project/budget locks before outbox in
  lease-ending paths (server -> job -> lease -> project/period/reservation -> outbox for
  completion/expiry, avoiding the claim outbox advisory lock inversion). `start_session`
  expiry loops server active leases ordered by `project_id ASC, id ASC` so a reconnect that
  expires leases across multiple projects acquires project locks in canonical order and
  cannot deadlock with another reconnect. If a linked reservation unexpectedly cannot be
  closed/settled (`budget_close_in_tx`/`budget_settle_estimated_in_tx` returns `None`), the
  lease completion/expiry transaction fails closed and rolls back rather than silently
  leaving an orphaned open reservation for the next claim to trip the one-open-per-job
  index.
- **Failure/head-of-line decision:** if the selected top candidate is budget-blocked or has
  an `empty` payload error (missing/empty chain, invalid/secret-shaped ref, missing
  `head_sha`, etc.), claim fails closed for that claim and leaves the job queued (no
  mutation); it does not scan past a blocked head job to a lower-priority job. This is
  simple and matches the scheduler's urgent/age ordering; a starvation caveat is documented
  for future scheduler work (a newly created urgent job is still selected first because
  ordering precedes candidate admission, and an unfixable missing-estimate/invalid-payload/
  chained-capability head job can hold back later jobs in the same server queue until
  fixed/held). **Missing producer note:** current job intake (`src/store.blood`
  `SQL_INSERT_JOB` and other existing enqueue paths) does not populate
  `budget_reserve_micro_usd`, `max_tokens`, `max_time_seconds`, `job_model_chain` or
  `environment_name`; until the intake/scheduler slice writes those fields (and updates
  project/workspace refs where needed), newly enqueued jobs fail closed with `lease_none`
  `empty` or `budget_blocked` and remain queued at the head. This is intentional fail-closed
  behavior, not a claim that current intake can lease v2 jobs end-to-end. Project soft
  pauses remain driven by recorded usage via the existing budget gate; over-cap/
  missing-backstop blocks do not mutate the project gate.
- **Gateway/shim/it wiring:** `worker_gateway` maps `ClaimedJob` to the extended
  `LeaseGranted` and `BudgetBlocked` to `lease_none` reason `budget_blocked`; shim
  `WorkItem`/`SpyRuntime.prepared_items` carry the expanded metadata to
  `WorkerRuntime.prepare`, strict server-message parsing validates top-level and nested `model_chain` shape/keys,
  bounds, refs and v2 (`lease_none` reason bounded), and no ref names/values are logged.
  `worker_shim_verify` covers v1 rejection, duplicate/unknown top-level keys, nested
  `model_chain` unknown/duplicate/missing/bad-type/non-object rejection, invalid refs and
  SpyRuntime metadata retention.

## Verification

`./scripts/gates.sh`: Blood `check`, `lint`, `test --frozen` 439 tests (worker 6,
worker_job 5, worker_store 2, worker_gateway 3, worker_shim 10, worker_it 1), checker 85
self-tests, merge guard 116 tests; no new `.Proved` claim. Live Postgres:
`scripts/testing/postgres_schema.py` 27 checks (34 tables, 397 required columns,
worker job payload chain/job/lease constraints, indices and column-name guard);
`scripts/testing/postgres_worker.py` 183 checks (21 of them ADR-0027 lease grant; the original 100 updated for v2 metadata
fixtures plus 33 new checks covering exact lease_granted payload/keys/bounds including a
`kms://` ref, PR head_sha schema requirement, v1 rejection close 1002, lease_none reasons,
script empty chain vs model empty/duplicate/unknown-capability/secret-shaped chain
fail-closed, prefixed token-shaped project/workspace ref sentinels
(`worker:ghp_...` model ref and `secret-ref://ghp_...` review/QA token ref) fail-closed
without wire/log/DB leak (including `lease_granted.secret_refs`), soft pause/hard stop/over-cap/
missing backstop/missing token/time caps/missing estimate budget_blocked with zero
job/lease/slot/period/reservation mutation, environment capability missing/rate_limited vs
ready grant metadata, completion close/release once and idempotent replay, failed completion
release, unexpected closed reservation fails completion closed and rolls back lease/job,
expired unstarted release, requeue new reservation with no duplicate open, expired running
estimated settle once and repeat sweep no-op, failed lease insert rollback leaving no
orphan reservation, two-server concurrent claim serialization with one grant and one
budget_blocked; existing
store 46 and budget/usage 23 suites pass unchanged). No new test script was added (worker suite extended in existing `postgres_worker.py`,
which CI already runs), but `scripts/testing/postgres_schema.py` and
`scripts/testing/postgres_worker.py` are under main's `scripts/testing/**` protected gate
path list (R-14), so this PR requires human owner approval on the exact current head
(`ADR-0008`/`INV-GATE-1`); no `.github/workflows`, `scripts/ci`, `scripts/agents` or gate
script changes are made.

## Pending

Real sandbox/OpenCode runtime adapter; worker credential broker/secret-store value
resolution and consumption of the expanded payload; environment profile runner pending
items are tracked in `ADR-0026` (protocol v3 metadata and fake/local runner slice now
exist; profile content/source fetch, real rootless runtime, GitHub fork/approval ingestion
and shared cache persistence still pending); durable local worker state/reconnect
reconciliation across restart; worker usage reporting and late-usage reconciliation;
head-of-line scheduler starvation mitigation; the intake/scheduler producer for
`budget_reserve_micro_usd`, caps, `job_model_chain` and `environment_name` (new jobs fail
closed until populated); and production gateway TLS/rate limiting. Migrations
`0001`-`0009` are contiguous on merged main; the harnesses apply sorted migrations
dynamically and preserve GitHub App onboarding (`0007`), worker job payload (`0008`) and
environment profile metadata (`0009`).
