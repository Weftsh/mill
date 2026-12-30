---
id: TRACEABILITY
status: active
summary: Requirement IDs mapped to design docs and invariants. Update in the same PR as behavior changes.
---

# Traceability

Legend: `M` model check (`pkg/verify`, must reach `.Proved`), `P` property-based test, `T` contract/integration test. Status is `planned` until the test exists and runs in CI.

| Requirement | Design | Invariants |
|---|---|---|
| PRD-1 | `trd/03-control-plane.md`, `prd/03-onboarding.md` | INV-ENV-2, INV-META-2 |
| PRD-2 | `prd/05-stages-and-routing.md`, `trd/05-environment-profiles.md` | INV-ENV-1 |
| PRD-3 | `prd/05-stages-and-routing.md`, `trd/06-routing-failover.md` | INV-ROUTE-1 |
| PRD-4 | `trd/03-control-plane.md`, `ADR-0013` | INV-JOB-1, INV-JOB-4 |
| PRD-5 | `trd/03-control-plane.md` | INV-JOB-2 |
| PRD-6 | `trd/07-autosizing.md` | INV-SLOT-1 |
| PRD-7 | `trd/12-ui-and-marketplace.md` | INV-META-1 |
| PRD-8 | `trd/11-projects-usage-budgets.md` | INV-USAGE-1 |
| PRD-9 | `trd/03-control-plane.md`, `prd/06-posthog.md`, `ADR-0013` | — |
| PRD-10 | `trd/03-control-plane.md` | INV-JOB-3 |
| PRD-11 | `trd/08-identity-and-security.md` | INV-GATE-1 |
| PRD-12 | `trd/08-identity-and-security.md` | INV-SEC-3 |
| PRD-13 | `trd/04-worker-and-sandbox.md` | INV-SLOT-2 |
| PRD-14 | `trd/03-control-plane.md`, `trd/09-updates.md` | — |
| PRD-15 | `trd/09-updates.md` | INV-UPD-1 |
| PRD-16 | `prd/04-providers-and-subscriptions.md`, `trd/06-routing-failover.md` | INV-ROUTE-1 |
| PRD-17 | `trd/06-routing-failover.md` | INV-ROUTE-2 |
| PRD-18 | `trd/08-identity-and-security.md` | INV-SEC-4 |
| PRD-19 | `trd/09-updates.md` | INV-UPD-1, INV-UPD-2 |
| PRD-20 | `trd/10-posthog.md` | INV-PH-1 |
| PRD-21 | `trd/10-posthog.md` | INV-PH-2 |
| PRD-22 | `trd/10-posthog.md` | INV-PH-3 |
| PRD-23 | `prd/06-posthog.md` | — |
| PRD-24 | `prd/07-projects-and-budgets.md` | INV-USAGE-2 |
| PRD-25 | `trd/11-projects-usage-budgets.md` | INV-BUDGET-1 |
| PRD-26 | `trd/11-projects-usage-budgets.md`, `ADR-0013` | INV-USAGE-2 |
| PRD-27 | `trd/06-routing-failover.md` | INV-ROUTE-3 |
| PRD-28 | `trd/06-routing-failover.md`, `trd/11-projects-usage-budgets.md` | INV-BUDGET-2, INV-ROUTE-4 |
| PRD-29 | `trd/03-control-plane.md`, `ADR-0001` | INV-META-1 |
| PRD-30 | `trd/04-worker-and-sandbox.md`, `ADR-0002` | INV-SEC-1, INV-SEC-2 |
| PRD-31 | `trd/05-environment-profiles.md`, `ADR-0011` | INV-ENV-1, INV-ENV-2 |
| PRD-32 | `trd/05-environment-profiles.md` | INV-ENV-3 |
| PRD-33 | `trd/11-projects-usage-budgets.md`, `ADR-0006` | INV-BUDGET-3 |
| PRD-34 | `trd/08-identity-and-security.md`, `ADR-0008` | INV-GATE-1 |
| PRD-35 | `trd/13-verification-policy.md`, `ADR-0010` | INV-VERIFY-1 |
| PRD-36 | `prd/03-onboarding.md`, `trd/08-identity-and-security.md`, `trd/04-worker-and-sandbox.md`, `ADR-0008` | INV-SEC-5, INV-GATE-1 |
| PRD-4, PRD-9 | `trd/05-environment-profiles.md` (startup services) | INV-ENV-1 |

