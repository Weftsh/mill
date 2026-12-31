---
id: PRD-02
status: active
summary: Plans, pricing aligned with weft.sh, server caps and managed factory updates.
requirements: [PRD-6, PRD-14, PRD-19]
depends_on: [ADR-0005]
---

# PRD: Plans and pricing

Pricing mirrors the Weft game plan at `weft.sh/pricing`: a small flat fee for the hosted control plane, customer-paid servers, extra servers metered monthly, self-host free.

| Plan | Price | Servers | Concurrent jobs | Notes |
|---|---|---|---|---|
| Hosted | $5/month | 2 included; $3/month per extra server, prorated to the second | Auto-sized per server | Hosted control plane, continuous managed factory updates, BYO servers, BYOK or local CLIs |
| Team | Not priced yet; not built | To decide | Auto-sized per server | Intended for SSO/SCIM and larger org needs; do not publish a price until it is designed |
| Self-hosted | Free, source-available | No plan cap | Auto-sized per server | Same code; customer installs public releases themselves and runs updates |

The control plane refuses a server registration above the plan server limit and says which limit applied. Hosted includes two servers; the limit rises to the paid `server_quantity` only when `workspace_billing` has a hosted plan, `active` or `past_due` status, a stored subscription id and quantity above two. Canceled/incomplete, missing-subscription-id, missing-row, non-hosted billing or malformed billing state falls back closed to the included two servers, and `cancel_at_period_end` does not change the granted limit; all existing server rows count regardless of status. Self-hosted and enterprise plans are uncapped. Concurrent jobs are computed on each server from its CPU, memory and disk, weighted by stage, so a Rust or Playwright run takes more room than a scoreboard run. The owner may lower the computed limit, never raise it. The formula is in `trd/07-autosizing.md`.

Hosted subscription billing is managed through Stripe Hosted Checkout and the Stripe Customer Portal. Workspace members can read metadata-only plan/subscription status, and only workspace owners can open a portal session; Weft Factory never stores or displays card data, customer PII, Stripe customer/subscription ids in API responses or raw provider payloads (`ADR-0017`, `PRD-39`).

## Fair use and cost guardrails

The $5 price pays for a hosted control plane whose storage is metadata only (`ADR-0001`) and whose heavy work runs on customer servers. To keep that true, the Hosted plan has internal-to-published fair-use limits that must be decided and published before launch: metadata retention, run history retention, webhook/event volume and support expectations. Until those are set, no unlimited-storage promise is made.

## Factory updates included in the $5 plan

The $5/month Hosted plan pays for more than the hosted control plane and UI. Its core value is continuous, pushed, versioned factory updates to the customer's own servers, so customers keep getting improvements without maintaining prompts and scripts by hand.

| Part | What the customer gets |
|---|---|
| Release contents | One versioned release bundles all 16 agent prompts, `render.py`, `coordinator.py`, `merge.py`, security and quality gates, routing presets, environment profile schema and the pinned OpenCode worker image |
| Canary channel | Early releases, starting with internal tenants, then any customer server the owner puts on canary |
| Stable channel | Default. Receives a release after it passes canary health checks |
| Changelog preview | Before applying, the owner sees what changes, affected stages, breaking changes and any conflict with per-repo overrides |
| Delivery | Weft pushes the release over the worker's existing outbound connection, drains running jobs and switches between jobs. The owner chooses automatic delivery or approval after preview, and can pause or defer updates |
| Rollback | One click restores the previous release as a whole and pauses that server on it until the owner resumes updates |
| Per-repo overrides | Repo settings, custom repository instructions, stage toggles, environment profile refs and model choices are stored separately and reapplied on top of every release |

Team, when built, includes the same managed updates. Self-hosted users download and install the public releases themselves and run the update process on their own.
