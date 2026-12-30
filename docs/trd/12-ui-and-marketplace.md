---
id: TRD-12
status: active
summary: Dashboard views, metadata-only live source viewing, environment profile UX and Weft Marketplace fit.
requirements: [PRD-7, PRD-15, PRD-19, PRD-31]
depends_on: [ADR-0001, TRD-03, TRD-09]
---

# TRD: UI and Marketplace fit

## Dashboard

- Built with `@opencode/ui` components behind the live-proxy boundary, reskinned with Weft colour, type and spacing; `weft.sh` homepage is the quality bar. Added UI primitives use shadcn/Tailwind only where `@opencode/ui` has no equivalent.
- **Metadata views** come from the control plane: projects, factories, providers, stage matrix, servers with computed slots/occupancy, runs list, needs a person, spend and throughput, PostHog mapping counts, updates/releases, environment profile status.
- **Source views** — session transcript, attempt diffs, log tail — are fetched live from the owning worker through an authenticated proxy request. Never stored, cached, logged or sent to analytics; responses carry `Cache-Control: no-store`. Worker offline shows metadata and “source unavailable.”
- Runs UX: like T3 Code, group by project, search by issue/branch/PR, show diffs by attempt and against base (live proxy), with active and needs-a-person runs first.
- Environment profile UX: show detected profile (prepare/start/healthcheck/env refs/services), let owner edit, “Test environment” runs setup + healthcheck in a sandbox with no model and no repo secrets unless approved; shows failing step and scrubbed logs. Secret values are entered only on the worker via worker CLI/UI, never in the control-plane console.
- Console must clearly label costs as estimated when usage is estimated and show budget state (soft paused/hard paused).

## Blood UI prototype (M0)

- `src/console.blood` (`mill.console`) is the metadata-only console view model; verification is `src/console_verify.blood`.
- `Dashboard` carries only metadata rows: projects, jobs (state, stage, model, provider, tokens, integer micro-USD cost with an estimated flag, duration, failover count), servers (slots/leased/free) and budget summaries derived from `mill.budget`. There are no transcript, diff, log-tail, prompt or session-content fields; source views stay on the live worker proxy (`ADR-0001`).
- `Msg.Filter`, `Msg.SelectJob` and `Msg.ClearSelection` drive pure `update(mut Model, move Msg)` transitions. `screen(model)` returns `Section`/`ScreenRow`/`Cell` values.
- External strings (project name, repo, model ID) become `CellKind.Untrusted` cells width-clamped with pure `ui.tokens.fit`; mounts must draw them with a safe text leaf (`text_untrusted` in `pkg/tui`, styled text in `pkg/ui`) and never raw HTML or shell text.
- Why a pure view-model first: `pkg/ui` `ui` is a native-window FFI package (13 C sources, 20 system libraries, `allow_ffi`) that is not verified against the headless Linux gate yet. `ui.tokens` is pure Blood and cross-platform. The native mount path is a thin `pkg/ui` window or `pkg/tui` app translating `Screen` cells to widgets and forwarding widget clicks to `Msg`; add it in a follow-up PR with cross-platform CI evidence.

## Weft Marketplace fit

- `Weftsh/weft#2481` installs a pinned OpenCode 2.x server on a team's Weft server with BYO keys; Weft Factory can run its worker beside that server over localhost.
- Shared Marketplace servers keep their manual update rule; only dedicated Weft Factory workers receive managed releases.
- `#2481` keeps Weft's GitHub App read-only; Weft Factory uses its own role apps and does not widen it.
- Pin by digest and never follow `latest`; `#2481` found `latest` still pointed at 1.19.6.
- A Marketplace server sized 2 CPU / 2 GB has zero factory slots (`trd/07-autosizing.md`); the UI must say the worker needs a separate/larger server rather than promising it fits beside OpenCode.
