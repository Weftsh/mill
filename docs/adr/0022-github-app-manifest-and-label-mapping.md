---
id: ADR-0022
status: Accepted
date: 2026-12-31
requirements: [PRD-1, PRD-4, PRD-12, PRD-36]
invariants: [INV-SEC-3, INV-META-1]
depends_on: [ADR-0001, ADR-0013, TRD-03, TRD-08]
---

# ADR-0022: Pure GitHub App manifest, provisioning conversion and label-mapping helpers

## Context

The onboarding/credential work merged into this PR adds a metadata-only `github_role_app`
onboarding registry (`ADR-0019`) and a pure credential boundary with KMS reference grammar
(`ADR-0021`). Neither converts a generated GitHub App Manifest into a real self-host app or
validates the non-human role bot identity and label trigger metadata used by label-driven
stages. That conversion involves GitHub's manifest code exchange and private-key/webhook-secret
handling, which must run outside the control plane (`ADR-0001`, `ADR-0002`). This slice adds the
pure, independent helper contract without a migration, control-plane HTTP route, network call or
secret value. The onboarding slice originally had a separate
`mill.github_apps.manifest_json` generator with a different shape (no hook, events or
callbacks). It is now consolidated: `mill.github_app_manifest.self_host_manifest_json` is the
single canonical generator used by the onboarding route (via the thin
`mill.github_apps.manifest_json` wrapper), preserving the route's exact metadata-only output
contract while removing the duplicate permission/JSON implementation.

## Decision

- **Pure modules.** `src/github_app_manifest.blood` (no sockets, Postgres, clock, env reads or
  crypto) and `src/github_app_manifest_verify.blood` (14 offline contract tests) implement three
  bounded helper groups. `src/main.blood` runs one pure smoke self-check so the built binary links
  the module without changing smoke output on success.
- **Manifest template and JSON.** `ManifestConfig`/`default_manifest_config` cover the exact five
  roles from `mill.broker`/`github_role_app` (`build`, `qa`, `review`, `merge`, `ops`) with
  default names `weft-factory-<role>` (all within GitHub's 34-character App name limit).
  `manifest_json` emits deterministic metadata-only JSON matching GitHub's manifest schema:
  bounded validated `name` (1..34 chars), `description` (1..256 printable ASCII, JSON-escaped
  including all C0 control escapes), homepage `url`, `redirect_url`, 1..4 distinct
  `callback_urls`, optional `setup_url`, plus `public:false`, `default_permissions` and
  `request_oauth_on_install:false`. When `hook_url` is absent, both `hook_attributes` and
  `default_events` are omitted (GitHub requires `hook_attributes.url` whenever that object is
  present and events are irrelevant without a hook). When `hook_url` is present, JSON includes
  `hook_attributes:{"url":"...","active":false}` and the conservative minimal per-role
  `default_events` derived from PRD-05 trigger labels and ADR-0013 webhook-wake events
  (`issues`, `pull_request`, plus `issue_comment` for build/QA/review/merge and `push` for ops);
  this event set is an explicit pending-live-wiring assumption, not a claim that GitHub events
  alone trigger jobs. URLs must be absolute HTTPS with validated DNS/IPv4/bracketed-IPv6 host
  labels; loopback HTTP is allowed only for redirect/callback/setup/hook URLs under an explicit
  `dev_local` flag and never for the homepage. Queries, fragments, userinfo, backslashes,
  whitespace, controls, malformed hosts and non-ASCII bytes are rejected.
  `default_permissions` follows the onboarding-registry least-privilege matrix (`ADR-0019`) exactly
  (no admin, organization, secrets, actions or migration permissions). Manifest config accepts
  no secret-bearing field and rejects realistic secret shapes in any input, returning fixed
  error labels with no payload. `self_host_manifest_json(role, redirect_url, dev_local)` reuses
  the same role naming, validation, strict manifest URL policy, least-privilege permission
  matrix and JSON escaping for the onboarding route's exact self-host manifest shape (`name`,
  `url` = redirect origin, `redirect_url`, `setup_url`, `public:false`,
  `default_permissions`); it omits `hook_attributes`/`default_events` when no hook URL is
  configured, never emits hook/secret/private-key fields, and keeps strict HTTPS/loopback-dev
  URL, role, bounds and secret-shape validation.
