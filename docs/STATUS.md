---
id: STATUS
status: active
summary: Current state of the Weft Factory plan and implementation.
---

# Status

**Phase:** M0 implementation started.

**Current milestone:** M0 — toolchain and specification de-risking (see `trd/14-failures-and-milestones.md`).

## Implemented

- Blood `0.0.28` pinned in `.blood-version`, `package.blood` and `package.lock` (with `pkg/verify`).
- Job lifecycle and delivery dedupe core in `src/jobs.blood`; verification in `src/jobs_verify.blood`: deterministic `job_key`, one active job per key, idempotent delivery IDs, first lease expiry requeues once, second expiry leaves the job `timed_out` for the coordinator sweep, and stale lease holders cannot start/complete/expire. Exhaustive `JobModel` reaches `.Proved`, 12 mutants are caught by `verify.breaks`, transition-equivalence tests tie the model to the implementation, and randomized walk plus seeded properties pass. 11 job tests pass. Postgres persistence, heartbeat timing and the coordinator sweep are still pending.
- Slot capacity, lease and local CLI concurrency core in `src/slots.blood`; verification in `src/slots_verify.blood`: exhaustive slot/lease/status/local-CLI model reaches `.Proved`, fourteen mutants are caught by `verify.breaks` (`INV-SLOT-1` overflow/old-peak; `INV-SLOT-2` drop-kills, inactive-leases, release-all, status-kills; CLI over-limit, slot-ignoring, release-leak, wrong-default, status-forget, non-CLI-blocked, shared-count, zero-weight), exhaustive transition-equivalence tests tie the model to `lease`/`release`, status changes preserve running leases with an expected-lease check plus a randomized walk that rejects drift using `ReachTracker`, and capacity/lease/CLI property tests run with fixed seeds. 23 slot tests pass.
- Gate-file merge gate core in `src/gate.blood`; verification in `src/gate_verify.blood`: protected-path changes require an approving human with write access on the current head, bot/stale/revoked approvals and non-write approvals never count, new commits dismiss approval and force-push back does not revive it, unprotected PRs merge normally. Exhaustive `GateModel` reaches `.Proved`, all 8 mutants are caught by `verify.breaks`, transition-equivalence and randomized walk tie the model to implementation, and multi-reviewer/path properties pass. 17 gate tests pass. GitHub adapter, fixture tests and `merge.py` wiring are still pending.
- Failover and cooldown core in `src/failover.blood`; verification in `src/failover_verify.blood`: chain entries tried once per failover cycle, failover never increments the 2-strike escalation counter, stopped attempts cannot write, plain 403 is not a quota cooldown, no eligible entry leaves the job queued, budget pause cannot be bypassed, one recovery probe is claimed at a time without interrupting fallback, and a limit from another job keeps the active probe and pending cooldown end (a successful probe clears it). Three exhaustive models reach `.Proved`, 13 mutants are caught by `verify.breaks`, and transition/unit/property/random-walk tests pass; 20 failover tests pass. Worker kill, checkpoint handoff, persisted cooldown store, owner alerts and budget lookup are still pending.
- Budget reservation, reconciliation and pause control in `src/budget.blood`; verification in `src/budget_verify.blood`: atomic daily+monthly reserve, exact-once release of remainder, no over-cap beyond the bounded in-flight response, daily and monthly soft/hard pauses block dispatch and retries/failover/classification cannot bypass, other projects continue, interrupt trigger near hard cap, resume/raise/reset transitions, hard-cap backstop and job max-token/max-time validation. Exhaustive `MoneyModel` and `PauseModel` reach `.Proved`, all 17 mutants (including monthly soft pause and monthly resume coverage) are caught by `verify.breaks`, transition-equivalence and seeded money properties pass; 10 budget tests pass. Transactional Postgres persistence, late/duplicate usage after a closed reservation (reconnect reconciliation), dispatcher/worker interrupt and provider-cap/config contract tests are still pending.
- Routing assignment, override and spillover guard core in `src/routing.blood`; verification in `src/routing_verify.blood`: deterministic 17-stage assignment (16 PRD stages plus feedback classification) with script stages unrouted, model callers one chain or unresolved, usable overrides applied, flagged unusable overrides never silently replaced, reset to deterministic auto assignment, pay-as-you-go frontier spillover opt-in and no attempt/failover/classification bypassing a project budget pause. Two exhaustive models (`RouteModel`, `GuardModel`) reach `.Proved`, all 25 mutants are caught by `verify.breaks` (one or more per asserted invariant), reachability checks and seeded properties pass; 12 routing tests pass. Preset data, provider discovery, override storage and dispatcher wiring are still pending.
- Intake and scheduler core in `src/scheduler.blood`; verification in `src/scheduler_verify.blood`: valid label/cron/merge transitions only, script stages have no model routing row, model stages require exactly one chain, `stop-all` blocks new work except Deploy watcher, Questions and Scoreboard, `hold` skipped, `urgent` before normal, and `needs-human` never auto-started. Both INV-JOB-1 and INV-JOB-3 models reach `.Proved`, all 10 mutants are caught by `verify.breaks`, transition-equivalence tests tie models to implementation, and 10 scheduler tests pass. Webhook/cron wiring, Postgres dispatch, label does-not-have filters and the 10-starts/hour pace cap are still pending.
- Job-hook receiver contract core in `src/job_hook.blood`; verification in `src/job_hook_verify.blood`: validates the `opencode-github-triggers` v0.2.0 metadata-only trigger (version 1, owner/name repo shape, kind, number>=1, bounded opaque delivery ID, non-empty rule/agent/label/url, empty issue head SHA or 40-hex PR head SHA, bearer secret), rejects malformed/unauthorized triggers before mutating state, dedupes delivery IDs idempotently across retries and late replays, keeps at most one active job per `job_key` with terminal re-arm, stores metadata only by typed payload/state fields, and maps responses to 201 created / 200 existing / 409 conflict / 400,401,422 rejected with plugin accepted/permanent classification. Exhaustive `HookModel` (two delivery IDs, two job keys) reaches `.Proved`, all 7 model mutants are caught by `verify.breaks` (metadata-only is not claimed as model-proved; it is enforced by types and direct tests), exhaustive transition equivalence ties the model to `JobHookReceiver`, and `ReachTracker` plus seeded validation/idempotency properties pass; 10 job-hook tests pass. HTTP endpoint and Postgres persistence are still pending. Known open gap: repeated delivery IDs return Existing, so issue label re-arm after removal/re-add currently creates no new job until an upstream re-arm epoch/nonce or receiver re-arm signal is added. 113 Blood tests pass across slots (23), jobs (11), failover (20), routing (12), budget (10), scheduler (10), gate (17) and job hook (10).
- Required gates in `scripts/gates.sh` (Blood check/lint/test/build smoke plus rule checks) and CI jobs `blood` and `rules`.
- Deterministic rules in `RULES.md` enforced by `scripts/ci/check_rules.py` with 80 self-tests in `scripts/ci/test_check_rules.py`, including bypass fixtures for commented/wrapped/early-exit/`||`/`set +o` gates, workflow conditionals/permissions/secrets, quoted unpinned actions, commented installer checksums, weak proofs, and agent permission ordering.
- Review/QA/merge flow in `docs/process/agent-workflow.md`, Sonnet 5.6 configs in `.opencode/agents/`, and a deterministic merge guard in `scripts/agents/merge_pr.py` with 53 tests (fail-closed on untrusted/unsigned/changed-signature verdict-shaped comments including decorated, list-, emoji- and case-prefixed forms, first-line-only verdict parsing, malformed verdict blocking, `needs-fix` blocking, required non-empty `Rules impact:`, exact head SHA). Lessons log: `docs/process/lessons.md`.

