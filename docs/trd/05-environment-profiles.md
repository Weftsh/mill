---
id: TRD-05
status: active
summary: Per-repo Environment profiles — prepare/start/healthcheck scripts, env and secret references, services, network, caching and trust.
requirements: [PRD-31, PRD-32, PRD-4, PRD-9]
depends_on: [ADR-0011, ADR-0002, TRD-04]
---

# TRD: Environment profiles

An **Environment profile** is the per-repo (optionally per-project) recipe that prepares the sandbox and injects environment for every job, similar to cloud-agent setup scripts and environment variables. Profiles are versioned, previewable and reapplied over release defaults like other overrides.

## Schema

Reuse existing standards first: detect from `devcontainer.json` lifecycle hooks, `Dockerfile`, lockfiles, package scripts, Playwright/Cargo config. Add a small `weft` block for secret references, network, healthcheck and stage gating. Illustrative shape:

```yaml
version: 1
prepare:                         # cached; network via allowlist; runs before agent
  - pnpm install --frozen-lockfile
start:                           # per-job services; no host Docker socket
  - pnpm dev
healthcheck:
  url: http://localhost:3000/health
  timeout_sec: 60
env:
  NODE_ENV: test                 # non-secret value committed with the profile
  DATABASE_URL: { secret: "DATABASE_URL" }   # reference only, resolved on worker
services:
  - name: db
    image: postgres:17
    env: { POSTGRES_PASSWORD: { secret: "TEST_DB_PASSWORD" } }
network:
  prepare: [registry.npmjs.org]
  run: []
resources:
  setup_timeout_sec: 900
  stack_mem_mb: 1024
stages: [builder, fixer, qa-tester, deploy-watcher]   # optional gating
```

- **Values vs references:** non-secret env values may live in repo config or control-plane metadata. Secret values live only in the worker's local secret store, entered through the worker CLI/UI. The control plane stores secret names/refs and profile metadata, never values.
- **Resolution order:** release defaults < project env < repo profile < per-stage override. Explicit overrides only; no implicit expansion that could copy a secret into a non-secret field.
- **Missing secret or invalid profile:** fail closed before leasing the job; show which reference is missing; never fall back to a workspace key.
- **Secrets are scoped:** the injection plan names exactly which secrets each job gets. A stage mapped to local Claude CLI does not receive codex credentials.

## Lifecycle

1. Resolve profile = release defaults + project/repo profile + human overrides.
2. Create the per-job sandbox and fresh worktree at the target SHA.
3. Run `prepare` with the prepare network allowlist, cgroup limits and timeout. `prepare` may use only secrets explicitly listed for setup.
4. Snapshot/cache the prepared root filesystem keyed by `cache_key` (`INV-ENV-4`). Cache is local to the server and tenant/repo scoped; never seeded by job output, only by the setup phase.
5. Start services and `start` scripts; wait for `healthcheck` (HTTP, TCP or command) within timeout.
6. Inject the resolved environment into the sandbox process at spawn; run the stage.
7. Tear down services and sandbox; destroy the per-job credential copies. Only `prepare` output may populate a shared cache, and never with credentials.

Failure of prepare, start or healthcheck sets job state `environment_failed`, surfaces the failing command with scrubbed logs, notifies the owner and stops. No model call and no infinite retry loop.

## Trust boundary

Setup and startup scripts are untrusted code (`ADR-0011`):

- They run inside the per-job sandbox under the same cgroup, network and no-host-credential rules as the agent.
- **PR heads do not run changed environment scripts with repo secrets.** Effective profile and scripts come from the default/base branch unless a human approves the environment change. Fork PRs never receive repo secrets.
- An unapproved profile change may be tested only in a no-secret, no-write sandbox with empty secret set.
- A human approval is on the current head/diff for the environment files; bots never count. Approval applies to that change, not blanket future PRs.
- Changing environment profiles is shown in release/update previews and per-repo overrides; conflicts are flagged.
- Services run as sidecars inside the per-job sandbox, never on the host runtime's Docker socket or shared network.

## Data and API

Control plane stores metadata only: `repo_environment_meta` (profile id, version, content hash, source commit, trusted flag, approval ref, cache key), `setup_run_meta` (job, status, duration, failing step class, cache hit). Logs from setup are live-proxied and never persisted by the control plane.

