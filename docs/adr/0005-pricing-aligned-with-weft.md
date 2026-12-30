# ADR-0005: Pricing mirrors the weft.sh Hosted plan

- **Status:** Accepted
- **Date:** 2026-12-30
- **Requirements:** PRD-6, PRD-14
- **Invariants:** —

## Context

Weft's pricing (`weft.sh/pricing`) is Hosted $5/month including 2 servers, $3/month per extra server prorated to the second, self-host free, and Team with no price yet and not built. The Factory draft invented a Team range of $19–29 and omitted the extra-server fee, creating an inconsistent product story and unmeasured cost risk.

## Decision

Factory pricing mirrors Weft: Hosted $5/month includes 2 servers; $3/month per extra server, prorated; managed factory updates included; self-host free with no plan cap; Team “not priced, not built” until designed. Hosted keeps internal-to-published fair-use limits on metadata storage, retention, event volume and support.

## Consequences

- The $5 plan stays aligned with the existing Weft game plan and messaging.
- Extra servers are a metered revenue line and align server cap enforcement.
- Fair-use limits must be defined before outside launch; no unlimited-storage promise is made.
- Team pricing remains an open question, not a published range.
