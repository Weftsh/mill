---
id: ADR-0037
status: Accepted
date: 2027-01-02
requirements: [PRD-13, PRD-30]
invariants: [INV-META-1, INV-SEC-2, INV-SEC-3]
depends_on: [ADR-0001, ADR-0002, ADR-0033, ADR-0034, TRD-04]
---

# ADR-0037: Worker-side stage prompt from the leased issue or PR

## Context

`ADR-0034` drove OpenCode through the credential broker but took the prompt from the dev-only
`WEFT_WORKER_SANDBOX_STAGE_PROMPT` environment variable and refused to start the broker without
it. Prompt and issue content are not stored in the control plane (`ADR-0001`, metadata-only), so
the worker must obtain the user's issue or pull request text itself, on the trusted host side.

## Decision

**Where.** A new first-party Blood module, `mill.prompt_source`, runs in the worker shim process
on the host. It never runs inside the sandbox and the fetched content never enters the sandbox
environment, argv, Postgres or logs.

**Fetch.** For an `issue` or `pr` lease with a positive number and validated repository name, the
worker performs one bounded `GET` on the GitHub REST API:

- default base `https://api.github.com`; `WEFT_WORKER_PROMPT_API_BASE` may override it only with
  `WEFT_DEV_LOCAL=1` and only to `http://127.0.0.1:<port>` for a loopback fixture;
- `GET {base}/repos/{owner}/{name}/issues/{number}` for issues, `.../pulls/{number}` for PRs;
- headers `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`,
  `User-Agent: weft-factory-worker` and a bearer token; no sandbox header is involved;
- redirects are not followed (a 3xx is a non-200 failure); timeouts 5 s connect, 15 s headers,
  20 s total, 5 s idle; response cap 256 KiB; non-200, malformed JSON and oversize fields fail;
- the token uses the explicit dev source from `ADR-0033` (`WEFT_DEV_ALLOW_ENV_TOKEN=1` plus
  `WEFT_DEV_CHECKOUT_TOKEN`, validated by `checkout_token.dev_token`) and is zeroized after the
  request. Without `WEFT_DEV_LOCAL=1` the token source fails closed (`TokenUnavailable`); a
  production minted credential is a follow-up like checkout.

**Parse and render.** Only `title` (required, 1..1024 bytes, no NUL) and `body` (absent/null is
empty, otherwise a string up to 48 KiB, no NUL) are read; every other field is ignored. The
worker renders a fixed plain-text prompt with the stage, repository, kind, number, PR head SHA
(required for `pr`), default branch, title and body, bounded to
`opencode_adapter.MAX_PROMPT_BYTES` (64 KiB). Stage-specific prompt bundles from a release are
future work; this is the minimal generic stage prompt. The OpenCode adapter JSON-escapes it into
the prompt request body, so it is passed to the sandbox only as that API call's input.

**When.** `docker_stage_opencode` uses a dev override (`WEFT_WORKER_SANDBOX_STAGE_PROMPT`) when
one is configured and otherwise calls `prompt_source.fetch_stage_prompt`. The broker no longer
requires the dev prompt at startup; it still requires checkout. A fetch failure completes the
attempt as `failed`/`runtime_error` without starting OpenCode, logging only
`weft-worker-shim event=prompt job=<id> result=<safe name>`. Success logs only
`event=prompt ... result=ok`; no title, body or rendered prompt is logged.

**Effects.** The shim provides `http.ClientFetch` with `allow_http` and `allow_private_ips` equal
to `dev_local`, so production uses HTTPS to the fixed GitHub API only.

## Proven and unproven

- `src/prompt_source_verify.blood` (4 tests): API base policy (default HTTPS in production,
  loopback HTTP only with dev), item URL validation, bounded title/body/null parsing and
  malformed-input rejection, prompt rendering for issues/PRs and bad-input rejection.
- `scripts/testing/shim_broker.py` (38 live checks, rootful OrbStack, outside CI): starts a loopback HTTP
  issue fixture requiring the dev bearer token; the job runs with no dev prompt override, the
  shim fetches/renders the prompt, OpenCode uses it (its shell tool reads the checked-out file),
  the fixture records one authenticated request per stage start and no prompt content appears in
  the shim or gateway logs.

Not proven: a production prompt credential, GitHub Enterprise Server, PR comments/reviews or
repository file context, stage-specific prompt bundles, non-blocking fetch during a very short
lease.

## Limits

- The dev token is visible to the worker's own user (same as checkout); production must mint a
  scoped credential.
- No labels, comments, changed files or linked issues are included; only title and body.
- The fetch blocks the shim thread for at most 20 s and does not pump the lease meanwhile; the
  default lease (90 s) absorbs this, a very short lease could expire during a slow fetch.
- Loopback overrides are development-only and rejected outside `WEFT_DEV_LOCAL=1`.

## Reuse (R-15, ADR-0013)

No new dependency: uses the pinned `http` client with audited `tls.awslc` already used by the
control plane.
