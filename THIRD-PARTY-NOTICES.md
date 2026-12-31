# Third-Party Notices

Weft Factory is licensed under `FSL-1.1-ALv2` (see [`LICENSE.md`](LICENSE.md)). Imported components remain under their own licenses. When a dependency is pinned or vendored, copy its exact license text and required notices here and in the build artifacts.

## Planned imports

| Component | License | Use |
|---|---|---|
| `Weftsh/software-factory` | MIT | 16 agent prompts, label state machine, coordinator and merge scripts, examples |
| `anomalyco/opencode` (`@opencode/*` packages) | MIT | Server, clients, UI components and plugins |
| T3 Code (`pingdotgg/t3code`) | MIT | Design patterns only; no code copied unless attributed here |
| Blood (`anomalyco/blood`) | MIT | Implementation language, `pkg/verify`, pure `pkg/ui/tokens`, `pkg/tui` and `pkg/terminal`, `pkg/pg` (PostgreSQL client), `pkg/http` with transitive `pkg/html`/`pkg/schedule` (local loopback HTTP service), and `pkg/crypto`/`pkg/tls` service signatures (`crypto.Unaudited`/`tls.Disabled` remain test-only local integration layers); compiler and packages pinned by `v0.0.28` release and `package.lock` |
| Blood `crypto.awslc` + `anomalyco/awslc` native archive | MIT (Blood binding package and `crypto_shim.c`); AWS-LC Apache-2.0 OR ISC (with bundled BoringSSL/OpenSSL notices); reference Argon2 CC0-1.0 OR Apache-2.0 | Audited AWS-LC HMAC backend for `crypto.Crypto` (`crypto.awslc.Sys`/`crypto.awslc.Live`) used by the root HTTP entrypoint for Stripe webhook signature verification; pinned in `package.lock` (`crypto.awslc` 0.1.0, Blood `v0.0.28` commit `c3b7430d145e`, blake3 `522945444fa4dda4330c6cc7ae03d30b7dbd21d214aa90d0427304e9a1f42231`) with per-target `anomalyco/awslc` `v5.19.0-1` archive SHA-256s (AWS-LC `v5.19.0` prefixed `anomaly_awslc_`, Argon2 `20190702` prefixed `anomaly_argon2_`) verified by `blood pkg fetch`; license files included in the native archive (`NOTICE.aws-lc`, `LICENSE.aws-lc`, `LICENSE.argon2`). Package README: Blood bindings and `crypto_shim.c` are early pre-alpha and unaudited; upstream AWS-LC and reference Argon2 are maintained separately; no FIPS validation claim |
| `Weftsh/opencode-github-triggers` | MIT (v0.2.0, pinned commit `ed0ffbdbd35fc5b0fffaa3a46767d14405daa35b`) | Inbound GitHub label triggers: poll plus optional signed webhook wake, label/stop rules, run dedupe; wrapped by our job hook |
| `Weftsh/opencode-slack-notify` | MIT (v0.1.0, pinned commit `cf178e14a61a62fe3f9bbee6f8e8be7498df5612`) | Outbound Slack session notifications: OpenCode 2.7 V2 plugin, project/source scoped events, one-way incoming webhook, queue/retry, URL redaction |
| OpenCode dependencies and npm packages | per package | Pin exact versions and record license in the release SBOM |

`@octokit/*`, Postgres/pg-boss, Stripe SDK, `posthog-node`, Slack SDK, shadcn/ui, Tailwind and `tls.awslc` are candidates, not yet pinned (AWS-LC is now pinned through `crypto.awslc`). Verify each license before adding it and do not add a dependency whose license is incompatible with distributing the combined work under FSL. The Stripe Hosted Checkout webhook slice (ADR-0014) adds no Stripe SDK dependency; checkout-session creation remains pending a thin stateless bridge. Signature HMAC verification uses the pinned Blood `pkg/crypto` service wired at the root to the pinned audited `crypto.awslc` AWS-LC backend; `crypto.Unaudited` remains only in test-only verification files.

`crypto.awslc` note: the package README marks the Blood binding and `crypto_shim.c` as early pre-alpha and unaudited, and makes no FIPS validation claim; upstream AWS-LC and reference Argon2 are maintained separately. The license texts (`NOTICE.aws-lc`, `LICENSE.aws-lc`, `LICENSE.argon2`) ship in the pinned native archive, and Weft Factory has not independently audited the binding or shim.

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
