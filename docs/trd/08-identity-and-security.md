---
id: TRD-08
status: active
summary: GitHub App roles, optional review/QA tokens, token/scoping rules, gate-file approval, secrets, sandbox rules and consumer subscription security.
requirements: [PRD-11, PRD-12, PRD-18, PRD-34, PRD-36]
depends_on: [ADR-0002, ADR-0008, TRD-04, ADR-0007]
---

# TRD: Identity and security

## GitHub App roles

Hosted uses five Weft-published role apps; self-host operators register their own five apps through GitHub's App Manifest flow. Onboarding installs the roles together. Every role is a distinct GitHub App identity, so GitHub cannot confuse a builder with a reviewer or merger.

| GitHub App | Used by | Access |
|---|---|---|
| `weft-factory-build` | Builder, Fixer, Error fixer, Planner, Design explorer, Issue checker | Contents, pull requests and issues write |
| `weft-factory-qa` | QA tester | Contents read; comments and issues write |
| `weft-factory-review` | Reviewer, Gardener | Contents read; reviews and issues write |
| `weft-factory-merge` | Merger, Coordinator | Write; the only identity allowed to merge |
| `weft-factory-ops` | Deploy watcher, Releaser, Release watcher, Questions, Scoreboard | As each stage needs; releases write only for Releaser |

- App private keys live in KMS/envelope-encrypted storage, never on workers. Installation tokens last one hour, are minted per job and role, bound to the leased repo/role/TTL, and travel only over the worker's authenticated connection. A worker cannot request tokens for another repo, role or tenant (`INV-SEC-3`).
- The factory check counts verdicts from the QA and Review apps — or from the configured `QA_TOKEN` / `REVIEW_TOKEN` account identities when those optional tokens are set — instead of one shared account.
- Branch rules on `main` require CI and the factory check; setup guides the owner through enabling them.

## Optional Review and QA tokens

Onboarding offers an optional worker-side step to add dedicated GitHub tokens for the accounts that drive reviews and QA comments. Either token may be omitted; when omitted, that role uses the matching GitHub App identity (`weft-factory-review` or `weft-factory-qa`).

- `REVIEW_TOKEN` is used only for Reviewer/Gardener comment and review activities; `QA_TOKEN` is used only by the QA tester. They are separate optional values: setting only one affects only that role. GitHub identity IDs for `REVIEW_TOKEN`, `QA_TOKEN`, the owner merge identity and the merge app must be distinct; comparing raw token strings is not sufficient (two tokens can belong to the same account). Values must not belong to the owner/main/merge account (`PRD-36`).
- Entry and storage: values are entered on the worker via the worker CLI/setup and live only in the worker secret store under the names `REVIEW_TOKEN` and `QA_TOKEN`. The control plane stores only configured status and secret-reference names/metadata (`review_token_ref`, `qa_token_ref`), never values. The onboarding UI offers the step and shows configured/not-configured status, but never accepts or posts the token value to the control plane. Tokens never appear in git, committed config, job payloads, prompts, sandbox images or environments, logs, transcripts, tests or analytics.
- Use dedicated automation machine accounts with least-privilege fine-grained personal access tokens (not short-lived GitHub App installation tokens) for `REVIEW_TOKEN`/`QA_TOKEN`: read repository contents/metadata and write pull-request reviews/comments; no admin and no merge permission. At configuration/rotation the worker validates each configured token's GitHub identity via the GitHub API (login/id/account type) and fails closed with an owner alert if it is missing, invalid, expired, not distinct from the other role or the owner/merge identity, or if a configured token has unexpected permissions. Never fall back to the owner, builder, merge or workspace token on an invalid configured token; absent tokens fall back to the matching role app identity.
- **No sandbox token exposure:** raw `REVIEW_TOKEN`/`QA_TOKEN` values never enter a job sandbox. The worker-side credential broker holds the token and exposes only a scoped review/comment broker endpoint for that leased Review/QA job (bound to repo, PR/head SHA and role). The stage's tools send the comment/review payload to the broker; the broker posts it to GitHub with the configured identity and returns metadata. The sandbox never receives the token in env, files, prompts, job payload or logs; destroying the job destroys the broker grant.
- When a configured token is present, that role's review/QA comments, verdicts and verdict labels are posted through the worker broker with the configured identity; the role app installation token is still used for repository operations that role needs beyond those comment/label actions, and is never substituted for a configured token on comments.
- **Gate approval semantics and identity registry:** configured Review/QA token identities are automation identities for the merge gate. At configuration/rotation the worker reports non-secret identity metadata (GitHub account ID, login and account type; never the token value) to the control plane, which keeps a non-secret registry of current and previously configured Review/QA identities so old reviews remain non-human after rotation. Even if the account has repository write access, the merge-gate adapter marks any identity in that registry as non-human (`is_bot`) so their reviews/approvals never satisfy human gate-file approval (`ADR-0008`, `INV-GATE-1`). If the registry is unavailable or an approving/review identity cannot be checked, the merge gate fails closed and refuses to merge. Configured review/QA identities can never merge; branch protection and the merger role keep merge authority with the owner/`weft-factory-merge` identity.
- Rotation/removal: rotate or revoke tokens in the worker secret store/settings; removing one returns that role to its role app identity. Values are redacted from logs/errors by the existing scrubber.
- Contract/acceptance tests: configured/not-configured status without value exposure; GitHub identity distinctness checks; only matching stage broker grant can post reviews/comments; raw token never in sandbox/control-plane DB/API/logs/payloads; configured accounts marked non-human and never count as gate approval; invalid/expired fails closed; verdict attribution by configured identity (`INV-SEC-5`).