## Agreed decisions

- Console stores metadata only; transcripts, diffs and logs are proxied live and never persisted (`ADR-0001`).
- The entire agent runtime is sandboxed per job; model keys go through a worker credential broker (`ADR-0002`).
- Server capacity is computed from total resources minus reserves; jobs must fit (`ADR-0003`).
- The routing matrix covers only stages/utilities that call a model (`ADR-0004`).
- Pricing mirrors weft.sh: Hosted $5/month includes 2 servers, $3/month per extra server, self-host free, Team not priced yet (`ADR-0005`).
- Budgets require provider-side hard caps or per-project gateway keys and per-job token limits (`ADR-0006`).
- PostHog webhooks are signed with a per-repo secret; Auto-revert PRs require human approval to merge in v1 (`ADR-0007`).
- Gate files require human approval on the current head to merge (`ADR-0008`).
- Postgres only, including self-host (`ADR-0009`).
- First-party logic in Blood; formal verification via `pkg/verify`; SDK bridges stateless (`ADR-0010`).
- Environment profiles provide `prepare`/`start`/`healthcheck`, env injection and secret references (`ADR-0011`).
- Repository is `Weftsh/mill`, licensed `FSL-1.1-ALv2`; describe it as source-available, not open source (`ADR-0012`).
- Onboarding offers optional worker-side `REVIEW_TOKEN` and `QA_TOKEN` for dedicated review/QA identities via a worker-side comment/review broker; raw values stay in worker secret store and never enter sandboxes or control plane, configured identities are non-human for gate approval, absent tokens use role apps, invalid/expired fail closed, and the owner/merge account remains the only merger (`PRD-36`, `INV-SEC-5`).
- Glue first: use MIT `Weftsh/opencode-github-triggers` (pinned) with a thin job hook for GitHub label/webhook triggers, so leases/budgets/slots/Postgres/sandbox apply; do not rebuild its poller, label rules or webhook wake. Outbound Slack session notifications use MIT `Weftsh/opencode-slack-notify` (pinned, one-way incoming webhook from env, project/source scoped) from a host-side notifier outside job sandboxes; workers must tag factory sessions with metadata `{ source: "opencode-github-triggers", repo, kind, number, sha }`. The plugin cannot send control-plane digests or interactive replies; `zenibako/opencode-webhooks` is V1-only and not adopted (`R-15`, `ADR-0013`).

