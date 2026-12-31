---
id: ADR-0025
status: Accepted
date: 2026-12-31
requirements: [PRD-6, PRD-7, PRD-37, PRD-38, PRD-39]
invariants: [INV-BILL-2, INV-META-1, INV-SEC-4]
depends_on: [ADR-0001, ADR-0005, ADR-0008, ADR-0014, ADR-0015, ADR-0016, ADR-0017, ADR-0020, TRD-03, TRD-07, TRD-11, TRD-12]
---

# ADR-0025: Server registration and hosted plan server limits

## Context

`ADR-0005` and `PRD-02` set the plan limits: Hosted includes two registered servers and
$3/month per extra server; self-host is free with no plan cap; Team is not priced or built.
`ADR-0014`/`ADR-0016`/`ADR-0017` made Stripe Checkout, webhook, billing status and portal
metadata-only slices, leaving "enforce the hosted plan server limit from
`workspace_billing.server_quantity`/`plan` at server registration" pending. There was no
authenticated API to register a server, so an owner could not add the first offline server to a
hosted or self-host workspace and the hosted limit could not be enforced at the control plane.

This slice adds the endpoint that creates a metadata-only `server` row (offline, stable,
automatic, one slot, empty metadata JSONB), enforces the effective plan server limit under a
workspace row lock, and keeps all billing identifiers, JSONB settings and credential columns out
of the request/response/log path. No migration is needed: `server`,
`workspace`, `workspace_member` and `workspace_billing` already exist.

## Decision

- **Pure policy (`src/server_register.blood`, `src/server_register_verify.blood`, 4 tests,
  SPDX):** constants `MAX_SERVER_REGISTER_BODY=8192`, `HOSTED_INCLUDED_SERVERS=2`,
  `MAX_SERVER_NAME_CHARS=200`, `SERVER_ID_PREFIX="srv_"`, `SERVER_LIMIT_ERROR="server_limit"`,
  `SERVER_NAME_TAKEN_ERROR="server_name_taken"`; `PlanLimit { Unlimited | Limited { max_servers } }`
  and `RegisterDecision { Allowed | ForbiddenRole | ServerLimit { limit } }`.
  `effective_server_limit(workspace_plan, billing_plan, billing_status, has_subscription_id,
  server_quantity)` returns `Unlimited` for `self_host`/`enterprise`; Hosted starts at the
  included two. Only a billing row with `plan == "hosted"`, status `active` or `past_due`, a
  stored `stripe_subscription_id` (`has_subscription_id == true`) and paid quantity `> 2` raises
  the limit to that quantity; `cancel_at_period_end` is intentionally not an input and never
  changes the limit. Missing, canceled, incomplete, no-subscription-id, non-hosted or malformed
  billing rows and unknown workspace plans fail closed to the included 2. The check counts all
  `server` rows for the workspace regardless of status.
  `server_name_ok` accepts 1..200 valid UTF-8 Unicode scalars with no C0/C1 control scalar
  (0x00..0x1f, 0x7f..0x9f) and at least one non-whitespace scalar; it never trims or normalizes.
  `parse_register_body` accepts only a JSON object with a single validated string `name` (duplicate
  `name` rejected) and ignores every other field so callers cannot choose `id`, `workspace_id`,
  `plan`, `role`, `status`, `channel`, `delivery_mode`, slots, `metadata` or credential fields.
  `evaluate_register` allows only `owner`/`admin` (`mill.auth.role_at_least(role, "admin")`),
  forbids members/unknown roles, and returns `ServerLimit { limit }` when the count reaches a
  limited cap.
- **Transactional store (`src/server_register_store.blood`,
  `src/server_register_store_verify.blood`, 2 tests, SPDX):** compile-time constant
  parameterized SQL: lock `workspace` row `SELECT id FROM workspace WHERE id=$1 FOR NO KEY UPDATE`
  (serializes concurrent registrations and billing updates for the workspace; compatible with
  billing webhook/checkout locks), load tenant-scoped context joining `workspace`,
  `workspace_member` for the authenticated `github_user_id` and `LEFT JOIN workspace_billing`
  selecting only `w.plan, wm.role, b.plan, b.status, b.server_quantity::text,
  (b.stripe_subscription_id IS NOT NULL)` (never selects Stripe customer/subscription id values,
  JSONB, settings or secrets), return `NotFound` for missing workspace/non-member, validate
  plan/role/billing protocol-safely, forbid non-admin roles, count `server` rows, apply the
  effective limit and return `ServerLimit { limit }` without mutation, check duplicate name with
  `SELECT 1 FROM server WHERE workspace_id=$1 AND name=$2` (`NameTaken`; unique
  `(workspace_id, name)` is the DB backstop), then insert explicit columns `id, workspace_id,
  name, status='offline', channel='stable', delivery_mode='automatic', total_slots=1,
  leased_slots=0, reserved_slots=0, metadata='{}'::jsonb` and `RETURNING` the explicit
  metadata-only `ServerView` allowlist with integer slots cast to text and timestamps as text.
  The returned view is validated with `mill.console_read.server_view_ok`; credential columns
  (`connect_digest`, `connect_digest_issued_at`, `connect_revoked_at`, `connection_epoch`,
  runtime/report fields) stay at schema defaults/NULL and are never touched. `Invalid` covers
  malformed request ids/names before any DB access; no new migration.
