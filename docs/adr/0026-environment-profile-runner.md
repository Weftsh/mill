---
id: ADR-0026
status: Accepted
date: 2026-12-31
requirements: [PRD-2, PRD-13, PRD-31, PRD-32]
invariants: [INV-ENV-1, INV-ENV-2, INV-ENV-3, INV-ENV-4, INV-SEC-6, INV-META-1]
depends_on: [ADR-0001, ADR-0002, ADR-0011, ADR-0018, ADR-0024, TRD-04, TRD-05]
---

# ADR-0026: Environment profile metadata, protocol v3 and worker lifecycle runner

## Context

`ADR-0011` and `src/env.blood` proved the pure environment profile contract (prepare →
services/start → healthcheck lifecycle, explicit env merge/secret resolution, PR-head trust
gate, prepare cache key/isolation and redaction), but the worker runtime (`ADR-0018`,
`ADR-0024`) carried only optional `environment_name`/version/hash fields and no runner.
Control-plane metadata had no typed profile source/trust/approval/cache columns and no ordered
profile secret-reference names, and the shim only called the stub `prepare`/`start` directly.
The objective is a testable worker environment-profile runner slice built on the proved
`mill.env` core, with metadata-only control-plane storage and explicit fake/local runtime
boundaries until the real rootless sandbox/OpenCode adapter and credential broker land.

## Decision

- **Migration `0009_environment_profile_metadata.sql` (metadata only):** `repo_environment_meta`
  gains `profile_id`, `profile_source` (`default_branch|pr_head` or null), `source_commit`
  (40-hex or null), `trusted boolean NOT NULL DEFAULT false`, `approval_sha` (40-hex or
  null) and `cache_key` (64-hex or null). Fork status is a property of one pull request at one
  head, so it is stored on `job`, never per repository: nullable `pr_from_fork` with
  `pr_from_fork_head_sha` (both set or both null, PR jobs only). Claim honors it only while the
  bound SHA equals `job.head_sha`; unknown and stale are treated as fork. Constraints require profile version/hash/source
  coherence, trusted ⇒ profile present, `(profile_source='pr_head' AND trusted) =
  (approval_sha IS NOT NULL)` (so `!trusted ⇒ approval_sha IS NULL` and a trusted PR head
  always carries an approval SHA). Before adding the constraints the migration normalizes
  pre-0009 rows safely: a coherent legacy version+hash row becomes untrusted
  `default_branch` metadata, legacy jobs stay unclassified, and an incoherent half-row is cleared
  to an empty profile (trusted false, source/hash/version null). New
  `repo_environment_secret_ref (workspace_id, project_id, repo_id, position 0..63,
  ref_name)` has ordered PK, unique `(repo meta, ref_name)`, composite `(workspace_id,
  project_id, repo_id) -> repo_environment_meta` + `(workspace_id, project_id) -> project`
  cascade FKs, and a strict bounded names-only `ref_name` check backstop
  (`kms://`/`secret-ref://`/`worker:`, <=256 bytes, no traversal, whitespace/control or
  secret shapes). The existing free-form `metadata` JSONB contract is not expanded; no
  script, setup log, transcript, diff, prompt or secret-value column exists.
- **Protocol v3 is a breaking version bump:** `PROTOCOL_VERSION = 3`. Strict v3 parsers reject
  old v2 (and v1) frames as `unsupported_version` (gateway close 1002); gateway and shim must
  be rolled out together. `lease_granted` adds bounded metadata-only
  `environment_profile_source` (`default_branch|pr_head`, empty when no profile),
  `environment_profile_trusted: bool`, `environment_approval_sha: Option<hex40>` and
  `environment_secret_refs: Vec<str>` (sorted/deduplicated validated reference names, cap
  64 names per list, up to 256 bytes each). Validation requires a present profile to carry
  version + 64-hex hash + valid source,
  untrusted profiles to have no approval/env secrets, a trusted PR head to carry a 40-hex
  approval SHA, and PR-head profiles to have empty `environment_secret_refs` (only a
  trusted default-branch profile receives profile secret names). Existing
  `environment_name`/version/hash, `secret_refs`, `review_token_configured`/
  `qa_token_configured` and PR `head_sha` rules remain.
