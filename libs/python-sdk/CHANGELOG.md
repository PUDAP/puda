# Changelog

All notable changes to the PUDA Python SDK are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

SDK versions are independent of the PUDA CLI. Edges report the PUDA Edge
Protocol version they speak (`protocol_version` in every pong), and clients
judge compatibility by that, not by package versions.

## [Unreleased]

### Added

- `@command(concurrent=True)`: the command can run at the same time as other concurrent commands of the same run, for example on two channels of one instrument. Each runs in its own thread, and the driver must refuse commands that conflict. Every other command still has the machine to itself. If one fails, the run ends and the others finish and keep their data (E-14). ([#102](https://github.com/PUDAP/puda/pull/102))
- The response to a queued command has `started_at`, the time the driver was called, next to `completed_at`; it is null if the command never reached the driver (E-18). ([#103](https://github.com/PUDAP/puda/pull/103))

### Fixed

- A finished command stayed in the machine state's `running` until the next state change, for example after `end --abort` (E-17). ([#102](https://github.com/PUDAP/puda/pull/102))
- After a reconnect while a command ran, the state read `idle`. ([#102](https://github.com/PUDAP/puda/pull/102))
- Immediate driver commands without a `command_id`, which is optional for them, failed with `EXECUTION_ERROR` since the change to `running` below; never released. ([#104](https://github.com/PUDAP/puda/pull/104))

### Changed

- **Breaking:** `running` in the machine state, and `data.running` and `data.aborted` of `end`, are arrays with one entry per command instead of a single command. Each entry has the command's `params` and `command_id`; `stream_seq` is gone. (E-14). ([#100](https://github.com/PUDAP/puda/pull/100))
- **Breaking:** queued commands must have a `header.command_id`; the edge refuses one without it. `CommandService` has sent it since 0.1.0rc3 (E-15). ([#100](https://github.com/PUDAP/puda/pull/100))

### Removed

- **Breaking:** matching a response without `command_id` by run, step and command name. `ResponseHandler.register_pending` takes only the command ID. ([#100](https://github.com/PUDAP/puda/pull/100))
- **Breaking:** the `CommandResponseCode` members no edge sends: `JSON_DECODE_ERROR`, `PAUSE_ERROR`, `RESUME_ERROR`, `NO_EXECUTION`, `CANCEL_ERROR`, `MACHINE_PAUSED` and `ESTOP_NOT_SUPPORTED`. ([#101](https://github.com/PUDAP/puda/pull/101))
- **Breaking:** `ExecutionState`. `EdgeRunner` and `CommandProcessor` track running commands themselves. ([#102](https://github.com/PUDAP/puda/pull/102))

## [0.2.0rc5] - 2026-12-30

### Added

- `@data(stream_interval=...)` sets the least time between two messages of a command's stream, 1 s by default. The edge joins the `rows` a driver gives `publish_stream` in between, so a driver can pass rows on as they arrive. The first rows go out at once, and all of them before the reply. ([#98](https://github.com/PUDAP/puda/pull/98))

### Changed

- `@tlm_stream()` without an `interval` samples every second; `interval` was required. ([#97](https://github.com/PUDAP/puda/pull/97))

### Removed

- **Breaking:** `EdgeNatsClient.publish_position()` and `POSITION_INTERVAL`. Mark the driver's position method `@tlm_stream(interval=3.0, name="pos")` instead; it publishes to the same `tlm.stream.pos` subject. ([#95](https://github.com/PUDAP/puda/pull/95))

## [0.2.0rc4] - 2026-12-29

### Added

- `publish_stream(name, data)` publishes live data of the running command on `tlm.stream.<name>`, with its `run_id`, `command_id` and `command` added. `@data(stream=...)` names that stream in the catalog, e.g. `ch{channel}` with the value of the command's `channel` parameter (E-13). ([#93](https://github.com/PUDAP/puda/pull/93))

## [0.2.0rc3] - 2026-12-22

### Changed

- `estop` on a driver without an `estop` hook succeeds with `data: {"hardware_stop": false}` instead of failing with `ESTOP_NOT_SUPPORTED`, and the edge no longer warns about it at startup: every lifecycle hook is optional. The latch still blocks queued commands until `reset` (E-12). ([#85](https://github.com/PUDAP/puda/pull/85))

### Fixed

- The hint for a queued `abort` names the full command, `puda machine end <machine_id> --run-id <run_id> --abort`. ([#84](https://github.com/PUDAP/puda/pull/84))

## [0.2.0rc2] - 2026-12-22

### Added

- `@hook` marks a lifecycle hook: a method the edge calls itself (`pause`, `resume`, `reset`, `estop`, `abort`, `shutdown`). ([#78](https://github.com/PUDAP/puda/pull/78))

### Changed

- **Breaking:** lifecycle hooks must be marked `@hook`; they were found by name. A misspelled hook such as `e_stop` was silently not a hook, and a vendor base class's `reset` or `shutdown` silently became one. `LifecycleHookError` now also covers `@hook` on an unknown name and a hook the driver defines without `@hook`. Same-named methods inherited from a class with no `@command` or `@hook` methods are logged and ignored. The protocol is unchanged. ([#78](https://github.com/PUDAP/puda/pull/78))

## [0.2.0rc1] - 2026-12-08

### Changed

- Renumbered: the SDK release paired with PUDA CLI 0.2.0 is `0.2.0`, so the SDK minor matches the CLI minor (CLI 0.2.x, SDK 0.2.x, Edge Protocol 1.0). The code is unchanged from `0.1.0rc5`; there will be no `0.1.0` final. Package versions still say nothing about compatibility: edges report `protocol_version`, and `0.1.0rc1`–`0.1.0rc5` edges also speak Edge Protocol 1.0.

## [0.1.0rc5] - 2026-12-07

### Changed

- **Breaking:** the immediate verb that ends a run is `end` instead of `complete` (Edge Protocol 1.0, changed before 1.0 is stable; no alias). It still takes `params: {"abort": true}`, and repeating it for a run that already ended answers `data: {"already_ended": true}` instead of `already_completed`. An edge on this release answers `complete` with `UNKNOWN_COMMAND`, and an older edge answers `end` the same way, so update edges and the PUDA CLI together. Related renames: `ImmediateCommand.COMPLETE` is `ImmediateCommand.END`, `CommandService.complete_run` is `CommandService.end_run`, `RunManager.complete_run` is `RunManager.end_run`, and messages say `end --abort` (`Stopped by end --abort`, run reason `aborted by end --abort`, the `abort` hook hint `use puda machine end --abort <machine_id>`). The reason of a normally ended run is still `completed`. ([#60](https://github.com/PUDAP/puda/pull/60))

## [0.1.0rc4] - 2026-12-04

### Added

- `@data` decorator for `@command` methods: `summary` (what the data means), optional `format` (free text, e.g. `csv`, `png`, `xy`) and optional `uses` (what it can be used for). Published as the optional `data` field of each catalog entry (spec §11.1) and read with `puda machine data`. It does not change dispatch. ([#56](https://github.com/PUDAP/puda/pull/56))

### Fixed

- An edge answers pings only once it is ready for commands: after its command subscriptions, command catalog and initial state, at startup and after a reconnect. It answered pings first, so for a few milliseconds `puda machine info` and `list` showed it online while `start` still got no responder. ([#55](https://github.com/PUDAP/puda/pull/55))

## [0.1.0rc3] - 2026-12-01

### Changed

- Protocol timestamps (message headers, `completed_at`, state, telemetry, events) carry nanoseconds: `YYYY-MM-DDTHH:MM:SS.nnnnnnnnnZ` instead of whole seconds. Two responses in the same second had identical timestamps, so the InfluxDB logger, which keys a row on its tags and timestamp, kept only one of them. Spec §4.3 already required receivers to accept fractional seconds; every logger template parses them. ([#48](https://github.com/PUDAP/puda/pull/48))

### Fixed

Edge Protocol 1.0 errata (spec §19); the protocol version stays `1.0`:

- `CommandService` sets a `header.command_id` (UUID) on each queued command, also as its `Nats-Msg-Id`, and matches the response by the echoed ID. It matched by run and step only, so two clients waiting on commands of one run with the same step could take each other's result. Responses from edges that do not echo the ID (before 0.1.0rc2) are matched by run, step and command name. `ResponseHandler.register_pending`, `get_response` and `remove_pending` now take the command ID (E-11). ([#49](https://github.com/PUDAP/puda/pull/49))
- A queued command whose run is not active is told why, and that it was not run: the run ended (completed, aborted, cleared by reset or estop, or a step failed, naming the step and code), it was never started on this edge, or another run is active. Before, a command sent after a failed step got "Send START command to start a run before sending commands", which hid the failure (E-9). ([#46](https://github.com/PUDAP/puda/pull/46))
- After an edge restart, commands queued before it are skipped with `COMMAND_CANCELLED` "Skipped: …; it was not run". The edge reads its previous `MACHINE_STATE` at start: the new `running` marker names the one queued command that may have started, and only that command is still reported as outcome unknown. Before, every redelivered command was outcome unknown, including commands NAKed on pause that never ran, and commands of the interrupted run got "Send START …". `offline` state now carries the active `run_id` (E-10). ([#46](https://github.com/PUDAP/puda/pull/46))

## [0.1.0rc2] - 2026-11-30

### Changed

- An edge on an unprovisioned broker creates the command and response streams with the provisioned settings instead of a minimal config: `COMMAND_QUEUE` holds at most 10 commands per machine and refuses more (`discard_new_per_subject`), and the response streams use file storage with a 24 h `max_age`. Provisioned brokers are unchanged by the edge, as before; `infra/nats/jetstream/streams/COMMAND_QUEUE.json` carries the same limit. ([#38](https://github.com/PUDAP/puda/pull/38))

### Fixed

Edge Protocol 1.0 errata (spec §19); the protocol version stays `1.0`:

- A command redelivered without a result while the estop latch is set is answered "outcome unknown" (it may already have run) instead of `MACHINE_ESTOPPED` (E-3). ([#43](https://github.com/PUDAP/puda/pull/43))
- While the estop latch is set, every state put from the command processor reads `estopped`, including after `pause` and a failed `reset` (E-4). ([#43](https://github.com/PUDAP/puda/pull/43))
- Responses echo unknown `header`, `command` and top-level fields unchanged, so fields added by a later 1.x minor survive the round trip (E-5). ([#43](https://github.com/PUDAP/puda/pull/43))
- A response `code` this SDK does not know is kept as a string instead of failing validation, so `CommandService` no longer times out on codes added by a later 1.x minor (E-6). ([#43](https://github.com/PUDAP/puda/pull/43))
- A malformed update request is answered `EXECUTION_ERROR` when it can be correlated, instead of leaving the CLI to time out (E-7). ([#43](https://github.com/PUDAP/puda/pull/43))
- A queued command can no longer start after an `estop` or `complete --abort` that was handled while the edge put `busy`. The latch and the stop mark are now checked in the same event-loop step that hands the command to the driver thread; such a command is answered `COMMAND_CANCELLED` without reaching the driver (E-8). ([#44](https://github.com/PUDAP/puda/pull/44))
- `StreamSubscriber` never acknowledges a message that failed. It subscribed with
  nats-py's auto-ack, which acked after the callback even when the handler raised
  (the wrapper swallowed the error), so a message whose payload could not be
  opened or whose handler failed was lost. Subscriptions now use `manual_ack`:
  the handler acks or terminates, and a failure is NAKed with a delay
  (`nak_delay`, 5 s) so JetStream redelivers it. Messages of one subscription are
  handled one at a time, in order. ([#40](https://github.com/PUDAP/puda/pull/40))
- `StreamSubscriber` never deletes a durable consumer. On "consumer is already
  bound" it deleted the durable and subscribed again, which on an
  interest-retention response stream drops the consumer's pending messages; it now
  raises a `RuntimeError` naming the consumer and the options. ([#40](https://github.com/PUDAP/puda/pull/40))
- `StreamSubscriber` keeps one connection and does not re-subscribe on reconnect.
  nats-py restores subscriptions itself; the reconnect callback cleared them and
  called `_resubscribe_all`, and the `run()` health loop opened a second
  connection while nats-py was still reconnecting. `_resubscribe_all` is removed;
  `run()` connects again (and calls `on_start()` again) only if the connection
  closes for good. ([#40](https://github.com/PUDAP/puda/pull/40))
- `StreamSubscriber` follows E2E key rotation: with a payload key it watches
  `E2E_KEYRING/current` like an edge (Edge Protocol 1.0, section 13.5), adopts and
  persists new rings, drops the previous key when the record is deleted, and
  refreshes the record after a payload it cannot open. ([#40](https://github.com/PUDAP/puda/pull/40))

## [0.1.0rc1] - 2026-11-25

Release candidate. First release speaking PUDA Edge Protocol 1.0
(`docs/edge-protocol/`); fixes its deviations D-1 to D-8. Use CLI 0.2.0
(`0.2.0-rc1`) or later. No compatibility with earlier SDKs, CLIs or brokers.

### Added

- Every pong carries `protocol_version: "1.0"` (exported as
  `puda.PROTOCOL_VERSION`). The CLI accepts edges speaking protocol 1.x,
  whatever their implementation (Python SDK, C SDK). ([#34](https://github.com/PUDAP/puda/pull/34))
- **Breaking:** the envelope's `header.version` (the protocol version, which
  nothing read) is now `header.protocol_version` and required. The edge answers
  a command without it, or with another major, `EXECUTION_ERROR` "Invalid
  command envelope: header.protocol_version: ..." and never runs it. ([#34](https://github.com/PUDAP/puda/pull/34))

### Changed

- **Breaking:** immediate commands (`start`, `complete`, `pause`, `resume`,
  `reset`, `estop`) are core NATS request/reply on `puda.<id>.cmd.immediate`
  instead of the `COMMAND_IMMEDIATE` JetStream stream. The edge answers on the
  request's reply inbox and records a copy on `RESPONSE_IMMEDIATE`. Nothing is
  stored, so a command sent while the edge is offline gets an instant "no
  responders" and can never replay later; a reply that times out means the
  outcome is unknown, and every immediate command is safe to retry (`start` of
  the active run answers `data: {"already_started": true}`). Edges no longer
  create `COMMAND_IMMEDIATE`. `CommandService.send_immediate_command` uses the
  same request/reply. ([#34](https://github.com/PUDAP/puda/pull/34))
- **Breaking:** lifecycle hooks (`pause`, `resume`, `reset`, `estop`, `abort`,
  `shutdown`) are plain methods found by name and must not carry `@command`.
  `EdgeRunner` raises `LifecycleHookError` at startup naming any decorated hook.
  Hooks are published in the catalog's new `hooks` list instead of as commands,
  and queueing one is answered `EXECUTION_ERROR` pointing at the right CLI
  command (previously only `estop` was refused; `pause` through the queue called
  the driver without pausing). Exported: `LIFECYCLE_HOOKS`, `LifecycleHookError`. ([#34](https://github.com/PUDAP/puda/pull/34))
- Pause now holds the queue instead of rejecting queued commands. While paused the
  edge stops pulling from `COMMAND_QUEUE`; commands sent meanwhile wait in the
  stream, and `resume` runs them in order. A command delivered at the instant of
  pausing is NAKed back to the stream (confirmed by the server, so it is
  redelivered before newer commands) and runs first on resume. A running command
  still finishes. `estop` discards held and backlogged commands
  (`MACHINE_ESTOPPED`). Previously such commands got `MACHINE_PAUSED`, were left
  unacknowledged and were redelivered 30 s later, so a command reported as failed
  could still run after `resume`. ([#34](https://github.com/PUDAP/puda/pull/34))
- `complete` is refused with `EXECUTION_LOCKED` while a queued command of the run
  is executing; `data` carries `running` (`name`, `step_number`, `elapsed_s`) and
  `queued`. With `params: {"abort": true}` the edge ends the run and replies at
  once, starting the driver's optional `abort` method on its own thread; `data`
  reports `aborted`, `driver_abort` and `queued`. The running command is answered
  `COMMAND_CANCELLED` when its driver call returns, and state stays `busy` (no
  run) until then. Completing a run that already ended succeeds with
  `data: {"already_completed": true}`. ([#34](https://github.com/PUDAP/puda/pull/34))

### Removed

- **Breaking:** `command.version` (`CommandRequest.version`). It was a
  per-command version nothing used. ([#34](https://github.com/PUDAP/puda/pull/34))
- **Breaking:** the `cancel` immediate command (`ImmediateCommand.CANCEL`). It did
  not stop the running command. Edges now answer `cancel` with `UNKNOWN_COMMAND`;
  use `complete` with `params: {"abort": true}`. ([#34](https://github.com/PUDAP/puda/pull/34))

### Fixed

- The edge keeps taking queued commands after a reconnect on nats-py 2.17.
  That version cancels in-flight queue fetches when the connection drops, and
  the cancellation escaped into the pull loop, which took it for shutdown and
  quietly stopped: the edge stayed online but never ran another queued
  command. Each fetch now runs in its own task, and only a cancel of the edge
  itself stops the loop. The SDK now requires nats-py >= 2.17.0 (the latest),
  and the dev lock uses it, so the tests cover what `pip install puda` installs. ([#36](https://github.com/PUDAP/puda/pull/36))
- A command stopped by `estop` or `complete --abort` keeps its driver thread
  until the call returns, and the next queued command waits for it. Previously
  the edge stopped waiting after 5 s (abort) or at once (estop) and started the
  next command while the hardware call could still be running. The CLI no longer
  raises its timeout for `--abort`. ([#34](https://github.com/PUDAP/puda/pull/34))
- `estop` is never delayed by another immediate command. Each request runs in its
  own task, `estop` skips the line, and `estop` and `abort` use separate threads.
  Previously an `estop` sent during `complete --abort` waited up to 5 s. ([#34](https://github.com/PUDAP/puda/pull/34))
- A queued command's result is no longer lost when the broker is unreachable
  as the command finishes. The edge stores the result in `RESPONSE_QUEUE` first,
  retrying until JetStream accepts it, and only then acks the command; it used
  to ack first and drop a result it could not publish, so the client waited
  forever. A command redelivered after its result was stored gets the same
  result again (`Nats-Msg-Id` makes it a duplicate JetStream drops) and does not
  run again. One redelivered with no result on record, because the edge
  restarted while handling it, is answered `EXECUTION_ERROR` "Redelivered without
  a result ... Outcome unknown; it was not run again" instead of
  `RUN_ID_MISMATCH`. Keep-alives (`+WPI`) also continue after a disconnect. ([#34](https://github.com/PUDAP/puda/pull/34))
- After a reconnect the edge keeps one queue pull loop. Every broker reconnect
  started another one. ([#34](https://github.com/PUDAP/puda/pull/34))
- Immediate commands sent while an edge was offline no longer act when it comes
  back (see request/reply above). Previously a stale `start`, `reset` or `estop`
  replayed on startup; a replayed `start` left an active run hidden behind
  `run_id: null` that blocked every new `start` until `reset`. ([#34](https://github.com/PUDAP/puda/pull/34))
- Startup and reconnect state report the active run instead of `run_id: null`. ([#34](https://github.com/PUDAP/puda/pull/34))
- `pause` and `resume` write the active run to `MACHINE_STATE` instead of the
  header's `run_id` (`""` from the CLI) and `null`. `resume` reports `busy` when a
  command is still running. ([#34](https://github.com/PUDAP/puda/pull/34))
- `pause` and `resume` succeed when the driver has no `pause`/`resume` method,
  like `reset` already did. The edge had applied the pause or resume but answered
  `UNKNOWN_COMMAND`. ([#34](https://github.com/PUDAP/puda/pull/34))
- Malformed commands are answered when the client can still match the response:
  a JSON object whose `header.machine_id`, `header.run_id` and
  `command.step_number` are usable gets `EXECUTION_ERROR` "Invalid command
  envelope: <field>: <problem>". Malformed queued commands are terminated without
  ending the run; malformed immediate commands no longer set state `error`, and
  every immediate request gets a reply on its inbox even when it cannot be
  matched. Unmatched payloads are not recorded on the response streams. ([#34](https://github.com/PUDAP/puda/pull/34))
- After a broker restart the edge keeps a single NATS connection. The main loop
  opened a second connection while nats-py was still reconnecting the first, so
  the edge answered every ping twice and held duplicate subscriptions. It now
  reconnects only when the connection is closed, and puts the catalog and state
  again once the automatic reconnect has restored JetStream. ([#34](https://github.com/PUDAP/puda/pull/34))
- The edge never modifies provisioned JetStream objects. It previously called
  `update_stream` with a minimal config when a command stream's subjects or
  retention differed, which replaces replicas, limits and discard policy, and
  tried `create_key_value` for every bucket before opening it. It now opens
  buckets first and creates a stream or bucket only when it is missing, with a
  warning to provision the broker with `setup_streams.sh`; a mismatched stream
  is logged and left unchanged. ([#34](https://github.com/PUDAP/puda/pull/34))

## [0.0.23] - 2026-11-19

### Added

- Emergency stop. A driver `@command` method named `estop` handles the new
  `estop` immediate command (`ImmediateCommand.ESTOP`, sent by
  `puda machine estop`). `EdgeRunner` runs it on a dedicated thread pool, so it is
  not delayed by a running queued command or by telemetry, then cancels the
  running queued command. `CommandProcessor` latches the stop before calling the
  driver, ends the active run and publishes the new `MachineState.ESTOPPED`
  (`estopped`). While latched, queued commands are discarded with
  `MACHINE_ESTOPPED` (terminated, not redelivered), and `start`/`resume` are
  refused; only a successful `reset` clears the latch. Published states stay
  `estopped` across reconnects until then.
- Drivers without `estop` still latch the queue and cancel the running command,
  but the response is an `ESTOP_NOT_SUPPORTED` error stating that no hardware stop
  was sent; the runner logs a warning at startup. `estop` sent through the queue is
  rejected with a pointer to `puda machine estop`.

### Notes

- Cancelling the running queued command stops waiting for it; its worker thread
  returns when the hardware call does. The driver's `estop` must make in-flight
  hardware calls return (for example, by halting the controller).
- Immediate commands are processed one at a time; an estop received while another
  immediate command's driver call is running is handled when that call returns.

## [0.0.22] - 2026-11-16

### Breaking

- Health and named telemetry streams (including position/threadsafe publication)
  emit `{timestamp, data: {...}}` instead of flattening measurements into the
  outer object. This breaks consumers that read measurements at the top level:
  upgrade consumers to accept both formats before upgrading SDK publishers.
  The caller API is unchanged: pass/return plain dictionaries, not pre-wrapped
  envelopes. Nested fields, nulls, and caller `timestamp`/`data` keys are preserved
  inside `data`; the outer timestamp is the SDK publication time. Shared
  `_publish`, heartbeat, state, command/response messages, subjects, encryption
  framing, and polling/throttling behavior are unchanged.

## [0.0.21] - 2026-10-14

### Breaking

- Removed process-global encryption functions and environment lookup. Use an
  explicit `puda.e2e.Context` for standalone framing, or pass file paths to clients.
- `CommandService` and `StreamSubscriber` now accept `ca_file` and
  `e2e_key_file`; response handlers share the owning service's context.

### Changed

- Rotation updates are owned by the context, with immutable keyring snapshots.
- Removed a duplicate response-handler method and unused publish assignments.

## [0.0.20] - 2026-10-14

Removed from PyPI; use 0.0.21 or later.

### Breaking

- Edges must pass security file paths explicitly to `EdgeNatsClient`.
  Applications that previously relied on automatic environment lookup must
  load their settings and supply `ca_file` and `e2e_key_file`.

### Added

- Optional `EdgeNatsClient(ca_file=..., e2e_key_file=...)` arguments with
  explicit configuration and independent TLS/payload encryption settings.
  Edge clients do not automatically read security paths from the environment.
- Edge encryption keys are isolated per client, including commands, updates,
  telemetry, KV state, and key rotation. Invalid configured files fail early.

## [0.0.19] - 2026-10-14

### Added

- Optional AES-256-GCM payload encryption, shared with the CLI. It stays off unless `PUDA_E2E_KEY_FILE` points at a lab key. `tls://` brokers also need `PUDA_NATS_CA`.
- `seal` and `open_payload` for that frame.
- Edges adopt lab-key rotations from the shared keyring and republish machine state after the key changes.
- Pong includes `e2e_encrypt_kid`, `e2e_decrypt_kids`, and `e2e_persist` when encryption is on.
- `cryptography` is a dependency, used only when a lab key is set.

### Changed

- Publishes, machine state, the command catalog, and ping/pong are sealed when a lab key is configured.

## [0.0.18] - 2026-09-30

### Breaking

- `puda.<machine_id>.tlm.pos` is removed. Position is a telemetry stream on `puda.<machine_id>.tlm.stream.pos`; declare it on the driver with `@tlm_stream(interval=..., name="pos")`.

### Added

- `@tlm_stream(interval=..., name=...)` decorator. `EdgeRunner` polls each marked driver method at its own interval and publishes non-`None` results to `puda.<machine_id>.tlm.stream.<name>`.
- `EdgeNatsClient.declare_tlm_stream`, `publish_tlm_stream`, and `publish_tlm_stream_threadsafe` for streams published outside the decorator.
- Pong replies include `tlm_streams` (name, subject, interval, description) for `puda machine info`.
- `@machine_state` decorator. The marked driver method's dict is merged into every `MACHINE_STATE` update. An explicit `state_handler` still takes precedence.

### Changed

- `EdgeRunner` publishes the heartbeat itself, and `telemetry_handler` is now optional. Existing `publish_heartbeat()` calls are harmless, because heartbeats are throttled to one every 5s.
- `EdgeRunner` publishes host health (`cpu`, `mem`, `temp`) on `tlm.health` every 5s. `psutil` is now an SDK dependency. Pass `host_health=False` if the edge publishes its own health.

## [0.0.17] - 2026-09-09

### Breaking

- Edge driver methods must be marked `@command` or they are not advertised or callable. Drivers with no `@command` methods fail with `SDK_UPDATE_ERROR` (`Update SDK to 0.0.17`).
- Machine KV is no longer one bucket per machine. Shared `MACHINE_STATE` and `MACHINE_COMMANDS` buckets use `machine_id` as the key. Old per-machine buckets are unused.
- `MACHINE_COMMANDS` now publishes a structured `catalog` (name, signature, doc, safety) alongside the command text. A 0.0.16 edge that only wrote `{"commands": "..."}` is incompatible with current `puda machine commands` and protocol validate.
- Immediate command timeouts default to 10s (`IMMEDIATE_COMMAND_TIMEOUT`). Queue commands stay at 120s.

### Added

- `@command` decorator to allowlist remote driver methods. Inherited serial APIs and other undecorated public methods are neither advertised nor callable.
- `@safety` decorator for advisory catalog metadata (`summary`, `hazards`, `requires`, `forbidden_when`, `confirm`). It does not change dispatch. `@safety` without `@command` is ignored.
- Core NATS ping/pong on `puda.<machine_id>.cmd.ping` and broadcast `puda.cmd.ping`. Pong includes `sdk_version`, `uptime_seconds`, `run_status`, and optional `description`.
- Driver class docstring first paragraph is advertised as `description` on ping. Pass `EdgeNatsClient(..., description="...")` to override.
- Telemetry throttling: heartbeat at most every 5s, position at most every 3s.
- Shared stream and KV names in `puda.constants`, kept in sync with `infra/nats/streams/*.json`.

### Changed

- Command handling moved from `EdgeNatsClient` onto `CommandProcessor`. Transport (JetStream, response subjects, KV) stays on the NATS client.
- `run_status` on ping is derived from the in-memory execution lock (`busy` / `idle`) and is not persisted to KV.
- Command handlers must raise to fail. Returning `False` is still a successful PUDA response whose payload is `{"result": false}`.
- Immediate `reset` always clears the active `run_id` and returns success even if the driver has no `@command` `reset` method. A present `reset` handler is still invoked; a real execution error still fails.

## [0.0.16] - 2026-07-09

### Added

- `MachineState` enum for values persisted to the machine state KV store (`idle`, `busy`, `paused`, `error`, `offline`).

### Changed

- Edge state updates write a timestamped payload to the machine state KV store, including optional machine-specific fields from a registered state handler.

## [0.0.15] - 2026-04-28

First public release of the `puda` package (renamed from `puda-comms`).
