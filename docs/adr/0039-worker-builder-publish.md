---
id: ADR-0039
status: Accepted
date: 2027-01-02
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-1, INV-SEC-2, INV-SEC-3, INV-META-1]
depends_on: [ADR-0002, ADR-0033, ADR-0034, ADR-0037, TRD-04]
---

# ADR-0039: Worker-side builder publish (branch push and pull request)

## Context

`ADR-0034` and `ADR-0037` let a builder stage read the repository, receive the issue prompt and
produce changes inside the sandbox. The sandbox has no remote, no GitHub credential and no
egress except the broker, so the worker host must turn those changes into a branch and a pull
request without putting the token or the sandbox on the internet.

## Decision

**Enablement.** `WEFT_WORKER_PUBLISH_NETWORK` selects an ordinary container network for the
push container (never `host` or `none`); absent/empty disables publishing. When set, checkout
must also be configured (`publish_needs_checkout`). Publishing applies only to `builder` issue
jobs in this slice; other stages/kinds are skipped.

**What is published.** The checkout base SHA is recorded on the host after checkout succeeds.
After an OpenCode stage reports `succeeded`, the worker runs `git add -A` in the sandbox and
checks `git diff --cached --quiet <base>`: exit 0 logs `publish job=<id> result=no_changes` and
keeps the job succeeded; exit 1 means there are changes; anything else fails the job. Stage
results other than `succeeded` are never published.

**Diff relay.** `git diff --cached --binary --full-index <base> --` is streamed directly from
`docker exec` in the sandbox to `docker exec -i` in a short-lived push container
(`weft-push-<job>-a<attempt>`, owner-labelled, hardened like the checkout fetch container,
`/tmp` tmpfs only, on the publish network) through the existing pumped relay (100 ms reads,
lease renewed between slices, bounded 16 MiB, both sides killed on lease loss). No patch bytes
touch the host disk or logs.

**Push container.** The container fetches the base commit with the dev token passed only as a
`docker exec --env WEFT_SECRET_0` CLI environment value (same inline credential helper pattern
as checkout; never in argv or URL), checks out the base, applies the index patch, commits with
a fixed `weft-factory` identity and message `weft: <stage> for issue #<number>`, then pushes
`refs/heads/weft-builder-<number>-a<attempt>` (unique per attempt, no force). The new commit SHA
is read from the output and validated as 40 lowercase hex. Teardown removes the push container;
the leftover sweep recognises `weft-push-*`.

**Pull request.** The host creates the PR with `POST <api base>/repos/{repo}/pulls` using the
same validated `WEFT_WORKER_PROMPT_API_BASE` / production `https://api.github.com` base and the
same dev token source (Authorization header only, never argv). Title and body are generic
metadata (`Weft factory: builder change for issue #N`, attempt number); issue text is not
re-sent. Success logs `event=publish job=<id> result=ok pr=<number>`; failures fail the builder
attempt with a safe error name (`token_unavailable`, `push_failed`, `response_status`, ...).

## Proven and unproven

- `src/publish_verify.blood` (3 tests): network parsing, branch/metadata validation, push SHA
  and PR number parsing, invocation shapes and token-only-in-secrets placement.
- `scripts/testing/shim_broker.py` (live, rootful OrbStack, outside CI): publishes the model's
  `proof.txt` change from the sandbox through the hardened push container to the HTTPS git
  fixture (new branch contains the file), creates the PR through the loopback GitHub API
  fixture (head branch/base/title), logs the publish milestone, removes the push container, and
  keeps the key/prompt out of logs and sandbox state.

Not proven: production minted tokens, real GitHub branch protection/force-push rules, rebasing
onto a moved default branch, publishing from `pr`/fixer stages, non-builder stages or binary
large diffs beyond the 16 MiB bound.

## Limits

- Only one commit per builder attempt; the base must still be fetchable by SHA from the remote.
- The branch is never force-pushed; a retry uses a new attempt number.
- The PR is created after push; a PR API failure fails the job even though the branch exists.
- Dev token only (same environment source as checkout); production needs a minted write token.
- Pushing uses the checkout image (git + trusted CA) on the publish network.

## Reuse (R-15, ADR-0013)

No new dependency: reuses pinned `git` in the existing checkout image, the checkout relay and
the GitHub HTTP client pattern of `ADR-0037`.
