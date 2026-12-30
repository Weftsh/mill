---
id: PRD-10
status: active
summary: Success metrics, operational metrics and phased rollout for tenants.
requirements: [PRD-8, PRD-19]
depends_on: [PRD-05, TRD-13]
---

# PRD: Success metrics and rollout

## Tenant metrics

| Metric | Target for tenants 1–3 |
|---|---|
| Onboarding, install to first successful run | Under 15 minutes |
| Claude weekly cap hit mid-week | Never, after buckets 1 and 2 move |
| First-submission QA and Reviewer pass rate, open-weight Builder | Within 10 points of the Claude baseline, measured on a pre-registered sample per repo with confidence interval recorded |
| Lost starts | None unrecovered; coordinator sweep recovers within the hour |
| Duplicate runs for one item and commit | Zero |
| Out-of-memory kills or full disks from jobs | Zero |
| Secrets in logs, events or control-plane storage | Zero |
| Uncontrolled spend past a project hard cap | Zero |

Baselines are measured on each tenant for one week before its stages move. Do not change routing presets or prompt defaults without an evaluation run and a recorded comparison.

## Operational metrics to add before outside launch

| Metric | Why |
|---|---|
| Update success rate and rollback rate | Managed updates are the core value of the $5 plan |
| Time to detect a bad canary release | Promotion gate quality |
| Environment setup success rate and time per repo | Onboarding and job latency |
| Failover count and queue time when no entry is eligible | Real capacity of the subscription setup |
| Cost per active tenant vs Hosted price | Keep the $5 plan margin positive |
| Onboarding completion and step drop-off | Validate the 15-minute target |
| False revert PR rate | Auto-revert safety |
| First-pass quality by stage/model over time | Catch silent routing or model regressions |

## Rollout

| Phase | Scope | Exit criteria |
|---|---|---|
| 0 Baseline | One week of current Claude runs on Weft: runs per stage, pass rates, cap timing; Blood M0 verification spike | Baseline recorded; M0 spike passed |
| 1 Tenant 1, bucket 1 | `Weftsh/weft`: 7 script ops stages plus Releaser on the worker, same stages off in Claude | A week with no lost or duplicate starts; Claude usage drops |
| 2 Tenants 2 and 3, bucket 1 | `admin-remix/asset-getter-*` and the Getter Suite add-on repos | Same checks on backend and Apps Script stacks; environment profiles working |
| 3 Bucket 2 | Connect PostHog on internal tenants; Builder, Fixer, Error fixer on strong open-weight with 2-strike escalation | First-pass rate within target; escalation rate known |
| 4 Bucket 3 | Judgment stages stay on frontier models, through a local CLI or frontier API chosen in setup | Quality unchanged |
| 5 Outside teams | Hosted plan at $5/month with managed factory updates | Onboarding target met by people who did not build it |
