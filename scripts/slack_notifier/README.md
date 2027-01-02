# Host-side Slack notifier bridge

Thin stateless host-side wrapper around pinned MIT `Weftsh/opencode-slack-notify` v0.1.0
(commit `cf178e14a61a62fe3f9bbee6f8e8be7498df5612`) for the outbound Slack session notification
first slice (`ADR-0043`, `ADR-0013`, `INV-SEC-8`).

- **Boundary:** runs only on the host, outside every job sandbox and outside the control-plane
  server. `SLACK_WEBHOOK_URL` is read only from this host process environment and is never
  passed to a sandbox, job payload, git, fixture, Postgres, stdout or stderr.
- **No reimplementation:** imports the pinned plugin's own `src/config.ts`, `src/notify.ts` and
  `src/sender.ts` (normalizeConfig, createNotifier, SlackSender) from a verified checkout of the
  exact pinned commit and clean tracked tree. Rendering, Slash escaping/truncation, queueing,
  spacing, retry, timeout and URL redaction are the pinned plugin's code.
- **No domain policy:** allowlists, metadata-only event validation, job/outbox state mapping,
  source filter and the fixed-field log contract live in `src/slack_notify.blood`. The bridge
  only maps a prevalidated `HostEnvelope` (metadata-only JSON line on stdin) into the plugin's
  session/event DTOs. It deliberately supplies no `error`, read other raw text fields only as
  absent: the event data sent to the plugin is only `{ sessionID }`. Failed notifications are
  opt-in via the Blood policy and still carry no raw error text.
- **One-way, best-effort, in-memory:** the pinned plugin's queue/event claim are process memory
  only. No interactive replies, Block Kit, Slack app/signing secret, or control-plane digests are
  implemented here. Those remain separate designs.

## Setup

Clone or check out the pinned commit into a read-only host directory (no `bun install` is needed
because only the internal TypeScript modules without the OpenCode plugin wrapper are imported),
then set:

```sh
export WEFT_SLACK_NOTIFY_DIR='/path/to/opencode-slack-notify'  # exact pinned commit, clean tree
export SLACK_WEBHOOK_URL='<host-only incoming webhook URL>'
bun scripts/slack_notifier/host_notifier.mjs < envelopes.jsonl
```

Input lines are `HostEnvelope` JSON objects produced by `mill.slack_notify.envelope_json`:

```json
{"outbox_id":1,"event_id":"outbox-1","job_id":"job_1","plugin_event":"session.execution.succeeded","session_id":"ses_abc123","project_id":"proj_1","source":"opencode-github-triggers","repo":"Weftsh/mill","kind":"pull_request","number":34,"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","stage":"builder","agent":"builder","title":""}
```

Each input line produces one metadata-only fixed-field log line on stdout, for example:

```text
weft-slack notify outbox=1 event=outbox-1 job=job_1 project=proj_1 event_type=session.execution.succeeded outcome=sent
```

Missing `SLACK_WEBHOOK_URL` exits `2` with `slack_notifier webhook_env_missing`; a missing,
wrong-commit or dirty pinned checkout exits `3` with a fixed `plugin_*` code. No URL, title,
prompt, body, error text or file path is printed.

## Contract test

Uses a loopback stub Slack webhook receiver, an obvious placeholder path and a child-only
environment; no real Slack credentials or network Slack calls:

```sh
WEFT_TEST_SLACK_NOTIFY_DIR='/path/to/pinned-opencode-slack-notify' \
  python3 scripts/slack_notifier/contract_test.py
```

Without `WEFT_TEST_SLACK_NOTIFY_DIR` the test fetches the pinned commit into a temporary
directory using `git` and needs network access to GitHub. It needs Bun on `PATH` (or `BUN`).
The test file is intentionally not named `test_*.py` and is not wired into `scripts/gates.sh`
(protected gate files are unchanged); run it directly like `scripts/testing/*` live harnesses.

## Limits (not in this slice)

No outbox dispatcher/worker wiring, no production process supervisor/deployment configuration,
no Postgres/config flag, no failed-error classification/scrubbing, no interactive Slack app or
signing secret, and no control-plane Scoreboard digest delivery. The default Blood allowlist
excludes `session.execution.failed`; explicitly enabling it only sends fixed `unknown: unknown
error` metadata, never raw error text.