## Open questions

1. What price and scope does the Team tier have? It stays “not priced, not built” until designed.
2. Which frontier provider is the default recommendation for judgment stages: local Claude CLI, local Codex CLI or a frontier API?
3. Does the hosted control plane launch standalone or first as a Weft Marketplace add-on?
4. Who holds and rotates the release signing key, and what is the promotion authority from canary to stable?
5. What exact fair-use limits apply to Hosted (storage/retention/runs) and where are they published?
6. Which GitHub App model ships first: five Weft-published role apps, or per-customer manifest-created apps?

## Next actions

- Prototype the Postgres repository for the job/lease lifecycle, delivery dedupe and budget reservation/reconcile (`INV-JOB-2`, `INV-BUDGET-*`, `INV-META-*`).
- Persist budget ledgers transactionally and reconcile late/duplicate usage after a reservation closes (`INV-USAGE-1`, `INV-BUDGET-1`).
- Wire routing and failover integration (worker kill/checkpoint, persisted cooldown store, dispatcher, presets/discovery, budget/usage lookup) (`INV-ROUTE-*`; routing core and `INV-ROUTE-3` core are proved, dispatcher integration pending).
- Persist the scheduler queue and wire inbound label/cron ingestion, label does-not-have filters, stop-all/hold/urgent/needs-human dispatch and the 10-starts/hour pace cap (`INV-JOB-1`, `INV-JOB-3`).
- Build the gate `merge.py` adapter and GitHub adapter/fixture tests over the proved decision core (`INV-GATE-1`); the gate model core is proved but not yet wired into merging.
- Prototype the control-plane Postgres schema and service layer; confirm the SDK bridge and AWS-LC crypto path.
- Confirm open questions 4–6.
- Resolve the remaining PostHog webhook-signing capability question (ADR-0007).
- Build the control-plane HTTP endpoint and Postgres delivery/job persistence for `INV-JOB-4` over the implemented Blood job-hook receiver contract/state layer, then wire the pinned `opencode-github-triggers` `jobHook` mode to it (`ADR-0013`).
- Enforce the worker session metadata contract (`source`, `repo`, `kind`, `number`, `sha`) and build the host-side Slack notifier boundary around pinned `opencode-slack-notify` (never inside job sandboxes); Scoreboard digest and interactive Slack paths remain pending (`ADR-0013`).
