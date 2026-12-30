# Third-Party Notices

Weft Factory is licensed under `FSL-1.1-ALv2` (see [`LICENSE.md`](LICENSE.md)). Imported components remain under their own licenses. When a dependency is pinned or vendored, copy its exact license text and required notices here and in the build artifacts.

## Planned imports

| Component | License | Use |
|---|---|---|
| `Weftsh/software-factory` | MIT | 16 agent prompts, label state machine, coordinator and merge scripts, examples |
| `anomalyco/opencode` (`@opencode/*` packages) | MIT | Server, clients, UI components and plugins |
| T3 Code (`pingdotgg/t3code`) | MIT | Design patterns only; no code copied unless attributed here |
| Blood (`anomalyco/blood`) | MIT | Implementation language, `pkg/verify` and pure `pkg/ui/tokens`; compiler pinned by version |
| `Weftsh/opencode-github-triggers` | MIT (v0.1.0, pinned commit `96ec78aa547519729383f52a5c99c7351a672f78`) | Inbound GitHub label triggers: poll plus optional signed webhook wake, label/stop rules, run dedupe; wrapped by our job hook |
| OpenCode dependencies and npm packages | per package | Pin exact versions and record license in the release SBOM |

`@octokit/*`, Postgres/pg-boss, Stripe SDK, `posthog-node`, Slack SDK, shadcn/ui, Tailwind and AWS-LC are candidates, not yet pinned. Verify each license before adding it and do not add a dependency whose license is incompatible with distributing the combined work under FSL.

Evaluated and not adopted: `zenibako/opencode-webhooks` (MIT) is an OpenCode V1 plugin and does not run on the target OpenCode 2.7 V2 plugin API; it only reacts to OpenCode session events and cannot send control-plane digests. Outbound Slack waits for the owner-provided notifier.
