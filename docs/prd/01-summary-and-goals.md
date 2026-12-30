---
id: PRD-01
status: active
summary: Product summary, problem, glue-first build philosophy, goals and non-goals.
requirements: [PRD-1, PRD-14, PRD-18]
depends_on: [PRD-02, PRD-05, ADR-0012]
---

# PRD: Summary, problem and goals

## Summary

Weft Factory turns the 16-agent factory that builds Weft into a reusable product. A team installs the Weft Factory GitHub App roles, picks repositories, connects a server it owns, chooses model providers and subscriptions, and switches stages on. The factory carries issues through to merged, deployed and released code, and asks a person only when stuck.

| Property | Value |
|---|---|
| Promise | Pick the repos and turn it on |
| Price | Hosted $5/month includes 2 servers; $3/month per extra server, prorated. Self-host is free. Models are paid by customer API keys, gateway accounts or local CLI subscriptions |
| Build rule | Glue first: import proven open-source packages and write the minimum possible code |
| Engine | OpenCode 2.7.0 (MIT), reused and reskinned to Weft's visual craft |
| Process | The 16-agent label state machine from `Weftsh/software-factory` (MIT) |
| First-party language | Blood, pinned; verification policy in `trd/13-verification-policy.md` |
| License | `FSL-1.1-ALv2`, source-available, same as the larger Weft codebase (`ADR-0012`) |
| First tenants | Weft, AssetRemix (`admin-remix/asset-getter-*`), Getter Suite add-on repos |

## Problem

- **Weekly caps:** a $200/month Claude plan runs out mid-week at factory volume. Once the weekly limit is gone, every run ends within seconds and the whole factory stands still, deploy watcher included, with no notice.
- **Hourly start caps:** Claude's label triggers drop starts above the hourly cap silently, which is why the coordinator starts at most 10 issues an hour.
- **One identity:** when every agent acts as the same GitHub account, GitHub cannot tell one agent from another, which weakens “nobody passes their own work.”
- **Not reusable:** setup means pasting 16 rendered prompts into scheduled tasks by hand for each repository, with no shared view of runs, spend or stuck work.
- **Raw frontier APIs** would cost thousands a month, and a smaller subscription only moves the weekly wall.
- **No safe place for repo setup:** each repo needs its own dependency install, services, env and secrets before an agent can work, and running arbitrary setup code near credentials is risky.

## Build philosophy: glue first

Always import and compose proven open-source packages instead of writing custom infrastructure. Weft Factory should be thin glue, and we write the minimum possible code.

Before writing custom infrastructure, check for a maintained library or an existing OpenCode or `software-factory` component. Any new custom component needs a written reason in its pull request explaining why an existing package does not fit. Check each dependency's license and pin its version. All first-party code that is not imported is Blood, with the verification standard in `TRD-13`.

## Goals

- Run the same 16-agent process on OpenCode, from webhooks and schedules we own, with no silent start cap, and with API routes that avoid consumer weekly caps.
- Route each stage to the cheapest model that holds its quality, keeping frontier models for judgment.
- Onboard in under 15 minutes to first successful run: install, pick repos, connect a server, choose providers, confirm environment, review automatic routing, switch on.
- Keep customer code, source views and secrets on customer servers; the control plane stores metadata only.
- Let each repo declare how to prepare, start and configure its job environment (startup scripts, services, env, secrets by reference).
- Enforce a server cap per plan, per-server job limits sized from the machine, and per-project budgets.
- Ship source-available and self-hostable under the Weft name and the same FSL license as Weft.

## Non-goals

- No paying for or reselling model usage.
- No consumer subscription OAuth, and no storing or proxying consumer subscription tokens. Users may run their own locally signed-in `claude` and `codex` CLIs on their own servers.
- No hosting customer builds on our infrastructure.
- No replacing GitHub labels as the state machine, and no other Git hosts in v1.
- No SQLite or alternative datastore/queue in v1.
- No console persistence of transcripts, diffs, logs or session content.
