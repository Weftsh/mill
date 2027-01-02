---
id: ADR-0038
status: Accepted
date: 2027-01-02
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-2, INV-META-1]
depends_on: [ADR-0032, ADR-0037]
---

# ADR-0038: Broker upstream request identity headers

## Context

The broker (`ADR-0032`) deliberately copies no sandbox header into an upstream request. OpenCode
Go (`https://opencode.ai/inference/go/v1`, used for the free `iceman-contributor-free` and
`beam-contributor` models in testing) rejects chat completions without a stable
`x-opencode-session` header, and its documentation asks coding-agent clients to identify
themselves with their own `User-Agent` rather than a generic HTTP-library name.

## Decision

`mill.model_broker_service.upstream_request` adds two fixed headers to every upstream request:

- `User-Agent: weft-model-broker/0.1`;
- `x-opencode-session: weft-<job_id>-a<attempt>`, stable for the job attempt's whole
  conversation (so routing and prompt caching can stick to it) and containing only metadata
  already present in the lease.

Nothing from the sandbox's request headers is forwarded. The headers carry no secret, are
built only from validated metadata and fixed strings, and are validated by the same
`with_header` error path as the existing headers (invalid session text makes the request
construction fail closed, returning `bad_request` and releasing the reservation).

The broker still forwards only the allowlisted body fields, the bearer key from the worker
environment, and rejects non-HTTPS/loopback upstreams unless dev loopback is enabled; hosted
HTTPS upstreams work with `WEFT_BROKER_DEV_LOOPBACK` unset.

## Proven and unproven

- `src/model_broker_service_verify.blood`: `upstream_request` builds the request for a valid key,
  rejects an invalid key, and rejects an invalid `x-opencode-session` value.
- `scripts/testing/shim_broker.py` (live, outside CI): with dev loopback off, a broker container
  calls the hosted `iceman-contributor-free` endpoint over HTTPS with the worker-provided key;
  OpenCode uses it for a tool call; the key and prompt content are absent from broker, shim and
  gateway logs and from sandbox configuration/process environments.

Not proven: other hosted providers' routing headers, prompt-cache hit rates, or a production
paid HTTPS provider.

## Limits

- The session value is per attempt, not per conversation turn or tool call; all model calls in
  one attempt share it.
- `User-Agent` and session are fixed broker identities; a provider requiring a different header
  or account-specific routing value would need configuration.
- The key still lives in the broker container's environment for the attempt, readable by the
  worker host and anyone with Docker API access (`ADR-0032`).

## Reuse (R-15, ADR-0013)

No new dependency: uses the existing pinned `http` client request builder.
