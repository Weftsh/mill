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

**Pure policy first (this slice).** `src/github_broker.blood` (`mill.github_broker`) is pure,
I/O-free policy plus `src/github_broker_verify.blood`; service, container, network, wrapper and
host wiring are not built yet. It contains:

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
- opaque token shape validation only (`wgb_` + 64 lowercase hex); the service will generate
  randomness and hash/HMAC with audited `crypto.awslc` (no hand-written crypto) and store only
  a digest;
- fixed safe error names and a metadata-only log line carrying job, attempt, role, action and
  status only (no repo, head, label, body, token or credential).

**Service/container requirements (follow-up).** One broker per attempt, hardened like
`ADR-0032`; admin listener loopback-only with worker admin token; no sandbox header copied
upstream; local fixed `User-Agent`/`Accept`/API headers; HTTPS only with audited `tls.awslc`, no
redirects, bounded bodies/timeouts; only the allowlisted REST endpoints with repo/number from the
grant request; metadata-only logs/DB (no token, repo content, body or credential); revocation on
lease loss/expiry and destruction with the attempt.

**Credential source.** Dev only, matching checkout/publish: `WEFT_DEV_ALLOW_ENV_TOKEN=1` and
`WEFT_DEV_CHECKOUT_TOKEN` in the broker's environment (never sandbox/argv/logs/Postgres).
Production minting, five distinct role App identities, KMS/audited signer and per-role
installation tokens (`ADR-0021`, `INV-SEC-3`) are explicitly pending.

**Verification.** `INV-SEC-7` is modeled in `src/github_broker_verify.blood`: finite
grant/revocation/expiry/quota/action/repo/head state machine reaches `.Proved` with 14 mutants,
`ReachTracker` anti-vacuity and exhaustive length-4 implementation equivalence, plus exhaustive
role/action matrices, allow/deny tests and a seeded admission property. Raw-credential
non-exposure remains a type/service contract test until the broker service exists.

**Limits/open decisions.** Audited KMS/signer and production role-App minting; whether the
sandbox client is a whitelisted `gh` wrapper or the full official `gh` CLI (current `gh` uses
HTTPS even with `GH_HOST` loopback); separate reviewer/QA identities; quota tuning; PR action
scope beyond head-gated comment/labels; and pagination/file-diff size caps.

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
  termination/CA setup or a thin wrapper; this slice uses no wrapper yet.
