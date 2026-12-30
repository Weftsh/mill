---
id: TRD-12
status: active
summary: Dashboard views, metadata-only live source viewing, environment profile UX and Weft Marketplace fit.
requirements: [PRD-7, PRD-15, PRD-19, PRD-31]
depends_on: [ADR-0001, TRD-03, TRD-09]
---

# TRD: UI and Marketplace fit

## Dashboard

- The v1 dashboard reskin is built with `@opencode/ui` components behind the live-proxy boundary, reskinned with Weft colour, type and spacing; `weft.sh` homepage is the quality bar. Added UI primitives use shadcn/Tailwind only where `@opencode/ui` has no equivalent. The M0 Blood console prototype (`src/console.blood`) is separate: its pending native mount uses `pkg/ui` (styled text) or `pkg/tui` through a thin adapter, not `@opencode/ui`.
- **Metadata views** come from the control plane: projects, factories, providers, stage matrix, servers with computed slots/occupancy, runs list, needs a person, spend and throughput, PostHog mapping counts, updates/releases, environment profile status.
- **Source views** — session transcript, attempt diffs, log tail — are fetched live from the owning worker through an authenticated proxy request. Never stored, cached, logged or sent to analytics; responses carry `Cache-Control: no-store`. Worker offline shows metadata and “source unavailable.”
- Runs UX: like T3 Code, group by project, search by issue/branch/PR, show diffs by attempt and against base (live proxy), with active and needs-a-person runs first.
- Environment profile UX: show detected profile (prepare/start/healthcheck/env refs/services), let owner edit, “Test environment” runs setup + healthcheck in a sandbox with no model and no repo secrets unless approved; shows failing step and scrubbed logs. Secret values are entered only on the worker via worker CLI/UI, never in the control-plane console.
- Console must clearly label costs as estimated when usage is estimated and show budget state (soft paused/hard paused).

## Blood UI prototype (M0)

- `src/console.blood` (`mill.console`) is the metadata-only console view model; verification is `src/console_verify.blood`.
- `Dashboard` carries only metadata rows: projects, jobs (state, stage, model, provider, tokens, integer micro-USD cost with an estimated flag, duration, failover count), servers (slots/leased/free) and budget summaries derived from `mill.budget`. `mill.budget.Period.has_estimated` records estimated usage added by `settle_estimated` until the period resets, and the console labels estimated job costs and budget spend with `(est)`. There are no transcript, diff, log-tail, prompt or session-content fields; source views stay on the live worker proxy (`ADR-0001`).
- `Msg.Filter`, `Msg.SelectJob`, `Msg.ClearSelection` and `Msg.ResumeBudget` drive pure `update(mut Model, move Msg)` transitions (owner resume delegates to `mill.budget.resume`, no new policy). `screen(model)` returns `Section`/`ScreenRow`/`Cell` values; end-to-end view-model journey tests cover failed-job filter/select/clear with estimated cost labels, monthly soft pause visibility and resume, and hostile metadata sanitization through filters/selections. Offline/unavailable source-view state is not modeled yet because the console has no source-view or worker-availability metadata; that joins the live-proxy adapter work.
- External strings (project, server and repo names, model ID) become `CellKind.Untrusted` cells sanitized before width clamping: ANSI/OSC sequences, C0/C1 controls, bidi formatters and zero-width/format scalars are stripped, line breaks and tabs collapse to spaces, and the result is hard-bounded in scan bytes and scalars then width-clamped with pure `ui.tokens.fit`. Mounts must draw them with a safe text leaf (`text_untrusted` in `pkg/tui`, styled text in `pkg/ui`) and never raw HTML or shell text.
- Why a pure view-model first: `pkg/ui` `ui` is a native-window FFI package (13 C sources, 20 system libraries, `allow_ffi`) that is not verified against the headless Linux gate yet. `ui.tokens` is pure Blood and cross-platform. The native mount path is a thin `pkg/ui` window or `pkg/tui` app translating `Screen` cells to widgets and forwarding widget clicks to `Msg`; add it in a follow-up PR with cross-platform CI evidence.

## Weft Marketplace fit

- `Weftsh/weft#2481` installs a pinned OpenCode 2.x server on a team's Weft server with BYO keys; Weft Factory can run its worker beside that server over localhost.
- Shared Marketplace servers keep their manual update rule; only dedicated Weft Factory workers receive managed releases.
- `#2481` keeps Weft's GitHub App read-only; Weft Factory uses its own role apps and does not widen it.
- Pin by digest and never follow `latest`; `#2481` found `latest` still pointed at 1.19.6.
- A Marketplace server sized 2 CPU / 2 GB has zero factory slots (`trd/07-autosizing.md`); the UI must say the worker needs a separate/larger server rather than promising it fits beside OpenCode.
