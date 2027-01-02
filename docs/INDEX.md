# Documentation Index

Read [`AGENTS.md`](../AGENTS.md) first. Then load only the context packet and canonical docs for your task. Every file has front matter with a short `summary`.

## Core

| Doc | Summary |
|---|---|
| [`../RULES.md`](../RULES.md) | Deterministic rules R-01..R-15 and enforcement map |
| [`STATUS.md`](STATUS.md) | Current state, milestone, open questions |
| [`GLOSSARY.md`](GLOSSARY.md) | Shared terms |
| [`TRACEABILITY.md`](TRACEABILITY.md) | Requirements → design → invariants |
| [`process/agent-workflow.md`](process/agent-workflow.md) | Sonnet author, Muse Ember reviewer, Hy4.1 flash QA and DeepSeek V4.1 Flash merger flow, verdict format, merge guard |
| [`process/lessons.md`](process/lessons.md) | Append-only solved-mistake log and the rule each became |

## Operations

| Doc | Summary |
|---|---|
| [`ops/deployment.md`](ops/deployment.md) | Production deployment, edge TLS examples, env reference and pending hardening |

## PRD

| Doc | Summary |
|---|---|
| [`prd/01-summary-and-goals.md`](prd/01-summary-and-goals.md) | Summary, problem, glue-first philosophy, goals and non-goals |
| [`prd/02-plans-and-pricing.md`](prd/02-plans-and-pricing.md) | Hosted/self-host pricing aligned with weft.sh, included updates |
| [`prd/03-onboarding.md`](prd/03-onboarding.md) | Onboarding flow, environment detection, auto-detection and quick start |
| [`prd/04-providers-and-subscriptions.md`](prd/04-providers-and-subscriptions.md) | Provider choices, automatic routing, consumer subscription boundary |
| [`prd/05-stages-and-routing.md`](prd/05-stages-and-routing.md) | 16 stages, deterministic scripts vs model callers, tiers and weights |
| [`prd/06-posthog.md`](prd/06-posthog.md) | Errors, feedback, deploy watcher, scoreboard loop |
| [`prd/07-projects-and-budgets.md`](prd/07-projects-and-budgets.md) | Workspace → project → repos, spend, budgets, reports |
| [`prd/08-failover.md`](prd/08-failover.md) | Fallback chains, cooldowns, spillover guardrails, reporting |
| [`prd/09-requirements.md`](prd/09-requirements.md) | Canonical requirement IDs `PRD-1`…`PRD-39` |
| [`prd/10-metrics-and-rollout.md`](prd/10-metrics-and-rollout.md) | Success metrics, operational metrics, rollout phases |
| [`prd/11-licensing-and-risks.md`](prd/11-licensing-and-risks.md) | FSL licensing, risks, open questions |

## TRD

| Doc | Summary |
|---|---|
| [`trd/01-architecture.md`](trd/01-architecture.md) | Glue-first constraint, component map, data flow |
| [`trd/02-reuse-maps.md`](trd/02-reuse-maps.md) | OpenCode reuse, software-factory reuse, T3 Code patterns |
| [`trd/03-control-plane.md`](trd/03-control-plane.md) | Webhooks, cron, labels, queue, dedupe, metadata-only console |
| [`trd/04-worker-and-sandbox.md`](trd/04-worker-and-sandbox.md) | Worker protocol, per-job sandbox, credential broker, lifecycle |
| [`trd/05-environment-profiles.md`](trd/05-environment-profiles.md) | Setup/startup scripts, env injection, services, caching, trust |
| [`trd/06-routing-failover.md`](trd/06-routing-failover.md) | Provider discovery, routing algorithm, local CLIs, failover |
| [`trd/07-autosizing.md`](trd/07-autosizing.md) | Server caps, slot capacity, weights, scheduling |
| [`trd/08-identity-and-security.md`](trd/08-identity-and-security.md) | GitHub App roles, tokens, secrets, gate-file approval, consumer security |
| [`trd/09-updates.md`](trd/09-updates.md) | Signed releases, canary/stable, delivery, rollback, migrations |
| [`trd/10-posthog.md`](trd/10-posthog.md) | Webhook signing, dedupe, deploy comparison, config |
| [`trd/11-projects-usage-budgets.md`](trd/11-projects-usage-budgets.md) | Usage ledger, budgets, hard caps, reports/digests |
| [`trd/12-ui-and-marketplace.md`](trd/12-ui-and-marketplace.md) | Dashboard views, Marketplace fit, update rules |
| [`trd/13-verification-policy.md`](trd/13-verification-policy.md) | Blood boundary, formal verification standard, CI gates |
| [`trd/14-failures-and-milestones.md`](trd/14-failures-and-milestones.md) | Failure behavior, milestones M0–M6 |

## Decisions

