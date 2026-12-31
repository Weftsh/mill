---
id: ADR-0020
status: Accepted
date: 2026-12-30
requirements: [PRD-7, PRD-15, PRD-19, PRD-29, PRD-37, PRD-38, PRD-39]
invariants: [INV-META-1, INV-SEC-4]
depends_on: [ADR-0001, ADR-0015, ADR-0016, ADR-0017, TRD-03, TRD-12]
---

# ADR-0020: Hosted console UI rendered by Blood with minimal JS action glue

## Context

The hosted control plane now has session-authenticated workspace APIs, metadata-only console read
routes (`projects`, `jobs`, `servers`, `usage`, `overview`), read-only billing status and
owner-only checkout/portal actions, and GitHub OAuth App login. Operators need a real multi-tenant
web console UI in front of those routes. This slice must stay metadata-only (`ADR-0001`), keep all
first-party logic in Blood (`ADR-0010`, `R-04`), avoid introducing a Node/Vite/React build chain or
client-side rendering of metadata, and defer richer live source views (transcript, diff, log tail)
to the future authenticated live-proxy boundary and `@opencode/ui` components.

Numbering note: ADR-0018 (worker) and ADR-0019 (GitHub apps) were reserved by then-open branches; this
decision uses the next free number, ADR-0020.

## Decision

- **Server-rendered HTML in Blood.** `src/console_web.blood` is a pure renderer with no store,
  socket or environment access. It uses `pkg/html` directly (a direct `Dep { name: "html", source:
  .Blood }` in `package.blood`; `package.lock` pins the same audited `v0.0.28` ref already used
  transitively by `http`) and `html.strict` templates plus `html.Attrs`,
  `html.Url.parse_local`, `html.Css` and `html.Js`. No `Html.raw_trusted` is applied to database or
  API metadata; the only raw-trusted strings are fixed program-controlled CSS/JS assets. All
  metadata passes through `display_text` (bounded scalar/byte scan; normalizes line/paragraph
  separators U+2028/U+2029 and whitespace controls to spaces; strips C0/C1 controls, U+00AD,
  U+061C, U+180E, covered bidi/format scalars (U+200B–U+200F, U+202A–U+202E, U+2060–U+206F, U+FEFF, U+FFF9–U+FFFB, U+E0000–U+E007F; not every Unicode `Cf` scalar) and invalid UTF-8
  tails with an ellipsis bound) and then HTML escaping in strict data/attribute contexts. No inline scripts, handlers or styles are emitted;
  assets are served from `/assets/console.css` and `/assets/console.js`.
