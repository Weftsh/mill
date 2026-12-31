---
id: ADR-0018
status: Accepted
date: 2026-12-31
requirements: [PRD-13, PRD-29, PRD-30, PRD-37, PRD-38]
invariants: [INV-SEC-6, INV-SLOT-2, INV-JOB-2, INV-META-1]
depends_on: [ADR-0001, ADR-0002, ADR-0009, ADR-0010, ADR-0024, TRD-03, TRD-04, TRD-07, TRD-08]
---

# ADR-0018: Worker runtime WebSocket protocol (v1 first slice)

> Follow-ups: `ADR-0024` bumps the wire protocol to **v2** (coordinated worker+gateway
> rollout; older frames are rejected as `unsupported_version`) and adds the metadata-only
> lease-bound job payload (head SHA, release/repo/environment, ordered model chain, budget
> reservation, per-job caps, secret-reference names/booleans, shared strict secret-ref
> validation) plus atomic claim budget admission and completion/expiry reservation
> close/settle. `ADR-0026` bumps the protocol to **v3** (v1/v2 rejected) adding environment
> profile source/trust/approval metadata and sorted environment-profile secret names, the
> `0009_environment_profile_metadata.sql` metadata tables/columns, and the worker
> environment-profile runner (`src/env_runner.blood` + `src/env_runner_verify.blood`) driven
> by the shim before `lease_start`. The v1 slice below remains the transport/auth/lease-fencing
> foundation.

## Context

TRD-04 specifies an outbound TLS WebSocket worker connection to the control plane with a
revocable per-server token, 15-second heartbeats, offline after 90 seconds, slot/weight/
capability-aware lease admission, lease lifecycle fencing and reconnect reconciliation. The
nodes in TRD-03/TRD-04/TRD-07/TRD-08 exist (slots, jobs, store leases, outbox, schema) and the
control plane is Postgres-only Blood, but there was no wire protocol, authenticated worker
gateway, worker-facing persistence or client shim. This slice builds the first vertical slice
with real WebSocket transport and real Postgres, without claiming the real sandbox, OpenCode
adapter, credential broker or environment profile runner.

## Decision

- **Transport and gateway executable:** `mill.worker_gateway.main` (`src/worker_gateway.blood`)
  is a separate loopback HTTP service using `pkg/http` `http.Exchange` + `http.serve_exchange_on`
  with `GET /healthz` (metadata-only JSON) and `GET /worker/ws` (`RouteKind.Upgrade`). The
  handshake is accepted only after `check_head` authenticates the request and validates the
  HTTP/1.1 `Upgrade`/`Connection`/`Sec-WebSocket-Key` headers via `pkg/http`; `Outcome.Upgrade`
  returns 101 with `Sec-WebSocket-Accept = http.websocket_accept_key(key)`, and `on_upgrade`
  takes the `DetachedConn`, preserves its buffered tail and hands the raw descriptor to a
  bounded connection worker. `WEFT_WORKER_MAX_CONNS` (default 8, max 64) bounds concurrent
  connections; excess handshakes get 503 without a 101. A new authenticated connection for the
  same server supersedes the previous token immediately and the old connection is closed 1008
  promptly. Hello deadline (`WEFT_WORKER_HELLO_TIMEOUT_MS`, default 10000) and idle protocol
  deadline (`WEFT_WORKER_IDLE_TIMEOUT_MS`, default 45000) close silent/stale connections 1008 so
  dropped links cannot exhaust the connection cap. Connection reservations are claimed in
  `on_upgrade`; unclaimed reservations (client abort/reset before the 101 write) are reaped after
  a bounded TTL (`UNCLAIMED_SLOT_TTL_MS`) so aborted handshakes cannot leak slots. Read loops and the wire codec are bounded:
  client frames must be masked, only text JSON data is accepted, frames/messages are capped at
  64 KiB, ping/pong/close and fragmented text reassembly are handled with `http.ws_decode_frame`
  and `http.ws_encode_frame`, malformed/protocol errors close 1002, unsupported data closes
  1003, oversized messages close 1009 and stale-epoch/revoked policy violations close 1008.
  Production terminates TLS at Caddy/nginx/Cloudflare or wires audited `tls.awslc` at the root;
  the gateway root wires audited `crypto.awslc` and `tls.awslc` and never uses `tls.Disabled` or
  `Unauthorized`. Caveat observed: the pinned `pkg/http` `websocket_accept_key` uses
  `std.crypto.sha1` inside the package dependency, `Outcome.Upgrade` under the package's
  TLS reactor currently answers 501, and `pkg/http`'s live `WsConn` client verifies wss over
  audited `tls.awslc`; loopback plaintext gateway is the local/dev mode. First-party production
  modules contain no `std.crypto` primitive.
