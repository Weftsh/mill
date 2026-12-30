# ADR-0002: Whole stage runtime runs in a per-job sandbox

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-30
- **Invariants:** INV-SEC-1, INV-SEC-2, INV-SEC-3

## Context

Running only build and test commands in a container leaves OpenCode, the local Claude/Codex CLIs and their tool calls on the worker host, where a prompt-injected issue or repo can read `~/.claude`, `~/.codex`, OpenCode credentials, SSH keys or other worktrees. Permission rules are not a security boundary.

## Decision

The entire stage runtime — OpenCode server, local CLIs, hooks, build/test commands, setup/startup scripts and every tool call — runs in a fresh per-job sandbox. The sandbox has no host credential files or home mounts, no host container socket, no cloud metadata access, cgroup limits, a per-job network namespace with egress allowlist, and gets model access only through a worker-side credential broker. GitHub tokens are minted per leased job for one repo and one role. `opencode serve` uses a random per-worker password, not a fixed one.

## Consequences

- Workers require Linux with cgroup v2 and a rootless container runtime; unsupported hosts lease no jobs.
- Local CLI adapters must authenticate through the broker or a short-lived per-job credential copy, or remain unsupported.
- Blood memory safety is defense in depth, not the sandbox; OS isolation remains the control.
- Sandbox startup/setup latency becomes part of job time, mitigated by environment profile caching.
