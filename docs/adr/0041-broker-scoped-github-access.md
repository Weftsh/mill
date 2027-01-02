---
id: ADR-0041
status: Accepted
date: 2027-01-02
requirements: [PRD-12, PRD-30, PRD-36]
invariants: [INV-SEC-1, INV-SEC-2, INV-SEC-3, INV-SEC-5, INV-SEC-7, INV-META-1]
depends_on: [ADR-0002, ADR-0011, ADR-0021, ADR-0027, ADR-0030, ADR-0032, ADR-0033, ADR-0040, TRD-04, TRD-08, TRD-13]
---

# ADR-0041: Broker-scoped GitHub access for sandboxed stages

## Context

`ADR-0030`–`ADR-0040` give each stage a per-job sandbox on an internal network and a
per-attempt model broker, but no GitHub API access from inside it. Git fetch/push and PR/issue
writes run host-side with a dev token (`ADR-0033`, `ADR-0039`, `ADR-0040`). Putting a raw GitHub
token or direct GitHub egress in the sandbox would expose repository-wide credentials to
untrusted code, and `gh` in the sandbox currently cannot be scoped to the leased job.

## Decision

**Shape.** Add a separate per-attempt GitHub broker container later, joined only to the job's
internal network under alias `weft-github` and with its own egress attach to a fixed HTTPS
upstream `https://api.github.com`. The sandbox gets a per-job opaque `wgb_` token, never a
GitHub credential. Raw credentials stay in broker memory/process environment only. Git
fetch/push and PR creation stay host-side for now; a whitelisted `gh` wrapper over the broker is
a follow-up.

**Pure policy.** `src/github_broker.blood` (`mill.github_broker`) is pure, I/O-free policy
plus `src/github_broker_verify.blood`; the service process, wrapper, network and host wiring
are follow-ups listed below. It contains:

- action allowlist `read_issue`, `read_pull`, `read_pull_files`, `create_comment`, `add_label`,
  `remove_label`; merge, admin, contents write, GraphQL mutations and arbitrary repo URLs have
  no representation and are rejected;
- registration validation: job/attempt/repo, stage→role from `mill.broker.role_for_stage`, TTL
  ≤ 3600s, bounded/deduped role-allowed action set, and the existing trust gate
  (`mill.worker_grant.job_trusted`): issue/schedule jobs are allowed; PR jobs need same-repo
  classification (`from_fork = false`) and an exact 40-hex head; fork, unclassified, stale or
  unknown kinds are refused;
- request authorization: action allowed for role and grant, repo equality, target kind,
  head-bound PR requests (grant and request head must match exact 40-hex), bounded issue/PR
  numbers, canonical label + role-label constraints (`role_label_allowed`), visible bounded
  comment text, and rejection of revoked/expired/quota-exceeded grants;
- fixed quotas: 100 requests, 64 KiB per body and 256 KiB total body bytes per grant; denied
  requests never charge counters;
- opaque token shape validation only (`wgb_` + 64 lowercase hex); the service generates
  randomness and hash/HMAC with audited `crypto.awslc` (no hand-written crypto) and stores only
  a digest;
- fixed safe error names and a metadata-only log line carrying job, attempt, role, action and
  status only (no repo, head, label, body, token or credential).

**Service slice (implemented).** `src/github_broker_service.blood` +
`src/github_broker_service_verify.blood` (9 offline contract tests) implement the two-listener
process; `broker/github.Dockerfile` builds `mill.github_broker_service.main` to
`/usr/local/bin/weft-github-broker` from the digest-pinned Debian base and pinned Blood installer
checksum with non-root UID 10003 and no baked secrets. The sandbox listener (default 8080,
loopback by default, `WEFT_GITHUB_BROKER_LISTEN=any` on the internal job network) exposes
`GET /healthz` and fixed routes for the six actions with `Authorization: Bearer wgb_<64 hex>`.
The admin listener (default 8081, always loopback) requires
`WEFT_GITHUB_BROKER_ADMIN_TOKEN` (>=32 visible bytes), verifies it with fixed-work HMAC digest
comparison and serves `GET /healthz`, `POST /admin/grants` (strict bounded body with
`job_id`/`attempt`/`repo`/`stage`/`kind`/`head_sha`/`from_fork`/`actions`/`ttl_seconds`,
validated by `register_grant`, one grant per attempt), `GET /admin/grants/{job}/{attempt}` meter
and `DELETE /admin/grants/{job}/{attempt}` revoke. Registration returns a random 32-byte
`wgb_` token once and stores only a domain-separated HMAC-SHA256 digest via root-wired audited
`crypto.awslc`; no raw token or credential is logged, stored or returned elsewhere. Requests
use only `mill.github_broker` policy (`build_request`/`admit_decision`): repo comes from the
grant, PR head comes from `X-Weft-Head` and must match the exact 40-hex grant head, payloads are
strict `{"body":...}`/`{"label":...}` JSON, quotas are charged only on allowed requests, and
policy denials return fixed safe errors. Upstream calls use fixed `https://api.github.com`
(loopback HTTP fixture base only under `WEFT_DEV_LOCAL=1` via `WEFT_GITHUB_BROKER_API_BASE`),
fixed `Accept`/`X-GitHub-Api-Version`/`User-Agent`, no sandbox headers, audited `tls.awslc`,
no redirects, bounded connect/headers/total/idle timeouts, a 1 MiB response cap and fixed 502
mapping without upstream bodies. Logs carry job/attempt/role/action/status metadata only plus
admin grant/revoke metadata.

