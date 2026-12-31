---
id: ADR-0027
status: Accepted
date: 2026-12-31
requirements: [PRD-12, PRD-13, PRD-30]
invariants: [INV-SEC-3, INV-SEC-6, INV-META-1]
depends_on: [ADR-0001, ADR-0002, ADR-0011, ADR-0018, ADR-0019, ADR-0021, ADR-0026, TRD-04, TRD-08]
---

# ADR-0027: Lease-bound GitHub App grant metadata endpoint

## Context

`ADR-0021` defines the pure grant contract but nothing binds it to a live lease, and token
minting is blocked on an audited RSA signer. The next safe step is the control-plane gate that a
future minter must pass through, with its replay ledger, returning metadata only.

## Decision

- **`POST /worker/lease-grant`** on `mill.worker_gateway`, with the same
  `Authorization: Bearer` + `X-Weft-Server-Id` HMAC auth as the WebSocket handshake. The worker
  protocol version is unchanged (v3): this is a separate HTTP route and no frame changes.
- **Request:** a JSON object of at most 4096 bytes with exactly `worker_id`,
  `connection_epoch`, `job_id`, `attempt` and `repo`. Workspace and server come from
  authentication; the role comes from the leased stage and cannot be requested.
- **Lease binding:** current connection epoch, non-revoked server, an active lease of this
  server and worker for that job and attempt, unexpired, acknowledged, job `leased` or
  `running`, and `repo` exactly equal to the job's repository. Every binding failure, including
  another tenant's job, returns the same `409 {"error":"lease_unavailable"}`.
- **Policy, only after binding:** the job must be trusted; the stage must be known; the
  workspace's role app must satisfy `mill.github_app_credentials.derive_grant` (`installed`,
  installation ID, valid signing reference name). Otherwise `403 {"error":"grant_denied"}`.
- **Untrusted jobs fail closed (`ADR-0011`).** A PR job gets nothing unless it is classified
  same-repo at its current head (fork, unclassified and stale are refused), and nothing while a
  `pr_head` environment profile covering that head lacks human approval at that head. Refusing
  outright, rather than issuing a read-only set, was chosen because no code writes fork status
  yet and a read grant on a private repository can still leak it. Relaxing this needs a new ADR.
- **Response:** `{job_id, attempt, repo, role, permissions[], expires_at, token_issued:false}`.
  Permissions are the `ADR-0019` role matrix. `expires_at` (epoch seconds) is the ceiling:
  `min(now + 3600, lease expiry at first issue)`. No token, JWT, key, secret reference, app ID
  or installation ID is returned.
- **Ledger (`0010_worker_grant_issue.sql`, `github_app_grant_issue`):** one row per lease
  (one job attempt), written in the same transaction as the checks, under server -> job -> lease
  locks. Every request re-evaluates binding and policy. A replay returns the stored ceiling and
  writes nothing; a lease renewal never extends it. If the role app, installation, repository or
  permissions no longer match the row, the replay is denied. Once the ceiling has elapsed the
  answer is `409 {"error":"grant_expired"}` and no second row is issued. Refusals write nothing.
- **Logs** are route and status only. Errors are the fixed bodies above plus `400 bad_request`,
  `401 unauthorized`, `403 forbidden` and `503 store_unavailable`.

## Verification

- `src/worker_grant_verify.blood` (9 tests): an exhaustive model of the gate with its ledger
  reaches `.Proved`; 12 mutants are caught (each binding, trust and installation fact ignored,
  second row, lapsed replay, changed replay); `decide` equals the model on all 2048 inputs; a
  `ReachTracker` walk reaches every verdict. Direct tests cover parsing, trust, stage/role,
  ledger classification and the response shape. The model covers the pure gate only: the SQL
  that derives its inputs is integration-tested, not proved.
- `src/worker_grant_store_verify.blood` (1 test): SQL shape.
- `scripts/testing/postgres_worker.py`: 21 live checks. `postgres_schema.py`: ledger table,
  columns and constraints.

## Consequences and limits

- No credential is minted or delivered. The audited KMS/HSM signer, installation ownership
  verification, token minting and the worker-side broker remain pending.
- Real PR jobs are all refused until a GitHub fork detector writes `job.pr_from_fork`.
- A job that outlives its first ceiling (for example a short lease later renewed) cannot get a
  new one. The minting slice must decide how to refresh, with a new ledger rule.
- The ledger records the first issue only; replays and refusals are not audited. There is no
  rate limiting and no retention job; rows cascade with their lease.