| ADR | Decision |
|---|---|
| [`adr/0001-metadata-only-console.md`](adr/0001-metadata-only-console.md) | Console stores metadata only; source views are proxied |
| [`adr/0002-whole-runtime-sandbox.md`](adr/0002-whole-runtime-sandbox.md) | Whole stage runtime runs in a per-job sandbox |
| [`adr/0003-autosizing-capacity.md`](adr/0003-autosizing-capacity.md) | Capacity from totals minus reserves; no over-size exception |
| [`adr/0004-routing-matrix-model-callers.md`](adr/0004-routing-matrix-model-callers.md) | Routing matrix covers only model callers |
| [`adr/0005-pricing-aligned-with-weft.md`](adr/0005-pricing-aligned-with-weft.md) | Pricing mirrors weft.sh hosted model |
| [`adr/0006-budget-enforcement.md`](adr/0006-budget-enforcement.md) | Budgets backed by provider caps and per-job limits |
| [`adr/0007-posthog-signing.md`](adr/0007-posthog-signing.md) | PostHog webhook signing key and verification |
| [`adr/0008-gate-file-human-approval.md`](adr/0008-gate-file-human-approval.md) | Gate files need human approval to merge |
| [`adr/0009-postgres-only.md`](adr/0009-postgres-only.md) | Postgres is the only datastore/queue backend |
| [`adr/0010-blood-and-formal-verification.md`](adr/0010-blood-and-formal-verification.md) | Blood first-party code and verification standard |
| [`adr/0011-environment-profiles.md`](adr/0011-environment-profiles.md) | Environment profiles for scripts and env injection |
| [`adr/0012-repo-name-and-fsl-license.md`](adr/0012-repo-name-and-fsl-license.md) | Repo `Weftsh/mill`, license `FSL-1.1-ALv2` |
| [`adr/0013-reuse-opencode-webhook-plugins.md`](adr/0013-reuse-opencode-webhook-plugins.md) | Reuse MIT opencode-github-triggers + job hook and opencode-slack-notify; do not rebuild |
| [`adr/0014-stripe-hosted-checkout-billing.md`](adr/0014-stripe-hosted-checkout-billing.md) | Stripe Hosted Checkout and metadata-only billing webhook |
| [`adr/0015-github-oauth-console-login.md`](adr/0015-github-oauth-console-login.md) | Hosted GitHub OAuth console login and workspace membership |
| [`adr/0016-stripe-checkout-session-creation.md`](adr/0016-stripe-checkout-session-creation.md) | Authenticated owner-only Stripe Checkout Session creation and metadata-only client |
| [`adr/0017-stripe-billing-portal-and-status.md`](adr/0017-stripe-billing-portal-and-status.md) | Member-read billing status and owner-only Stripe Billing Portal sessions |
| [`adr/0018-worker-runtime-websocket-protocol.md`](adr/0018-worker-runtime-websocket-protocol.md) | Worker runtime v1 WebSocket protocol, gateway, store and shim first slice |
| [`adr/0019-github-app-onboarding-registry.md`](adr/0019-github-app-onboarding-registry.md) | Metadata-only GitHub App onboarding registry, self-host manifests and install state |
| [`adr/0020-hosted-console-ui.md`](adr/0020-hosted-console-ui.md) | Hosted console UI: Blood server-rendered HTML, metadata pages including budget and updates/releases views (global release metadata + workspace rollout rows), minimal JS action glue, CSP and no Node build chain; workspace member management |
| [`adr/0021-github-app-credential-boundary.md`](adr/0021-github-app-credential-boundary.md) | Pure GitHub App credential boundary contract, strict KMS/secret-ref grammar, TTL caps, lease/replay binding and signer capability gate |
| [`adr/0022-github-app-manifest-and-label-mapping.md`](adr/0022-github-app-manifest-and-label-mapping.md) | Pure offline GitHub App manifest/provisioning-conversion and role bot label/trigger helpers; canonical strict self-host manifest generator for the onboarding route (consolidated with `ADR-0019`) |
| [`adr/0024-worker-job-payload-and-budget-admission.md`](adr/0024-worker-job-payload-and-budget-admission.md) | Worker protocol v2 lease-bound metadata payload and atomic claim budget admission |
| [`adr/0025-server-registration-and-hosted-server-limit.md`](adr/0025-server-registration-and-hosted-server-limit.md) | Authenticated metadata-only server registration and hosted plan server-limit enforcement |
| [`adr/0026-environment-profile-runner.md`](adr/0026-environment-profile-runner.md) | Environment profile metadata, protocol v3 and worker lifecycle runner |
| [`adr/0027-worker-lease-grant-metadata.md`](adr/0027-worker-lease-grant-metadata.md) | Lease-bound GitHub App grant metadata endpoint and replay ledger; no token minting |
| [`adr/0028-job-intake-payload.md`](adr/0028-job-intake-payload.md) | Job intake writes caps, budget estimate, environment and model chain from server configuration; console editing of that configuration |
| [`adr/0029-claim-skip-budget-any-model.md`](adr/0029-claim-skip-budget-any-model.md) | Claim skips over-budget jobs (bounded) and needs only one ready model chain entry |
| [`adr/0030-docker-sandbox-and-opencode-adapter.md`](adr/0030-docker-sandbox-and-opencode-adapter.md) | Docker per-job sandbox, broker-only egress and pinned OpenCode 2.7.0 adapter; proven and unproven |
| [`adr/0031-worker-shim-docker-sandbox.md`](adr/0031-worker-shim-docker-sandbox.md) | Worker shim runs leased jobs in the Docker sandbox: lease upkeep, leftovers, dev-only stage |
| [`adr/0032-model-credential-broker.md`](adr/0032-model-credential-broker.md) | Worker model-credential broker: per-job grants, chain allowlist, fail-closed metering and caps; proven and unproven |
| [`adr/0033-worker-repository-checkout.md`](adr/0033-worker-repository-checkout.md) | Worker-side repository checkout into the sandbox: fetch container, dev-only token source; proven and unproven |
| [`adr/0034-worker-shim-broker-checkout-opencode.md`](adr/0034-worker-shim-broker-checkout-opencode.md) | Shim wires pumped checkout, the per-attempt broker and the OpenCode stage through it; dev-only, proven and unproven |
| [`adr/0035-gateway-periodic-lease-expiry-sweep.md`](adr/0035-gateway-periodic-lease-expiry-sweep.md) | Worker gateway periodic due-lease expiry sweep across workspaces: config, store reuse, proven and limits |
| [`adr/0036-lease-granted-from-fork.md`](adr/0036-lease-granted-from-fork.md) | Protocol v4: head-bound PR fork status in `lease_granted`; shim passes it to checkout so classified same-repo PR jobs can fetch |
| [`adr/0037-worker-stage-prompt-fetch.md`](adr/0037-worker-stage-prompt-fetch.md) | Worker-side stage prompt from the leased issue/PR on the host with the dev token; bounded parse/render, never logged or stored |
| [`adr/0038-broker-upstream-identity-headers.md`](adr/0038-broker-upstream-identity-headers.md) | Broker upstream requests add fixed `User-Agent` and per-attempt `x-opencode-session` headers for hosted routing |
| [`adr/0039-worker-builder-publish.md`](adr/0039-worker-builder-publish.md) | Worker-side builder publish: pumped diff into a hardened push container, unique branch push, host GitHub API PR |
| [`adr/0040-review-qa-verdicts-and-merger-gate.md`](adr/0040-review-qa-verdicts-and-merger-gate.md) | Reviewer/QA verdict files posted as head-bound PR comments; merger script stage checks PASS/PASS + green CI on exact head before squash merge |
| [`adr/0041-broker-scoped-github-access.md`](adr/0041-broker-scoped-github-access.md) | Per-attempt sandbox GitHub broker: narrow allowlisted API actions, lease/role/repo/head-bound grants, opaque per-job token, pure policy/model first; alternatives evaluated and reuse notes |
| [`adr/0042-open-artifacts-per-user-bridge.md`](adr/0042-open-artifacts-per-user-bridge.md) | Opt-in per-user Open Artifacts bridge policy: default-off two-key connection, metadata-only boundary, per-job relay `woa_` token, action/path/quota rules; service/relay/live test pending |
| [`adr/0043-host-side-slack-outbound-notifier.md`](adr/0043-host-side-slack-outbound-notifier.md) | Host-side outbound Slack notifier on pinned `opencode-slack-notify`: metadata-only event policy/mapping, host-only webhook URL boundary, thin host bridge, no interactive/digest claims |
| [`adr/0044-aws-kms-github-app-signing.md`](adr/0044-aws-kms-github-app-signing.md) | AWS KMS RS256 GitHub App JWT signer boundary (private key never in worker/control plane), grant-scoped signing, GitHub installation ownership verification and metadata-only pending-to-installed promotion contract |

## Invariants and context packets

| Doc | Summary |
|---|---|
| [`invariants/README.md`](invariants/README.md) | Invariant format and model/property requirements |
| [`invariants/control-plane.md`](invariants/control-plane.md) | Job, delivery, lease and metadata invariants |
| [`invariants/security.md`](invariants/security.md) | Sandbox, secret, environment and gate invariants |
| [`invariants/routing-budgets.md`](invariants/routing-budgets.md) | Routing, failover, budget and slot invariants |
| [`invariants/updates-environments.md`](invariants/updates-environments.md) | Update, rollback, environment and cache invariants |
| [`context/README.md`](context/README.md) | How to use task packets |
| [`context/control-plane.md`](context/control-plane.md) | Control-plane tasks |
| [`context/worker.md`](context/worker.md) | Worker and sandbox tasks |
| [`context/routing-and-budgets.md`](context/routing-and-budgets.md) | Routing, failover, spend, slots |
| [`context/security.md`](context/security.md) | Identity, approvals, secrets |
| [`context/environment-profiles.md`](context/environment-profiles.md) | Environment profile tasks |
| [`context/updates.md`](context/updates.md) | Release delivery and rollback |
| [`context/verification.md`](context/verification.md) | Blood and proof work |
