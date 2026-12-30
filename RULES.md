# Rules

Deterministic rules for every contributor and agent in `Weftsh/mill`. Read this with
[`AGENTS.md`](AGENTS.md). Each rule has an ID, and every checkable rule is enforced by
`python3 scripts/ci/check_rules.py` and the CI `rules` job.

When a rule is automated, the checker is canonical; prose here explains intent. Never weaken a
rule or checker to make a change pass. Change the rule first, with a reason, in its own PR.

## Rules

| ID | Rule | Enforced by |
|---|---|---|
| R-01 | Weft Factory is **source-available** under `FSL-1.1-ALv2`. Never claim the product, repository or `mill` is open source or MIT. Only imported dependencies may be described as MIT open source. `README.md` and `LICENSE.md` must state `FSL-1.1-ALv2`. | Checker + reviewer |
| R-02 | Every first-party source file (`src/`, `scripts/`, `.github/`, `package.blood`) starts with `SPDX-License-Identifier: FSL-1.1-ALv2` in its first three lines. Generated files and vendored code follow their own headers. | Checker |
| R-03 | No secret values in the repository, fixtures, docs, prompts, logs or CI. Only names and environment references are allowed. | Checker + reviewer |
| R-04 | First-party logic is Blood in `src/`, pinned to the exact version in `.blood-version` with `package.lock` committed. `src/` contains only `.blood` files; non-Blood code is limited to stateless tooling in `scripts/` with no domain logic. | Checker + reviewer |
| R-05 | Postgres only. No SQLite dependency, import, path or second queue backend anywhere in `src/`, `package.blood` or `package.lock`. | Checker + reviewer |
| R-06 | Definition of done is `./scripts/gates.sh`: `blood check`, `blood lint`, `blood test --frozen`, `blood build` + smoke, the rule checker and both tooling test suites. Each required command must be an active (uncommented, exact) top-level line in its gate script, not nested in an `if`/loop/function; gate scripts must use `set -euo pipefail`, must not `exit 0` early and must not swallow failures with `||` or `set +o`. `gates.sh` must invoke both gate scripts, and CI must run both scripts as active `run:` steps on `pull_request` and `push` to `main`, with no conditional `if:` steps or jobs (quoted keys included). Gate scripts and `.github/workflows/ci.yml` must match their pinned SHA-256 digest over exact file bytes in the checker (ASCII printable plus LF/tab only; shebang exact; comments included); any byte change requires updating the pinned digest in the same reviewed PR. Gate scripts must not use heredocs or brace blocks to hide commands; tooling tests run their test files directly so root shadow modules cannot skip them, and the repository root must not contain `unittest.py`/`unittest/` shadow files. Every `scripts/**/test_*.py` file must be listed as an active top-level `python3 <path>` command in `scripts/gates-rules.sh`. Never skip, weaken, ignore or delete a gate; no `continue-on-error`, `|| true`, `set +e`, `set +o`, `--skip`, `if: false` or disabled tests. | Checker + reviewer |
| R-07 | Every workflow under `.github/workflows/` declares top-level read-only permissions (`permissions:` with `contents: read`), has no job-level `permissions:`, no quoted or unquoted `write`/`write-all`, no `pull_request_target`, and no `secrets` references anywhere (including `secrets[...]`, `secrets: inherit` and `toJSON(secrets)`). Quoted or unquoted checkout actions pin a full 40-char commit SHA and set `persist-credentials: false`. The Blood installer is downloaded to a file and an active line verifies it against the pinned `BLOOD_INSTALLER_SHA256` via `sha256sum -c`, then runs it; never `curl ... | sh`. Pull-request code must never receive repository or provider credentials. | Checker + reviewer |
| R-08 | Every production module `src/<name>.blood` (except `main.blood`) has `src/<name>_verify.blood` with at least one `test "..."` block. | Checker |
| R-09 | Critical invariants reach `.Proved` with a finite-state model, `ReachTracker` anti-vacuity (`expect` + `assert_all`) and `verify.breaks`/`assert_all_break` mutation coverage. Every asserted invariant needs a mutant that breaks it, and the model must be tied to the implementation by exhaustive transition tests and/or a randomized walk that compares implementation output with model output. Never accept `.Sampled`, `.Bounded` or `.Unknown` as a proof; never call `requires`/`ensures` proofs. A model test must contain an active `let assert verify.Proof.Proved { .. }`, not `assert_ok` on a verdict; proof tokens in comments do not count. | Checker + reviewer |
| R-10 | Review, QA and merge use separate agents. Reviewer and QA run on `console-anthropic/claude-sonnet-5-6` and post verdict comments whose first non-empty line is exactly `VERDICT: PASS|BLOCK` / `TEST VERDICT: PASS|FAIL`, signed `— Reviewer` / `— QA`, naming the full head commit. Only `scripts/agents/merge_pr.py --merge` may merge, and only when required CI checks are green; `review-pass` and `qa-pass` labels are set and `needs-fix` is absent; the newest reviewer and QA verdicts are from an `OWNER`/`MEMBER`/`COLLABORATOR` comment author, parse as PASS, match the current head commit; and the reviewer verdict has a non-empty `Rules impact:` line on the same line. Later lines that quote a PASS verdict do not count, and a malformed/decorated newest verdict blocks; unsigned, re-signed or untrusted verdict-shaped comments fail closed, including list-, checkbox-, numbered-, word-, HTML-, emoji-, underscore- and case-wrapped/prefixed forms. Agent permission lists are evaluated last-match-wins, so the merger's narrow `merge_pr.py` allow must come after the catch-all shell deny; the checker evaluates the effective permission. Review and QA rounds are capped at three per PR: after a third BLOCK or FAIL, stop and escalate remaining blockers to the owner instead of posting a fourth-round verdict unless the owner explicitly authorizes a new round. Reviewer and QA post from a dedicated agent GitHub account (`WEFT_REVIEW_GH_TOKEN`, via `scripts/agents/agent_gh.sh`), never the owner/merger account; the merger runs under the owner account and `merge_pr.py` requires `WEFT_REVIEW_LOGIN` and rejects verdicts authored by any other login. The guard's regression tests for forged/stale/malformed/needs-fix/Rules-impact/unsigned-block/changed-signature/empty-Rules-impact cases are mandatory. | Checker + merger script + reviewer |
| R-11 | Commit early and often; one scoped change per PR. Update the canonical doc, invariant status, `docs/TRACEABILITY.md` and `docs/STATUS.md` in the same PR when behavior or state changes. Never commit directly to `main`. | Reviewer + merger |
| R-12 | When the user repeats an instruction, add or tighten a rule here and automate it when possible. When a bug or tool failure takes more than two attempts to solve, append a lesson to [`docs/process/lessons.md`](docs/process/lessons.md) and add a rule or check so it cannot recur. | Reviewer |
| R-13 | No hand-written cryptography or TLS. Use `crypto.awslc`/`tls.awslc` or terminate TLS at Caddy/nginx/Cloudflare. | Reviewer |
| R-14 | Gate files and rule/CI/agent files need explicit rule review. A PR touching `RULES.md`, `scripts/ci/`, `scripts/agents/`, `.opencode/agents/` or `.github/workflows/` gets the reviewer's "Rules impact:" line and cannot be merged by QA alone. | Reviewer |
| R-15 | Glue first: do not rebuild an existing component. Use `Weftsh/opencode-github-triggers` (MIT, pinned) for inbound GitHub label/webhook triggers: its poller, label/stop rules, run dedupe and optional signed webhook wake; use its jobHook mode so matched triggers call the control-plane job hook instead of starting an OpenCode session directly, so leases, budgets, slots, Postgres dedupe and the sandbox are preserved. Use `Weftsh/opencode-slack-notify` (MIT, pinned) for outbound Slack session notifications with the incoming webhook URL in an environment variable (never git/config/logs); do not build a duplicate Slack delivery stack or claim it supports interactive replies/digests. Do not write a second GitHub label poller, webhook listener or label-rule engine. Check for an existing package or plugin before custom code; any new custom component needs a written reason an existing package does not fit. Record imports in `THIRD-PARTY-NOTICES.md` and the reuse map (`ADR-0013`). | Checker + reviewer |