**Worker/sandbox wiring (implemented).** `WEFT_WORKER_GITHUB_BROKER_IMAGE` (immutable image
ref) enables the broker in `mill.worker_shim`; configured without Docker settings or without
explicit dev-local credentials (`WEFT_DEV_LOCAL=1`, `WEFT_DEV_ALLOW_ENV_TOKEN=1`, valid
`WEFT_DEV_CHECKOUT_TOKEN`) the shim fails startup closed (`github_broker_requires_docker`,
`github_broker_credential_missing`), and a missing image marks the host unsupported
(`github_broker_image_missing`). Per attempt the shim builds a policy-validated registration
only for a known stage role and trusted job (issue/schedule; PR only same-repo `from_fork=false`
at its exact 40-hex head); fork/unclassified/unknown/invalid jobs skip the broker and get no
token. Action sets come from `github_broker.action_allowed_for_role` (builder/reviewer/QA:
all six; merger: reads + add/remove label, no comment/merge; ops: reads + comment, no labels)
and TTL is min(job time cap, sandbox wall left, 3600). The broker runs as
`weft-ghb-<job>-a<attempt>` on its own egress bridge `weft-ghegr-<job>-a<attempt>`, hardened
like the model broker (no state volume, 256 MiB, read-only root, `--cap-drop ALL`,
`no-new-privileges`, `--restart no`, no host network), with a random per-attempt admin token,
`WEFT_GITHUB_BROKER_LISTEN=any`, `WEFT_DEV_ALLOW_ENV_TOKEN=1` and the dev credential passed only
as `docker run --env NAME` from the CLI environment (never argv/logs/Postgres). After the
sandbox workspace starts, a seed `docker network connect --alias weft-github` joins the existing
internal job network; the shim polls `/healthz` and registers `POST /admin/grants` through the
loopback admin listener. The resulting `wgb_` token and fixed `http://weft-github:8080` URL are
injected only into the OpenCode `docker exec` environment (`WEFT_GH_BROKER_URL` literal,
`WEFT_GH_BROKER_TOKEN` as a secret env alias); the legacy dev stage command gets the same
optional env. Teardown disconnects the GitHub broker from the job network, revokes its grant,
and removes only `weft-ghb-*`/`weft-ghegr-*`; model broker, fetch and push objects are
untouched. The leftover sweep recognises both new prefixes.

**`gh` wrapper.** `sandbox/Dockerfile` installs `sandbox/gh_wrapper.py` (Python 3 stdlib only)
as `/usr/local/bin/gh` and `/usr/local/bin/weft-gh`. It reads only `WEFT_GH_BROKER_URL` and
`WEFT_GH_BROKER_TOKEN`, rejects missing/invalid tokens, ignores `GH_TOKEN`/`GITHUB_TOKEN`,
disables proxy/redirect following, and sends `X-Weft-Head` for PR commands from the checked-out
`/workspace/.git/HEAD`. Supported commands map to fixed routes only: `gh issue|pr comment <n>
--body <text>` -> `POST /v1/issues/<n>/comments`; `gh issue|pr edit <n>
--add-label|--remove-label <label>` -> `POST`/`DELETE /v1/issues/<n>/labels`; `gh issue view <n>
[--json <fields>]` -> `GET /v1/issues/<n>`; `gh pr view <n> [--json <fields>]` ->
`GET /v1/pulls/<n>`; `gh pr diff <n>` -> `GET /v1/pulls/<n>/files`. Everything else fails
closed. `view` prints the broker's GitHub JSON (optional top-level field projection), `pr diff`
prints the files JSON (not a unified patch), and write commands print the broker response;
supported `gh` auth/global flags, multiple labels, body files and pagination are not
implemented.

**Service/container requirements (implemented by service + worker wiring).** One broker per attempt, hardened like
`ADR-0032`; admin listener loopback-only with worker admin token; no sandbox header copied
upstream; local fixed `User-Agent`/`Accept`/API headers; HTTPS only with audited `tls.awslc`, no
redirects, bounded bodies/timeouts; only the allowlisted REST endpoints with repo/number from the
grant request; metadata-only logs/DB (no token, repo content, body or credential); revocation on
lease loss/expiry and destruction with the attempt.