- **Routes and authorization.** `src/http_service.blood` adds `GET /w/{id}/budgets`, `GET /api/workspaces/{id}/budgets`, `GET /w/{id}/releases`, `GET /api/workspaces/{id}/releases` and the other hosted UI routes (42 total on this branch including server registration id 41; budgets API/page use ids 32-33 and releases API/page use ids 39-40 to keep existing ids stable):
  - `GET /`: signed-out GitHub sign-in page with a plain `<a href="/auth/github/login">Sign in with
    GitHub</a>` (no consumer Claude/ChatGPT OAuth); a live session redirects `303` to `/workspaces`.
  - `GET /workspaces`: sign-in required (`401` HTML page), lists only member workspaces
    (`name`, `plan`, `role`, links), plus a create-workspace form whose JS posts JSON `{name}` to
    `POST /api/workspaces` (201 -> `/w/{id}/overview`).
  - `GET /w/{id}/overview`, `/projects`, `/jobs`, `/servers`, `/usage`, `/budgets`, `/releases`, `/billing`:
    reuse the existing session cookie lookup, workspace membership authorization (owner/admin/member
    for reads; non-member/unknown `404` non-enumerating), and console read/billing/checkout/portal
    store helpers and DTO validators. Jobs/usage/budgets reuse the API query validators
    (`unknown`/`duplicate`/`malformed` -> fixed `400` page; cross-tenant project filter -> `404`).
    HTML page parsers treat empty values only for the page's allowed filter keys (jobs:
    `project_id`, `state`, `limit`; usage: `project_id`, `from`, `to`; budgets: `project_id`;
    releases: `channel`, `limit`) as
    absent so no-JS GET submissions render defaults/all results; unknown keys and duplicate keys
    (including empty duplicates) remain fixed `400`, and the JSON API parsers remain strict and
    reject every empty value with `400`. Empty query parameters are omitted from server-built
    links/forms and pruned by the filter-form JS before native GET submission.
  - `GET /api/workspaces/{id}/budgets` and the `/budgets` page: session/member-scoped read-only
    metadata from the current `budget_period` row per project/window; explicit allowlist
    (`workspace_id`, `project_id`, `window_kind`, `period_start`, nullable `soft_cap_micro_usd`/
    `hard_cap_micro_usd`, `reserved_micro_usd`, `spent_micro_usd`, `overrun_micro_usd`,
    `has_estimated`, `hard_stop`, `gate`, `updated_at`; no JSONB, settings, credentials,
    reservations or content). Integer micro-USD stays an exact decimal string; caps are
    `Uncapped`/null when missing; order is project_id/window_kind `COLLATE "C"` ascending then
    period_start descending. The page shows per-project/window daily/monthly caps, reserved/spent/
    overrun formatting, estimated marker, gate/hard_stop labels, a strict `project_id` filter and
    empty states.
  - `GET /api/workspaces/{id}/releases` and the `/releases` page (nav label **Updates**): a
    session/member-scoped, read-only, metadata-only updates view with no migration. `release` rows
    are global product release metadata with no tenant columns; the API requires workspace
    membership (so non-members/unknown workspaces get non-enumerating `401`/`404`) and selects an
    explicit allowlist (`id`, `version`, `channel`, `manifest_sha256`, `opencode_image`,
    `worker_version`, `min_compatible_version`, `published_at`, `created_at`) gated by a workspace
    existence predicate, ordered `published_at DESC NULLS LAST, created_at DESC, id COLLATE "C"`
    ascending. `server_release` rollout rows are strictly workspace-scoped through
    `sr.workspace_id = $1` plus composite `(workspace_id, server_id)` server join and the referenced
    release version/allowlist (`server_id`, `server_name`, `release_id`, `release_version`,
    `channel`, `delivery_mode`, `status`, `current_version`, `previous_version`, `offered_at`,
    `staged_at`, `activated_at`, `failed_at`, `error_class`, `created_at`, `updated_at`), ordered
    `server_id COLLATE "C" ASC, created_at DESC, release_id COLLATE "C" ASC`, bounded to 200 rows
    with a truncation flag. `changelog` and `signature` free text and all JSONB/secret/credential
    fields are never selected, rendered or logged; no cross-tenant server/rollout row leaks.
    Strict optional query keys are `channel` (`canary`|`stable`, filtering both lists) and `limit`
    (default 50, 1..200, bounding the release list); API rejects empty/unknown/duplicate/malformed
    values with `400`, while the page treats empty `channel`/`limit` filter fields as absent and
    renders the release/rollout tables, filters, empty states and truncation notice. All release
    and rollout timestamps are emitted as fixed-width UTC ISO-8601 (`to_char(... AT TIME ZONE
    'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')`) so the response DTO string order check agrees with
    SQL instant ordering under non-UTC session timezones (repeated DST-hour regression tested).
    Release `opencode_image`/`worker_version` DTO validators are bounded and non-empty, stricter
    than the current schema; future release writers must enforce the same bounds or add CHECKs.
  - `GET /billing`, `/billing/success`, `/billing/cancel`: fixed-copy landing pages with relative
    links. `/billing/success` and `/billing/cancel` never read, render or log `session_id`.
  - `GET /assets/console.css`, `/assets/console.js`: fixed trusted asset strings generated and
    served by Blood without a session.
- **Billing UI safety.** Members read metadata-only plan/status/quantity/period/cancel/
  `has_subscription`; only `owner` sees **Start checkout** and **Manage billing** buttons, which
  call the existing owner-only JSON API routes (`POST /api/workspaces/{id}/billing/checkout` and
  `/portal`, body `{}`) with the browser's automatic same-origin `Origin`/cookie (never set by JS).
  Admin/member see a fixed owner-only note and no action buttons. Stripe customer/subscription ids,
  keys, card/PII, raw provider responses and secrets are never selected, rendered, logged or
  embedded in JS.
- **Minimal JS action glue.** The static JS asset contains only fixed click/submit/fetch glue:
  JSON POST with `credentials: 'same-origin'`, `Content-Type: application/json` and `Accept:
  application/json`; fixed error-code/status messages (specific `billing_config`/`store_unavailable`
  codes mapped before the generic `503` fallback); redirect URL validation (HTTPS always,
  loopback HTTP only when the current page is loopback, no userinfo); `location.assign`; a logout
  POST to `/auth/logout` then `/`; workspace creation and filter-empty pruning. It never uses
  `innerHTML`, `outerHTML`, `document.write`, `eval`, `document.cookie`, `localStorage` or
  `console.log`, never renders metadata into JS source, and never sets `Origin`/`Cookie` headers.