- **Secret-shape filter.** `secret_like` is boundary- and length-aware: PEM `-----BEGIN`/
  `-----END` markers; case-sensitive JWT-shaped `eyJ...` values with three dot-separated
  base64url segments; token-boundary GitHub prefixes (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`,
  `github_pat_`); Stripe API key prefixes (`sk_live_`, `sk_test_`, `rk_live_`, `rk_test_`),
  Anthropic API key prefixes (`sk-ant-`) and Stripe webhook signing-secret prefix (`whsec_`);
  case-sensitive AWS `AKIA`/`ASIA` followed by exactly 16 `[A-Z0-9]` and then a
  non-alphanumeric boundary or end; and Slack `xoxb-`, `xoxp-`, `xoxa-`, `xoxr-`, `xoxs-`
  prefixes. Innocent substrings such as `acme/network_test_suite`, `acme/task_test_runner`,
  `acme/slovakia`, `acme/keyjs-lib`, `acme/highs_and_lows`,
  `acme/asia-pacific-gateway`, `acme/asia_region_deployments`,
  `acme/akia-kurosawa-archive`, `asia-pacific-marketing/site`,
  `https://monkeyjump.example.com`, `https://nakia.dev`,
  `https://asia-northeast1-docker.pkg.dev` and
  `https://mill.example.com/asia-pacific-rollout` are accepted. This shape filter is defense in
  depth, not a proof that an arbitrary label or reference name contains no secret; manifest
  fields have no secret values, and reference names never carry values. Documented shape limits:
  `sk-proj-*`, `xapp-*`, unprefixed secrets and prefixes glued to a preceding alphanumeric are
  not detected.
- **Post-manifest provisioning conversion.** `ManifestProvisioning` accepts only metadata
  (`role`, positive bounded `app_id`, strict lowercase `app_slug`, strict `owner/name` repo) and
  secret-reference names. `convert_provisioning` validates the strict `kms://...` /
  `secret-ref://...` grammar compatible with the pending credential boundary: bounded 256 bytes;
  body bytes in `[A-Za-z0-9._/-]`; no leading/trailing dot or slash, `//`, `..` or `/./`; no
  whitespace/control/non-ASCII/secret-shape values. Documented secret prefixes (`whsec_`,
  `sk-ant-`, live/test Stripe keys, GitHub-style tokens and Slack tokens) are rejected at the
  start of any ref body segment regardless of suffix length, so `kms://whsec_abc`,
  `kms://sk-ant-abc`, `secret-ref://weft/whsec_abc` and `secret-ref://weft/sk-ant-abc` are
  rejected while names such as `kms://weft/asia-pacific-signing-key` are accepted. The
  signing-key reference is required and the webhook-secret reference is optional. Output is
  metadata-only `ProvisioningRecord` lineage
  (`owner`, `repo`) plus `RoleAppConfigRow` matching `github_role_app` insert inputs
  (`source=self_host`, `installation_status=not_installed`, `installation_id=none`, refs only).
  Raw private keys, client secrets, webhook secret values, PEM/JWT strings and tokens are never
  input or output fields. The helper never performs GitHub's manifest code exchange: the
  returned private key and webhook secret must be stored in KMS/worker secret storage outside
  the control plane and only their reference names may be passed here.
- **Role bot identity and label/trigger mapping.** `RoleBotIdentity` requires a non-human
  `<app_slug>[bot]` login for each role and `role_bot_identities_valid` requires all five roles
  with distinct roles, slugs, logins and non-zero account IDs. Canonical labels come from
  PRD-05/PRD-06/PRD-09 (`building`, `needs-fix`, `needs-check`, `needs-qa`, `needs-review`,
  `needs-human`, `needs-plan`, `plan-approved`, `prd`, `needs-design`, `review-pass`, `bug`,
  `error-fix`, `hold`, `stop-all`, `urgent`); trigger labels are the stage-start labels only.
  `label_set_ok` bounds canonical sets to 1..32 duplicate-free labels. `role_trigger_labels` maps
  stage ownership using `mill.broker` role semantics (Build: builder/fixer/error-fixer/planner/
  design/issue-checker labels; QA: `needs-qa`; Review: `needs-qa`/`needs-review`; Merge:
  `review-pass`; Ops: `needs-human`) and `validate_trigger` checks repo, kind (`issue`/
  `pull_request`), positive bounded item number, canonical trigger label and role-label
  consistency. These are metadata validators only; the pinned `opencode-github-triggers` plugin
  remains the only poller/label-rule/webhook engine (`ADR-0013`, R-15).
- **Not in scope / pending.** No control-plane HTTP route, migration, database write, label
  poller/engine, network call, remote manifest code exchange, live GitHub API validation,
  installation callback, private-key/webhook-secret storage or secret values (manifest
  generation is consolidated on `self_host_manifest_json` for the onboarding route). No `.Proved` model
  is claimed; evidence is contract/unit tests for `INV-SEC-3`/`INV-META-1`.

## Verification

`BLOOD_NO_VERDICT_CACHE=1 ./scripts/gates.sh` passes with 411 Blood tests total (374
main-module including 14 `mill.github_app_manifest` tests, 20 onboarding registry/credential
tests and 5 `mill.worker_job` tests, 27 broker, 10 console), rule checker 85 self-tests and merge guard 116 tests.
Manifest consolidation adds no new test blocks (411 total on branch after env-runner slice; consolidation itself added no new test blocks), keeps the exact
onboarding route output covered by `src/github_apps_verify.blood` and
`scripts/testing/postgres_github_apps.py` (71 checks), and required no migration,
dependency, route or protected gate/script change. The 14 tests cover role permission/event matrices;
deterministic manifest JSON and no secret fields; no-hook vs with-hook GitHub schema shapes;
JSON escaping/bounds/controls/unicode; HTTPS/loopback-dev URL policy, strict host labels and
callback/setup/hook failures; secret-like input rejection and fixed error labels; innocent
name/URL false-positive acceptance (including `asia-pacific-*`, `asia_region_*`,
`akia-kurosawa-*` and `asia-northeast1-docker.pkg.dev`) and realistic token-shape rejection
(case-sensitive AWS `AKIA`/`ASIA` + exactly 16 `[A-Z0-9]` boundary/end); strict secret-ref
grammar accept/reject including short `whsec_`/`sk-ant-` prefixes; metadata-only conversion
column mapping/lineage and encoded DTO non-exposure; conversion field/secret rejection; distinct
non-human role bot identities; canonical/trigger label set validation; issue/PR numbers and
trigger role-label consistency; and a hostile-string sweep. Local Postgres suites on the merged
branch (`origin/main` `0fd0369`, including this helper, console budget-state API/page PR #40,
owner-approval merge guard PR #38, GitHub App onboarding PR #41 and console releases view PR #43) pass: schema 26, store 46, http 34, budget/usage 23, Stripe 34,
auth 68, checkout 59, billing portal 63, console_read 154, worker 162 and github_apps 71;
42 routes (36 main + 5 onboarding). This slice itself adds no migration, dependency or protected
gate/workflow/checker change; the merged onboarding slice includes its own migration and gate
updates.
