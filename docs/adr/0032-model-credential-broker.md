---
id: ADR-0032
status: Accepted
date: 2026-12-31
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-2, INV-SEC-1, INV-META-1]
depends_on: [ADR-0002, ADR-0013, ADR-0030, ADR-0031, TRD-04]
---

# ADR-0032: Worker model-credential broker

## Context

`ADR-0002` requires model calls to leave the sandbox through a worker-side broker that holds the
upstream keys. `ADR-0030` gave the sandbox one network peer, reachable as `weft-broker`, and used
a test stub there. Job code shares a user with OpenCode, so the broker token and everything the
sandbox reports, including usage, are untrusted.

## Decision

**Shape.** A Blood service (`mill.model_broker_service.main`, image `broker/Dockerfile`) run as a
container joined to the job's internal network. Pure policy is in `mill.model_broker`. It is
separate from `mill.broker` (GitHub and review/QA token policy).

**One broker per attempt.** Outside dev-loopback mode a broker registers one attempt in its
lifetime. A sandbox can therefore exhaust only its own broker: the pinned `http` server exposes
no peer address, so a shared broker cannot limit connections per job before their headers arrive.

**Two listeners.** The model port (8080) serves `POST /v1/chat/completions` and `/healthz`. The
admin port (8081) listens only on the container's loopback and needs the worker's admin token; the
worker reaches it with `docker exec` through `register_job`, `job_meter`, `revoke_job` and
`route_for`. The sandbox cannot reach it.

**Grant.** Registering `(job, attempt, model chain, token cap, time cap, budget, TTL)` returns a
random `wbt_` token; only its HMAC digest is kept. The token expires no later than the time cap
and the `mill.broker` ceiling of one hour, and can be revoked. An attempt registers once, so its
meter cannot be reset. Calls in flight are cut on revocation or expiry.

**Connections and uploads.** The model port takes 32 connections. A whole request must arrive
within 30 seconds, with no gap over 10 seconds. From the request head, before any body is
buffered, the broker checks the token and then admits at most 4 bodies and 8 MiB per job, and
16 MiB in total.

**Restart.** At start the broker creates a marker in its state directory
(`/var/lib/weft-broker`). If it cannot, because the marker exists or the directory is not
writable, it has lost its meters or cannot guard against that, and registers nothing.

**Request.** The request is rebuilt member by member from an allowlist, including messages,
content parts and tool calls; unknown members are dropped. The model must be on the job's chain,
content is text only, tools are function tools only and duplicate keys are refused. The JSON
schemas of tools and `response_format` are forwarded as given. No sandbox header is forwarded.
Output is clamped and streaming usage is forced on.

**Upstream.** HTTPS only, through the pinned `http` client with `tls.awslc`, without redirects,
with bounded sizes and timeouts. Keys come from worker environment variables named
`WEFT_UPSTREAM_KEY_*`. A response containing the key, as sent or behind up to three levels of
JSON escaping, is cut off, including across chunks. Error bodies are replaced with a fixed body
and upstream headers are dropped.

**Metering and caps.** Before a call the broker reserves the worst case: the upstream body size in
bytes plus `input_overhead_tokens` (default 1024) for input, and the clamped output limit. A call
that does not fit the token cap or budget is refused. Settlement uses the usage the upstream
reports:

| Outcome | Charge |
|---|---|
| Usage read | Reported usage |
| Upstream refused (4xx other than 408) | Nothing |
| Unknown (redirect, 5xx, timeout, disconnect, cut) | Whole reservation |
| 200 that cannot be metered, or any other 2xx | Whole reservation, and the job is locked |

A non-streamed 200 body is released only after it is metered. At most 4 calls are in flight and 500
are made per attempt.

**Dev-loopback mode.** `WEFT_BROKER_DEV_LOOPBACK=1` allows loopback upstreams only, over HTTP or
HTTPS, for local model servers and tests. Without it, plain HTTP and loopback are refused. The
mode also lets one broker serve many attempts, so it does not isolate jobs from each other.

## Required of the caller

The worker shim must:

- run one broker container per job attempt, with `--restart no` and a memory limit of 512 MiB;
- keep the state directory on the container's writable layer or a per-attempt volume, never a
  tmpfs;
- never start a second broker for an attempt. A replacement container has no marker and would
  meter from zero, and the broker cannot detect that. If a broker dies or refuses, the attempt
  fails and its reservation is settled as estimated;
