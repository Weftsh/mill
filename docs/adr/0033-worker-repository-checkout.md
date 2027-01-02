---
id: ADR-0033
status: Accepted
date: 2026-12-31
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-1, INV-SEC-3, INV-META-1]
depends_on: [ADR-0002, ADR-0011, ADR-0021, ADR-0027, ADR-0030, TRD-04, TRD-08]
---

# ADR-0033: Worker-side repository checkout into the sandbox

## Context

The `ADR-0030` sandbox starts with an empty `/workspace` and no Internet route, and holds no
GitHub credential. Something trusted has to put the leased commit there. Repository content is
hostile, and no production credential exists yet (`ADR-0021`).

## Decision

**Where git runs.** In a separate short-lived fetch container (`weft-fetch-<job>-a<attempt>`),
not on the worker host and not in the job sandbox. It uses the sandbox image (which has git),
has the sandbox's user, capability, CPU, memory and PID restrictions, has no mounts, and its only writable filesystem is a size-bounded
tmpfs. The files are then streamed with `tar` from its `docker exec` stdout into the sandbox's
`docker exec` stdin; nothing is written on the host. A volume was not used: Docker does not
bound its size, and `ADR-0030` sandboxes have none.

**Credential.** `mill.checkout_token.CheckoutToken` is the source interface. `DevEnv` reads
`WEFT_DEV_CHECKOUT_TOKEN` only when `WEFT_DEV_ALLOW_ENV_TOKEN` is exactly `1`. `Production`
always fails closed: installation-token minting needs an audited KMS/RSA signer. The token is
in the CLI process environment of one `docker exec` (the fetch) under `WEFT_SECRET_0`, never in
argv, URL, git config or container config. An inline git credential helper scoped to the remote
host hands it to git. It is sent with the first request (`http.proactiveAuth`), so a bad token
fails even for a public repository.

**What may be fetched** (`ADR-0011`). The repository name, default branch and 40-hex SHA are
validated. A `pr` job needs a head SHA and a positive `from_fork = false`; a known fork is
refused for any kind. Because GitHub also serves fork commits by SHA, a requested SHA must in
addition be the current tip of a branch of the leased repository. A superseded or fork head is
refused. Without a SHA the default branch is fetched at its tip.

**Hostile content.** `https` only, no redirects, TLS verification on, no system or global git
config, empty template directory, hooks off, object fsck on fetch, depth 1, no tags, no
submodule or LFS fetch. Before checkout the tree listing is checked (paths, modes, no `.git`
or `..`, valid UTF-8, file count, total bytes, depth). After it every symlink must be relative,
and Blood resolves it as the kernel would, one component at a time, expanding each link met on
the way (at most 40). No step may go above the repository root, so the answer does not depend on
where the tree is mounted: a link that climbs out and would come back is refused. One refusal
rejects the whole checkout, so a repository with an absolute or escaping symlink cannot be
checked out at all.

**Content is not converted.** `.git/info/attributes` switches off `working-tree-encoding`, line
ending, `ident` and filter attributes, which repository `.gitattributes` would otherwise apply.
Files are the blobs, so the tree byte limit bounds what is written. The file stays in the
sandbox so that git there agrees with the files; a job's commits are therefore not normalized.

**What the sandbox gets.** The working tree and a shallow `.git` with no remote, no hooks, no
`FETCH_HEAD`, the attributes file above and a three-line config, owned by uid 10001. Its `HEAD` is read back and compared.

**Remote.** GitHub, or for development an `https` base under the reserved `.test` domain, so a
development remote cannot receive a real credential.

## Interface

`mill.repo_checkout.checkout(cfg, request)` needs `DockerCli`, `TreeRelay` and `CheckoutToken`
and returns metadata (`sha`, file, byte, symlink and submodule counts) or a fixed error.
`checkout_drive_begin`/`checkout_drive_next` run the same flow as a pumped step driver for the
shim (`ADR-0034`). The fetch
container carries a random per-run label: if `docker create` outlives its deadline, the container
is removed only if the label matches, and `CleanupFailed` is returned if it cannot be read. Git
output is never returned. Call it after the sandbox is started and before any job code; on any
error discard the sandbox.

## Proven and unproven

- `src/repo_checkout_verify.blood`: the pure fetch gate has an exhaustive `.Proved` model, six
  mutants are caught and it matches `gate` on all 128 inputs. The model covers only that gate.
  Validation, command construction, credential placement, the relay and per-step fault
  injection are tests, not proofs.
- `scripts/testing/repo_checkout.py` (139 checks, rootful OrbStack, arm64, outside CI): hostile
  fixture repositories over HTTPS, and an authenticated read-only fetch of `Weftsh/mill`. The
  token was searched for in argv, Docker events and inspect, the image, the fetch and sandbox
  filesystems, git objects, process environments, output and the worktree.

Not proven: a private repository; a production credential; rootless Docker, x64 or a Linux
worker host.

## Limits and follow-ups

- Wired by `ADR-0034`: the shim runs the pumped driver (`checkout_drive_begin`/`_next`)
  between sandbox start and `prepare`.
- `lease_granted` initially carried no fork status; `ADR-0036` adds head-bound `from_fork` so
  checkout accepts only PR jobs classified same-repo at their head.
- A non-PR job pinned to a SHA that its branch has moved past is refused.
- The fetch container has unrestricted egress through its network; it runs only git.
- A crashed worker can leave a fetch container; it stops at its deadline and the restarted
  shim's leftover sweep removes `weft-fetch-*` containers (`ADR-0034`).
- A `create` that completes only after that label check leaves an unstarted container behind.
- The token is visible to the worker's own user and to whoever controls the Docker daemon.
- A blocked relay write relies on the in-container timeout; a hung daemon can hang it.
- git writes runs of zeros as holes, so the fetch tmpfs does not count them; the tree byte limit
  and the sandbox tmpfs do.
- Submodules and LFS files are not materialized. SHA-256 repositories are not supported.

## Reuse (R-15, ADR-0013)

git, tar and Docker are used as shipped. The Blood `git` package only reads local repositories
and cannot fetch. The custom part is the command sequence and its checks.
