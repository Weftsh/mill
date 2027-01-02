---
id: ADR-0042
status: Accepted
date: 2027-01-02
requirements: [PRD-29, PRD-30, PRD-35]
invariants: [INV-ART-1, INV-SEC-1, INV-SEC-2, INV-META-1]
depends_on: [ADR-0001, ADR-0002, ADR-0013, ADR-0032, TRD-04, TRD-08, TRD-13]
---

# ADR-0042: Opt-in per-user Open Artifacts bridge for sandbox agents

## Context

Agents should be able to use Open Artifacts (whiteboards, pages, pictures, decks) when the
owning user turns it on. Open Artifacts is a local `@openartifactsai/cli` runtime and daemon
with loopback HTTP/Unix-socket access and a daemon token in the local Open Artifacts home
(`daemon.json`). Its official integration is a Node OpenCode plugin/harness and skill. Our
sandbox has no Node guarantee and the entire runtime is untrusted, so the official plugin
cannot run there, and the per-user daemon token must never enter a sandbox, job payload,
Postgres, console or log.

The user requirement is per-user, default-off access: no shared host daemon token, no
cross-user or cross-workspace access, no artifact content in the control plane, and no daemon
token in sandbox code. This ADR defines the design and policy boundary; the host bridge,
relay service, database persistence, protocol endpoints, console controls and live daemon
test are later slices.

## Decision

**Two-key opt-in, default off.** A connection is metadata keyed by connection, workspace and
user. Its lifecycle is `not_connected -> host_ready -> enabled <-> disabled -> revoked`;
revocation is terminal. Usability requires both the control-plane connection enable and a
present local worker enrollment, plus status `enabled`. Either key missing, control-plane
disable, local enrollment removal, lease expiry, grant expiry or revocation fails closed.

**Host bridge owns the daemon.** A per-user worker-side host bridge (outside every sandbox)
owns the local Open Artifacts daemon connection and daemon token, and scopes it to that user's
connection, workspace membership and dedicated per-connection artifact folder/root under the
user's Open Artifacts home. It has no shared host daemon token across users or workspaces and
never accepts another connection's scope. Artifact content stays in the user's home; the
control plane stores connection/status metadata only.

**Per-job relay.** A worker-side hardened relay container on the job's internal network
(like the model broker, `ADR-0032`) carries only a short-lived per-job opaque `woa_...` token
that dies with the sandbox/lease. The service stores only its HMAC-SHA256 digest via audited
`crypto.awslc` and compares fixed-work; no hand-written crypto (`R-13`). The relay validates
the token shape `woa_...` and binds the grant to the exact connection, workspace, user,
project, job, attempt, role, repo, lease and expiry/TTL ceiling. A mismatch, revoked/expired
lease, expired grant or missing opt-in key is refused with a fixed safe error.

**Scope and action matrix.** Grants are deny-by-default: actions `read`, `list`, `create`,
`update` and `comment` are allowed; destructive, sharing/visibility, movement, outbound and
external actions (`delete`, `share`, `move`, `send`, `import`, `sync`, `open`, `external`,
`marketplace`, `shell`, `publish`) and every unknown action are denied. Relative paths only,
bounded depth and bytes, no absolute paths, `.`/`..`, `.git`, control bytes, backslashes,
colons or traversal; every path resolves under the connection's dedicated root. File count,
request/response bytes, single-file bytes, timeout, actions and in-flight requests per job are
bounded.

**Metadata-only boundary and logs.** Postgres, API responses, console views and logs contain
only connection/status metadata and access metadata (connection id, job, attempt, action,
fixed result label). They never contain artifact ids, titles, URLs, paths, files, comments,
bodies, content or tokens. The log builder has fixed fields and rejects unknown actions. The
sandbox receives no host path, daemon token, daemon home mount or control-plane token; its
only capability is the per-job relay token when a grant exists. `ADR-0001` and `ADR-0002`
continue to apply.

