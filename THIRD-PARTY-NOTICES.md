# Third-Party Notices

Weft Factory is licensed under `FSL-1.1-ALv2` (see [`LICENSE.md`](LICENSE.md)). Imported components remain under their own licenses. When a dependency is pinned or vendored, copy its exact license text and required notices here and in the build artifacts.

## Planned imports

| Component | License | Use |
|---|---|---|
| `Weftsh/software-factory` | MIT | 16 agent prompts, label state machine, coordinator and merge scripts, examples |
| `anomalyco/opencode` (`@opencode/*` packages) | MIT | Server, clients, UI components and plugins |
| T3 Code (`pingdotgg/t3code`) | MIT | Design patterns only; no code copied unless attributed here |
| Blood (`anomalyco/blood`) | MIT | Implementation language, `pkg/verify`, pure `pkg/ui/tokens`, `pkg/tui` and `pkg/terminal`, `pkg/pg` (PostgreSQL client), `pkg/http` with transitive `pkg/html`/`pkg/schedule` (local loopback HTTP service), and `pkg/crypto`/`pkg/tls` service signatures (test-only unaudited local integration layers); compiler and packages pinned by `v0.0.28` release and `package.lock` |
| `Weftsh/opencode-github-triggers` | MIT (v0.2.0, pinned commit `ed0ffbdbd35fc5b0fffaa3a46767d14405daa35b`) | Inbound GitHub label triggers: poll plus optional signed webhook wake, label/stop rules, run dedupe; wrapped by our job hook |
| `Weftsh/opencode-slack-notify` | MIT (v0.1.0, pinned commit `cf178e14a61a62fe3f9bbee6f8e8be7498df5612`) | Outbound Slack session notifications: OpenCode 2.7 V2 plugin, project/source scoped events, one-way incoming webhook, queue/retry, URL redaction |
| OpenCode dependencies and npm packages | per package | Pin exact versions and record license in the release SBOM |

`@octokit/*`, Postgres/pg-boss, Stripe SDK, `posthog-node`, Slack SDK, shadcn/ui, Tailwind and AWS-LC are candidates, not yet pinned. Verify each license before adding it and do not add a dependency whose license is incompatible with distributing the combined work under FSL. The Stripe Hosted Checkout webhook slice (ADR-0014) adds no Stripe SDK dependency; checkout-session creation remains pending a thin stateless bridge. Signature HMAC verification uses the pinned Blood `pkg/crypto` service (MIT, already listed above); the local test entrypoint uses its test-only `crypto.Unaudited` layer and production must provide audited `crypto.awslc` once pinned.

Evaluated and not adopted: `zenibako/opencode-webhooks` (MIT) is an OpenCode V1 plugin and does not run on the target OpenCode 2.7 V2 plugin API; it only reacts to OpenCode session events and cannot send control-plane digests.

## Pinned plugin license notices

Both pinned plugins below are MIT licensed, Copyright (c) 2026 Weftsh. The exact
license text for each package is copied here:

```text
MIT License

Copyright (c) 2026 Weftsh

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

Applies to `Weftsh/opencode-github-triggers` and `Weftsh/opencode-slack-notify`.
