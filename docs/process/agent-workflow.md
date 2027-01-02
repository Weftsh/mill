---
id: AGENT-WORKFLOW
status: active
summary: Sonnet author, Muse Ember reviewer, Hy4.1 flash QA and DeepSeek V4.1 Flash merger agent workflow, labels, verdict format and merge guard.
requirements: [PRD-35]
depends_on: [RULES, TRD-13]
---

# Agent workflow

Every change lands through a pull request. One author (`console-anthropic/claude-sonnet-5-6`) writes code and tests; a reviewer
(`opencode-go/muse-ember-1.1`) and a QA agent (`opencode-go/hy4-flash`), separate agents, check it
independently; a separate merger agent lands it only after CI is green and the guard script allows it.

## Roles

| Agent | Model | File | May edit | Output |
|---|---|---|---|---|
| Author | `console-anthropic/claude-sonnet-5-6` | — | branch files | commits pushed to the PR branch |
| Reviewer | `opencode-go/muse-ember-1.1` | `.opencode/agents/reviewer.md` | nothing | `VERDICT: PASS` or `VERDICT: BLOCK` comment + labels |
| QA | `opencode-go/hy4-flash` | `.opencode/agents/qa.md` | `scripts/testing/*`, `src/*_verify.blood` | `TEST VERDICT: PASS` or `TEST VERDICT: FAIL` comment + labels + reusable scripts |
| Merger | `opencode-go/deepseek-v4.1-flash` | `.opencode/agents/merger.md` | nothing | runs `merge_pr.py --merge`; merges or reports blockers |

In a session where custom agent IDs are not selectable, launch `general` subagents with
`model: opencode-go/muse-ember-1.1` for reviewer, `model: opencode-go/hy4-flash` for QA (one
subagent each), and `model: opencode-go/deepseek-v4.1-flash` for merger, plus the matching
agent file as the prompt.

## PR flow

1. Author branches from `main`, commits in small scoped commits, runs `./scripts/gates.sh`, pushes
   and opens a PR with a verification matrix (invariant → model/test → command → verdict).
2. Reviewer and QA are launched together against the head SHA. Both read `AGENTS.md`, `RULES.md`
   and the relevant `docs/context/` packet. Reviewer checks correctness, invariants, proof
   strength and rules; QA builds/runs the real binary and writes reusable checks under
   `scripts/testing/` when a needed check is missing.
3. Reviewer posts one comment on the PR:

   ```text
   VERDICT: PASS
   Commit `<40-char head SHA>`

   <findings, verification matrix check, Rules impact: ...>
   — Reviewer
   ```

   On pass: `gh pr edit <n> --add-label review-pass --remove-label needs-fix`.
   On block: `gh pr edit <n> --remove-label review-pass --add-label needs-fix`.
4. QA posts one comment:

   ```text
   TEST VERDICT: PASS
   Commit `<40-char head SHA>`

   | Checked | Command | Saw | Result |
   |---|---|---|---|
   <rows>
   — QA
   ```

   On pass: `gh pr edit <n> --add-label qa-pass --remove-label needs-fix`.
   On fail: `gh pr edit <n> --remove-label qa-pass --add-label needs-fix`.
5. If either blocks, the author fixes, pushes, and both agents run again against the new head.
   Old verdicts are stale by design: the guard matches full commit SHAs. **Round cap:** reviewer and QA
   each count their own signed verdict comments on the PR and may post at most three rounds total.
   If a third round ends in BLOCK/FAIL, stop and report an escalation to the owner with the remaining
   blockers; do not post a fourth-round verdict unless the owner explicitly authorizes a new round
   in the caller prompt or PR thread.
6. When CI is green and both labels are set, the merger runs:

   ```sh
   python3 scripts/agents/merge_pr.py <n>          # dry run: print decision
   python3 scripts/agents/merge_pr.py <n> --merge  # squash-merge only if guard allows
   ```

   The guard refuses unless: PR is open, not a draft, base `main`, mergeable; every check is
   `pass`; required checks `blood`, `rules` and `postgres` exist; labels `review-pass` and `qa-pass` are
   present; `needs-fix` is absent; the newest reviewer and QA comments are signed `— Reviewer` /
   `— QA` by an `OWNER`, `MEMBER` or `COLLABORATOR`, start on their first non-empty line with an
   exact verdict, parse as PASS, and carry the current head SHA; and the reviewer comment has a
   non-empty `Rules impact:` line on that line. Any comment whose text contains a verdict token — including
   `**VERDICT: BLOCK**`, `- VERDICT: BLOCK`, `- [x] VERDICT: BLOCK`, `1. VERDICT: BLOCK`,
   `Final VERDICT: BLOCK`, `<b>VERDICT: BLOCK</b>`, `__VERDICT: BLOCK__`, `TEST_VERDICT: FAIL`,
   `**TEST** VERDICT: FAIL`, verdicts after an HTML comment, emoji prefixes or lowercase
   `verdict: block` — counts as verdict-shaped and fails closed. A malformed newest verdict blocks, later quoted PASS lines are
   ignored, and untrusted authors cannot approve. Verdict-shaped comments fail closed even when
   unsigned, signed with a changed signature, or from an untrusted author; they block instead of
   falling back to an older PASS. QA pushing new commits clears the guarantee because the SHA
   changes.
