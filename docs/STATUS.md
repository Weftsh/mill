---
id: STATUS
status: active
summary: Current state of the Weft Factory plan and implementation.
---

# Status

**Phase:** documentation baseline, pre-implementation.

**Current milestone:** M0 — toolchain and specification de-risking (see `trd/14-failures-and-milestones.md`).

## Agreed decisions

- Console stores metadata only; transcripts, diffs and logs are proxied live and never persisted (`ADR-0001`).
- The entire agent runtime is sandboxed per job; model keys go through a worker credential broker (`ADR-0002`).
- Server capacity is computed from total resources minus reserves; jobs must fit (`ADR-0003`).
- The routing matrix covers only stages/utilities that call a model (`ADR-0004`).
- Pricing mirrors weft.sh: Hosted $5/month includes 2 servers, $3/month per extra server, self-host free, Team not priced yet (`ADR-0005`).
- Budgets require provider-side hard caps or per-project gateway keys and per-job token limits (`ADR-0006`).
- PostHog webhooks are signed with a per-repo secret; Auto-revert PRs require human approval to merge in v1 (`ADR-0007`).
- Gate files require human approval on the current head to merge (`ADR-0008`).
- Postgres only, including self-host (`ADR-0009`).
- First-party logic in Blood; formal verification via `pkg/verify`; SDK bridges stateless (`ADR-0010`).
- Environment profiles provide `prepare`/`start`/`healthcheck`, env injection and secret references (`ADR-0011`).
- Repository is `Weftsh/mill`, licensed `FSL-1.1-ALv2`; describe it as source-available, not open source (`ADR-0012`).

## Open questions

1. What price and scope does the Team tier have? It stays “not priced, not built” until designed.
2. Which frontier provider is the default recommendation for judgment stages: local Claude CLI, local Codex CLI or a frontier API?
3. Does the hosted control plane launch standalone or first as a Weft Marketplace add-on?
4. Who holds and rotates the release signing key, and what is the promotion authority from canary to stable?
5. What exact fair-use limits apply to Hosted (storage/retention/runs) and where are they published?
6. Which GitHub App model ships first: five Weft-published role apps, or per-customer manifest-created apps?

## Next actions

- M0 spike: pin Blood, prototype the control-plane job/lease state machine, prove budget reservation and slot invariants, confirm the SDK bridge and AWS-LC crypto path.
- Confirm open questions 4–6.
- Resolve the remaining PostHog webhook-signing capability question (ADR-0007).
