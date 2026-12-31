---
id: TRD-04
status: active
summary: Worker protocol, per-job sandbox boundary, credential broker, optional review/QA tokens, token handling and job lifecycle.
requirements: [PRD-13, PRD-30, PRD-33, PRD-36]
depends_on: [ADR-0002, TRD-05, TRD-07, TRD-08]
---

# TRD: Worker and per-job sandbox

## Connection and leasing

1. **Connect outbound.** TLS WebSocket to the control plane with a revocable per-server token. Heartbeat every 15 seconds; offline after 90 seconds and leases expire. No inbound port opens.
2. **Lease.** Take a job only if the server has `free_slots >= weight` and required providers/environment capability are ready.
3. **Get scoped credentials.** Control plane mints a short-lived installation token for the stage's role app, bound to the leased job, repository, role and TTL. GitHub App private keys live in KMS/envelope-encrypted storage and never reach workers. For a Review/Gardener job whose worker has the optional `REVIEW_TOKEN`, or a QA job with `QA_TOKEN`, the worker-side comment/review broker holds the raw token and exposes only a scoped review/comment endpoint for that leased job (repo, PR/head SHA, role); the sandbox never receives the raw token. If absent it uses the role app token. The broker validates distinct GitHub identity IDs, non-owner/merge identity and permissions, and fails closed with an alert when configured tokens are invalid/expired, never falling back to the owner or another role.
4. **Prepare sandbox.** Fresh per-job worktree at the target SHA, fresh sandbox, then environment profile lifecycle (`trd/05-environment-profiles.md`).
5. **Run.** Drive `opencode serve` or the local Claude/Codex adapter inside the sandbox with the rendered prompt, model chain and injected env. For factory sessions, create the OpenCode session with metadata `{ source: "opencode-github-triggers", repo, kind, number, sha }` from the leased job trigger (metadata only; no prompt/transcript/diff) so `opencode-slack-notify` source filtering can match. Never load the Slack notifier or put `SLACK_WEBHOOK_URL` inside the job sandbox; the host-side notifier consumes metadata-only lifecycle events.
6. **Finish.** On timeout interrupt, save job-local checkpoint metadata, read outcome from labels, delete worktree, destroy sandbox. Preserve unpushed work configurable for failure inspection without exposing it to the control plane.

Default timeouts: 10 minutes for ops stages and 30 minutes for build, fix, QA, review and planning stages, plus separate setup/healthcheck timeouts from the environment profile.

## Sandbox boundary (the security control)

The **entire stage runtime** — OpenCode, local CLIs, build/test commands, hooks, startup scripts and every tool call — runs in a per-job sandbox (`ADR-0002`). Prompt/permission policies are defense in depth, not the boundary.

Required properties:

- Linux x86-64 or arm64, cgroup v2; rootless container runtime (Docker rootless or Podman) on the worker. Unsupported hosts lease no jobs.
- Non-root user, read-only base image, per-job writable layer, no host Docker/Podman socket, no host home mounts, no host IPC/PID namespaces, no cloud metadata endpoints.
- CPU, memory, pids, disk and wall-clock limits enforced by cgroups. Sandbox memory counts against the job weight.
- Per-job network namespace with egress allowlist. Model calls go to the worker credential broker on a localhost-only endpoint; the sandbox has no direct route to provider credential stores.
- Only secrets named in the resolved injection plan for this job are present in the sandbox process environment, and only as short-lived scoped credentials where the provider allows. No repo-wide secret is exposed to a PR-head profile without human approval (`ADR-0011`).
- Local CLI credentials are supplied by the broker or as a per-job short-lived copy; the user's `~/.claude`, `~/.codex` and OpenCode credential store are never mounted into the sandbox. If a CLI cannot authenticate through the broker or a scoped copy, that CLI is unsupported until an adapter exists.
- `opencode serve` listens on localhost inside the sandbox with a random per-worker password stored in a restricted file, rotated on update, never logged. No fixed shared password.
- Logs and events are scrubbed for known secret values before leaving the worker; scrubbing is defense in depth, not a guarantee for arbitrary user scripts.

## Credential broker

The broker is worker-side first-party Blood code:

- Holds model provider keys and OAuth credentials outside the sandbox, plus optional `REVIEW_TOKEN`/`QA_TOKEN` in the worker secret store. Raw review/QA tokens stay broker-side: the broker posts matching-stage reviews/comments via a scoped endpoint and never exposes the token to the sandbox, prompts or logs.
- Exposes a localhost-only endpoint the sandbox uses for model calls; injects real credentials when forwarding, strips them from logs.
- Enforces per-job allowlist: only providers/models on the leased job's chain are reachable; every call is metered against budget reservation.
- For local CLIs that cannot use a proxy endpoint, issues a per-job short-lived credential copy scoped to the selected CLI and provider; the credential is destroyed with the sandbox.
- Never returns secret values to the control plane, console, logs or job payload.

## Job payload

The control plane sends: job ID, stage, prompt version/release, repo, issue/PR, head SHA, model chain, budget reservation, environment profile version, and **secret reference names** (including whether optional `review_token`/`qa_token` references are configured). It never sends secret values, model keys, review/QA token values or subscription tokens.

## Worker state

Persist locally (survives restart): active lease IDs, job checkpoints, staged releases (current + previous), provider cooldown reports pending to control plane, slot occupancy. On restart, reconcile with control plane; do not double-run a still-leased job.