- **Claim resolves stored profile trust fail-closed:** `worker_store` claim loads the typed
  profile columns and ordered refs (`ORDER BY position`, cap 64) and validates them. Absent,
  incoherent, invalid-hash (including overlong-version), untrusted or unapproved-PR-head
  metadata falls back to an empty profile with source `""`, `trusted=false`, no approval and
  no profile secret refs (the job still receives `lease_granted`); a trusted
  default-branch profile resolves its sorted/deduped profile secret names; a trusted PR head
  requires the stored approval SHA to equal the job's current PR head and non-fork trust via
  the shared `mill.env` trust policy (`new_trust_head`/`push_trust`/`review_trust`/
  `trust_policy`/`approval_on_current_head`) and receives an empty profile secret list.
  Fork PRs and PRs whose fork status is unknown or stale for the job's head are untrusted: a
  default-branch profile keeps its version/hash/source but is emitted with
  `environment_profile_trusted=false` (so the runner writes no prepare cache) and empty
  `environment_secret_refs`, and a stored PR-head profile falls back to an empty untrusted
  profile. Only a PR job classified same-repo at its current head can take a PR-head profile;
  issue and schedule jobs never do. Invalid stored profile hash or overlong version metadata falls
  back to an empty untrusted profile with no profile secrets (job still receives
  `lease_granted`); invalid stored profile secret refs fail the claim closed (`lease_none
  empty`) with zero job/lease/slot/budget mutation. Stored trust metadata is a fixture/test
  contract in this slice: no GitHub fork detector or human environment-change approval
  ingestion exists yet.
- **New pure runner module `src/env_runner.blood` + `src/env_runner_verify.blood` (SPDX):**
  `build_plan` validates an explicit profile (empty profiles allowed; non-explicit rejected),
  step/value/key bounds, secret-shaped literal rejection, trust/source coherence, untrusted
  profile secrets rejected, explicit last-wins env layering through `mill.env.resolve_env`,
  injection-plan/available-name validation and fail-closed `mill.env.resolve_for_job`
  resolution (validated reference names up to 256 bytes and env-runner support for a
  combined injection-plan union up to 128 names from the two 64-name lists); it exposes
  masked rendering (`render_masked`) and computes `cache_key` only for trusted profiles. Log
  scrubbing is described below. The shim's
  `work_item_env_plan` validates both wire lists but puts only explicit
  `environment_secret_refs` in the profile injection plan; model/review/QA token
  `secret_refs` stay excluded from profile injection until the real credential broker/sandbox
  wiring lands (ADR-0002). A `Runtime` trait (`create_workspace`, `run_prepare`, `run_start`,
  `check_health`, `cleanup`, `exec`, `kill`) is implemented by test-only `FakeRuntime`
  (ordered events, failure/timeout/cancel injection, cleanup/kill/exec counters). The
  orchestrator drives `mill.env.Lifecycle`/`advance` through workspace → prepare →
  services/start → healthcheck, returns `Ready` / `EnvironmentFailed { failing_step_class }`
  / `Cancelled`, scrubs secret values from bounded logs, calls `kill` on timeout/cancel and
  `cleanup` exactly once on every failure/cancel terminal path, offers idempotent
  `cleanup_after_ready`, seeds the prepare cache only after a trusted prepare becomes fully
  ready (never on untrusted or failed environments), and `run_with_stage` executes the stage
  only after `model_call_allowed` (healthcheck passed), then cleans up once. No new `.Proved`
  model is claimed; the existing `mill.env` Lifecycle/Resolve/Trust/Cache models remain
  `.Proved`, and runner tests add lifecycle conformance coverage.
- **Worker completion and shim ordering:** the existing store completion path already allows
  `environment_failed` from an acked-but-not-started (`leased`) lease; tests lock in that it
  releases the linked reservation via the `Release` disposition and slot weight exactly once,
  sets `job_attempt` state/error_class without `started_at`, writes no `job.running` outbox,
  and is idempotent on replay (no model call). The gateway maps the expanded `ClaimedJob` to
  v3. The shim orders `lease_ack` → workspace/sandbox `runtime.prepare` → environment
  runner `create_workspace`/prepare/services/start/healthcheck → only then `lease_start`; on
  environment failure/cancel it sends `lease_complete` (`environment_failed`/
  `environment_failed`, or `cancelled`/`cancelled`) through the existing pending-completion
  state machine and cleans up; the shim tracks the ready lifecycle per lease and invokes
  `cleanup_after_ready`/runtime cleanup exactly once on successful completion, stage start
  failure, lease loss (renew lost/lease_lost/invalid_state), local deadline timeout and
  disconnect (never before healthcheck/start) and logs `env_cleanup` metadata only (the
  synchronous rebuild on reconnect blocks renewals/other frames until prepare/services/
  healthcheck finish; acceptable for the fake/local adapter, real async bounded rebuild is a
  follow-up); a resumed
  already-running lease re-runs workspace/sandbox prepare and the full env runner
  (prepare/services/start/healthcheck) before local `runtime.start` without resending
  `lease_start`; rebuild failure/timeout/cancel completes `environment_failed`/`cancelled`
  with cleanup and no runtime start, while a resumed acked/leased lease prepares and runs the
  environment before start; pending completion retry/resume semantics are preserved and logs
  contain no secret refs/values. The shim profile is explicit and empty because profile
  script content is not stored in this slice; real worker checkout/default-branch fetch and
  secret value resolution remain pending.