## How enforcement works

- `python3 scripts/ci/check_rules.py` runs in the CI `rules` job and in `scripts/gates-rules.sh`.
  It is self-tested by `scripts/ci/test_check_rules.py`; a checker that cannot fail a known-bad
  fixture is a bug.
- `.opencode/agents/reviewer.md`, `qa.md` and `merger.md` hold the agent instructions.
- `scripts/agents/merge_pr.py` is the only merge path. Its guard logic is tested in
  `scripts/agents/test_merge_pr.py`; `--merge` is refused unless every guard passes.
- Reviewers check the non-automated rules (R-11, R-12, R-13, R-14, R-15) and spot-check that automated
  checks still assert what their names claim.
- `docs/process/agent-workflow.md` describes the PR flow and verdict formats.
- `docs/process/lessons.md` is the append-only log of solved mistakes that became rules.

## Adding a rule

1. Write the lesson in `docs/process/lessons.md` (what failed, the exact error, the cause, the fix).
2. Add or tighten the rule row here with the next free `R-nn` ID.
3. If automatable, implement it in `scripts/ci/check_rules.py` with a failing fixture in
   `scripts/ci/test_check_rules.py` (test both clean and violating cases).
4. If it changes the merge or review flow, update the agent files and `merge_pr.py` tests.
5. Run `./scripts/gates.sh` and include the rule ID in the PR description.
