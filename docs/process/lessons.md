---
id: LESSONS
status: active
summary: Append-only log of solved mistakes and tool failures; each entry names the rule it became.
requirements: [PRD-35]
depends_on: [RULES]
---

# Lessons

Append a row when a bug or tool failure took more than two attempts to solve, or when the user
corrects the same thing twice. Keep each entry short and actionable, then add or tighten the rule.
Do not rewrite history: later fixes add a new row.

| Date | Symptom / exact error | Cause | Fix | Rule |
|---|---|---|---|---|
| 2026-12-30 | `let mut` rejected: `old_syntax: let mut was removed` | Blood 0.0.28 locals are mutable until borrowed; no `let mut` | Write `let x = ...` and pass `mut x` where a mutable borrow is needed | R-04 |
| 2026-12-30 | `let assert ... else` rejected: `cannot combine let assert with else` | Syntax rule in Blood 0.0.28 | Use `let .Some { value } = expr else { ... }`; use `let assert` only without `else` | R-04 |
| 2026-12-30 | `if !(st is s.status)` failed `unbound_name` | `is` pattern tests do not negate that way on payload-less enums with `!` | Use `st != s.status` (enums with `@derive(Eq)`) | R-04 |
| 2026-12-30 | `no verdict field on verify.Space` | `Spec.explore` returns only a `Space`; the `Proof` lives on `Spec.try_explore().verdict` | Use `try_explore` and assert `verify.Proof.Proved { .. }` | R-09 |
| 2026-12-30 | `assert_proved` failed on `verify.simulate` with `expected proved, got sampled` | Randomized `simulate_with` returns `.Sampled`, which is anti-vacuity evidence, not a proof | Use `assert_ok()` for `simulate_with` and `ReachTracker.assert_all()`; use `try_explore` + `Proof.Proved` for proofs | R-09 |
| 2026-12-30 | `@derive(Show)` on enum failed: field type has no `Show` | Every field of a `Show`-derived enum needs `Show`; payload-less enums had none | Derive `Show` on nested enums or drop `Show` and map names explicitly | R-04 |
| 2026-12-30 | `blood pkg add http` refused: `authority approval required ... requires caps` | Blood packages declare capability requirements; adding one changes the package authority manifest | Add only when the capability set is intentional; pure domain packages should need no extra caps | R-04 |
| 2026-12-30 | Slot model proof was vacuous: broken `release` and broken capacity-drop/status mutants still passed 7/7 | Model only checked states reachable by its own transitions, the `bug=2` mutant set its own failure flag, and nothing compared model transitions to `src/slots.blood` | Add mutants for every invariant, make assertions inspect real transition state, add exhaustive transition-equivalence tests for `lease`/`release`, and run a randomized implementation walk inside `ReachTracker` checks | R-09 |
| 2026-12-30 | Merge guard accepted a forged PASS from an untrusted commenter, a BLOCK that quoted a PASS line, a newer malformed BLOCK, and a lingering `needs-fix` label | Guard scanned all verdict matches anywhere in the body, ignored comment authors and labels, and required no `Rules impact:` line | Parse only the first non-empty line of trusted `OWNER`/`MEMBER`/`COLLABORATOR` comments, treat malformed as block, block on `needs-fix`, require `Rules impact:`, and add regression tests enforced by R-10 | R-10 |
| 2026-12-30 | Merger agent could not run `merge_pr.py`: trailing shell deny overrode the earlier allow | OpenCode permission rules are last-match-wins; `allow merge_pr.py` came before `deny *` | Put catch-all deny first and the specific allow last; checker evaluates the effective last-match permission and tests the original ordering bug | R-10 |
| 2026-12-30 | Gate check passed when `blood test --frozen` was commented out or followed by `exit 0`, or when `gates.sh` skipped `gates-rules.sh` | R-06 used substring checks over raw text | Parse active uncommented lines, require exact gate commands and both gate scripts called from `gates.sh`, reject early `exit 0`, and require exact CI `run:` steps; add negative fixtures | R-06 |
| 2026-12-30 | CI check passed with job-level `write-all`, `pull_request_target`, `secrets['X']`, or a second workflow file, and left checkout token/installer unpinned | R-07 only inspected one workflow with simple regexes | Scan every workflow file, forbid job-level permissions/write/write-all/`pull_request_target`/`secrets.`/`secrets[`, pin checkout actions to 40-char SHAs with `persist-credentials: false`, pin the Blood installer by SHA-256 and forbid `curl | sh`; add negative fixtures | R-07 |
| 2026-12-30 | Merge guard still allowed an empty `Rules impact:` line and let an older PASS stand after a newer unsigned or re-signed `VERDICT: BLOCK` | `\s*` crossed the newline into following text; verdict lookup skipped comments without the exact signature | Restrict whitespace to `[ \t]*` and fail closed on any verdict-shaped or signed comment, flagging missing signature/untrusted author/malformed first line as blockers; add regression tests for each | R-10 |
| 2026-12-30 | Rule checker still accepted `false \|\| exit 0`, `if: ${{ false }}`, commands inside `if false; then ... fi`, `set +o errexit`, `toJSON(secrets)`, `secrets: inherit`, quoted `write`/unpinned checkout, and commented `sha256sum -c` | R-06/R-07/R-04 used substring/line-only checks, did not track shell block nesting, and ignored quotes/comments differently | Require gate commands at shell top level, forbid `\|\|`/`set +o`/any non-`exit 1`, ban all CI `if:` and any `secrets` token, accept quoted YAML values, require active checksum line; add a negative self-test for every case | R-04, R-06, R-07 |
