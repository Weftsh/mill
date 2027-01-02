---
id: CTX-WORKER
status: active
summary: Task packet for worker, sandbox, credential broker and CLI adapters.
requirements: [PRD-13, PRD-30]
depends_on: [TRD-04, TRD-05, INV-SECURITY]
---

# Context: worker and sandbox

## Read

1. [`AGENTS.md`](../../AGENTS.md)
2. [`docs/trd/04-worker-and-sandbox.md`](../trd/04-worker-and-sandbox.md)
3. [`docs/invariants/security.md`](../invariants/security.md)
4. [`docs/trd/05-environment-profiles.md`](../trd/05-environment-profiles.md) when touching setup/startup

## Non-negotiables

- Whole stage runtime is in a fresh per-job sandbox: OpenCode, local CLIs, tools, setup scripts (`ADR-0002`).
- No host home mounts, no host container socket, no metadata endpoint, non-root, cgroup v2 limits, egress allowlist.
- Model credentials stay in the worker broker; the sandbox gets only broker endpoints or short-lived per-job copies. Never mount `~/.claude`, `~/.codex` or OpenCode credential stores.
- GitHub token is scoped to `(leased job, repo, role, TTL)`; never request another repo/role/tenant.
- `opencode serve` password is random per worker, restricted file, rotated on update, never logged.
- Worker local state survives restart; reconcile with control plane; never double-run a leased job.
- Unsupported host (no cgroups v2 / rootless runtime) leases no jobs.

## Surface

- Worker shim: outbound TLS WebSocket, heartbeat 15s, leases, slot reports, local durable state.
- Sandbox runner: rootless container runtime, cgroup enforcement, network policy, worktree lifecycle, cleanup.
- Credential broker: job-network-only, provider/model allowlist, metering, redaction (`ADR-0032`).
- Adapters: OpenCode, local Claude via `claude-agent`, local Codex adapter; one interface for start/stream/cancel/usage/normalized errors.
- Environment profile runner calls `trd/05` lifecycle.

## Commands

```sh
./scripts/gates.sh   # runs blood check, blood lint, blood test --frozen and the rule checks
```

## Done when

- Sandbox/broker/token invariants have model or contract-test evidence.
- A secret-read/exfiltration test and a cleanup test pass.
- OpenCode pinned image digest and version contract tests pass.