- **Visual system.** Server-rendered pages share a fixed trusted CSS design system in
  `/assets/console.css`: white surfaces with 1 px hairline borders, a soft tinted 260 px workspace
  sidebar that becomes a horizontally scrolling nav row below 900 px (navigation is never hidden),
  compact stat cards for counts/usage/billing, 38 px controls, soft status pills
  (`tone-ok`/`tone-wait`/`tone-bad`/`tone-track`/`tone-neutral`) that always keep the written
  status word, scrollable table wrappers with right-aligned tabular numbers, visible
  `:focus-visible` (inset on the narrow nav row), hover, disabled and reduced-motion states, and a
  system font stack (`Geist` and `Inter` when available; no external font/CDN fetch). Money and
  numeric values stay unbroken and fully visible at every width using length-aware adaptive stat
  sizing and 310px minimum total columns while long project/server metadata wraps safely; the
  active and focused nav items are revealed in the narrow scroll row on load/resize/focus using
  small DOM/CSSOM glue only. Markup keeps all existing routes, query forms, labels, numbers, dates, IDs and JS
  hooks; no inline styles/scripts/handlers are added and the CSP remains strict.
- **Response and error policy.** HTML responses send `Content-Type: text/html; charset=utf-8`,
  `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
  `X-Frame-Options: DENY`, and CSP `default-src 'none'; script-src 'self'; style-src 'self';
  img-src 'self' data:; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors
  'none'`. Assets get their content type, `no-store`, `nosniff`, `no-referrer`, `DENY` and a
  restricted CSP (CSS only styles; JS only self script). Errors are fixed HTML pages (`401` sign
  in, `403` owner only, `404` workspace not found, `400`/`413`/`415` invalid request, `503`
  unavailable, generic otherwise) with no raw provider/API details. Logs remain route/status only;
  query strings, cookies, bodies, `session_id`, metadata and secrets are never logged.
- **Scope boundaries.** Pages show only allowlisted metadata already returned by read APIs
  (including exact integer micro-USD/token decimal strings formatted without floats/overflow and
  `(est)` labels). No source views, prompts, transcripts, diffs, logs, email/avatar/OAuth tokens,
  Stripe ids, card/PII, or secrets are shown or requested. Budget-state panels read the current
  `budget_period` metadata allowlist and the updates/releases view reads the allowlisted
  `release`/`server_release` metadata; detailed reservation lists, PostHog/needs-a-person,
  environment/profile and invite UIs remain omitted rather than backed by
  invented data until their read APIs exist. `@opencode/ui` is deferred to future
  live source views behind the authenticated worker proxy; no Node/Vite/React build chain is added
  for metadata views.

- **Workspace member management.** `src/members.blood` (pure policy/DTOs) and
  `src/members_store.blood` add three API routes and one page (ids 42-45), with no migration:
  - `GET /api/workspaces/{id}/members`: any member; rows are exactly `github_user_id` (decimal
    string), `login`, `role`, `created_at` (UTC), ordered by `created_at` then numeric
    `github_user_id` ascending.
  - `PATCH` / `DELETE /api/workspaces/{id}/members/{github_user_id}`: owner-only, same-origin
    `Origin` required. `PATCH` takes a JSON object with only `role` (`owner`/`admin`/`member`,
    8192-byte cap) and returns the member; `DELETE` returns `204` and removes only the membership.
  - A workspace always keeps one owner (`409 last_owner`, `INV-MEM-1`). Each change runs in one
    transaction that locks the workspace row (`FOR NO KEY UPDATE`) and then its member rows, so
    concurrent demotions and removals are serialized.
  - Statuses: `401` bad session; non-enumerating `404` for a non-member, unknown workspace or a
    target that is not a member (including a non-canonical id); `403` wrong origin or non-owner;
    `400` bad body or query; `413`/`415` oversized or non-JSON body; `503` store failure.
  - `GET /w/{id}/members` (in the nav on every workspace page) lists members with written role
    pills. Owners get labelled role and remove controls driven by the fixed console script
    (`PATCH`/`DELETE`, confirm before removal); others see a read-only note.
  - Invites and adding members are not implemented.

- **Server registration form.** `GET /w/{id}/servers` shows owners/admins a name form and members a
  fixed read-only note (no new route or migration; `ADR-0025` route 41 stays the authority).
  The fixed script posts `{name}` (untrimmed) as JSON with same-origin credentials, checks the
  endpoint shape, shows fixed text for `400`, `401`, `403`, `404`, `409 server_limit`,
  `409 server_name_taken` and `503`, and reloads on success. The input's `maxlength` is 400 UTF-16
  units so a 200-scalar name is never truncated. A new server is listed offline; the page says
  connecting a worker is not available yet.

## Consequences

- The hosted console is a small Blood/HTML/vanilla-JS slice with no new native or Node dependency
  and no database migration. Metadata views inherit the existing API tenant, query and no-store
  guarantees.
- Verification: pure renderer tests in `src/console_web_verify.blood` (38 tests: pages/links/
  forms, owner vs admin/member billing controls, budget caps/uncapped/labels/filter/escaping,
  estimated labels, large decimal/date overflow-safe formatting, empty/error states, hostile
  metadata escaping, covered bidi/format/line-separator stripping (including U+061C,
  U+2028/U+2029), local URL/path safety, JS asset contract/message-order/forbidden APIs, CSS
  tokens/focus/responsive rules, status-pill words plus tone classes, responsive shell/table
  wrappers/action hierarchy, CSP/header constants, no source/card/secret content,
  updates/releases rendering/filtering/escaping/empty/truncation states) plus
  `src/console_read_verify.blood` (11 tests including budgets/releases query and DTO validation),
  `src/console_read_store_verify.blood` (4 tests including budget/release SQL
  allowlist/scoping/order), `src/http_service_verify.blood` route/header/asset assertions (42
  routes; hosted UI/budget/release ids 19-33 and 39-40) and the extended
  `scripts/testing/postgres_console_read.py` (154 real-service checks: 83 read-API checks
  including budgets/releases auth/404/strict query/allowlist/exact-string/large-value/tenant/
  project-filter/workspace-rollout checks plus 71 hosted-UI checks covering session/redirects,
  workspace list/create form, overview/projects/jobs/servers/usage/budgets/releases/billing
  auth/tenant/escaping/empty/missing-row checks, no-JS empty-filter pages rendering defaults while
  unknown/duplicate/unsupported empty filter keys stay fixed `400`, owner vs member billing
  buttons, `/billing/success` ignoring `session_id`, asset headers/CSP and billing error-mapping
  order, releases metadata/rollout/truncation/filter/escaping checks and repeated-DST-hour UTC ordering checks in a temporary `America/New_York` database, hostile metadata escaping
  (including U+061C/U+2028/U+2029 and the covered bidi/format controls), metadata-only logs and
  cleanup). No new `.Proved` model is claimed; these are contract/integration tests (`INV-META-1`,
  `INV-SEC-4`, `INV-UPD-1`/`INV-UPD-2` read-view inputs only). No new migration/index, dependency,
  route or gate/workflow/checker file is changed by the visual-polish slice, and
  `scripts/testing/postgres_console_read.py` is unchanged here (154 checks) and remains a
  protected `scripts/testing/**` path for any future edit requiring human owner approval on the
  exact current head (`R-14`, `INV-GATE-1`). 411 Blood tests total (374 main-module including
  env_runner 19, server_register 4, server_register_store 2, worker 6, worker_job 5, worker_store 2,
  worker_gateway 3, worker_shim 10, worker_it 1, console_read 11, console_read_store 4 and
  console_web 35, plus `github_app_manifest` 14 and GitHub App onboarding/credential 20; plus 27
  broker and 10 console); checker 85 self-tests and merge guard 116 tests pass.
- Member management verification: `src/members_verify.blood` (5 tests),
  `src/members_store_verify.blood` (2 tests), 3 more renderer/script tests and 35 more
  `postgres_console_read.py` checks (189 in total: 83 read-API, 71 hosted UI, 35 members),
  including a held-lock check and races across two service processes. Blood total is now 439
  tests (402 main-module, 27 broker, 10 console); 46 routes. The counts above describe the
  earlier slice. These are tests, not proofs.
- Server form verification: 3 more renderer/script tests (`console_web_verify` 41) and 13 more
  `postgres_console_read.py` checks (202 in total: 83 read-API, 71 hosted UI, 35 members, 13
  server form). Blood total is 442 tests (405 main-module, 27 broker, 10 console). Tests, not
  proofs. The script is checked by text assertions; no browser runs in CI.
- Intake page verification (`ADR-0028`): 3 more renderer/script tests (`console_web_verify` 44)
  and 19 more `postgres_console_read.py` checks (221 in total). Blood total is 454 tests
  (417 main-module, 27 broker, 10 console); 49 routes. Tests, not proofs.
- Pending: member invites, checkout/portal multi-step polish and rate limiting,
  logout UX polish, budget reservation detail/PostHog/needs-a-person/
  environment-profile views once backed by APIs, release approval/rollback actions and live
  changelog/file preview (requires a future explicit allowlist separate from metadata), live source proxy/`@opencode/ui` source views,
  accessibility/i18n audit and production HTTPS/edge header configuration.
