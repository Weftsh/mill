---
id: GLOSSARY
status: active
summary: Shared terms used across Weft Factory docs.
---

# Glossary

| Term | Meaning |
|---|---|
| Workspace | A customer account. Owns billing, members and server limits. |
| Project | A group of repositories that belong to one product, used for spend, budgets and reports. |
| Factory | The configured stage/model/environment setup for a repository or project. |
| Repo | A GitHub repository tracked by the factory. |
| Stage | One of the 16 roles in the software-factory label state machine. |
| Bucket | Stage class: Ops (8), Build (3), Judgment (5). |
| Deterministic stage | Stage whose work is done by a script, not a model. It still consumes scheduler weight but has no model or failover chain. |
| Model caller | Any component that invokes a model: model-calling stages plus Feedback classification. |
| Worker | Customer-owned server process that connects outbound to the control plane, runs sandboxes and drives OpenCode/local CLIs. |
| Control plane | Hosted (or self-hosted) service for webhooks, cron, queue, dedupe, limits, metadata and UI. |
| Job | A unit of work for one stage, issue/PR and head SHA or schedule slot. |
| Attempt | One try at a job with a specific model/provider. Recorded separately for usage. |
| Lease | Time-bounded grant for a worker to run a job. |
| Slot | Unit of server capacity. One slot = 1 core, 2 GB memory, 5 GB disk. |
| Weight | Slots a job reserves while running. |
| Escalation | Moving to a stronger model after repeated quality failures (e.g. two strikes). |
| Failover | Moving to the next provider/model because of a rate limit or exhaustion. Does not count as a strike. |
| Cooldown | Period a provider/model/credential is skipped after exhaustion. |
| Environment profile | Per-repo recipe for `prepare`, `start`, `healthcheck`, env, services, network and caching. |
| Gate file | Files whose change could weaken review/merge/security checks. Require human approval to merge. |
| Release | Immutable, signed bundle of prompts, scripts, gates, routing presets, OpenCode image digest and worker version. |
| Channel | `canary` or `stable` release track for a server. |
| Gate | A required check before merge, such as QA/Reviewer verdicts or CI. |
