# ADR-0003: Auto-sizing capacity from totals minus reserves

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-6, PRD-33
- **Invariants:** INV-SLOT-1, INV-SLOT-2

## Context

The earlier formula used available memory and free disk on every heartbeat, so capacity shrank as jobs ran and double-counted usage. It also let a job heavier than the server's slots run alone on an idle server, which would run a weight-4 Playwright/Rust job on a 2 GB server and contradict the zero-OOM target.

## Decision

Compute capacity from total resources minus fixed reserves. Track occupancy (`leased_slots`) separately. A job starts only when `free_slots >= weight`; there is no “runs alone” exception. Actual memory/CPU/disk are cgroup-enforced per job. Capacity is recomputed only on hardware change or heartbeat from totals; running jobs are never killed when capacity drops.

```
cpu_slots  = floor(total_cores / 1)
mem_slots  = floor(max(0, total_mem_gb - reserve_mem_gb) / 2)
disk_slots = floor(max(0, total_disk_gb - reserve_disk_gb) / 5)
slots      = max(0, min(cpu_slots, mem_slots, disk_slots, ceiling))
```

## Consequences

- Small servers honestly show fewer or zero slots (2 CPU / 2 GB has 0; 2 CPU / 3 GB has 1).
- Jobs requiring more slots wait or the owner adds a larger server; the console explains why.
- The capacity function and lease transitions are model-checked and property-tested.
