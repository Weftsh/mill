# Third-Party Notices

Weft Factory is licensed under `FSL-1.1-ALv2` (see [`LICENSE.md`](LICENSE.md)). Imported components remain under their own licenses. When a dependency is pinned or vendored, copy its exact license text and required notices here and in the build artifacts.

## Planned imports

| Component | License | Use |
|---|---|---|
| `Weftsh/software-factory` | MIT | 16 agent prompts, label state machine, coordinator and merge scripts, examples |
| `anomalyco/opencode` (`@opencode/*` packages) | MIT | Server, clients, UI components and plugins |
| T3 Code (`pingdotgg/t3code`) | MIT | Design patterns only; no code copied unless attributed here |
| Blood (`anomalyco/blood`) | MIT | Implementation language, `pkg/verify`, pure `pkg/ui/tokens`, `pkg/tui` and `pkg/terminal`, `pkg/pg` (PostgreSQL client), `pkg/http` with transitive `pkg/schedule` (local loopback HTTP service), direct `pkg/html` (strict HTML/attribute/URL/CSS/JS escaping and server-rendered hosted console pages, `ADR-0020`; `package.lock` pins its `v0.0.28` ref), and `pkg/crypto`/`pkg/tls` service signatures (`crypto.Unaudited` remains test-only; `tls.Disabled` remains only in the standalone Postgres store/ledger integration drivers, while the HTTP service entrypoint wires `tls.awslc`); compiler and packages pinned by `v0.0.28` release and `package.lock` |
| Blood `crypto.awslc` + `tls.awslc` + `anomalyco/awslc` native archive | MIT (Blood binding packages, `crypto_shim.c` and `tls_shim.c`); AWS-LC Apache-2.0 OR ISC (with bundled BoringSSL/OpenSSL notices); reference Argon2 CC0-1.0 OR Apache-2.0 | Audited AWS-LC backends: `crypto.awslc.Sys`/`crypto.awslc.Live` for `crypto.Crypto` HMAC-SHA256 (Stripe webhook and console session/state digests) and `tls.awslc.Sys`/`tls.awslc.Live` for TLS 1.3 (`tls.Tls`) used by the root HTTP entrypoint for outbound GitHub OAuth HTTPS and for Postgres TLS when negotiated (production non-loopback Postgres wiring remains pending and must require `sslmode=require`/`verify-full` or a TLS proxy because pinned `pg` defaults to `sslmode=prefer`, which can fall back to plaintext); pinned in `package.lock` (`crypto.awslc` 0.1.0, blake3 `522945444fa4dda4330c6cc7ae03d30b7dbd21d214aa90d0427304e9a1f42231`; `tls.awslc` 0.1.0, blake3 `98b8932e6a95c2ff68dc594a4225324963a6cd4fb8377d0703b2c62691bff8a5`; both Blood `v0.0.28` commit `c3b7430d145e`, caps `tls.awslc` `[.Fs, .Random]`, `allow_ffi: true`) sharing the same `anomalyco/awslc` `v5.19.0-1` native archive per target with SHA-256s (AWS-LC `v5.19.0` prefixed `anomaly_awslc_`, Argon2 `20190702` prefixed `anomaly_argon2_`) verified by `blood pkg fetch`; license files included in the native archive (`NOTICE.aws-lc`, `LICENSE.aws-lc`, `LICENSE.argon2`). Package README: Blood bindings and shims are early pre-alpha and unaudited; upstream AWS-LC and reference Argon2 are maintained separately; no FIPS validation claim |
| `Weftsh/opencode-github-triggers` | MIT (v0.2.0, pinned commit `ed0ffbdbd35fc5b0fffaa3a46767d14405daa35b`) | Inbound GitHub label triggers: poll plus optional signed webhook wake, label/stop rules, run dedupe; wrapped by our job hook |
| `Weftsh/opencode-slack-notify` | MIT (v0.1.0, pinned commit `cf178e14a61a62fe3f9bbee6f8e8be7498df5612`) | Outbound Slack session notifications: OpenCode 2.7 V2 plugin, project/source scoped events, one-way incoming webhook, queue/retry, URL redaction. Host-side first slice (`ADR-0043`) runs the pinned checkout on the host outside every job sandbox and outside the control plane: `scripts/slack_notifier/host_notifier.mjs` verifies the exact pinned clean commit and imports pinned internal `src/config.ts`/`src/notify.ts`/`src/sender.ts` (`normalizeConfig`/`createNotifier`/`SlackSender`) with `SLACK_WEBHOOK_URL` only in host env; no upstream source is vendored or installed into the sandbox; no plugin `setup(ctx)` runs in the sandbox or control plane. `scripts/slack_notifier/contract_test.py` exercises the pinned checkout against a loopback stub receiver only (no real credentials); license text included below applies |
| `@openartifactsai/cli` (Open Artifacts runtime) | Apache-2.0 (evaluated/planned, version 0.43.6, protocol min/max 1; not vendored in this slice) | Per-user opt-in Open Artifacts bridge (`ADR-0042`): upstream local CLI/daemon, built-in artifact types, skill and harness; host bridge owns the user's local daemon token and connection, sandbox uses a thin relay wrapper with per-job `woa_` token and no Node. Local package metadata/license verified; `NOTICE` records YAMNet/TensorFlow Apache-2.0, Mediabunny MPL-2.0, public-domain Natural Earth and third-party trademarks. Copy exact LICENSE/NOTICE texts when vendoring; no Open Artifacts code, daemon or skill is copied into this repository yet |
| `anomalyco/opencode` CLI v2.7.0 release binary | MIT | Run unmodified as `opencode serve` inside the per-job sandbox image (`sandbox/Dockerfile`, `ADR-0030`); SHA-256 pinned: linux arm64 `15ed34ebf68256a86b808ccbd99d32e9ab654186487c06d8199acb662edb498a`, linux x64 baseline `da3079ad0a80fa2c4c751ac5a14e1d6f7877f2529cbc417a039fe563e7171c60`. The image is built locally and not distributed; its license text and Debian package notices (`ca-certificates`, `curl`, `git`) must ship with any published image |
| OpenCode dependencies and npm packages | per package | Pin exact versions and record license in the release SBOM |