## Gate files need human approval

Merger (`merge.py`) refuses to merge a PR that changes any gate file without approval by a human collaborator on the **current head** (`ADR-0008`, `INV-GATE-1`):

Protected paths: `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**` (including `merge.py`, `factory-check.sh`, `render.py`), `factory.json`, `RULES.md`, `.opencode/agents/**`, `scripts/ci/**`, `scripts/agents/**`, `scripts/gates.sh`, `scripts/gates-blood.sh`, `scripts/gates-rules.sh`, `src/gate.blood`, `src/gate_verify.blood`, label/workflow config, release manifest files, and any repo file the owner marks protected. Renamed files carry their previous path, so moving a protected file is also a gate change.

- Approval means a GitHub review/approval from a non-bot human identity with write access, on the current head. Bot approvals, including Weft agents, configured `REVIEW_TOKEN`/`QA_TOKEN` automation identities and the owner's automations, never count. New commits dismiss approval.
- The rule is enforced by `merge.py`, not only by the check script. A PR that tries to weaken the rule is itself a gate-file change.
- Environment profile files are additionally covered by `ADR-0011`: unapproved PR-head scripts never receive repo secrets.

## Secrets and logs

- No secret values in git, control-plane storage, job payloads, logs, prompts, tests or docs. Worker local secret store holds values; control plane holds names/metadata only.
- Model keys are broker-held on the worker; sandbox receives no raw long-lived keys. OpenCode backups may contain keys; setup must say so and keep backups encrypted/local only.
- `opencode serve` listens on localhost with a random per-worker password stored in a restricted file, rotated on update, never logged. No fixed shared password.
- Logs and session events are scrubbed of known token/key patterns before leaving the worker; scrubbing is defense in depth.
- Issue and comment text is untrusted data. Prompt injection is expected; sandbox, egress allowlist, token scoping and gate rules are the controls, not policy text.

## Hosted billing and payment data

- Hosted billing uses Stripe Hosted Checkout; Weft Factory never stores card data, email, customer name, raw Stripe webhook payloads or signature headers (`ADR-0014`, `PRD-37`). Postgres tables `workspace_billing` and `stripe_webhook_event` store only Stripe ids, plan, server quantity, mapped status and timestamps.
- `STRIPE_WEBHOOK_SECRET` is read from the process environment only, never committed, logged or stored in the database; missing/empty/whitespace-only configuration fails closed `503`. Signature verification happens before parsing or DB access over the exact raw body with HMAC-SHA256 via the pinned `crypto` package service wired at the root to audited `crypto.awslc.Sys`/`crypto.awslc.Live` (AWS-LC); production modules contain no `std.crypto` primitive and signature hex comparison is a fixed-work 64-byte loop. Event `created` and period timestamps are bounded to `<= 9_000_000_000` (out-of-range `400` before DB access); invoice events must resolve a subscription id and invoice service period end comes only from `lines.data[].period.end` (not top-level `period_end`). `crypto.Unaudited` remains test-only. Logs contain only route/status metadata.

## Consumer subscription security

- The SaaS control plane never offers “Sign in with Claude” or “Sign in with ChatGPT” OAuth, and never stores or proxies consumer subscription tokens. Hosted UI does not expose OpenCode OAuth endpoints for these subscriptions.
- The user installs and signs in to `claude` and `codex` directly on their own BYO server. Credentials remain with vendor CLIs; per-job access is brokered or copied short-lived inside sandbox only.
- The worker reports only provider, available models and status (`ready`, `not_installed`, `signed_out`, `rate_limited`).
- A dispatched job carries job ID, stage, prompt version and a local provider/model reference. No control-plane endpoint accepts, stores, relays or refreshes consumer subscription tokens.
- Credential files and CLI home directories are excluded from synced data, caches and release bundles.
- Acceptance test scans control-plane DB, API schemas, logs and dashboard for any consumer OAuth flow or consumer token field (`INV-SEC-4`).
- Local-CLI jobs run in the same per-job worktree and sandbox limits; access is granted only for stages mapped to that CLI.