Job payload carries the profile version/hash, secret *names* and injection plan; the worker resolves values locally. Protocol v2 (`ADR-0024`) carries optional `environment_name`, `environment_profile_version`/`environment_profile_hash` (validated 64 lowercase hex) from `repo_environment_meta`, and sorted/deduped validated `secret_refs` names from project `model_credential_refs` plus configured workspace token refs (never values; allowed `kms://`/`secret-ref://`/`worker:` reference names through shared strict `github_app_manifest` validation rejecting secret shapes/traversal); jobs naming `environment_name` are not claimed unless the server reports a ready `environment` capability. Protocol v3 (`ADR-0026`) adds metadata-only `environment_profile_source` (`default_branch|pr_head`, empty when no profile), `environment_profile_trusted`, `environment_approval_sha` (40-hex or null) and `environment_secret_refs` (sorted/deduped names only, cap 64). Claim resolves stored `repo_environment_meta` trust fail-closed through the shared `mill.env` trust policy: absent/incoherent/invalid-hash/overlong-version/untrusted/unapproved-PR-head metadata falls back to an empty untrusted profile and no profile secrets (job still gets `lease_granted`); a trusted default-branch profile receives its ordered profile secret names only for a non-PR job or a PR classified same-repo at its current head (`job.pr_from_fork=false` with `job.pr_from_fork_head_sha` equal to `job.head_sha`), while fork, unknown and stale-classification PRs get the profile with `trusted=false` and empty `environment_secret_refs`; a trusted PR head requires the stored approval SHA to match the job's current PR head and non-fork status and gets empty `environment_secret_refs`; an invalid stored profile secret reference fails the claim closed with `lease_none empty` and zero job/lease/slot/budget mutation. Migration `0009_environment_profile_metadata.sql` adds those typed columns (plus the per-job, head-bound fork status on `job`; legacy pre-0009 rows normalized to untrusted metadata or empty profile; profile version/hash/source coherence, trusted ⇒ profile, trusted PR head ⇒ approval SHA, untrusted ⇒ no approval) plus `repo_environment_secret_ref` (ordered 0..63, unique ref name, composite repo/project cascade FKs, strict names-only reference grammar backstop); the existing free-form `metadata` JSONB contract is not expanded and no script/log/secret-value columns exist. `src/env_runner.blood` builds a validated explicit plan (empty allowed, explicit last-wins env layering through `mill.env.resolve_env`, injection-plan resolution fail-closed, masked rendering, cache key only for trusted profiles), drives the `Runtime` trait through workspace → prepare → services/start → healthcheck using `mill.env.Lifecycle`/`advance`, scrubs secret values from logs before bounding them, cleans up/kills once on failure/cancel/timeout, seeds cache only after trusted readiness, and never enters the stage/model call before healthcheck. The shim integrates it after `lease_ack` workspace prepare and before `lease_start` (and rebuilds workspace/env through healthcheck on resumed running leases before local restart, without resending `lease_start`); `environment_failed` completion is allowed from an acked-not-started lease and releases slot/reservation once with no `started_at` or model call; profile injection plans include only safe explicit `environment_secret_refs` (any ref also present in model/review/QA token `secret_refs` is dropped fail-closed), excluding model/token refs until the real broker/sandbox wiring, and log scrubbing (`src/log_scrub.blood`) redacts multi-line, split and overlapping secrets with fixed bounds, failing closed, then truncates only at UTF-8 character boundaries. **Partial slice caveats:** profile content/scripts are not stored (the shim uses an explicit empty profile; real worker checkout/default-branch fetch and worker secret-store value resolution remain pending), the real rootless sandbox/OpenCode adapter is pending (`FakeRuntime`/`SpyRuntime` are dev/test-only), stored trust metadata is fixture/test only with no GitHub fork detector or human environment-change approval ingestion yet, no shared prepare-cache persistence exists, and protocol v3 is a breaking coordinated worker+gateway rollout. Current job intake still does not populate `environment_name`, `budget_reserve_micro_usd`, caps or `job_model_chain`, so newly enqueued jobs fail closed until intake/scheduler writes them.

## Verification

- `INV-ENV-1`: no job enters `running` before prepare, services and healthcheck succeed.
- `INV-ENV-2`: every job has an explicit resolved profile (possibly empty) and every referenced secret is either resolved or the job fails closed.
- `INV-ENV-3`: an unapproved PR-head profile change cannot access repo secrets or mutate default-branch caches.
- `INV-ENV-4`: cache hits require matching repo, tenant, profile hash, lockfile/base hash, architecture and worker image digest; no cross-tenant reuse.
- Property tests: env expansion, secret-name resolution, redaction, schema parsing. Models and tests in `invariants/updates-environments.md`.
