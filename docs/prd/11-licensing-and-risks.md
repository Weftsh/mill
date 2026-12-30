---
id: PRD-11
status: active
summary: FSL licensing for Weft Factory, MIT imports, risks and open questions.
requirements: [PRD-14, PRD-19]
depends_on: [ADR-0012]
---

# PRD: Licensing, risks and open questions

## Licensing

Weft Factory lives in its own repository, `Weftsh/mill`, under the **Functional Source License 1.1, ALv2 Future License** (`FSL-1.1-ALv2`) — the same license as the larger Weft codebase (`Weftsh/weft`). It is **source-available**, not OSI-certified open source. Each release converts to Apache 2.0 two years after release.

| Component | License | Meaning |
|---|---|---|
| Weft Factory (`Weftsh/mill`) | FSL-1.1-ALv2 | Source-available: use, copy, modify and redistribute for any non-competing purpose; converts to Apache 2.0 after two years |
| `Weftsh/software-factory` | MIT | Prompts, scripts and label flow reusable with attribution |
| OpenCode (`anomalyco/opencode`, `@opencode/*`) | MIT | Server, clients, UI components and plugins reusable with attribution |
| T3 Code (`pingdotgg/t3code`) | MIT | Design patterns; copy code only with attribution |
| Blood (`anomalyco/blood`) | MIT | Implementation language and `pkg/verify` |
| AWS-LC and other native imports | per component | Listed in `THIRD-PARTY-NOTICES.md` and the release SBOM |

Rules:

- Keep Weft Factory code in its own repository under FSL; do not copy FSL code from other Weft repositories into MIT dependencies or vice versa.
- Call only MIT components “open source.” Describe Weft and Weft Factory as source-available.
- Self-host remains free for non-competing use; the hosted $5 service is the commercial offering.
- Public pages say Weft is not made by or affiliated with the OpenCode team.
- Verify license compatibility before adding any dependency; preserve third-party notices.

## Risks

| Risk | Mitigation |
|---|---|
| Open-weight Builders lower first-pass rate | Reviewer and QA stay on frontier; 2-strike escalation; eval harness and measured rollout before bucket 2 |
| OpenCode experimental APIs change | Pin by digest, canary/stable releases, rollback, contract tests on the pinned version |
| Agents run untrusted code and can be prompt-injected | Whole-runtime per-job sandbox, no host credential files, credential broker, egress allowlist, scoped tokens; never rely on model policy as a security boundary |
| Runaway jobs drain keys, budgets or disk | Per-job token/time/resource caps, provider hard caps, project budgets, disk reserve; fail closed |
| Budget metering lag overshoots hard cap | Provider/gateway capped keys plus app-level reservation; interrupt job near cap |
| Reviewer/Builder gate tampering | Gate files require human approval on current head (`ADR-0008`) |
| PR-head environment scripts exfiltrate secrets | Trusted default-branch profile unless human approves; sandbox; short-lived scoped credentials (`ADR-0011`) |
| Consumer CLI terms or enforcement change | API/gateway recommended for all critical tiers; local-only setup labeled best-effort; no OAuth tokens stored |
| PostHog signing capability differs by plan/version | Verify HMAC header support; fallback per-repo secret header plus server-side event fetch (`ADR-0007`) |
| False auto-revert | Revert PRs require human approval to merge in v1; bind to release SHA; thresholds per repo |
| Blood is pre-alpha with known ownership gaps and unaudited crypto/TLS | Pin version; AWS-LC wrappers or external TLS termination; no hand-written crypto; M0 spike; OS sandbox remains security boundary |
| Policy failures leak customer source through console | Metadata-only control plane; live proxy with `no-store`; acceptance scan (`ADR-0001`) |
| $5 Hosted plan cost creep | Metadata-only storage, measured cost per tenant, fair-use limits, extra-server fee |

## Open questions

1. Team tier price and scope (stays “not priced, not built” until designed).
2. Default frontier provider for judgment: local Claude CLI, local Codex CLI or frontier API.
3. Launch standalone or first as a Weft Marketplace add-on.
4. Release signing key custody, rotation and canary promotion authority.
5. Published fair-use limits for Hosted (storage, retention, runs, support).
6. GitHub App model: five Weft-published role apps vs per-customer manifest-created apps.
7. PostHog HMAC capability confirmation and fallback choice.
