---
id: PRD-06
status: active
summary: Optional PostHog loop from production errors and feedback to issues, fixes, deploy checks and scoreboard.
requirements: [PRD-20, PRD-21, PRD-22, PRD-23]
depends_on: [TRD-10, ADR-0007]
---

# PRD: PostHog error and feedback loop

Each repository can connect to PostHog for a closed loop from production errors and user feedback to issues, fixes, deployment checks and a daily report. The connection is optional; a repository that skips it works exactly as before.

## Optional connection during setup

- Per repository, enter the PostHog host — US Cloud (`https://us.posthog.com`), EU Cloud (`https://eu.posthog.com`) or a self-hosted HTTPS URL — and the Project ID.
- Store the PostHog API key on the customer's worker. Weft Factory generates a per-repo webhook URL and a rotatable signing secret, and setup confirms the connection with a test event.
- Turn error tracking and feedback tracking on independently. Choose in-app feedback event names and surveys to include, and filter by environment or service if several repositories share a PostHog project.
- A user can add, test, rotate or disconnect the integration later. Disconnecting stops new intake and removes stored credentials.

## Errors, deployments and feedback

| Input | Handled by | Behavior |
|---|---|---|
| New or recurring production exception | Error fixer | Opens one deduplicated GitHub issue labeled `bug`, `error-fix` and `needs-check`, adding `urgent` for severe spikes or errors returning after a fix. Includes a redacted stack trace, release SHA, occurrence count and PostHog link. Further occurrences update that issue |
| Error spike after a merge | Deploy watcher | Compares PostHog error rates before and after each deployment. A sustained spike opens a revert pull request with both rates. The revert goes through normal checks and requires human approval to merge in v1 |
| In-app feedback or Survey response: bug | Feedback intake → Issue checker | Creates or links an issue with `needs-check` and a link to the event and, if the owner allows it, the session recording |
| In-app feedback or Survey response: feature request | Feedback intake → a person | Routes to `needs-human` (default) or `needs-plan` per repository policy. Feature requests never ship automatically without a person's approval by default. Unclear submissions go to `needs-human` |

## Safety and accounting rules

- Feedback intake is a small component, not a 17th agent. It classifies clear submissions by rules and uses a cheap model only when the category is unclear. The model call is metered, budgeted and counted in the routing matrix (`ADR-0004`).
- Error fixer keeps its limits and safety rules: group errors with the same cause, one issue per PostHog error, never resolve an error just to shorten the list. Suspected security problems go to a private security advisory.
- Emails, names, IP addresses, tokens and raw event data are removed before anything is written to GitHub or a model prompt. For public repositories, sensitive feedback goes to the private board instead.
- If PostHog is unreachable, Deploy watcher reports that it could not watch and never opens a revert on a guess.
- **Auto-revert PRs are created, not auto-merged in v1.** A human must approve merging a revert. This avoids reverting a good change because of unrelated traffic or an error spike.
- PostHog webhook deliveries are signed with the per-repo signing key; see `ADR-0007` and `trd/10-posthog.md`.

## Closed-loop Scoreboard

Daily and weekly Scoreboard digests are segmented by project and add three PostHog lines for each connected repository: errors triaged and resolved, feedback items converted into pull requests, and revert pull requests opened after post-deploy regressions, including how many of those reverts merged. Each count links to the underlying issues or pull requests in the dashboard.