- **HTTP route (`src/http_api.blood`, `src/http_service.blood`):**
  `POST /api/workspaces/{id}/servers` is route id `41` (46 routes total with the member routes, ids 0..45), registered
  after the existing `GET /servers`. Order: live console session auth (`401 unauthorized` or
  `503` missing auth config), same-origin `Origin` (`403 forbidden`) and JSON `Content-Type`
  (`415 unsupported_media_type`) before body/DB, valid workspace id format (`404`), 8192-byte
  body cap (`413 payload_too_large`; the framework global 256 KiB ceiling stays and no route
  `max_body` policy is set so there is no pre-auth framework `413`), parse/name validation
  (`400 bad_request`), then the single transactional store call (`404` non-member/unknown,
  `403` member/non-admin, `409 {"error":"server_limit","limit":N}` via new `ServerLimitBody`,
  `409 {"error":"server_name_taken"}`, `201` metadata-only `ServerView` JSON with
  `Cache-Control: no-store`/`X-Content-Type-Options: nosniff`, `503 store_unavailable` on DB
  failure). Server ids are `srv_` + `random_token_hex(16)` (32 lowercase hex). Logs stay
  route/status only (`weft-http route=41 status=CODE`); names/bodies/headers/cookies/tokens/
  Stripe ids are never logged. Existing `GET /servers` is unchanged and lists the new offline
  server with `free_slots=1`.
- **Integration evidence:** new `scripts/testing/postgres_server_register.py` (55 local checks
  on Postgres 16, wired into the required CI `postgres` job) covers auth/CSRF/role/tenant
  denials without mutation, body cap/boundary and strict name validation (200-char multibyte,
  201 rejected, controls/whitespace, extra fields ignored incl. id/metadata/status/slots/
  connect_digest/role/plan/server_quantity/secret sentinels, DB defaults and credential columns),
  owner/admin 201 exact `ServerView` allowlist, `GET /servers` list `free_slots=1`, duplicate
  same-workspace `409 server_name_taken` with no row and same name in another workspace allowed,
  hosted limit matrix (no billing row 2, active qty 4, past_due qty 3, active no subscription
  base 2, canceled qty 5 base 2 with 4 pre-existing mixed-status rows untouched, incomplete
  base 2, qty 1 floor 2, non-hosted billing plan base 2, `cancel_at_period_end` ignored, self_host
  4+ and enterprise 4+ uncapped), two-process barrier concurrency at limit-1 yielding exactly
  `[201, 409 server_limit]` and exactly limit rows plus same-name concurrency yielding exactly
  `[201, 409 server_name_taken]` and one row, metadata-only log/DB scans (no sentinels, Stripe ids,
  cookie/token/header/name leaks; all server rows keep `{}` metadata and null digest columns) and
  redacted temp-schema cleanup. No new `.Proved` model is claimed; verification is contract and
  integration tests (`INV-BILL-2`, `INV-META-1`, `INV-SEC-4`).

## Consequences

- Owners/admins can register the first offline server through an authenticated, CSRF-protected,
  metadata-only API on hosted, self-host and enterprise workspaces; members, non-members and
  cross-tenant callers cannot mutate servers, and callers cannot select server-owned fields.
- Hosted server limits now follow `workspace_billing` quantity only for a live active/past_due
  hosted subscription with a stored subscription id; canceled/incomplete/no-subscription/
  non-hosted states safely fall back to the included two servers, and self-host/enterprise stay
  uncapped. Concurrent registrations and billing updates serialize on the workspace row lock.
- **Protected gate paths:** this slice edits `.github/workflows/ci.yml`,
  `scripts/ci/check_rules.py` (pinned workflow digest),
  `scripts/ci/test_check_rules.py` (required postgres suite tuple) and adds
  `scripts/testing/postgres_server_register.py`. All are protected under `R-14`/`INV-GATE-1`,
  so merging requires human owner approval on the exact current head (`ADR-0008`), enforced by
  `scripts/agents/merge_pr.py`.
- **Console form (follow-up):** `/w/{id}/servers` now has an owner/admin registration form over
  this route (`ADR-0020`); members see a read-only note.
- **Pending:** worker enrollment/connect credential
  issuance/rotation for registered servers, rate limiting/abuse controls, trial/Team pricing,
  and full billing reconciliation/out-of-order handling remain pending.
