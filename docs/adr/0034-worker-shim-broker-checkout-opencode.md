---
id: ADR-0034
status: Accepted
date: 2027-01-02
requirements: [PRD-13, PRD-30]
invariants: [INV-SEC-1, INV-SEC-2, INV-SEC-3, INV-META-1]
depends_on: [ADR-0002, ADR-0013, ADR-0030, ADR-0031, ADR-0032, ADR-0033, TRD-04]
---

# ADR-0034: The shim wires checkout, the per-attempt broker and the OpenCode stage

## Context

`ADR-0030`–`ADR-0033` built the sandbox, the shim runtime, the model broker and repository
checkout, each with a seam but no caller: the shim ran one dev command as the stage, the broker
had no caller, and checkout had no step between sandbox create and `prepare`. This ADR connects
them for local development. It adds no production credential, prompt source or GitHub write.

## Decision

**Order with checkout.** After the sandbox starts and before `prepare`, the shim runs the
checkout driver. `prepare` stays inside `env_runner`; `docker_runtime`'s replay driver gains a
`Checkout` step (`env_drive_checkout`, `EnvNext.Checkout`) that `workspace_step` runs as a seed
command, and a non-zero seed result is a setup failure (`environment_failed`, no `lease_start`).

**Pumped checkout driver.** Rather than hand the shim checkout's services (it would need its
own relay and would run `docker exec` outside the lease pump), `mill.repo_checkout` exposes
`checkout_drive_begin`/`checkout_drive_next`: each call yields one `DockerCli` invocation or one
relay action, mirroring the synchronous `checkout()`, which stays for standalone use. The shim
runs every yielded CLI invocation through `docker_run_leased` and the pack stream through
`checkout_relay_leased` (reads of at most 100 ms, lease pumped between them). A lost lease kills
the relay, removes an owner-labelled fetch container (`checkout_cleanup_lost`) and reports
nothing. The fetch container is created with a per-run owner label (`create_owned_invocation`)
so a timed-out create can be cleaned only when the label matches.

**One broker per attempt.** Broker settings require checkout; anything else fails startup. The
stage prompt is a dev override or the worker-side fetch of `ADR-0037`. For each job `docker_broker_start`:

- creates the egress bridge `weft-egr-<job>-a<attempt>` with the worker owner label;
- starts the broker `weft-bkr-<job>-a<attempt>` on that bridge — hardened like the sandbox
  (read-only root, `--cap-drop ALL`, `no-new-privileges`, 512 MiB, anonymous state volume,
  `--restart no`) — with the model list, random admin token, listen mode and upstream keys
  passed as `docker run --env NAME` read from the CLI environment, never argv;
- in dev-loopback mode starts the forwarder `weft-bkr-<...>-fwd` (pinned Python image, 128 MiB,
  `--network container:<broker>`, the loopback forward script mounted read-only) and polls the
  broker health script for up to 10 s;
- registers the job's ready model chain on the loopback admin port, decodes the `Grant`, builds
  the `BrokerRoute` holding the per-job token (never logged) and logs `broker ... started`.

The job network `weft-net-<job>-a<attempt>` stays internal. `docker_runtime.workspace_step`
attaches the broker to it under alias `weft-broker`, the sandbox's only peer
(`Network.Broker { container }`). Broker start, health or registration failure fails the job
without a stage. Teardown disconnects the broker from the job network, revokes the grant with
the admin token, removes forwarder, broker and fetch containers, and removes both networks.

**OpenCode stage.** With a broker the stage is the `ADR-0030` adapter: start `opencode serve` in
the sandbox with the broker `OPENCODE_CONFIG_CONTENT` and the per-job token in the environment
only; request its version; create a session from lease metadata (`repo`, `kind`, `number`,
`sha`); submit the prompt; poll the session until the outcome or the deadline (the job's
`max_time_seconds`, bounded by what is left of the sandbox wall clock). `opencode_outcome` maps
succeeded/failed/interrupted/running to `(outcome, error_class)`. Every call runs through
`docker_run_leased`, so the lease is renewed while the model works; lease loss or a dropped
connection tears down without reporting. Without a broker the dev stage command path remains.