**Skill and thin CLI wrapper.** When and only when a grant exists for the leased job, the
sandbox image/tooling exposes the Open Artifacts skill and a thin CLI wrapper that talks only
to the relay with the `woa_...` token. No grant means no wrapper/skill access. MCP and the Node
plugin/harness are deferred; the sandbox needs no Node.

**Prompt integration requirement (follow-up).** Upstream `Weftsh/software-factory` prompts
reference an artifacts tool: `agents/design-explorer.md` (private whiteboard
`Designs #<number>` per issue, updated in place, links in issue/PRD comments),
`agents/qa-tester.md` (private page `Pictures #<number>` per PR, never Git/GitHub comments,
replace each round, no personal data/secrets, `### Pictures` verdict link),
`agents/reviewer.md` (reads QA pictures at 1280/375, at most 8 at a time),
`agents/builder.md` (reads design/QA pictures at 1280/375 when screens are involved) and
`agents/questions.md` (Slack design questions link pictures). Those mappings must use
per-user private/restricted artifacts under the dedicated connection scope. The bridge must
never change artifact visibility or create public share links, and must never let one user
or workspace read another's artifacts. Actual upstream prompt connector/skill/link updates are
a separate follow-up; this slice does not copy or edit those prompts.

**Reuse (R-15, ADR-0013).** The evaluable upstream runtime is `@openartifactsai/cli` 0.43.6
(Apache-2.0; protocol min/max 1; includes CLI, daemon, built-in artifact types, skill,
harness, NOTICE with third-party notices including YAMNet/TensorFlow Apache-2.0 and
Mediabunny MPL-2.0). It is recorded as evaluated/planned in `THIRD-PARTY-NOTICES.md` and is
not vendored in this slice. No existing project provides per-user lease-scoped, token-digest
sandbox access to a local user daemon with our fail-closed metadata-only boundary, so the
thin CLI wrapper + host bridge is a justified custom component; we reuse the official runtime
and skill rather than rebuilding artifact types or the daemon, and pin version/protocol when
the integration slice lands. No Node is installed in the sandbox.

## Proven and unproven

`src/artifacts_bridge.blood` + `src/artifacts_bridge_verify.blood`: two exhaustive finite
models reach `.Proved` under `INV-ART-1` (connection lifecycle with 7 mutants; access gate
with 9 mutants), with `ReachTracker` anti-vacuity walks and exhaustive implementation
equivalence (20 lifecycle combinations, 2304 gate inputs), plus direct tests for grant
binding, token shape/digest helpers, action/path validation, quotas, metadata-only log
projection and a seeded property. `src/main.blood` includes a pure smoke call so production
code reaches the policy. No live service, relay, database, protocol or daemon test is claimed.

Not proven or pending: host bridge daemon mediation, per-user scope enforcement against a
live Open Artifacts daemon, dedicated root isolation and revocation propagation; per-job relay
container/service, `woa_` token minting/digest verification with audited `crypto.awslc`,
streaming bounds and streamed artifact redaction; connection metadata persistence/migration,
console/API opt-in controls, worker enrollment lifecycle and authenticated protocol endpoints;
thin CLI wrapper + skill packaging in the sandbox image; upstream prompt/connector updates for
design-explorer/qa-tester/reviewer/builder/questions; live contract test against pinned Open
Artifacts 0.43.6; artifact-type action mapping (some operations may need allowlisted actions
later).

## Limits

This slice adds policy only: no migration, service, container, skill/wrapper source or
network path. The policy validates `woa_` shape but minting and digest computation belong to
the future relay using audited crypto. Unknown future Open Artifacts actions stay denied until
explicitly reviewed. The policy does not itself verify content redaction or prevent a user's
own artifact from containing secrets; no content is stored or logged by Weft Factory, and the
sandbox only reaches its own lease-scoped connection.

## Reuse (R-15, ADR-0013)

Pinned Blood packages supply validation patterns; `mill.worker.hex64_ok`/`digest_eq` are
reused for digest shape/fixed-work equality, and `mill.github_app_credentials.repo_ok` for
repository grammar. No new package, Node runtime or vendored Open Artifacts code is added in
this slice.
