// SPDX-License-Identifier: FSL-1.1-ALv2
// Host-side outbound Slack notifier bridge (ADR-0043, ADR-0013, INV-SEC-8, INV-META-1).
//
// This file contains no domain policy: allowlisting, metadata-only event validation, job/outbox
// mapping and the fixed-field log contract live in `src/slack_notify.blood`. The bridge only
// unwraps a metadata-only host envelope, maps fixed fields to the pinned MIT
// `Weftsh/opencode-slack-notify` v0.1.0 session/event DTOs, and calls the pinned plugin's own
// `normalizeConfig`/`createNotifier`/`SlackSender` (rendering, queue, retry, spacing and URL
// redaction are not reimplemented here). It must run on the host outside every job sandbox; the
// webhook URL is read only from the host process environment variable `SLACK_WEBHOOK_URL` and
// is never logged, echoed or persisted.
//
// Usage:
//   WEFT_SLACK_NOTIFY_DIR=<pinned checkout> SLACK_WEBHOOK_URL=<host env> \
//     bun scripts/slack_notifier/host_notifier.mjs
// Reads newline-delimited metadata-only HostEnvelope JSON objects on stdin.

import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

const PINNED_REPO = "Weftsh/opencode-slack-notify";
const PINNED_COMMIT = "cf178e14a61a62fe3f9bbee6f8e8be7498df5612";
const PINNED_VERSION = "0.1.0";
const SESSION_SOURCE = "opencode-github-triggers";
const WEBHOOK_ENV = "SLACK_WEBHOOK_URL";
const PLUGIN_DIR_ENV = "WEFT_SLACK_NOTIFY_DIR";
const REQUIRED_FILES = ["src/config.ts", "src/notify.ts", "src/sender.ts", "src/log.ts"];
const SAFE_TOKEN = /^[A-Za-z0-9_.:-]{1,128}$/;
const SAFE_NAME = /^[a-z0-9][a-z0-9_-]{0,99}$/;

function fail(code, exitCode = 1) {
  process.stderr.write(`slack_notifier ${code}\n`);
  process.exit(exitCode);
}

function git(dir, args) {
  return execFileSync("git", ["-C", dir, ...args], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "ignore"],
    timeout: 10000,
  }).trim();
}

function verifyPinnedPlugin() {
  const raw = process.env[PLUGIN_DIR_ENV];
  if (!raw) fail("plugin_dir_missing", 3);
  const dir = path.resolve(raw);
  if (!existsSync(dir)) fail("plugin_dir_missing", 3);
  for (const rel of REQUIRED_FILES) {
    if (!existsSync(path.join(dir, rel))) fail("plugin_pin_mismatch", 3);
  }
  let head;
  try {
    head = git(dir, ["rev-parse", "HEAD"]);
  } catch {
    fail("plugin_pin_mismatch", 3);
  }
  if (head !== PINNED_COMMIT) fail("plugin_pin_mismatch", 3);
  let dirty;
  try {
    dirty = git(dir, ["status", "--porcelain", "--untracked-files=no"]);
  } catch {
    fail("plugin_pin_mismatch", 3);
  }
  if (dirty !== "") fail("plugin_worktree_dirty", 3);
  let pkg;
  try {
    pkg = JSON.parse(readFileSync(path.join(dir, "package.json"), "utf8"));
  } catch {
    fail("plugin_pin_mismatch", 3);
  }
  if (pkg.version !== PINNED_VERSION) fail("plugin_pin_mismatch", 3);
  return dir;
}

function safeLogLine(env, pluginEvent, outcome) {
  return (
    `weft-slack notify outbox=${env.outbox_id} event=${env.event_id} job=${env.job_id} ` +
    `project=${env.project_id} event_type=${pluginEvent} outcome=${outcome}`
  );
}

function validEnvelope(raw) {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return false;
  if (!Number.isInteger(raw.outbox_id) || raw.outbox_id <= 0) return false;
  if (!Number.isInteger(raw.number) || raw.number <= 0) return false;
  for (const key of ["event_id", "job_id", "project_id", "plugin_event"]) {
    if (typeof raw[key] !== "string" || !SAFE_TOKEN.test(raw[key])) return false;
  }
  if (typeof raw.agent !== "string" || !SAFE_NAME.test(raw.agent)) return false;
  for (const key of ["session_id", "source", "repo", "kind", "sha", "stage", "title"]) {
    if (typeof raw[key] !== "string") return false;
  }
  return true;
}

async function loadPinnedPlugin(dir) {
  const load = (name) => import(pathToFileURL(path.join(dir, "src", name)).href);
  const [configMod, notifyMod, senderMod] = await Promise.all([
    load("config.ts"),
    load("notify.ts"),
    load("sender.ts"),
  ]);
  return {
    normalizeConfig: configMod.normalizeConfig,
    createNotifier: notifyMod.createNotifier,
    SlackSender: senderMod.SlackSender,
  };
}

async function main() {
  const webhookUrl = process.env[WEBHOOK_ENV]?.trim();
  if (!webhookUrl) fail("webhook_env_missing", 2);
  const pluginDir = verifyPinnedPlugin();
  let plugin;
  try {
    plugin = await loadPinnedPlugin(pluginDir);
  } catch {
    fail("plugin_load_failed", 3);
  }

  async function handleLine(line) {
    let raw;
    try {
      raw = JSON.parse(line);
    } catch {
      process.stdout.write("weft-slack notify outcome=invalid\n");
      return;
    }
    if (!validEnvelope(raw)) {
      process.stdout.write("weft-slack notify outcome=invalid\n");
      return;
    }

    let config;
    try {
      config = plugin.normalizeConfig({
        webhookEnv: WEBHOOK_ENV,
        events: [raw.plugin_event],
        sources: [SESSION_SOURCE],
        timeoutSeconds: 10,
      });
    } catch {
      process.stdout.write(safeLogLine(raw, raw.plugin_event, "failed") + "\n");
      return;
    }

    let failed = false;
    const log = (level, _message) => {
      if (level === "error") failed = true;
    };
    const sender = new plugin.SlackSender({
      webhookUrl,
      timeoutSeconds: config.timeoutSeconds,
      log,
    });
    let sendCalled = false;
    const session = {
      id: raw.session_id,
      projectID: raw.project_id,
      agent: raw.agent,
      metadata: {
        source: raw.source,
        repo: raw.repo,
        kind: raw.kind,
        number: raw.number,
        sha: raw.sha,
      },
    };
    if (raw.title !== "") session.title = raw.title;
    const notifier = plugin.createNotifier({
      config,
      getSession: async (sessionID) => (sessionID === raw.session_id ? session : undefined),
      send: (payload) => {
        sendCalled = true;
        return sender.send(payload);
      },
      log,
      projectID: raw.project_id,
    });
    // Deliberately no error/message/prompt/transcript/diff/log field: the pinned renderer emits
    // its fixed `unknown: unknown error` line for failed events instead of raw error text.
    const event = {
      id: raw.event_id,
      type: raw.plugin_event,
      data: { sessionID: raw.session_id },
    };
    try {
      await notifier(event);
    } catch {
      failed = true;
    }
    sender.stop();
    const outcome = failed ? "failed" : sendCalled ? "sent" : "skipped";
    process.stdout.write(safeLogLine(raw, raw.plugin_event, outcome) + "\n");
  }

  const rl = createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of rl) {
    if (line.trim() === "") continue;
    await handleLine(line);
  }
}

try {
  await main();
} catch {
  fail("unexpected_error", 1);
}