- **Configuration fail-closed:** gateway env `WEFT_DATABASE_URL` (loopback `localhost`/
  `127.0.0.1`/`::1` only; non-loopback/URL host override reject), `WEFT_DATABASE_SCHEMA`
  (validated identifier), `WEFT_WORKER_WS_PORT` (default 8788), `WEFT_WORKER_MAX_CONNS` and
  `WEFT_WORKER_AUTH_SECRET` (>=32 bytes, missing/empty/whitespace/short fails startup without
  logging the secret/URL). Shim env `WEFT_WORKER_URL` (production requires `wss://`; plaintext
  `ws://` only for loopback with explicit `WEFT_DEV_LOCAL=1`), `WEFT_WORKER_SERVER_ID`,
  `WEFT_WORKER_CREDENTIAL` or `WEFT_WORKER_CREDENTIAL_FILE` (regular bounded file, trimmed),
  `WEFT_WORKER_ID`, `WEFT_WORKER_VERSION`, `WEFT_WORKER_OPENCODE_IMAGE` and explicit runtime
  support flag (default false; unsupported hosts advertise false and lease nothing).
- **Authentication and credential handling:** `Authorization: Bearer <worker credential>` is
  accepted only from that header and `X-Weft-Server-Id` names the server. The raw credential is
  never stored or logged. The server stores only the 64-lowercase-hex
  `HMAC-SHA256(WEFT_WORKER_AUTH_SECRET, "weft-worker-connect-v1:" + server_id + ":" + raw_credential)`
  computed in Blood via pinned `crypto.hmac.sha256` over `crypto.Crypto`/`crypto.awslc` and
  compared with fixed-work 64-byte `digest_eq`. Unknown server, missing digest, revoked server
  and wrong credential return the same generic 403 body (missing/malformed bearer returns 401;
  database failure 503), with no enumeration oracle. Enrollment/admin helpers
  (`worker_store.set_connect_digest`/`revoke_connection`) exist for the integration slice; no
  unauthenticated HTTP enrollment route is added.
- **Protocol v1:** strict JSON with `v: 1`, `type`, unknown top-level keys rejected, bounded
  enums/arrays (capabilities <=256, lease arrays <=64, names 1..200 no control characters,
  hardware upper bounds, bounded `error_class`):
  `hello` (worker/version/image/runtime_supported/cores/mem_gb/disk_gb/capabilities/
  active_leases), `heartbeat`, `lease_claim`, `lease_ack`, `lease_start`, `lease_renew`
  (batch <=64), `lease_complete` (outcome succeeded/failed/timed_out/cancelled/
  environment_failed; error_class `sandbox_failed|runtime_error|environment_failed|timeout|
  cancelled|provider_error|budget_exceeded|unknown` or empty). Responses: `hello_ack`,
  `heartbeat_ack`, `lease_granted`/`lease_none`, `lease_acked`, `lease_started`,
  `lease_renewed`, `lease_completed`, `lease_lost`, `error`. Messages carry metadata only: no
  transcript, diff, log, prompt, frame body or secret fields. Pure DTO validation, digest,
  config validation, WorkerSession lease phase state machine and metadata-only log shapes live
  in `src/worker.blood`.
