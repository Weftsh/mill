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
