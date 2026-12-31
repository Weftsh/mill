---
id: ADR-0022
status: Accepted
date: 2026-12-31
requirements: [PRD-1, PRD-4, PRD-12, PRD-36]
invariants: [INV-SEC-3, INV-META-1]
depends_on: [ADR-0001, ADR-0013, ADR-0019, ADR-0021, TRD-03, TRD-08]
---

# ADR-0022: Pure GitHub App manifest, provisioning conversion and label-mapping helpers

## Context

The unmerged onboarding branch (`ADR-0019`) adds a metadata-only `github_role_app` registry and
manifest redirect; the unmerged credential branch (`ADR-0021`) adds the pure credential boundary
and strict KMS/secret-store reference grammar. Neither slice converts a generated GitHub App
Manifest into a real self-host app, nor validates the non-human role bot identity and label
trigger metadata used by label-driven stages. That conversion involves GitHub's manifest code
exchange and private-key/webhook-secret handling, which must run outside the control plane
(`ADR-0001`, `ADR-0002`). This slice adds the pure, independent helper contract so it can merge
in parallel with both branches without a migration, control-plane HTTP route, network call or
secret value. The next free ADR number on `main` is 0022; ADR-0019 and ADR-0021 are reserved by
the unmerged onboarding/credential branches, so this ADR deliberately uses 0022.

## Decision

- **Pure modules.** `src/github_app_manifest.blood` (no sockets, Postgres, clock, env reads or
  crypto) and `src/github_app_manifest_verify.blood` (12 offline contract tests) implement three
  bounded helper groups. `src/main.blood` runs one pure smoke self-check so the built binary links
  the module without changing smoke output on success.
- **Manifest template and JSON.** `ManifestConfig`/`default_manifest_config` cover the exact five
  roles from `mill.broker`/`github_role_app` (`build`, `qa`, `review`, `merge`, `ops`) with
  default names `weft-factory-<role>`. `manifest_json` emits deterministic metadata-only JSON:
  bounded validated `name` (1..64), `description` (1..256 printable ASCII, JSON-escaped),
  homepage `url`, `redirect_url`, 1..4 distinct `callback_urls`, optional `setup_url`, optional
  `hook_url` inside `hook_attributes` with `active:false` (never a webhook secret field), plus
  `public:false`, `default_permissions`, `default_events` and `request_oauth_on_install:false`.
  URLs must be absolute HTTPS; loopback HTTP is allowed only for redirect/callback/setup/hook
  URLs under an explicit `dev_local` flag and never for the homepage. Queries, fragments,
  userinfo, backslashes, whitespace, controls and non-ASCII bytes are rejected. `default_permissions`
  follows the documented ADR-0019 self-host least-privilege matrix exactly (no admin,
  organization, secrets, actions or migration permissions). `default_events` is the conservative
  minimal per-role set derived from the PRD-05 trigger labels and ADR-0013 webhook-wake events
  (`issues`, `pull_request`, plus `issue_comment` for review/comment roles and `push` for the ops
  deploy watcher); this is an explicit assumption pending live webhook wiring, not a claim that
  GitHub events alone trigger jobs. Manifest config accepts no secret-bearing field and
  rejects PEM markers, JWT-shaped values, GitHub token prefixes and live/test secret-key shapes in
  any input, returning fixed error labels with no payload.
- **Post-manifest provisioning conversion.** `ManifestProvisioning` accepts only metadata
  (`role`, positive bounded `app_id`, strict lowercase `app_slug`, strict `owner/name` repo) and
  secret-reference names. `convert_provisioning` validates the strict `kms://...` /
  `secret-ref://...` grammar compatible with the credential boundary (bounded 256 bytes, safe body
  segments, no traversal/whitespace/control/non-ASCII and no secret-shaped content), requires
  `signing_key_ref`, allows optional `webhook_secret_ref`, and returns metadata-only
  `ProvisioningRecord` lineage (`owner`, `repo`) plus `RoleAppConfigRow` matching
  `github_role_app` insert inputs (`source=self_host`, `installation_status=not_installed`,
  `installation_id=none`). Raw private keys, client secrets, webhook secret values, PEM/JWT
  strings and tokens are never input or output fields. The helper never performs GitHub's manifest
  code exchange: the returned private key and webhook secret must be stored in KMS/worker secret
  storage outside the control plane and only their reference names may be passed here.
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
  installation callback, private-key/webhook-secret storage or secret values. No `.Proved` model
  is claimed; evidence is contract/unit tests for `INV-SEC-3`/`INV-META-1`.

## Verification

`BLOOD_NO_VERDICT_CACHE=1 ./scripts/gates.sh` passes with 322 Blood tests total (285
main-module including 12 new `mill.github_app_manifest` tests, 27 broker, 10 console), rule
checker 83 self-tests and merge guard 56 tests. The 12 tests cover role permission/event matrices;
deterministic manifest JSON and no secret fields; JSON escaping/bounds/controls/unicode;
HTTPS/loopback-dev URL policy and callback/setup/hook failures; secret-like input rejection and
fixed error labels; strict secret-ref grammar accept/reject; metadata-only conversion column
mapping/lineage and encoded DTO non-exposure; conversion field/secret rejection; distinct
non-human role bot identities; canonical/trigger label set validation; issue/PR numbers and
trigger role-label consistency; and a hostile-string sweep. No migration, dependency or
protected gate/workflow/checker change is included.
