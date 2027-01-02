---
id: ADR-0040
status: Accepted
date: 2027-01-02
requirements: [PRD-13, PRD-30, PRD-35]
invariants: [INV-SEC-2, INV-SEC-3, INV-META-1, INV-GATE-1]
depends_on: [ADR-0013, ADR-0034, ADR-0037, ADR-0039, TRD-04]
---

# ADR-0040: Worker-side reviewer/QA verdict comments and merger gate

## Context

`ADR-0034`–`ADR-0039` let a builder stage produce a PR, but PR stages had no way to return a
verdict, and the merger had no deterministic gate on the head. In production the worker-side
review/comment broker (`ADR-0002`, `INV-SEC-5`) will post with separate scoped identities; that
broker is not built yet. For the development end-to-end run the same worker-host dev token is
available as for checkout/prompt/publish.

## Decision

**Stage prompts.** `prompt_source.render_prompt` appends stage-specific instructions: `builder`
on an issue implements and leaves changes in the tree; `reviewer` on a PR reviews without
modifying files and writes `/workspace/.weft/verdict.txt` starting with `VERDICT: PASS` or
`VERDICT: BLOCK`; `qa_tester` on a PR tests without modifying files and writes the same file
starting with `TEST VERDICT: PASS` or `TEST VERDICT: FAIL`. The process/issue text still comes
from the worker-side fetch and is never logged.

**Verdict comment.** After a succeeded reviewer/QA OpenCode stage on a PR, the shim reads the
verdict file bounded to 32 KiB (`docker exec cat`), accepts only the stage's two first-line
forms, and builds a comment whose first two lines are the verdict and
`Commit \`<40-hex head>\``. It posts `POST /repos/{repo}/issues/{number}/comments` from the
host with the dev token in the Authorization header only (same validated API base as prompt
fetch/publish), logging only `verdict job=<id> result=posted` or a safe error name. The model
file content is never logged or stored in Postgres. A missing/invalid verdict file fails the
stage (`failed`/`runtime_error`).

**Merger stage.** A `merger` job is a script stage (empty model chain), so the shim skips broker
startup for stages with an empty chain. On a PR merger job the host calls GitHub APIs and merges
only when all of the following hold for the lease's exact head SHA:

- the PR issue comments contain a body starting with `VERDICT: PASS\nCommit \`<head>\`` and one
  starting with `TEST VERDICT: PASS\nCommit \`<head>\``;
- `GET /repos/{repo}/commits/{head}/check-runs` reports at least one run, every run completed
  with conclusion `success` and `head_sha == head`.

Only then it sends `PUT /repos/{repo}/pulls/{number}/merge` with `sha=<head>` and
`merge_method=squash`; success logs `merge job=<id> result=merged`, otherwise
`result=blocked` and the merger attempt fails with `failed`/`runtime_error`. Comment bodies,
check names and merge responses are never logged. The dev token can author all comments and the
merge in this development slice; separate reviewer/QA identities remain required for production
(`INV-SEC-5`).

## Proven and unproven

- `src/publish_verify.blood`: verdict comment construction/refusal, head-bound comment marker
  parsing, check-run extraction (success/pending/wrong head/empty/failed/total-count mismatch).
- `scripts/testing/factory_e2e.py` (live, outside CI): issue #1 label hook -> builder PR on
  `Weftsh/mill-sandbox-test` (run 2027-01-02, PR #4 merged at head
  `a9225b46d478212782ced5958f43ec11a6694dcb`); PR reviewer and QA jobs started via the job hook with
  head-bound fork metadata, posting PASS comments; check-runs green on the head; merger job merged
  the PR; the merged branch contains `multiply` and its tests (the sandbox has no Python runtime,
  so reviewer/QA verified statically and CI ran the tests). Every stage runs through the real HTTP hook service, Postgres, gateway, shim, Docker,
  hosted free model and GitHub token, with no token/key in logs or argv.

Not proven: separate reviewer/QA GitHub identities and scoped comment broker, real label
ingestion through the upstream plugin, non-`builder` publish/fixer stages, check-run name
filtering, required checks by branch protection, review approvals, or concurrent PRs on one repo.

## Limits

- Development only: one host dev token posts checker comments, QA comments and merges; it cannot
  prove distinct-identity enforcement.
- The merger gate accepts any completed successful check runs on the head and requires the
  `check_runs` page to cover `total_count`; it does not map a required-check list or GitHub
  branch-protection settings, so a builder-authored workflow can supply the green check as it did
  in the sandbox test.
- Comment lookup reads only the first 100 issue comments (`per_page=100`); a verdict on a later
  page fails closed as blocked.
- The merger job still prepares/cleans a sandbox (checkout) even though the merge itself is
  host-side; a later slice can skip sandbox creation for script stages.
- Verdict file path is fixed `/workspace/.weft/verdict.txt` and the model may write any extra
  text after the first line; only the first line is checked and the body is posted verbatim.
- No review approval events, inline comments or requested changes; only issue comments.

## Reuse (R-15, ADR-0013)

No new dependency: reuses the existing pinned HTTP client, GitHub REST API patterns and the
worker job hook/control plane built earlier.
