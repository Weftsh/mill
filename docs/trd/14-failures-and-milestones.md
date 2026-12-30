---
id: TRD-14
status: active
summary: Failure behavior table and milestones M0–M6.
requirements: [PRD-14, PRD-19, PRD-31]
depends_on: [TRD-04, TRD-05, TRD-06, TRD-09, TRD-11]
---

# TRD: Failures and milestones

## Failure behavior

| Failure | Behavior |
|---|---|
| Worker offline mid-job | Lease expires; job requeued once; coordinator sweep catches the rest |
| OpenCode not ready | Worker stops leasing and reports unhealthy |
| Disk below reserve | No new jobs; alert |
| Timeout | Interrupt session/sandbox, save checkpoint metadata, remove worktree, `timed_out` |
| Webhook missed | Hourly coordinator sweep finds labeled items with no run |
| Consumer or gateway rate limit | Cooldown provider/credential, fail over through chain within budget and spillover rules; queue if none; not an escalation strike |
| Budget metering lag | Provider/gateway hard cap backstop; reconcile reservation; surface estimated cost |
| Project hard cap reached | Pause dispatch for project; interrupt running job approaching cap; other projects continue |
| Environment prepare/start/healthcheck fails | `environment_failed`; show failing step with scrubbed logs; notify owner; no model call, no retry loop |
| PR-head environment change | Untrusted; default-branch profile used; no repo secrets until human approval |
| Gate-file PR | Merge refused until human approval on current head; bot approvals ignored |
| Factory update fails | Keep/restore previous release, stop rollout, alert |
| Offline server missed incompatible release | Install intermediate releases in order or hold and alert; never jump |
| PostHog webhook missed | Optional fallback polling recovers from stored cursor with same dedupe |
| PostHog unavailable during deployment | Report deployment could not be watched; no revert without data |
| PostHog HMAC unsupported | Use documented fallback secret-header mode plus server-side event fetch |
| Control plane down | Running jobs finish; labels keep state; workers resume on reconnect |
| Sandbox tries host credentials/network | Denied by sandbox isolation, egress allowlist, broker; no host credential files exist in sandbox |

## Milestones

| Milestone | Output |
|---|---|
| M0 | Docs baseline in `Weftsh/mill`; pin Blood; prototype control-plane job/lease FSM; prove budget reservation and slot invariants; confirm SDK bridge and AWS-LC crypto path; resolve open toolchain questions |
| M1 | Webhooks, Postgres queue, dedupe, cron; worker runs one deterministic ops stage and one model stage on OpenCode 2.7.0; one working Environment profile with prepare/start/healthcheck and Test environment button; metadata-only console; Postgres-only self-host compose |
| M2 | All bucket 1 stages on Weft; role apps; factory check updated; gate-file human-approval rule; environment trust rule; schema migrations expand/contract |
| M3 | Auto-sizing with corrected capacity; server caps and extra-server billing; provider picker and automatic routing; local Claude and Codex CLI adapters in sandbox; dashboard v1 reskinned UI; budgets with reservations and provider hard-cap backstop |
| M4 | AssetRemix and Getter Suite tenants; environment profiles for their real stacks; usage attribution and segmented reports |
| M5 | Bucket 2 with 2-strike escalation; signed canary/stable updates with rollback; spend and throughput views; PostHog errors, feedback classification (metered utility) and deploy comparison; fallback chains and failover reporting |
| M6 | Self-host packaging, docs, `FSL-1.1-ALv2` public release; Hosted $5 plan with managed updates and $3/extra server |

Every milestone keeps the Blood verification gates green; no milestone ships with `.Bounded`/`.Unknown` on a critical invariant.
