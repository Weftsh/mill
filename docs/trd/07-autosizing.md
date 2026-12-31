---
id: TRD-07
status: active
summary: Server caps, static capacity from totals minus reserves, occupancy, weights and placement.
requirements: [PRD-6, PRD-13, PRD-33]
depends_on: [ADR-0003, TRD-04, PRD-05]
---

# TRD: Auto-sizing and server caps

## Plan caps

Hosted includes 2 registered servers; extra servers cost $3/month each (prorated). Team is not priced or built. Self-hosted has no plan cap. The control plane refuses registration above the limit and names the limit.

Server registration (`POST /api/workspaces/{id}/servers`, `ADR-0025`) enforces the effective
limit under a workspace row lock before inserting a metadata-only offline server:
`self_host`/`enterprise` are uncapped; Hosted defaults to the included 2 and only raises to the
paid `workspace_billing.server_quantity` when the billing plan is `hosted`, status is `active`
or `past_due`, a subscription id is stored and quantity is above 2 (floor 2). Missing, canceled,
incomplete, no-subscription-id, non-hosted or malformed billing rows and unknown plans fail
closed to 2; `cancel_at_period_end` is ignored. All existing server rows count regardless of
status. Owner/admin registrations only; duplicate name in the same workspace returns `409
server_name_taken`; an over-limit request returns `409 {"error":"server_limit","limit":N}` with
no mutation and existing rows untouched.

## Capacity formula (corrected)

Each server reports logical cores, **total** memory and **total** disk on the worktree volume on registration and heartbeat. Capacity is computed from totals minus fixed reserves, never from momentary free/available memory or disk (`ADR-0003`):

```
cpu_slots  = floor(total_cores / 1)
mem_slots  = floor(max(0, total_mem_gb - reserve_mem_gb) / 2)
disk_slots = floor(max(0, total_disk_gb - reserve_disk_gb) / 5)
slots      = max(0, min(cpu_slots, mem_slots, disk_slots, ceiling))
```

Defaults: 1 slot = 1 core, 2 GB memory, 5 GB disk; `reserve_mem_gb = 1`, `reserve_disk_gb = 10`, `ceiling = null` (no extra cap). The owner may lower `ceiling`, never raise `slots` above the computed value.

Occupancy is tracked separately from capacity:

```
leased_slots = sum(weight of leased + running jobs on the server)
free_slots   = slots - leased_slots
```

- A job of weight `w` starts only when `free_slots >= w`. **There is no “weight > slots runs alone” exception.** If no server has enough slots, the job stays queued and the console explains the required vs available slots.
- Slots are recomputed from totals on each heartbeat/hardware change only. If capacity drops below occupancy (ceiling lowered, disk resized), no new leases start; running jobs are never killed.
- Actual use is cgroup-enforced per job: a job exceeding its memory/CPU/disk allocation is killed as failed and alerts; it must not cause host OOM or fill the disk. Weight is the reservation, not a limit on host use beyond the reservation.
- `total_disk_gb` is the worktree volume capacity, not free bytes. Host runtime/container overhead is part of the reserves.
- Weights are in `prd/05-stages-and-routing.md`. Value in brackets (4) applies when the repo has `Cargo.toml` or a Playwright config.
- Placement: the online server with the most free slots that fits the weight and has required providers/environment. Stages can be pinned to a server. In the implemented worker claim slice (`ADR-0024`, `ADR-0026`), admission requires ready `provider`/`model` capabilities for the job's named provider/model and every `job_model_chain` entry plus a ready `environment` capability when `environment_name` is set; a selected job that fails budget admission leaves the job queued with `lease_none` `budget_blocked` and zero slot mutation; missing payload metadata (`job_model_chain`, caps, estimate) fails closed (`empty`/`budget_blocked`) until intake/scheduler populates it, leaving new jobs queued at the head. Environment profile metadata/trust is resolved fail-closed at claim (untrusted/absent/incoherent falls back to an empty profile with no profile secret refs); the worker runs prepare/services/healthcheck only after `lease_ack` and before `lease_start`, and `environment_failed` completion from an acked-not-started lease releases the slot weight and linked budget reservation once with no `started_at` or model call.
- Local CLI concurrency limit (default 1 per CLI per server) is checked in addition to slots and still counts toward slots.

## Examples

Reserves: 1 GB memory, 10 GB disk; 1 slot = 1 core / 2 GB / 5 GB.

| Server | Cores | Total RAM | Total disk | cpu / mem / disk slots | Slots | What runs |
|---|---|---|---|---|---|---|
| Marketplace OpenCode size | 2 | 2 GB | 20 GB | 2 / 0 / 2 | 0 | Too small for factory jobs; OpenCode only. Worker refuses to lease |
| Small VPS | 2 | 3 GB | 30 GB | 2 / 1 / 4 | 1 | Weight-1 ops/script jobs only |
| Mid VPS | 4 | 7 GB | 60 GB | 4 / 3 / 10 | 3 | One weight-3 Builder, or one weight-2 Reviewer + one weight-1 job |
| Large VPS | 8 | 15 GB | 150 GB | 8 / 7 / 28 | 7 | Weight-4 heavy job + weight-3 build, or several lighter jobs |

On the mid VPS, 3 slots allow three weight-1 ops jobs, one weight-3 Builder, or one weight-2 Reviewer plus one weight-1 job. A weight-4 Playwright/Rust job requires at least 4 slots (for example a Large VPS or a 4-slot configuration above the mid profile).

## Verification

- `INV-SLOT-1`: capacity is a pure function of reported totals, reserves and ceiling; occupancy never exceeds capacity; `weight <= free_slots` required to lease.
- `INV-SLOT-2`: pause/drain/offline server leases nothing; slots freed on lease expiry; running jobs not killed on capacity drop.
- Property tests: formula monotonicity (more total resources never lowers slots; raising ceiling never lowers slots; lowering ceiling never raises), occupancy conservation across lease/complete/expire transitions.