- register only the chain entries the routing guard admitted (`INV-ROUTE-4`). The sandbox can
  call any registered model at any time, including a pay-as-you-go fallback.

## Mismatches with the shim seam (ADR-0031)

The shim does not use the broker yet. Its seams do not fit it as they stand, and the wiring
change must resolve each of these:

| Shim today | Broker needs |
|---|---|
| `stage_invocation` returns one `docker` command | The OpenCode stage is several adapter calls (`start_server`, `start`, `wait`, `state`) |
| Lease upkeep pumps between commands run from an `Invocation` | `register_job`, `job_meter` and `revoke_job` run Docker themselves and block up to 40 s; the shim must drive `admin_invocation` and `admin_body` instead and decode `Grant` and `Meter` |
| `SandboxSettings.config` is built once, with `Network.Offline` | `Network.Broker { container }` naming a different broker per attempt |
| Nothing creates a broker | The broker container and its egress network must exist before the sandbox, meet the caller requirements above and be removed afterwards |
| Leftover removal disconnects `config.network`'s broker and matches `weft-job-`/`weft-net-` names | It must disconnect each attempt's broker and remove broker containers and egress networks |
| A dropped connection removes the sandbox and a resumed lease rebuilds it for the same attempt | Keep that attempt's broker and token across the reconnect, or fail the attempt; never a second broker |
| A restart sweeps every labelled object and keeps no state | The admin token and job token are gone, so a resumed attempt must fail |
| `WorkItem` has `model_chain: Vec<ModelRef>`, `max_tokens`, `max_time_seconds`, `budget_amount_micro_usd` | Map to `Registration`; set `ttl_seconds` from the job's time limit, not the 90 s lease, and revoke on lease loss (there is no renewal) |
| Script stages have an empty chain | Registration refuses an empty chain; these stages take no broker |
| Capabilities name the stub provider and model | Real entries matching `WEFT_BROKER_MODELS` |
| `Completion` carries outcome and error class only | Nowhere to report the meter; a protocol change is needed |

## Proven and unproven

`src/model_broker_verify.blood` (20 tests): a finite model of one grant is `.Proved`. The cap,
lock, lost-charge, double-charge, admission and revocation properties are read from the state and
a record kept from the actions, not set by the transition under test; 10 mutants are caught, and
editing the unmutated transition to raise the cap, drop the lock, reset the meter or charge twice
fails the proof. The implementation matches the model on every action sequence of length 5, and a
random walk shows the caps, lock, revocation and expiry states are reached. The model covers
admission and settlement only; connection and upload limits, restart, parsing, relay, redaction
and transport have direct tests.

`scripts/testing/model_broker.py` (a protected path, outside gates and CI) passed 89 checks
with `--splash` on OrbStack (rootful, arm64) with OpenCode 2.7.0 in the Docker sandbox, including
tool calls, egress probes, caps, revocation and HTTPS to a stub with a test CA. From the sandbox,
511 stalled 4 MiB uploads left a 512 MiB broker running and serving another job, and header
stalls against one broker did not affect a second broker. Its upstreams were test stubs and a
**real local model** on `127.0.0.1:8000`, reached through a test-only forwarder. Caps were
enforced on that model's responses, streamed and not.

Not proven:

- A call to a paid HTTPS provider, with a real key, public certificate and provider usage format.
- The worker shim registering, metering or revoking grants, or meeting the requirements above.
- Rootless Docker or a Linux worker host.

## Limits and follow-ups

- Grants and meters are in memory. A restart loses unread meters, and the attempt fails.
- A grant lasts at most one hour and an attempt registers once, so a job with a longer time cap
  loses model access after an hour. Renewal is not implemented.
- A sandbox that holds or floods connections to its own broker delays its own model calls.
- Only the OpenAI-compatible chat completions API is served. Images and hosted tools are refused.
- The key search does not see a key split across separate stream deltas or otherwise re-encoded
  by the upstream.
- The input bound assumes a token covers at least one byte and that hidden upstream additions fit
  the overhead. Reported usage above the reservation is charged, so a cap can then be exceeded by
  that call.
- The byte bound is conservative: calls are refused while real usage is still below the cap.
- The model is chosen by model id; the first matching chain entry wins.

## Reuse (R-15, ADR-0013)

Server, client, TLS, streaming relay (`http.Outcome.Pipe`), hashing and JSON come from pinned
Blood packages, and token TTL and cost arithmetic from `mill.broker` and `mill.usage`. No
existing package enforces per-job grants, chain allowlists and fail-closed metering in this
runtime.