- **Persistence and lease fencing:** migration `0006_worker_runtime.sql` adds server
  `connect_digest` (nullable 64-hex + unique partial index), `connect_digest_issued_at`,
  `connect_revoked_at`, `connection_epoch`, `runtime_supported`, reported hardware fields,
  `server_capability` (`workspace_id, server_id, kind provider|model|environment|runtime,
  name 1..200 no controls, status ready|not_installed|signed_out|rate_limited|unsupported,
  reported_at`, PK/composite server FK cascade, ready partial index), job/lease `slot_weight`
  (1..1024) and lease `acked_at`. `src/worker_store.blood` uses constant parameterized SQL,
  authenticated workspace/server scoping and lock order server -> job -> lease:
  `start_session` locks server `FOR UPDATE`, increments `connection_epoch` (fencing the old
  connection), maps offline -> ready while preserving draining/error/needs_attention, updates
  worker version/image metadata and capacity via `mill.slots.capacity`, replaces capabilities
  transactionally, resumes only active unexpired same server/worker/attempt leases reported in
  `hello.active_leases` and expires/requeues others into `lost`; resumed entries carry the
  authoritative `acked` flag and `job_state` (`leased`/`running`) so the shim can reconcile lost
  frames without guessing from local phase; `heartbeat` checks epoch/
  revocation and never trusts `leased_slots` from the worker; `claim_job` verifies epoch/status
  ready/non-revoked/runtime_supported/fresh heartbeat <=90s, selects the top queued non-held
  job (`urgent` then `queued_at`, `id`) fitting free slots with ready provider/model
  capabilities when the job names them using `FOR UPDATE OF j SKIP LOCKED`, calls the shared
  `mill.store.acquire_lease_in_tx`, records `job_attempt` metadata, sets lease `slot_weight`
  and increments `server.leased_slots`; ack/start/renew/complete wrappers verify the active
  lease belongs to the authenticated server/worker/job/attempt/epoch before calling shared
  store lease helpers; ack sets `acked_at`; start requires acked + unexpired; renew refuses
  elapsed leases and returns lost; ack and start are idempotent for the same active
  owner/job/attempt when already acked/running (no job/lease/outbox/slot mutation), wrong
  owner/closed/elapsed remains lost/invalid; complete maps outcome/error_class, releases weight
  exactly once, emits outbox events and is idempotent only for a released same-owner completion.
  `src/store.blood` expiry now releases `server.leased_slots` by lease `slot_weight` and
  updates `job_attempt` once on the active->expired transition; `src/store.blood` expiry locks server -> job -> lease consistently with every worker lease
  operation (expiry reads the lease server id, locks the server row first, then job/lease) and
  `worker_store.expire_due_leases` exposes the shared sweep. Worker complete refuses elapsed
  leases as `lease_lost`, and the idempotent-complete branch accepts only a `released` lease
  (an expired attempt is never treated as completed). Duplicate `(kind, name)` capabilities are
  rejected in pure validation before SQL.
- **Shim and runtime boundary:** `mill.worker_shim.main` (`src/worker_shim.blood`) uses
  `http.WsConn.connect`, sends hello (including active leases after reconnect), heartbeat,
  claim, ack, start, renew and complete; it never logs credential, headers or frame bodies. A
  pure client state map tracks Granted -> Acked -> Prepared -> Started -> Completing plus
  suspended/lost; local deadline self-fence aborts work and loses leases. Disconnect and a
  transient `store_unavailable` error on any lease operation cancel runtime work and reconnect
  with bounded backoff; reconnect hello reports suspended leases and reconciles through
  server-authoritative `hello_ack.resumed/lost` (`acked`/`job_state`). Resumed leases return to
  `Granted` pending a fresh `lease_ack`; after the server `lease_acked` reply the shim prepares
  and starts the runtime once per connection segment, sending at most one `lease_start` per
  attempt (a running server job is restarted locally without `lease_start`). A job interrupted
  by a disconnect is cancelled and re-prepared/re-started on the next connection (regression
  windows: lost `lease_started` prepare/start=2/1, second drop before `lease_acked`
  prepare/start=2/2). Completion is stored as a pending outcome in phase `Completing`: if
  `lease_complete` returns `store_unavailable` or its reply is lost, reconnect re-acknowledges
  and resends the stored completion idempotently without re-preparing, re-starting or
  re-running the job, until `lease_completed` or `lease_lost` arrives. `resume_running` is
  never cleared across nested drops before `lease_acked`; `invalid_state` lease errors drop
  the targeted lease and reconnect to reconcile server state rather than renewing forever.
  `WorkerRuntime`
  is the adapter trait; the first-slice `SpyRuntime` records prepare/start/cancel events,
  refuses start before prepare, and exposes explicit completion settings only for the
  stub/test. The real sandbox/OpenCode adapter and durable state across process restart are
  pending.
- **Language/tooling:** all first-party logic is Blood; `http.Exchange`/`DetachedConn` upgrade
  loop was spiked and works on loopback; no external WebSocket dependency is added because the
  pinned `pkg/http` already provides RFC 6455 frame/handshake helpers and `WsConn`.