7. The merge guard requires the `blood`, `rules` and `postgres` checks, plus a pull request, no
   force pushes and the review/QA verdict rules; changes land only through the guard. The repository
   ruleset `main-protection` requires the `blood`, `rules` and `postgres` status checks.
8. **Protected gate files require human owner approval on the exact current head**
   (`ADR-0008`, `INV-GATE-1`, `R-14`). Protected paths are the compile-time
   `PROTECTED_PATH_PATTERNS` in `scripts/agents/merge_pr.py`, matching `TRD-08`:
   `.github/workflows/**`, `.github/actions/**`, `.github/CODEOWNERS`, `tools/factory/**`,
   `factory.json`, `RULES.md`, `.opencode/agents/**`, `scripts/ci/**`, `scripts/agents/**`
   (including the guard and its tests), `scripts/testing/**` (required `postgres` suites),
   `scripts/gates*.sh`, `src/gate.blood`, `src/gate_verify.blood`, and owner-marked
   label/workflow/release manifest paths (`labels.yml`/`.github/labels.yml`, `release/**`,
   `release-manifest.json`). The guard requires the `changedFiles` count, reads every page of
   the PR file list, counts renames by their previous path, treats deletes as gate changes, and
   fails closed if the file list or count is missing, malformed, duplicated, inconsistent or
   truncated. GitHub blocks PR-author self-approval, so the owner (`hkd987`) approves by posting
   an **unedited** comment whose first non-empty line starts at column 0 and is exactly:

   ```text
   Owner approval for the protected gate-file change on `<full 40-char head SHA>`
   ```

   Only a single optional trailing period `.` is allowed on that line; explanations go on later
   lines. Indented/code-block or quoted lines, any refusal/negation/withheld/revoked/do-not-merge
   suffix, and edited comments (`updated_at` differs from `created_at` or `includesCreatedEdit`)
   fail closed. Comments are fetched from the paginated REST issue-comments endpoint
   (`GET /repos/{owner}/{repo}/issues/{n}/comments?per_page=100`, which carries real
   `created_at`/`updated_at`, `user` and `author_association`), not `gh pr view --json comments`
   (which lacks `updated_at`). The author must be an `OWNER`, `MEMBER` or `COLLABORATOR` human
   with verified GitHub collaborator write/admin/maintain permission; lookup errors and 403 fail
   closed, so the merger/guard must run with a token allowed to read collaborator permissions
   (push/admin, e.g. owner `hkd987`), never the pull-only `weftybot` token. Logins ending in
   `[bot]`, bot-marked authors, `weftybot`, configured automations and untrusted authors fail
   closed. PR-author self-approval is allowed only when the author is the pinned repo owner login `hkd987` with collaborator `admin` permission; `Weftsh/mill` is org-owned and reports `hkd987` as `MEMBER`, so `OWNER` association is neither required nor sufficient, and non-owner `MEMBER` or non-admin `hkd987` self-approval fails closed. Any stale approval
   comment blocks every later head **until the owner deletes that stale comment** (even alongside
   a current-head approval comment or `APPROVED` review); duplicates, malformed/mid-text approvals
   and conflicting current-head `CHANGES_REQUESTED` reviews fail closed. A real GitHub `APPROVED`
   review on the exact current head from a trusted non-bot human with write access is also
   accepted. Missing or unverifiable approval blocks both dry-run and `--merge` with an explicit
   `blocked:` reason.

## Labels

Created once per repo: `review-pass`, `qa-pass`, `needs-fix`. Agents only change these labels
through `gh pr edit`.

## Rules and lessons

When a repeated user correction or a solved mistake appears, add it to `RULES.md` (and `lessons.md`
if it was a debugging failure) in the same PR that fixes the code. The reviewer checks R-12.
