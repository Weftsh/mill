---
id: AGENT-WORKFLOW
status: active
summary: Author, Sonnet reviewer/QA and merger agent workflow, labels, verdict format and merge guard.
requirements: [PRD-35]
depends_on: [RULES, TRD-13]
---

# Agent workflow

Every change lands through a pull request. One author writes code and tests; a reviewer and a QA
agent (both `console-anthropic/claude-sonnet-5-6`) check it independently; a separate merger agent
lands it only after CI is green and the guard script allows it.

## Roles

| Agent | Model | File | GitHub account | May edit | Output |
|---|---|---|---|---|---|
| Author | primary session | — | main/owner account | branch files | commits pushed to the PR branch |
| Reviewer | `console-anthropic/claude-sonnet-5-6` | `.opencode/agents/reviewer.md` | dedicated reviewer/QA agent account (`WEFT_REVIEW_GH_TOKEN`) | nothing | `VERDICT: PASS` or `VERDICT: BLOCK` comment + labels |
| QA | `console-anthropic/claude-sonnet-5-6` | `.opencode/agents/qa.md` | dedicated reviewer/QA agent account (`WEFT_REVIEW_GH_TOKEN`) | `scripts/testing/*`, `src/*_verify.blood` | `TEST VERDICT: PASS` or `TEST VERDICT: FAIL` comment + labels + reusable scripts |
| Merger | `console-anthropic/claude-sonnet-5-6` | `.opencode/agents/merger.md` | main/owner account (normal `gh` auth) | nothing | runs `merge_pr.py --merge`; merges or reports blockers |

In a session where custom agent IDs are not selectable, launch `general` subagents with
`model: console-anthropic/claude-sonnet-5-6` and the matching agent file as the prompt.

## GitHub account separation

Keep review/QA activity separate from the owner account that merges:

- Reviewer and QA run with a dedicated agent GitHub account and its own token in the environment variable `WEFT_REVIEW_GH_TOKEN`. They use `scripts/agents/agent_gh.sh` for every `gh` command; it refuses to run without that token and sets `GH_TOKEN` only for the wrapper command. Never put the token in git, prompts, logs or comments.
- The merger (and owner) runs under the main/owner account with normal `gh` auth and never uses `WEFT_REVIEW_GH_TOKEN`.
- Set `WEFT_REVIEW_LOGIN` to the dedicated agent account login. `scripts/agents/merge_pr.py` requires it and blocks unless the newest reviewer and QA verdict comments are authored by that exact login (in addition to trusted author association, signature, verdict and head SHA checks). Verdicts posted from the owner/main account do not merge.
- The dedicated agent account needs comment/label permissions on the repository (collaborator with write access or GitHub App installation user as configured). The main owner account remains the only merge identity.

## PR flow

1. Author branches from `main`, commits in small scoped commits, runs `./scripts/gates.sh`, pushes
   and opens a PR with a verification matrix (invariant → model/test → command → verdict).
2. Reviewer and QA are launched together against the head SHA. Both read `AGENTS.md`, `RULES.md`
   and the relevant `docs/context/` packet. Reviewer checks correctness, invariants, proof
   strength and rules; QA builds/runs the real binary and writes reusable checks under
   `scripts/testing/` when a needed check is missing.
3. Reviewer posts one comment on the PR (via `scripts/agents/agent_gh.sh`):

   ```text
   VERDICT: PASS
   Commit `<40-char head SHA>`

   <findings, verification matrix check, Rules impact: ...>
   — Reviewer
   ```

   On pass: `scripts/agents/agent_gh.sh pr edit <n> --add-label review-pass --remove-label needs-fix`.
   On block: `scripts/agents/agent_gh.sh pr edit <n> --remove-label needs-fix --add-label needs-fix`.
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
   `pass`; required checks `blood` and `rules` exist; labels `review-pass` and `qa-pass` are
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
7. `main` branch protection requires the `blood` and `rules` checks, a pull request, and no force
   pushes; changes land only through the guard.

## Labels

Created once per repo: `review-pass`, `qa-pass`, `needs-fix`. Agents only change these labels
through `gh pr edit`.

## Rules and lessons

When a repeated user correction or a solved mistake appears, add it to `RULES.md` (and `lessons.md`
if it was a debugging failure) in the same PR that fixes the code. The reviewer checks R-12.