## Verification

Offline Blood tests (`./scripts/gates.sh`, 439 tests total including console/budget, GitHub App manifest/onboarding/credential and worker job payload tests): `src/worker_verify.blood` 6,
`src/worker_job_verify.blood` 5 (v2 payload/ref/chain/disposition in `ADR-0024`),
`src/worker_store_verify.blood` 2, `src/worker_gateway_verify.blood` 3,
`src/worker_shim_verify.blood` 10, `src/worker_it_verify.blood` 1 cover strict protocol parsing,
digest/domain separation, config fail-closed/loopback rules, session lease phases/claim
eligibility/deadline/reconnect, pending completion preservation and idempotent retry across
`store_unavailable` reconnect, bounded WebSocket codec (masking, fragmentation, UTF-8,
oversize/close codes), SpyRuntime prepare/start ordering and SQL scoping/locking. No new
`.Proved` model is claimed (contract tests only). Live Postgres + WebSocket integration:
`scripts/testing/postgres_worker.py` creates a temp schema applying all sorted migrations (`0001`-`0009`, including `0007_github_apps.sql`, `0008_worker_job_payload.sql` and `0009_environment_profile_metadata.sql`), builds and
runs the gateway/shim/sweep driver on loopback with placeholder test-only HMAC digests, and
passes 183 checks (21 of them ADR-0027 lease grant; v1 100 plus the ADR-0024 v2 payload/budget checks) covering handshake/auth missing/malformed/wrong/revoked/unknown generic/no
leak, 101 accept-key, hello epoch/capacity/status/capabilities replacement/unsupported
runtime/duplicate capability rejection, heartbeat freshness/revocation, claim
priority/hold/weight/free-slot/provider+model capability filters, two-worker
concurrency/no duplicate lease, ack/start/renew/complete outcomes/error_class/idempotence,
elapsed-lease complete refusal (unswept and expired-match), stale epoch/wrong server/wrong
worker/superseded-connection fencing, exact slot accounting, due expiry
requeue-once/timed_out/slot release/no double decrement, reconnect resume/lost/old-epoch
fence, hello/idle timeout closing silent connections and same-server supersede freeing cap,
live shim TCP-drop resume/restart/complete + next-job claim with one prepare/start per
connection segment (resumed running rebuilds workspace/env prepare/services/healthcheck before local restart without resending `lease_start`; lost `lease_started` prepare/start=2/1, second drop before `lease_acked` prepare/start=2/2; at most one server `lease_start` per attempt; environment prepare/services/healthcheck runs before `lease_start` and env failure/timeout/cancel completes without start), injected one-shot Postgres
faults returning `store_unavailable` on `lease_ack`/`lease_start`/`lease_complete`/`lease_renew`
with real shim reconnect/reconcile (pending completion resent without re-prepare/re-run, no
slot leak, next job claimed), aborted pre-101 handshake slot reaping, expiry-vs-complete lock-order concurrency with separate processes, shim e2e with credential
file and runtime-supported gating, malformed/oversized close codes 1002/1003/1008/1009,
connection cap 503/release, fail-closed missing auth secret/non-loopback DB/production ws://
shim, metadata-only logs/DB scan and cleanup. Added to the required CI `postgres` job.

## Pending

Real sandbox/OpenCode runtime adapter and container/cgroup/network enforcement; worker
credential broker and model/CLI secret refs; real environment profile content/source fetch
and secret value resolution (protocol v3 metadata + `FakeRuntime`/`SpyRuntime` runner slice
landed in `ADR-0026`; the real rootless adapter and GitHub fork/approval ingestion remain
pending); full reconnect reconciliation
(durable local state surviving process restart, in-flight work reattachment, worker usage
reporting); authenticated enrollment/rotation/revocation API and owner pause/remove flow;
production non-loopback Postgres wiring and gateway TLS-termination deployment; periodic
gateway expiry-sweep scheduling (manual/shared `worker_it` today); rate limiting and real worker
heartbeat/scheduler service beyond the 90s freshness check. Protected gate
changes (`.github/workflows/ci.yml`, `scripts/ci/check_rules.py`,
`scripts/ci/test_check_rules.py`) require human owner approval on the exact current head
(`ADR-0008`/`INV-GATE-1`/`R-14`), enforced by `scripts/agents/merge_pr.py`.