**Capabilities.** The worker advertises `runtime`, `provider` and `model` capabilities. The
stub provider/model stay; with broker settings the provider/model pairs parsed from
`WEFT_BROKER_MODELS` are added once each, so the gateway can claim jobs naming them.

**Settings.** New env: `WEFT_WORKER_BROKER_IMAGE` (pinned), `WEFT_WORKER_BROKER_MODELS`,
`WEFT_WORKER_BROKER_DEV_LOOPBACK=1`, `WEFT_WORKER_BROKER_FORWARD_SCRIPT` and
`WEFT_WORKER_BROKER_FORWARD_IMAGE` (both dev-only, required together),
`WEFT_WORKER_CHECKOUT_IMAGE` (pinned), `WEFT_WORKER_CHECKOUT_NETWORK` (default `bridge`),
`WEFT_WORKER_CHECKOUT_REMOTE_BASE` (`.test` HTTPS only, dev), `WEFT_WORKER_SANDBOX_STAGE_PROMPT`
(dev-only, bounded), and one `WEFT_UPSTREAM_KEY_*` per broker `key_env` (set in the worker
environment, never argv). Missing or oversized key values fail startup.

**Cleanup.** The leftover sweep recognises `weft-bkr-` and `weft-fetch-` names as well as
`weft-job-`/`weft-net-`, so a killed shim's broker, forwarder, fetch container and egress
network are removed on restart.

## Proven and unproven

Offline: `src/repo_checkout_verify.blood` drives the pumped driver through success, hostile
request, credential-missing, fail-closed loop, relay-failure and cleanup paths (7 new tests);
sandbox/shim/docker tests cover the new settings, broker invocations (no secret in argv),
checkout ordering, the checkout-needs-Docker startup guard and capability lists.

Live: `scripts/testing/shim_broker.py` (39 checks, rootful OrbStack, arm64, outside CI) runs Postgres, the
real gateway and `mill.worker_shim.main` against a local HTTPS git fixture, a local model
server on loopback and real images: checkout lands before the stage, the broker joins the
internal job network as `weft-broker` only, OpenCode calls the model through broker and
forwarder and runs a shell tool on the checked-out file, the job succeeds, nothing leaks into
the sandbox or logs, every object is removed, and a `kill -9` mid-stage is swept by a restart.

Not proven (this ADR): a real GitHub token (fetch image + dev token are test-only), a paid
HTTPS model provider, rootless Docker, x64 or a Linux worker. The worker-side prompt fetch is
`ADR-0037`; hosted free-model broker use is `ADR-0038`.

## Limits and follow-ups

- The checkout and prompt tokens use dev-only environment sources; production must mint them
  via an audited signer (`ADR-0021`). `WEFT_WORKER_SANDBOX_STAGE_PROMPT` is a dev-only override;
  the prompt fetch is `ADR-0037`.
- `lease_granted` initially carried no fork status; `ADR-0036` adds head-bound `from_fork`, so
  checkout accepts only PR jobs classified same-repo at their head.
- The fetch container's network egress is unrestricted; it runs only git.
- The broker registers the chain as delivered (`lease_granted.model_chain`), not the routing
  guard's result (`INV-ROUTE-4`).
- A reconnect after a lost lease loses the admin token and route; the resumed attempt fails
  rather than start a second broker. A restarted shim cannot resume its previous attempt.
- The completion frame reports no meter; usage goes only to the broker's admin meter (`ADR-0032`).

## Reuse (R-15, ADR-0013)

No new dependency: this connects existing Blood modules with `std.sys.spawn_io` and the pinned
Docker, OpenCode and broker images.
