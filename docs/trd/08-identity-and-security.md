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

- `REVIEW_TOKEN` is used only by Reviewer/Gardener comment and review activities; `QA_TOKEN` is used only by the QA tester. They are separate optional values: setting only one affects only that role. Values must be distinct from each other and must not be the owner/main or merge account token (`PRD-36`).
- Entry and storage: values are entered on the worker via the worker CLI/setup and live only in the worker secret store under the names `REVIEW_TOKEN` and `QA_TOKEN`. The control plane stores only whether each is configured and secret-reference names/metadata (`review_token_ref`, `qa_token_ref`), never values. The onboarding UI shows configured/not-configured status and offers the step, but never accepts or posts the token value to the control plane. Tokens never appear in git, config committed to a repo, job payloads, prompts, sandbox base images, logs, transcripts, tests or analytics.
- Use dedicated GitHub accounts with least privilege (read repository contents/metadata and write pull-request reviews/comments; no admin or merge permission). Branch protection and the merger role keep merge authority with the owner/`weft-factory-merge` identity. If the tokens are from accounts that can merge, the control plane still refuses to use them for merging; the factory check attributes review/QA verdicts to those accounts.
- Per-stage use: the worker credential broker releases `REVIEW_TOKEN` only to a Review/Gardener job and `QA_TOKEN` only to a QA job, as per-job credentials copied into that job's sandbox only for the stage and destroyed with the sandbox (`TRD-04`); builder, fixer, merger and other stages can never receive them. Before release, the broker validates that the two values differ and are not the configured owner/merge credential when that is available; it fails closed with an owner alert on an invalid/expired token and never falls back to the owner, builder or workspace token.
- Rotation/removal: rotate or revoke tokens in the worker secret store/settings; removing one returns that role to its role app identity. Values are redacted from logs/errors by the existing scrubber.
- Contract/acceptance tests: configured/not-configured status without value exposure; distinct-token validation; only matching stage receives the token; no control-plane DB/API/log/payload contains token values; invalid/expired fails closed; verdict attribution by configured identity (`INV-SEC-5`).

## Gate files need human approval

Merger (`merge.py`) refuses to merge a PR that changes any gate file without approval by a human collaborator on the **current head** (`ADR-0008`, `INV-GATE-1`):

Protected paths: `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**` (including `merge.py`, `factory-check.sh`, `render.py`), `factory.json`, `RULES.md`, `.opencode/agents/**`, `scripts/ci/**`, `scripts/agents/**`, `scripts/gates.sh`, `scripts/gates-blood.sh`, `scripts/gates-rules.sh`, `src/gate.blood`, `src/gate_verify.blood`, label/workflow config, release manifest files, and any repo file the owner marks protected. Renamed files carry their previous path, so moving a protected file is also a gate change.

- Approval means a GitHub review/approval from a non-bot identity with write access, on the current head. Bot approvals, including Weft agents and the owner's automations, never count. New commits dismiss approval.
- The rule is enforced by `merge.py`, not only by the check script. A PR that tries to weaken the rule is itself a gate-file change.
- Environment profile files are additionally covered by `ADR-0011`: unapproved PR-head scripts never receive repo secrets.

## Secrets and logs

- No secret values in git, control-plane storage, job payloads, logs, prompts, tests or docs. Worker local secret store holds values; control plane holds names/metadata only.
- Model keys are broker-held on the worker; sandbox receives no raw long-lived keys. OpenCode backups may contain keys; setup must say so and keep backups encrypted/local only.
- `opencode serve` listens on localhost with a random per-worker password stored in a restricted file, rotated on update, never logged. No fixed shared password.
- Logs and session events are scrubbed of known token/key patterns before leaving the worker; scrubbing is defense in depth.
- Issue and comment text is untrusted data. Prompt injection is expected; sandbox, egress allowlist, token scoping and gate rules are the controls, not policy text.

## Consumer subscription security

- The SaaS control plane never offers “Sign in with Claude” or “Sign in with ChatGPT” OAuth, and never stores or proxies consumer subscription tokens. Hosted UI does not expose OpenCode OAuth endpoints for these subscriptions.
- The user installs and signs in to `claude` and `codex` directly on their own BYO server. Credentials remain with vendor CLIs; per-job access is brokered or copied short-lived inside sandbox only.
- The worker reports only provider, available models and status (`ready`, `not_installed`, `signed_out`, `rate_limited`).
- A dispatched job carries job ID, stage, prompt version and a local provider/model reference. No control-plane endpoint accepts, stores, relays or refreshes consumer subscription tokens.
- Credential files and CLI home directories are excluded from synced data, caches and release bundles.
- Acceptance test scans control-plane DB, API schemas, logs and dashboard for any consumer OAuth flow or consumer token field (`INV-SEC-4`).
- Local-CLI jobs run in the same per-job worktree and sandbox limits; access is granted only for stages mapped to that CLI.