`@octokit/*`, Postgres/pg-boss, Stripe SDK, `posthog-node`, Slack SDK, shadcn/ui and Tailwind are candidates, not yet pinned. Verify each license before adding it and do not add a dependency whose license is incompatible with distributing the combined work under FSL. The Stripe Hosted Checkout webhook slice (ADR-0014) adds no Stripe SDK dependency; checkout-session creation remains pending a thin stateless bridge. Signature HMAC verification uses the pinned Blood `pkg/crypto` service wired at the root to the pinned `crypto.awslc` AWS-LC backend (`crypto.Unaudited` remains only in test-only verification files). Hosted GitHub OAuth console login (ADR-0015) adds no GitHub SDK dependency; outbound HTTPS uses the pinned `tls.awslc` AWS-LC `tls.Tls` backend alongside `crypto.awslc`, and the local test mock GitHub server uses Python stdlib test-only code.

`crypto.awslc` note: the package README marks the Blood binding and `crypto_shim.c` as early pre-alpha and unaudited, and makes no FIPS validation claim; upstream AWS-LC and reference Argon2 are maintained separately. The license texts (`NOTICE.aws-lc`, `LICENSE.aws-lc`, `LICENSE.argon2`) ship in the pinned native archive, and Weft Factory has not independently audited the binding or shim.

`tls.awslc` note: the package README marks the Blood binding and `tls_shim.c` as early pre-alpha and unaudited and makes no FIPS validation claim; upstream AWS-LC is maintained separately. It shares the pinned `anomalyco/awslc` native archive/license files with `crypto.awslc`; Weft Factory has not independently audited the binding or shim.

Evaluated and not adopted: `zenibako/opencode-webhooks` (MIT) is an OpenCode V1 plugin and does not run on the target OpenCode 2.7 V2 plugin API; it only reacts to OpenCode session events and cannot send control-plane digests.

`@openartifactsai/cli` 0.43.6 is evaluated/planned for the per-user opt-in Open Artifacts bridge (`ADR-0042`) and is not vendored or installed in the sandbox image in this slice. Its `package.json` declares `Apache-2.0`, `node >= 22.18`, protocol min/max 1, and its `LICENSE`/`NOTICE` include the Apache-2.0 text plus third-party notices (YAMNet/TensorFlow Apache-2.0, Mediabunny MPL-2.0, public-domain Natural Earth, and Tencent/Feishu/Google trademarks). If vendored later, copy the exact license and notice texts and pin the version/protocol; the sandbox does not depend on Node.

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

The `Weftsh/opencode-slack-notify` host bridge in `scripts/slack_notifier/` imports the pinned package's internal TypeScript modules from an exact-commit clean checkout at runtime because the package currently exports only its OpenCode plugin default and `shouldNotify`. It does not copy, modify or vendor upstream source in this repository; the version, commit and MIT notice above are pinned in `host_notifier.mjs`, the ADR and the release SBOM. Upstream may later add an explicit host/library export; upgrading or replacing this pinned internal import requires rerunning the loopback contract test.
