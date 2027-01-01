---
id: ADR-0032
status: Accepted
date: 2026-12-31
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-2, INV-SEC-1, INV-META-1]
depends_on: [ADR-0002, ADR-0013, ADR-0030, TRD-04]
---

# ADR-0032: Worker model-credential broker

## Context

`ADR-0002` requires model calls to leave the sandbox through a worker-side broker that holds the
upstream keys. `ADR-0030` gave the sandbox one network peer, reachable as `weft-broker`, and used
a test stub there. Job code shares a user with OpenCode, so the broker token and everything the
sandbox reports, including usage, are untrusted.

## Decision

**Shape.** A Blood service (`mill.model_broker_service.main`, image `broker/Dockerfile`) run as a
container and joined to each job's internal network. Pure policy is in `mill.model_broker`. It is
separate from `mill.broker` (GitHub and review/QA token policy).

**Two listeners.** The model port (8080) serves `POST /v1/chat/completions` and `/healthz`. The
admin port (8081) listens only on the container's loopback and needs the worker's admin token; the
worker reaches it with `docker exec` through `register_job`, `job_meter`, `revoke_job` and
`route_for`. The sandbox cannot reach it.

**Grant.** Registering `(job, attempt, model chain, token cap, time cap, budget, TTL)` returns a
random `wbt_` token; only its HMAC digest is kept. The token expires no later than the time cap
and the `mill.broker` ceiling of one hour, and can be revoked. An attempt registers once, so its
meter cannot be reset. Calls in flight are cut on revocation or expiry.

**Request.** The request is rebuilt from an allowlist of fields: the model must be on the job's
chain, content is text only, tools are function tools only and duplicate keys are refused. No
sandbox header is forwarded. Output is clamped and streaming usage is forced on.

**Upstream.** HTTPS only, through the pinned `http` client with `tls.awslc`, without redirects,
with bounded sizes and timeouts. Keys come from worker environment variables named
`WEFT_UPSTREAM_KEY_*`. A response containing the key is cut off, including across chunks. Error
bodies are replaced with a fixed body and upstream headers are dropped.

**Metering and caps.** Before a call the broker reserves the worst case: the upstream body size in
bytes plus `input_overhead_tokens` (default 1024) for input, and the clamped output limit. A call
that does not fit the token cap or budget is refused. Settlement uses the usage the upstream
reports:

| Outcome | Charge |
|---|---|
| Usage read | Reported usage |
| Upstream refused (4xx other than 408) | Nothing |
| Unknown (redirect, 5xx, timeout, disconnect, cut) | Whole reservation |
| 2xx that cannot be metered | Whole reservation, and the job is locked |

A non-streamed body is released only after it is metered. At most 4 calls are in flight and 500
are made per attempt.

**Dev-loopback mode.** `WEFT_BROKER_DEV_LOOPBACK=1` allows loopback upstreams only, over HTTP or
HTTPS, for local model servers and tests. Without it, plain HTTP and loopback are refused.

## Proven and unproven

`src/model_broker_verify.blood` (16 tests): a finite model of one grant is `.Proved` with 10
mutants caught, the implementation matches it on every action sequence of length 5, and a random
walk shows the caps, lock, revocation and expiry states are reached. The model covers admission
and settlement only; parsing, relay, redaction and transport have direct tests.

`scripts/testing/model_broker.py` (a protected path, outside gates and CI) passed 71 checks with
`--splash` on OrbStack (rootful, arm64) with OpenCode 2.7.0 in the Docker sandbox, including tool
calls, egress probes, caps, revocation and HTTPS to a stub with a test CA. Its upstreams were
test stubs and a **real local model** on `127.0.0.1:8000`, reached through a test-only forwarder.
Caps were enforced on that model's responses, streamed and not.

Not proven:

- A call to a paid HTTPS provider, with a real key, public certificate and provider usage format.
- The worker shim registering, metering or revoking grants. It does not use this service yet.
- Rootless Docker or a Linux worker host.

## Limits and follow-ups

- Grants and meters are in memory. A broker restart forgets them: tokens stop working, unread
  meters are lost and the same attempt could be registered again with a fresh meter. The shim
  must treat a restart as ending the attempt.
- Only the OpenAI-compatible chat completions API is served. Images and hosted tools are refused.
- The input bound assumes a token covers at least one byte and that hidden upstream additions fit
  the overhead. Reported usage above the reservation is charged, so a cap can then be exceeded by
  that call.
- The byte bound is conservative: calls are refused while real usage is still below the cap.
- The model is chosen by model id; the first matching chain entry wins.
- One broker process serves all jobs on a worker; the admin token grants control over all of them.

## Reuse (R-15, ADR-0013)

Server, client, TLS, streaming relay (`http.Outcome.Pipe`), hashing and JSON come from pinned
Blood packages, and token TTL and cost arithmetic from `mill.broker` and `mill.usage`. No
existing package enforces per-job grants, chain allowlists and fail-closed metering in this
runtime.