## Operations

Owner actions: drain (finish running jobs, lease no new work), pause (lease nothing), remove (revoke server token and wipe staged credentials/releases). Removing a server releases its leases and marks queued jobs for other servers.

## Implemented worker runtime v1 slice (local/dev)

`src/worker.blood` (pure protocol DTOs/strict validation, `connect_digest` HMAC-SHA256 through pinned `crypto` over audited crypto.awslc at the root with fixed-work 64-hex comparison, config validation, `WorkerSession` hello/claim/lease phase state machine, metadata-only log shapes; 5 offline tests), `src/worker_store.blood` (parameterized workspace/server-scoped SQL, authenticated server + digest resolution, server-lock `FOR UPDATE` session start with `connection_epoch` fencing, offline->ready status transition preserving draining/error/needs_attention, capacity via `mill.slots`, transactional capability replacement, reconnect active-lease resume/lost expiry, heartbeat epoch/revocation checks never trusting worker `leased_slots`, `FOR UPDATE OF j SKIP LOCKED` claim with urgent/queued_at/id ordering, slot weight/free-slot/provider+model ready capability admission, `acquire_lease_in_tx` reuse, job_attempt metadata, slot accounting, server/worker/job/attempt/epoch-checked ack/start/renew/complete wrappers, elapsed-lease complete refused, released-only idempotent complete, server->job->lease locking across expiry/lease operations, due-expiry sweep wrapper; 2 offline tests), `src/worker_gateway.blood` (`mill.worker_gateway.main` separate loopback HTTP+WebSocket service using `http.Exchange`/`serve_exchange_on`/`on_upgrade`/`DetachedConn`, auth in `check_head` before upgrade, 101 accept key, bounded masked-text JSON codec built on `http.ws_decode_frame`/`ws_encode_frame` with 64 KiB cap, fragment reassembly, ping/pong/close, preserved buffered tail, bounded connection workers and env connection cap, hello/idle deadlines, same-server supersede token close, metadata-only logs; 3 offline tests), `src/worker_shim.blood` (`mill.worker_shim.main` outbound `http.WsConn.connect` client: hello/heartbeat/claim/ack/start/renew/complete, `WorkerRuntime` trait with first-slice `SpyRuntime`, prepare only after ack reply/start only after prepare, in-memory lease phase map, server-authoritative resumed lease state, nested-drop safe resume re-ack then prepare/start once per connection segment (at most one server `lease_start` per attempt), pending completion stored in `Completing` and retried idempotently across `store_unavailable` reconnect without re-prepare/re-run, `store_unavailable` disconnect/reconcile on any lease operation, deadline self-fence, disconnect abort/reconnect backoff and hello active-lease resume validation, true/false runtime_supported gating; 6 offline tests), and `src/worker_it.blood` (local sweep driver; 1 offline test). Migration `db/migrations/0006_worker_runtime.sql` adds metadata-only server digest/revocation/epoch/runtime_supported/reported fields, `server_capability` (provider/model/environment/runtime, ready/not_installed/signed_out/rate_limited/unsupported, bounded names), and job/lease `slot_weight` plus lease `acked_at`. `src/store.blood` expiry now decrements `server.leased_slots` by lease `slot_weight` and updates `job_attempt` once on the active->expired transition. `scripts/testing/postgres_worker.py` (100 checks) and the other Postgres suites run in CI. The gateway enforces hello/idle deadlines (`WEFT_WORKER_HELLO_TIMEOUT_MS`/`WEFT_WORKER_IDLE_TIMEOUT_MS`), closes silent/stale connections with policy close, promptly closes an older same-server connection when a new connection supersedes its token, and reaps unclaimed connection reservations after a short TTL when an aborted pre-101 handshake never reaches `on_upgrade`; expiry/lease operations share server -> job -> lease lock order (expiry locks server first). `hello_ack.resumed` carries server-authoritative `acked`/`job_state` (leased/running); `lease_ack`/`lease_start` are idempotent for the same active owner/attempt/already-running lease with no mutation/outbox/slot change, while wrong owner/closed/elapsed returns lost/invalid. The shim re-acknowledges resumed leases after reconnect, prepares/starts once per connection segment from server state (locally starting already-running jobs without resending `lease_start`, at most one `lease_start` per attempt), reconciles `store_unavailable` by dropping the connection and reconciling pending completions idempotently without re-preparing/re-running, and treats `invalid_state` as lost/reconcile rather than renewing forever; elapsed-lease complete is refused as lost and expired attempts are not treated as idempotent complete. Periodic gateway expiry-sweep scheduling remains pending (sweep is manual/shared `worker_it` today). See `docs/adr/0018-worker-runtime-websocket-protocol.md`. No new `.Proved` model is claimed (contract/integration evidence only). Pending: real sandbox/OpenCode runtime adapter, credential broker and secret refs, environment profile runner, budget reservation in the job payload, durable local worker state/reconnect reconciliation, authenticated enrollment/rotation/revocation API and owner pause/remove flow, production non-loopback Postgres wiring, gateway TLS termination deployment and rate limiting. The pinned `pkg/http` `websocket_accept_key` uses `std.crypto.sha1` inside the dependency and its TLS reactor currently returns 501 for `Outcome.Upgrade`; local/dev gateway is plaintext loopback with production TLS terminated at the edge or wired with audited `tls.awslc`, and first-party production modules contain no `std.crypto`/`tls.Disabled`.
