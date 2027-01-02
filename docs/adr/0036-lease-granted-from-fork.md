---
id: ADR-0036
status: Accepted
date: 2027-01-02
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-1, INV-SEC-6, INV-META-1]
depends_on: [ADR-0024, ADR-0026, ADR-0033, ADR-0034, TRD-04]
---

# ADR-0036: Head-bound PR fork status in `lease_granted` (protocol v4)

## Context

`ADR-0033` refuses every `pr` job unless it is positively known not to be from a fork, because
GitHub also serves fork commits by SHA. The control plane already stores head-bound fork
metadata (`job.pr_from_fork` and `job.pr_from_fork_head_sha`, migration 0009) and claim already
reads a head-bound fork flag from the same SQL expression for environment-profile trust. The
shim, however, had no field for it, so `ADR-0034` passed `from_fork: Option.None` to checkout and
every PR job was refused before fetching. Reviewer, QA and merger stages run on PRs, so the PR
stages cannot start without this.

## Decision

**Protocol v4.** The worker protocol version is bumped from 3 to 4 (strict breaking bump; older
v1, v2 and v3 frames are rejected as `unsupported_version`, close 1002) and `lease_granted` gains
one metadata-only field, `from_fork: Option<bool>`:

| Job | Value |
|---|---|
| `pr` classified at its current head, not a fork | `Some(false)` |
| `pr` classified at its current head, from a fork | `Some(true)` |
| `pr` unclassified or classified for another head | `null` |
| non-PR (`issue`, `schedule`) | `null` |

The gateway sends the same claim column it already uses for profile trust (`CASE WHEN kind = 'pr'
AND pr_from_fork_head_sha = head_sha THEN pr_from_fork END`); no new query or control-plane
storage is added and fork classification is still metadata the control plane must ingest.

**Validation.** `lease_granted_json_strict` requires the key in its allowlist (null allowed) and
`lease_granted_ok` rejects a non-null value on a non-PR job. A PR job may carry `null`, `true` or
`false`: `null` and `true` remain refused by the existing checkout gate; only `Some(false)`
reaches the fetch.

**Shim.** `WorkItem` carries `from_fork`, and the Docker stage passes it to
`repo_checkout.CheckoutRequest.from_fork` instead of `Option.None`. The value lives only in the
in-memory lease map; it is not a secret and is not logged.

## Proven and unproven

- `src/worker_job_verify.blood`: `from_fork` present/false/true/null validation and rejection on
  a non-PR job; strict JSON allowlist includes the key.
- `src/worker_verify.blood`: v4 frames parse, v1/v2/v3 frames rejected as
  `unsupported_version`.
- `src/worker_shim_verify.blood`: strict server parser rejects v1/v2/v3 grants and unknown keys
  and accepts the v4 grant with `from_fork`.
- `scripts/testing/postgres_worker.py` (205 checks): protocol v4 frames; live grants for PR jobs
  carry `from_fork: true`, `false` and `null`; script/non-PR grants are `null`; old v3/v2/v1
  hellos are rejected.
- The checkout gate's `from_fork` decision already has its `.Proved` fetch-gate model
  (`src/repo_checkout_verify.blood`); no new `.Proved` model is claimed here.

Not proven: live GitHub fork classification ingestion (control-plane metadata is fixture/test
only), builder push/PR, rootless/x64 workers.

## Limits

- A PR job classified for a different head (`pr_from_fork_head_sha` mismatch) or not at all is
  `null` and still refused by checkout: a new push needs a fresh classification.
- The protocol bump is breaking: gateway and shim must be rolled together; the local harness
  and tests were updated to v4.
- This changes only metadata transport; it does not add any GitHub write or fork detection.

## Reuse (R-15, ADR-0013)

No new dependency: reuses the existing claim SQL, protocol DTOs and checkout gate.