Detailed invariant → model/test mapping lives in each `docs/invariants/*.md` file and is filled in as `pkg/verify` specs land.

## Implemented verification evidence

| Invariant | Model / test | Command | Status |
|---|---|---|---|
| INV-SLOT-1 | `src/slots_verify.blood`: exhaustive `SlotModel` with local CLI limits (`Proof.Proved`), mutants `bug=1`/`5`/`7`/`8`/`10`/`12`/`13`/`14`, `ReachTracker` walk over implementation `lease_job`/`release_job`, exhaustive transition-equivalence tests, capacity/lease/CLI-limit properties; implementation `src/slots.blood` | `./scripts/gates.sh` | core model proved + implementation transition equivalence, including local CLI concurrency |
| INV-SLOT-2 | `src/slots_verify.blood`: exhaustive `SlotModel` (`Proof.Proved`), mutants `bug=2`/`3`/`4`/`5`/`6`/`9`/`11`, exhaustive `lease_job`/`release_job`/`set_status` transition equivalence against `src/slots.blood` (slot weight and CLI counts), randomized implementation walk, `ReachTracker`; capacity drop checked in the model + walk | `./scripts/gates.sh` | core model proved + implementation transition equivalence, including local CLI concurrency |
| INV-GATE-1 | `src/gate_verify.blood`: exhaustive `GateModel` (`Proof.Proved`), mutants `bug=1`–`bug=8`, decision/`push` equivalence over every reachable state and action against `src/gate.blood`, randomized implementation walk with `ReachTracker`, multi-reviewer and protected-path properties | `./scripts/gates.sh` | core decision model proved + implementation equivalence; GitHub adapter, fixture tests and `merge.py` wiring pending |
| INV-ROUTE-1 | `src/routing_verify.blood`: exhaustive `RouteModel` over `assign` (`Proof.Proved`), mutants `bug=1`–`bug=6` and `bug=10`–`bug=12` (every asserted check has a mutant), `ReachTracker` walk, random permutation properties; implementation `src/routing.blood` | `./scripts/gates.sh` | assignment core proved (finite model) + properties; preset data, discovery and lease-time enforcement pending |
| INV-ROUTE-2 | `src/routing_verify.blood`: `RouteModel` override/reset checks (`Proof.Proved`), mutants `bug=7`–`bug=9` and `bug=13`–`bug=16` (every asserted check has a mutant), random override/reset properties; implementation `src/routing.blood` | `./scripts/gates.sh` | merge core proved (finite model) + properties; storage and console display pending |
| INV-ROUTE-3 | `src/failover_verify.blood`: exhaustive `FailoverModel` one-job and two-job configurations plus exhaustive `ProbeModel` (`Proof.Proved`) composed from the transitions in `src/failover.blood`, mutants `bug=1`..`bug=13` (including another job's limit overwriting a probe or dropping its pending cooldown end), `ReachTracker` state expectations and randomized walk, exhaustive job/key transition tables, seeded `pick`/`cooldown_end` properties | `./scripts/gates.sh` | core model proved over implementation transitions; worker runtime kill, persistence, alerts and budget lookup pending |
| INV-ROUTE-4 | `src/routing_verify.blood`: exhaustive `GuardModel` over `admit` (`Proof.Proved`), mutants `bug=1`–`bug=9` (every asserted check has a mutant), `ReachTracker` witnesses; implementation `src/routing.blood` | `./scripts/gates.sh` | guard function proved; dispatcher/failover wiring and allowance detection pending |
| INV-BUDGET-1 | `src/budget_verify.blood`: exhaustive `MoneyModel` (one project, daily + monthly, two concurrent jobs; `Proof.Proved`), mutants `bug=1`..`8` (over-reservation, skipped monthly/daily check, double release, leak, no drawdown, uncapped usage, month not charged), `ReachTracker`, exhaustive transition equivalence with `src/budget.blood`, seeded money properties. The in-flight bound assumes each job's usage exceeds its reservation by at most one bounded response (worker caps, not yet built); excess is recorded as `overrun`. Usage arriving after a reservation closes (late/duplicate usage) is rejected by `record` and not counted yet | `./scripts/gates.sh` | core ledger model proved + implementation transition equivalence; transactional Postgres persistence and late/duplicate usage reconciliation pending |
| INV-BUDGET-2 | `src/budget_verify.blood`: exhaustive `PauseModel` (two projects, two concurrent jobs on one; primary/retry/failover/classification attempts; daily and monthly soft caps; `Proof.Proved`), mutants `bug=1`..`9` (soft or hard not enforced, retry bypass, global pause, no interrupt, resume lifts hard stop, reset lifts soft pause, monthly soft pause ignored, monthly resume lost), `ReachTracker` including monthly-only pause, monthly resume and monthly reset survival, exhaustive transition equivalence with `src/budget.blood`. Soft pause triggers on recorded spend; hard stop latches when recorded spend comes within `margin` of the cap | `./scripts/gates.sh` | core pause model proved + implementation transition equivalence; dispatcher, worker interrupt, failover budget lookup and persistence pending |
| INV-BUDGET-3 | `src/budget.blood` `lease_block`, enforced inside `reserve`; `src/budget_verify.blood`: rejection test and seeded property. Checks that a backstop reference and positive job caps are present, not that the provider cap exists or is sized correctly | `./scripts/gates.sh` | pure lease validation + property tests; config validation and broker/provider contract tests pending |
| INV-JOB-1 | `src/scheduler_verify.blood`: exhaustive `IntakeModel` (`Proof.Proved`), mutants `bug=1`..`bug=5` (invalid transition, script routing row, missing chain, chain lost at start, two routing rows), exhaustive stage × trigger × route-config equivalence with `create_job`/`can_start`, randomized intake with `ReachTracker`; implementation `src/scheduler.blood`. Labeled, cron, merge and PR-event triggers; no PostHog webhook trigger | `./scripts/gates.sh` | core model proved + implementation equivalence; queue persistence, label ingestion and dispatch pending |
| INV-JOB-2 | `src/jobs_verify.blood`: exhaustive `JobModel` (`Proof.Proved`; one `job_key`, three delivery IDs), `ReachTracker` over every job state and behavior, mutants `bug=1`..`bug=12`, exhaustive grant/start/expire/complete/close and intake equivalence against `src/jobs.blood`, randomized `JobQueue` walk, `job_key`/dedupe properties with `regress` tokens; implementation `src/jobs.blood` (in-memory; second expiry ends as `timed_out` for the sweep) | `./scripts/gates.sh` | core model proved + implementation transition equivalence; Postgres store (transactional uniqueness/dedupe), heartbeat timing and coordinator sweep pending |
| INV-JOB-3 | `src/scheduler_verify.blood`: exhaustive three-item `SchedModel` (`Proof.Proved`), mutants `bug=1`..`bug=5` (exempt blocked, `stop-all` ignored, `hold` started, FIFO over `urgent`, `needs-human` started), `select_next` equivalence in every model state and for every item pair over all 16 stages, `ReachTracker` walk, longer-queue property; implementation `src/scheduler.blood` | `./scripts/gates.sh` | core model proved + implementation equivalence; queue persistence, label ingestion and dispatch pending |
| INV-JOB-4 | `src/job_hook_verify.blood`: exhaustive two-delivery/two-key `HookModel` (`Proof.Proved`), mutants `bug=1`..`bug=7` (duplicate delivery creates second job, retry after terminal duplicates, malformed accepted, unauthorized accepted, second active job for same key, response misclassification, delivery record overwritten); metadata-only is enforced by typed payload/state fields and direct tests, not claimed as model-proved, `ReachTracker` exhaustive expectations and randomized walk, exhaustive model transition equivalence against `JobHookReceiver` and seeded validation/idempotency properties; implementation `src/job_hook.blood` | `./scripts/gates.sh` | core model proved + implementation transition equivalence; HTTP endpoint and Postgres persistence pending Known gap: issue re-arm repeats the same delivery ID and creates no new job until an epoch/nonce or explicit re-arm signal is added |
| INV-USAGE-1 | `src/usage_verify.blood`: exhaustive `UsageModel` (two attempts, two models, ghost expected rows; `Proof.Proved`), mutants `bug=1`..`bug=10` (duplicate double count, dropped later cumulative report, missing attribution row, cached tokens priced as input, wrong estimated flag/cost, key ignores model/attempt, finish estimate double count, actual keeps estimated flag), `ReachTracker` expectations, exhaustive transition equivalence against `src/usage.blood`, randomized ledger walk, seeded cost property with stored `regress` token and replay mutant plus seeded price-table selection property; implementation `src/usage.blood` | `./scripts/gates.sh` | core model proved + implementation transition equivalence; Postgres persistence, worker reporting/reconnect and price-table release data pending; store must keep `run_id` globally unique for the `(run, attempt, model)` key |
| INV-USAGE-2 | `src/usage_verify.blood`: exhaustive `AttribModel` (two workspaces, repo moves; `Proof.Proved`), mutants `bug=1`..`bug=8` (duplicate assignment, cross-workspace project, history rewrite on move, stale future attribution, clobbering other workspace, unassigned start, record uses current project, lookup ignores workspace), `ReachTracker` expectations, exhaustive assignment/move/start/record equivalence and randomized walk including Record against `src/usage.blood`, seeded attribution property with stored `regress` token and replay mutant; implementation `src/usage.blood` | `./scripts/gates.sh` | core model proved + implementation transition equivalence; Postgres `project_repo` persistence and console/worker wiring pending |
| PRD-7 / INV-META-1 (partial) | `src/console_verify.blood`: metadata-only console view model (`src/console.blood`) has no transcript/diff/log/session fields by construction; unit + seeded property + end-to-end journey tests cover failed-job filter/select/clear with estimated cost labels and metadata-only headers, monthly/daily budget pause state with owner resume, exact/estimated/mixed cost labels, `Untrusted` marking for every external column, and sanitization/width+length bounds for ANSI/OSC/control/bidi/invisible/generated external strings through journeys with `ui.tokens` | `./scripts/gates.sh` | pure view-model tests pass; offline source-view UX and native `pkg/ui`/`pkg/tui` mount pending, full data/API/log acceptance scan pending |
| PRD-14 / PRD-29 (schema partial) | `db/migrations/0001_control_plane.sql` + `scripts/testing/postgres_schema.py`: metadata-only Postgres schema contract, workspace-scoped partial unique indexes (`job_key` active job, active lease, active server release), workspace-scoped `delivery (workspace_id, delivery_id)` idempotency, `job_usage (run_id, attempt, model)` uniqueness, integer micro-USD columns, composite tenant foreign keys with adversarial cross-workspace linkage rejection (15 cases), repository project-ownership triggers for job/posthog/env/setup/delivery rows with historical job-bound exemption and repo-move preservation, capacity-drop allowance, column-name guard with 16-column negative secret-name fixture (not a value proof; JSONB validation pending in store layer), harness credential/options/query redaction safety including unencoded-`?` password, transactional job transition + outbox commit/rollback (18 local integration checks) | `WEFT_TEST_DATABASE_URL=... python3 scripts/testing/postgres_schema.py` (local; CI Postgres service pending) | local schema/constraint integration harness passes against Postgres 16; live Postgres store/service layer, budget reservation tables, JSONB value validation/redaction, HTTP persistence and full `INV-META-1` data/API/log acceptance scan pending |