**Credential source.** Dev only, matching checkout/publish: `WEFT_DEV_ALLOW_ENV_TOKEN=1` and
`WEFT_DEV_CHECKOUT_TOKEN` in the broker's environment (never sandbox/argv/logs/Postgres). The
service reads them at startup and refuses to start when absent or invalid; with
`docker run --env` the container environment is visible to `docker inspect`, the same exposure
as the model broker pattern, and must never be baked into an image or passed in argv.
Production minting, five distinct role App identities, KMS/audited signer and per-role
installation tokens (`ADR-0021`, `INV-SEC-3`) are explicitly pending.

**Verification.** `INV-SEC-7` is modeled in `src/github_broker_verify.blood`: finite
grant/revocation/expiry/quota/action/repo/head state machine reaches `.Proved` with 14 mutants,
`ReachTracker` anti-vacuity and exhaustive length-4 implementation equivalence, plus exhaustive
role/action matrices, allow/deny tests and a seeded admission property. The service slice adds
9 offline contract tests for settings fail-closed startup, admin HMAC auth/register/revoke,
sandbox auth/policy/quota/expiry/revocation, upstream URL/header/body construction without
sandbox headers, response caps/error mapping and metadata-only logs. The wiring slice adds 8
offline tests (637 total): settings/credential fail-closed and attachment, policy-derived
actions and registration trust/head/TTL, registration-body roundtrip, container/egress/admin
invocations with no secret in argv, alias attach/disconnect, stage env token placement, sweep
prefixes, shim registration-from-lease-metadata, OpenCode env injection, and a loopback stub
test of the `gh` wrapper's allowlist/header/body/fail-closed behavior. Raw-credential
non-exposure remains a contract test, not model-proved; `INV-SEC-7` stays `.Proved` unchanged.

**Limits/open decisions.** Audited KMS/signer and production role-App minting (the shim
currently refuses to configure the GitHub broker outside `WEFT_DEV_LOCAL=1` with the dev
flag/token); live HTTPS GitHub fixture/integration test and forwarding a dev loopback
`WEFT_GITHUB_BROKER_API_BASE`/`WEFT_DEV_LOCAL` to the broker container are not wired yet;
separate reviewer/QA identities; quota tuning; PR action scope beyond head-gated
comment/labels; full official `gh` compatibility (only the thin wrapper commands above);
pagination/file-diff size caps (1 MiB broker response cap; `gh pr diff` returns files JSON);
merger still has no GitHub comment/merge broker action; and no `scripts/testing/**` harness
changes (protected gate path left untouched).

## Alternatives considered / reuse (R-15)

No drop-in dependency is added; we reuse the existing `mill.model_broker_service` container
pattern, audited `tls.awslc` HTTP client, `mill.broker` stage→role policy and
`mill.worker_grant` trust gate.

- `credfeto/credfeto-github-api-proxy` (MIT, active .NET Native AOT): closest agent-oriented
  GitHub API proxy; holds a real PAT in a credentials file, issues static fake tokens, blocks
  git/code-write endpoints and GraphQL mutations, and has a merge gate. Not adopted as-is: no
  per-job dynamic token issuance/revocation, no lease/role/head-scoped grants or action policy,
  requires writing raw credentials to a file mounted into the container, is a separate .NET
  runtime/build stack and new/low-adoption. Our thin Blood broker reuses the narrow-proxy idea
  and existing model-broker container pattern.
- `google/magic-github-proxy` (Apache-2.0, 148 stars): archived since 2022; alpha Flask/Python
  with old dependencies and JWT magic-token scopes; no maintenance, no per-job
  lifecycle/role/head binding; not adopted.
- `Lazurio/github-app` (Apache-2.0, active Node/Cloudflare broker): verifies GitHub App
  installation/Team grants and has a `brokered-gh` wrapper over official `gh`, but is tied to
  GitHub Teams/Workspace policy, requires Node 24/Cloudflare or mounted policy/secret files, and
  passes a raw minted token into the official `gh` child process environment (conflicts with our
  no-raw-token-in-sandbox boundary). Its permission-ceiling/audit ideas can inform later minting;
  not adopted now.
- `actions/create-github-app-token` (MIT, GitHub official action): GitHub Actions-only token
  minting step, not a broker/proxy; production minting should use the GitHub App installation
  token API with an audited KMS signer, not a new OSS runtime.
- `jdx/octroi` (MIT): Cloudflare Worker for GitHub Actions OIDC, tied to Actions OIDC and
  Cloudflare; not our worker-host runtime.
- Official `gh` CLI: kept as the eventual client compatibility target; our test shows current
  `gh` uses HTTPS even with `GH_HOST` loopback, so full compatibility needs TLS
  termination/CA setup or a thin wrapper; this slice ships the thin
  `sandbox/gh_wrapper.py` (`/usr/local/bin/gh`) over fixed broker routes instead.