- **Tests/evidence:** offline Blood 439 tests (new `env_runner_verify` 21 tests —
  including arbitrary-overlap + UTF-8-boundary-safe truncation scrub regressions —
  `worker_shim_verify` 10 tests — including model/review/QA token refs filtered out of
  `environment_secret_refs` in the profile injection plan while safe env refs remain —
  `worker_job_verify` 5, `worker_verify` 6, `log_scrub_verify` 6; existing counts updated), `postgres_schema.py`
  27 checks (34 tables, 397 required columns, 416 scanned columns; populated legacy
  0008->0009 upgrade/backfill normalization, environment metadata
  coherence/trust/approval, job fork-status constraints, secret-ref grammar, composite FK/cascade), and
  `postgres_worker.py` 183 checks (133 v2-era updated to v3 + 29 new + 21 lease grant: default-branch
  source/trust/approval/ordered sorted env refs including a 256-byte ref, approved PR-head
  empty env secrets; same-repo, fork, unclassified and stale-head PR jobs queued together in
  one repo for both default-branch and PR-head profiles, plus a non-PR job at the approved
  SHA; untrusted/mismatched approval/untrusted
  default-branch/absent/overlong-version/invalid-hash fallback to empty untrusted profile,
  invalid stored ref `lease_none empty` with zero mutation/no wire leak,
  `environment_failed` completion from acked-not-started with
  slot/reservation/no-start/no-model/idempotency, live shim ordering + env prepare/timeout/
  cancel failure cleanup and success cleanup once, live TCP-drop resume rebuild ordering
  (disconnect cleanup -> workspace prepare -> env prepare/healthcheck -> runtime start, no
  lease_start) plus failure-on-rebuild environment_failed cleanup, metadata-only env log/DB
  scans).

## Log scrubbing (amended for multi-line secrets)

The first version scrubbed line by line, so a multi-line secret (for example a PEM key) was not
redacted. `src/log_scrub.blood` replaces it:

- The runner collects raw log lines from every step (and the stage) and scrubs them once, as one
  stream with CR and LF removed from both logs and secrets. A secret split across lines, chunks,
  steps or line-ending styles is found.
- Redacted bytes are those in a whole secret, in any 16-byte run of a secret, in a whole line
  (8 bytes or more, trimmed) of a multi-line secret, or in a secret's first or last 8 bytes or
  more at the start or end of a line or chunk. Overlaps merge into one `***`, widened to whole
  UTF-8 characters. Each input line yields one output line.
- Redaction runs before the 512-byte line truncation and the 64-line cap.
- Bounds: 4096 chunks, 256 KiB of log text, 128 secrets, 16 KiB per secret, 64 KiB of secrets.
  Over any bound, every log line is replaced by one "withheld" marker.

## Consequence / limitations

- `environment_secret_refs` are names only; the worker secret store/credential broker still
  resolves values. Profile content/scripts are not persisted in the control plane; the
  runner is exercised with fake/local plans and an explicit empty shim profile until profile
  schema parsing/source fetch lands.
- The runtime is dev/test-only: `FakeRuntime` and `SpyRuntime` adapters record in-process
  events; the real rootless container/OpenCode adapter, cgroup/network enforcement and
  cleanup of real workspaces remain pending (`ADR-0002`).
- No prepare cache persistence or snapshot storage exists; only cache key/seed decisions are
  computed (trusted prepare only), with `base_hash` still required to be the full checked-out
  source-tree digest when persistence lands.
- **Log scrubbing is defense in depth.** It does not detect encoded or transformed values
  (base64, URL or JSON `\uXXXX` escapes, reversed or spaced-out text), fragments under 16 bytes
  from the middle of a secret, or cut ends under 8 bytes of the whole secret. Such a middle
  fragment stays visible whether it is inside a line, a whole line by itself between unrelated
  lines, or part of an inner line of a multi-line secret that is prefixed and cut to 8-15 bytes
  (the 8-byte rules cover only complete lines and the start and end of the whole secret). A line
  shorter than 8 bytes of a multi-line secret is caught only next to the rest of the secret. Over-redaction is possible
  where log text shares a 16-byte run or a whole line with a secret.
- Unscrubbed step logs are held in worker memory until the run ends; the runtime adapter must
  bound what it returns.
- A stored PR-head row replaces the repo's one profile row, so other jobs in that repo get an
  empty profile. Its approval is bound to the head SHA, not to a PR number.
- Stored trust metadata (including job fork status) is fixture/test only: no GitHub fork
  detector or human approval ingestion, no default-branch profile lookup/fetch separate from
  a stored PR-head row. Nothing writes job fork status yet, so every real PR job fails closed.
- Protocol v3 is breaking for older workers/gateways; there is no v2 compatibility shim.
- Protected gate paths `scripts/testing/postgres_schema.py` and
  `scripts/testing/postgres_worker.py` change under `R-14`, so merge requires human owner
  approval on the exact current head (`ADR-0008`/`INV-GATE-1`); no `scripts/ci`,
  `scripts/agents`, `.github/workflows` or gate-script changes.
