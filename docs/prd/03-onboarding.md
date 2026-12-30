---
id: PRD-03
status: active
summary: Onboarding flow from GitHub install to first successful run, including environment profile detection.
requirements: [PRD-1, PRD-2, PRD-16, PRD-31, PRD-36]
depends_on: [TRD-04, TRD-05, TRD-08]
---

# PRD: Onboarding

Target: under 15 minutes from install to first successful run for a repo the user knows. Measure time-to-first-successful-run and step drop-off; do not assume the target is met until outside users complete it. The quick-start path defers optional steps (PostHog, extra projects, custom overrides, optional role apps) until after the first run.

## Steps

1. **Install the Weft Factory GitHub App roles.** Choose repositories and the board repository if plans live apart from code. Hosted onboarding should present the role apps as one guided install; self-host can create them through GitHub's App Manifest flow. See `trd/08-identity-and-security.md`.
2. **Optional: add dedicated Review and QA tokens.** If you want separate GitHub identities to drive reviews and QA comments instead of (or alongside) the role apps, add an optional `REVIEW_TOKEN` and an optional `QA_TOKEN` on the worker. Each may be set independently; any missing token uses the matching role app identity. During onboarding the UI records only whether to configure each optional token; the actual values are entered through the worker CLI/secret store when the server connects in step 5 or later in settings — the UI never asks for or posts token values to the control plane. Use dedicated automation machine accounts with fine-grained personal access tokens (not short-lived GitHub App installation tokens; never the owner/merger account), with distinct GitHub identity IDs and only the permissions needed to read the repository and post reviews/comments; their reviews never count as human gate-file approval. The worker-side review/comment broker holds each token and performs GitHub review/comment calls for its stage, so raw token values never enter a job sandbox or control plane. The owner/main account or merge app remains the only identity that merges. This step can be skipped and added later in settings (`trd/08-identity-and-security.md`).
3. **Assign a project.** Group selected repositories into a new or existing project, or accept the default project. A repository belongs to one project at a time.
4. **Seed the factory.** The app creates labels with `scripts/labels.sh` and opens a pull request adding `merge.py`, `factory-check.sh` and the factory check.
5. **Connect a server.** One install command on a VPS, or the worker beside a Weft Marketplace OpenCode server. The worker connects outbound, so no inbound port opens. The command is signed and checksum-verified.
6. **Choose providers and subscriptions.** Check off API/gateway keys, local CLI subscriptions on the user's server, or both.
7. **Review automatic routing.** Weft Factory generates assignments for every model-calling stage and utility. The user can override any stage or reset it to automatic.
8. **Confirm the environment profile.** Weft Factory detects `prepare`, `start`, `healthcheck`, services and environment needs from the repo (devcontainer, lockfiles, package scripts, Playwright/Cargo config) and shows them for confirmation or edit. “Test environment” runs setup and healthcheck in a sandbox with no model. See `trd/05-environment-profiles.md`.
9. **Confirm commands.** Detected `GATES`, `STACK_UP`, `WALK` and other repo commands are shown for confirmation.
10. **Connect PostHog (optional).** Per repository: US, EU or self-hosted host, Project ID, API key stored on the worker, generated webhook URL and secret.
11. **Turn stages on.** Default order from `docs/setup.md`: Reviewer and QA tester, then Fixer and Merger, then Issue checker, Builder and Coordinator, then Planner, the rest last.
12. **Watch the first runs.** `stop-all` on any open issue stops new work, as today.

## Environment detection rules

- Propose a profile only; never run setup before the owner confirms or before a worker is connected.
- Public/PR-head changes to setup or startup scripts are untrusted and cannot receive repo secrets until a human approves (`ADR-0011`).
- A failed environment test shows the failing command and logs (scrubbed) without calling a model or changing GitHub labels.
- A repo that needs no setup still gets an explicit empty profile so jobs are reproducible.

## Onboarding acceptance checks

- A new user can reach a first successful ops run with only steps 1, 3–5, 7 and 11 required.
- Every optional step can be skipped and added later from settings.
- The UI never asks the user to paste a secret into the control plane; secrets are entered on the worker or in the worker CLI.
- Optional `REVIEW_TOKEN` and `QA_TOKEN` can each be added later on the worker; configured/not-configured status is shown without revealing values. Missing tokens use the matching role app identity; configured but invalid/expired tokens fail closed with an alert and never fall back to the owner or another role, and neither token can act as the merger or count as human gate approval.
