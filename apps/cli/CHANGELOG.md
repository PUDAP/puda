# PUDA CLI changelog

## 0.2.0-rc7 — 2026-12-31 (prerelease)

Pairs with Python SDK 0.2.0rc6. Update the CLI and the edges together.

### Added

- A protocol step can use one machine several times if all those commands are `concurrent` in its catalog; they then run at the same time. ([#102](https://github.com/PUDAP/puda/pull/102))
- The project database keeps each queued command's `response.started_at` in `command_log.payload`, for edges on Python SDK 0.2.0rc6 or later. ([#103](https://github.com/PUDAP/puda/pull/103))

### Changed

- `puda machine state --human` starts with the state, run, running commands and last error; it printed the whole state as JSON. ([#105](https://github.com/PUDAP/puda/pull/105))
- `puda run watch --human` shows every running command with its parameters and start time. It reads the `running` array of edges on Python SDK 0.2.0rc6 or later. ([#100](https://github.com/PUDAP/puda/pull/100), [#105](https://github.com/PUDAP/puda/pull/105))
- **Breaking:** responses are matched by `command_id` only, so queued commands need an edge on Python SDK 0.1.0rc2 or later. ([#100](https://github.com/PUDAP/puda/pull/100))

### Fixed

- `puda machine run --run-id` gives every command its own step number when it is sent. A command sent while another was still running got the same number. The `run` table gains a `last_step` column. ([#103](https://github.com/PUDAP/puda/pull/103))

### Removed

- **Breaking:** the old `userid` key in the user config (use `user_id`), and livestream records that have a `url` but no `host`. ([#101](https://github.com/PUDAP/puda/pull/101))

## 0.2.0-rc6 — 2026-12-29 (prerelease)

Pairs with Python SDK 0.2.0rc4.

### Added

- `puda machine data` shows `stream`: the subject on which a command publishes its data live while it runs, or null. Watch it with `puda machine watch`. ([#93](https://github.com/PUDAP/puda/pull/93))

## 0.2.0-rc5 — 2026-12-22 (prerelease)

Pairs with Python SDK 0.2.0rc3.

### Changed

- **Breaking:** `puda machine run` without `--run-id` is a run of its own: it publishes `run.start`, starts a run with a new random run ID, runs the command, ends the run and publishes `run.end`, so `puda machine run first home` needs no `machine start` or `end`. Before, it sent the command with a run ID no edge had started, which was always refused with `RUN_ID_MISMATCH`. It must run inside a PUDA project; it sends nothing if the machine is offline, its command catalog cannot be read (so a safety confirmation is never skipped) or `run.start` cannot be published. SIGINT/SIGTERM aborts the command and ends the run. The JSON adds `published` / `publish_error` / `queued` for the `run.end`. With `--run-id` nothing changes. ([#79](https://github.com/PUDAP/puda/pull/79))
- `puda machine estop --human` says when no hardware stop was sent (`"hardware_stop": false`, from edges whose driver has no `estop` hook; it was the error `ESTOP_NOT_SUPPORTED`). ([#85](https://github.com/PUDAP/puda/pull/85))

### Removed

- **Breaking:** `puda machine home`. Use `puda machine run <machine_id> home`, once per machine. It skipped the safety confirmation, and ended a manual session that was open on the machine. ([#79](https://github.com/PUDAP/puda/pull/79))

### Fixed

- `puda machine end` requires `--run-id`. Without it, it sent a random run ID, which edges always refused with `RUN_ID_MISMATCH`. Now nothing is sent, and the error names each machine's active run. ([#84](https://github.com/PUDAP/puda/pull/84))

## 0.2.0-rc4 — 2026-12-07 (prerelease)

Pairs with Python SDK 0.1.0rc5 (the `end` verb replaces `complete`; see the SDK changelog). Edges, CLIs and UIs must be upgraded together.

### Added

- Run events (Edge Protocol §12.2) on the new `RUN_EVENTS` stream, sealed when E2E is on, so loggers can store runs centrally. `puda protocol run` publishes `puda.run.start` (project, protocol label and description, the commands as `commands_json` with their `sha256`, `--steps`, `username`, `user_id`) before any machine command, and `puda.run.end` (`completed`, `failed` or `aborted`, `error`, `last_step`) when it ends, including after the abort + `end` cleanup on SIGINT/SIGTERM. `run.start` is published first, before the run is recorded in the project database: if it cannot be published, no run row is written, no machine command is sent and the command fails naming `RUN_EVENTS`; provision the stream before upgrading. `puda machine start` publishes `run.start` without a protocol on every start, also of a reused run ID such as `manual` (the broker drops repeats within its 2-minute duplicate window and loggers keep the first start per `run_id`), then records the run and sends start; a failed `run.start` fails the command the same way. `puda machine end` publishes `run.end` after an edge confirms the end (`aborted` with `--abort`), not for `data.already_ended`. Their JSON reports `published` and `publish_error`; a failed `run.end` is not fatal. ([#61](https://github.com/PUDAP/puda/pull/61))
- `puda machine home` runs in the run ID `manual` instead of a new random run ID, still sending start, one `home` step per machine and end itself. A manual session already open on a machine (e.g. a UI's `machine start --run-id manual`) is joined (start answers `already_started`) and ended by home's end. Home steps are numbered after the highest step logged for `manual`, so they never reuse a step number of the session. Like `machine start`, home first publishes `run.start` (no protocol) and waits for it, every time: if it cannot be published, nothing is recorded, no machine command is sent and the command fails naming `RUN_EVENTS`; then it creates the `manual` run row or marks the existing one running again. After homing, `run.end` is published; one that cannot be published is queued in the outbox. The JSON's `published` / `publish_error` / `queued` describe that `run.end` only. ([#61](https://github.com/PUDAP/puda/pull/61))
- `puda run note --run <run_id> --text <text>` appends a note to any run in the project database, protocol or manual, and publishes it as `puda.run.note`. It prints `run_id`, `note_id`, `noted_at`, the read-back `notes`, and `published` / `publish_error`; a failed publish keeps the local note and exits 0. It needs an active NATS profile: without one it fails before writing the note, telling you to run `puda profile add`. ([#61](https://github.com/PUDAP/puda/pull/61))
- `puda run watch --id <run_id> [--timeout N] [--human]` follows a run from any host, read-only: the machines in the run from `MACHINE_STATE`, then its queued commands, responses, notes, end and machine state changes as NDJSON, using core NATS subscriptions only. It exits 0 only when the run completed and 1 otherwise; the last line (`"type": "exit"`) gives the reason, a message and the `run.end` event. If no machine is in the run for 15 s (it already ended or never started) it stops with reason `not running`. ([#61](https://github.com/PUDAP/puda/pull/61), [#62](https://github.com/PUDAP/puda/pull/62))
- `puda machine data <machine_id> [--command <names>]` lists what each command produces, as declared with `@data` in the driver: `summary`, `format` and `uses`. Commands without `@data`, and edges older than the SDK that adds it, show no entries. ([#56](https://github.com/PUDAP/puda/pull/56))
- `puda entity` records which samples, parts, lots or work orders a run acted on (Edge Protocol §12.1). `entity add` writes versions of `puda:` registry entities (`--update` for a changed one, else `CONFLICT`); `entity link --run <run_id>` links any `prefix:value` ID to an existing run as `input`, `output`, `subject` or `context`; `entity unlink --link <link_id>` appends a retraction; `entity show <entity_id>` lists the active links, their runs and the entities one run upstream (`derived_from`) and downstream (`used_in`). `add` and `link` take one item or a batch of up to 10000 as `--json` (or `--json -` for stdin), validate the whole batch and write it all or nothing. Repeating an identical item is `unchanged`. New rows go to the new `entity` and `entity_link` tables, then are published to `puda.entity.add` / `puda.entity.link` (`ENTITY_EVENTS`, sealed when E2E is on); if the publish fails, the local write is kept and the result shows `"published": false` with `publish_error`. Without an active NATS profile, `add`, `link` and `unlink` fail with `NATS_NOT_CONFIGURED` before writing anything (`show` needs no profile). `"published": true` means the broker accepted the rows; `ENTITY_EVENTS` uses interest retention, so without a logger consuming it nothing is kept. Every `entity` command prints one JSON object and exits non-zero when `ok` is false. ([#59](https://github.com/PUDAP/puda/pull/59), [#61](https://github.com/PUDAP/puda/pull/61))
- An outbox for events that could not be published: a `run.note`, `run.end`, `entity.add` or `entity.link` whose publish to the configured broker failed after the retries (or could not connect) is stored in the new `outbox` table of the project database, and the command's JSON adds `"queued": true` next to `"published": false` and `publish_error` (a protocol run's warning says the `run.end` was queued). The next command that publishes events (`protocol run`, `machine start`/`end`/`home`, `run note`, `entity add`/`link`/`unlink`) first sends them, oldest first, with one attempt each and stopping at the first failure, sealed with the current lab key, and deletes each one the broker accepts; a failed flush never fails the command. Commands and `run.start` are never queued, and nothing is queued without a NATS profile: those commands fail first. Existing project databases get the table when the CLI opens them. ([#61](https://github.com/PUDAP/puda/pull/61))
- **Breaking:** `puda protocol run`, `puda machine start` and `puda machine home` require a PUDA project: outside one (no `puda.config`) they fail at once with `run this inside a PUDA project: no puda.config in the current directory (create one with puda init)` and exit non-zero, before connecting, publishing or sending anything; a project database without a project row also fails. SQLite mirrors every run event the CLI sends, so a run needs a local project database and a real project in `run.start`, which therefore never has an empty `project_id` or `name`. Before, they also ran outside a project, recording nothing. `puda machine end` still works anywhere, but outside a project it only sends `end` and publishes no `run.end`. ([#61](https://github.com/PUDAP/puda/pull/61))

### Changed

- `puda healthcheck` also requires the `ENTITY_EVENTS` and `RUN_EVENTS` streams: a missing one makes the report `unhealthy`, with the `setup_streams.sh` command as its next step, since `puda protocol run` refuses to start without `RUN_EVENTS`. ([#61](https://github.com/PUDAP/puda/pull/61))
- `puda run watch`'s last line, `{"type": "exit", ...}`, also carries `run_id`, a `message` explaining a non-zero exit, and the `run_end` event (status, error, last step) when one arrived. ([#61](https://github.com/PUDAP/puda/pull/61))
- The `protocol` table has one row per distinct command list, keyed by `sha256`, the SHA-256 of the stored `commands` text (the exact `commands_json` published in `run.start`). Rerunning a file reuses its row; editing a command adds one; this fixes stored commands going stale when a file was edited but kept its `protocol_id`. The label, description and user move to `run`, which gains `protocol_sha256`, `protocol_description`, `username`, `user_id`, `status` (`running`, `completed`, `failed`, `aborted`), `ended_at` and `error`. Existing project databases are migrated once when the CLI opens them, keeping every row: old runs point at the first commands stored under their `protocol_id` (which may not be what ran) and keep `status` NULL; `protocol.project_id` (never written) is dropped. ([#61](https://github.com/PUDAP/puda/pull/61))
- The process exit code is the command's own code (see `puda run watch`); every other failure still exits 1. ([#61](https://github.com/PUDAP/puda/pull/61))
- **Breaking:** `puda machine complete` is now `puda machine end` (`puda machine end <machine_ids> --run-id <run_id> [--abort]`), sending the Edge Protocol 1.0 verb `end` instead of `complete`, with no alias. Repeating it for a run that already ended reports `data.already_ended` instead of `data.already_completed`. `puda protocol run` sends `end` (with `abort` when interrupted) to every started machine, and `protocol validate`/`run` reject `end` instead of `complete` as a step. Edges need the matching Python SDK: an older edge answers `end` with `UNKNOWN_COMMAND`, and a new edge answers `complete` the same way. ([#60](https://github.com/PUDAP/puda/pull/60))
- `puda project hash` help describes what it hashes: the whole project database file, now including entities and links. It no longer mentions the removed sample and measurement data. ([#59](https://github.com/PUDAP/puda/pull/59))

### Removed

- **Breaking:** `puda protocol note`. Use `puda run note --run <run_id> --text <text>`; there is no alias. ([#61](https://github.com/PUDAP/puda/pull/61))
- The unused `sample` and `measurement` tables from new project databases. Nothing wrote to them; existing databases keep them, empty. ([#58](https://github.com/PUDAP/puda/pull/58))

## 0.2.0-rc3 — 2026-12-01 (prerelease)

Pairs with Python SDK 0.1.0rc3 (Edge Protocol 1.0 errata E-9 to E-11, nanosecond timestamps; see the SDK changelog).

### Changed

- Command headers carry nanosecond timestamps (`YYYY-MM-DDTHH:MM:SS.nnnnnnnnnZ`) instead of whole seconds, so loggers keyed on the timestamp no longer merge two commands sent in the same second. ([#48](https://github.com/PUDAP/puda/pull/48))

### Fixed

- Each queued command carries a `header.command_id` (a UUID) that the edge echoes, and the CLI matches its response by that ID, for `machine run` and `protocol run`. Before, responses were matched by run ID, step number and machine only, and `machine run` always sent step 1, so two commands of one run waiting at once could take each other's result: on `first` a failed `aspirate_from` (no tip) was reported ok. Edges older than Python SDK 0.1.0rc2 do not echo the ID; for them the command name must also match. The ID is also the publish `Nats-Msg-Id`, so a retried publish is not queued twice. ([#49](https://github.com/PUDAP/puda/pull/49))
- `puda machine run` numbers steps itself: one past the run's highest logged step (1 for a new run or without a project), so manual sessions read in order in run history. ([#49](https://github.com/PUDAP/puda/pull/49))
- `puda machine run` and `puda machine estop` results include the edge's response `code` (for example `RUN_ID_MISMATCH`, `COMMAND_CANCELLED`, `ESTOP_NOT_SUPPORTED`), and `machine run` includes the command's return value in `data`. Before, both showed only the error text, and a successful `machine run` dropped the returned data. ([#46](https://github.com/PUDAP/puda/pull/46))

## 0.2.0-rc2 — 2026-11-30 (prerelease)

Pairs with Python SDK 0.1.0rc2 (Edge Protocol 1.0 errata E-3 to E-8 and `StreamSubscriber` fixes; see the SDK changelog).

### Fixed

- A full machine queue no longer loses commands. `COMMAND_QUEUE` now holds at most 10 commands per machine (was 100) and refuses an 11th; before, the broker accepted it and silently deleted that machine's oldest command, possibly the one running, so the CLI waited forever for its response. The CLI reports the refusal as `queue full: machine <id> already has the maximum number of commands waiting …` without retrying. Re-run `infra/nats/jetstream/setup_streams.sh` on existing brokers to apply the new stream config, while no machine has more than 10 commands waiting (for example with no protocol runs in progress): lowering the limit makes the broker delete the oldest excess commands. ([#38](https://github.com/PUDAP/puda/pull/38))

## 0.2.0-rc1 — 2026-11-25 (prerelease)

CLI 0.2.0 speaks Edge Protocol 1.0 and pairs with Python SDK 0.1.0, the first SDK release that speaks it. The CLI judges edges by the `protocol_version` in their pong, not by SDK version: edges on Python SDK older than 0.1.0 report none and are flagged as unsupported.

### Added

- `puda machine commands` reports the lifecycle hooks the driver implements (`hooks` in JSON, a "Lifecycle hooks" line with `--human`), so agents can tell whether `estop` or `abort` reaches the hardware. `puda protocol validate` and `run` reject `start`, `complete` and hook names as steps with an explanation instead of "not found". ([#34](https://github.com/PUDAP/puda/pull/34))
- `puda machine complete --abort` stops the running command instead of being refused, then ends the run (requires Python SDK 0.1.0 edges). Results now include the edge's `code` and `data` for every immediate command, so a refused `complete` reports `code: EXECUTION_LOCKED` with `data.running` (name, step, elapsed) and `data.queued`, and an abort reports `data.aborted`, `driver_abort` and `queued`. An abort returns at once; the running command is answered `COMMAND_CANCELLED` when its driver call returns, and the machine runs nothing else until then. ([#34](https://github.com/PUDAP/puda/pull/34))
- `puda healthcheck` checks the PUDA JetStream resources, not just that JetStream answers. The new `puda` section reports each stream and KV bucket (status, replicas, leader, lagging replicas, consumers). Required resources that are missing, leaderless or below quorum make the report `unhealthy` (exit 1); a single replica in a cluster or a lagging replica is `degraded`. A broker with JetStream but no PUDA streams was previously `ok`. ([#24](https://github.com/PUDAP/puda/pull/24))
- `puda healthcheck` adds a top-level `issues` list. Each issue has `code`, `severity` (`unhealthy`, `degraded` or `advisory`), `target`, `source` (JSON path to the evidence; error text is not duplicated) and a concrete `next_step`, such as the exact `setup_streams.sh` command with the right `NATS_URL` and `REPLICAS`. Every non-ok status has a matching issue, and one cause affecting several resources is one issue. `--human` prints the issues first. ([#24](https://github.com/PUDAP/puda/pull/24))
- Lost JetStream quorum is reported as `jetstream_no_quorum` / `puda_resource_no_quorum`, including the window after nodes stop while an old leader still claims leadership. ([#24](https://github.com/PUDAP/puda/pull/24))

### Changed

- **Breaking:** the envelope header field `version` is renamed `protocol_version` and is required: edges refuse a command whose `header.protocol_version` is missing or not `1.x`. `command.version` is removed from command envelopes and from protocol files (a leftover `"version"` key in a protocol step is ignored). ([#34](https://github.com/PUDAP/puda/pull/34))
- Edge compatibility is judged by the pong's `protocol_version` (`"MAJOR.MINOR"`) instead of CLI/SDK version ranges. This CLI supports Edge Protocol 1.x; a missing value (Python SDK before 0.1.0), another major or a malformed value is unsupported. `machine list`/`info` warn on stderr with `warning: machine <id> speaks edge protocol <v|none>; this CLI supports 1.x (update the edge's PUDA SDK)`, and `machine info` reports `protocol_version`. The `healthcheck` `compatibility` section reports `supported_protocol: "1.x"` and per machine `machine_id`, `sdk_version`, `protocol_version` and `status` (`supported`/`unsupported`); the `unknown` state, `cli_version` and `supported_ranges` are gone. See `apps/cli/docs/compatibility.md`. ([#34](https://github.com/PUDAP/puda/pull/34))
- Interrupting `puda protocol run` (Ctrl+C, SIGTERM) now sends `complete --abort` to every started machine, so commands still running on the edges are stopped instead of continuing unobserved. A normal finish or a failed step still sends plain `complete`. ([#34](https://github.com/PUDAP/puda/pull/34))
- Immediate commands (`start`, `complete`, `pause`, `resume`, `reset`, `estop`) use core NATS request/reply on `puda.<id>.cmd.immediate` instead of the `COMMAND_IMMEDIATE` stream (edges need the matching Python SDK). An offline machine fails at once with `no responders: machine offline`; a missing reply fails with `no reply within Ns; outcome unknown`, and immediate commands are safe to retry. ([#34](https://github.com/PUDAP/puda/pull/34))

### Removed

- The unused `cancel` immediate command constant. Use `puda machine complete --abort`. ([#34](https://github.com/PUDAP/puda/pull/34))
- `compatibility.json`, the root Go module that embedded it and the version-range checks, replaced by `protocol_version`. Source builds no longer need the repository root. ([#34](https://github.com/PUDAP/puda/pull/34))
- `puda update` no longer runs a Python SDK preflight against edges before replacing the binary; run `puda healthcheck` afterwards. ([#34](https://github.com/PUDAP/puda/pull/34))

### Fixed

- `puda machine info` and the immediate lifecycle commands that ping first (`start`, `complete`, `reset`, ...) no longer report online machines as `invalid pong response`. A direct ping now reads every reply until a valid pong arrives or the timeout expires, so another subscriber on `puda.<id>.cmd.*` (such as a service answering `-NAK`) answering first is ignored. Remote edges (for example over Tailscale) were affected most because they always lose that race. If only non-pong replies arrive, the error reads `invalid pong response: no valid pong before timeout (ignored N non-pong replies)`. ([#32](https://github.com/PUDAP/puda/pull/32))
- `puda healthcheck` no longer conflates endpoints with brokers. `--human` prints `endpoints: N/M reachable` and `unique brokers responding: K`, counting distinct non-empty server IDs from successful probes (never names or URLs), shows each endpoint's server `id`, notes endpoints that reported no ID instead of grouping them, and prints `cluster: <name>` only for a real cluster, without the advertised-address count (that list stays in JSON `cluster.discovered`; advertised addresses prove neither identity nor cluster size). JSON keeps every existing field and adds `cluster.brokers` / `gateways[].brokers`, each broker's server `id`, `name` and the `endpoints` that reached it (plus `unidentified_endpoints` when non-zero). ([#23](https://github.com/PUDAP/puda/pull/23), [#24](https://github.com/PUDAP/puda/pull/24))

## 0.1.6 — 2026-11-19

### Added

- `puda machine estop <machine_ids>` sends the new `estop` immediate command to every listed machine in parallel, without a ping or confirmation, and reports JSON results. Edges with Python SDK 0.0.23+ run the driver's `estop` command on a dedicated thread, cancel the running queued command, end the active run and latch the machine in state `estopped` until `puda machine reset` succeeds. `ESTOP_NOT_SUPPORTED` means the driver has no `estop` command and no hardware stop was sent; older SDKs answer "Unknown immediate command: estop". `compatibility.json` extends the CLI 0.1.x rule to SDK 0.0.23.
- `puda skills install <path>` and `puda skills update <path>` symlink skills from a local directory instead of copying them through npx, so edits stay in the source repository (for example a deployment monorepo's `skills/`). A path may be one skill folder, a folder of skills, or a repository root with `skills/`. Skills are linked as `~/.agents/skills/<name>` and into the skills directories of installed Hermes (`$HERMES_HOME`), Claude Code and Cursor; every link is printed as `symlinked <target> -> <source>`. Existing symlinks are replaced; copied folders with the same name are kept and reported with a non-zero exit. Missing path-like arguments and folders without skills fail before anything is installed.

### Changed

- `puda healthcheck` now emits exactly one JSON report for agents. SDK compatibility is included as an advisory `compatibility` object (`supported`/`unsupported`/`unknown`, or `not_checked` with `nats_unreachable`, `no_responders` or `discovery_error`; `discovery_incomplete` when some edges replied before an error), listed after `gateways`. Transport errors appear once, on the affected server; dependent JetStream checks report `status`/`reason` (`not_checked` vs `failed`), and JetStream or discovery permission denials are captured in the report instead of leaking to stderr. Unhealthy reports still exit 1 but no longer print a redundant `Error: NATS healthcheck …` line or compatibility prose on stderr. Configuration and output errors remain visible.
- Login is no longer required. Commands that need an identity (`init`, machine commands, protocol runs, `config`) create and persist a default identity in the global config when none exists: the sanitized OS username plus a generated user ID, marked `"default": true`. Later runs reuse it. `puda config list` prints `user.default=<bool>`; `puda config get user.default` reads it.
- `puda login --username <name>` replaces a default identity, keeping its user ID, and no longer prints simulated authentication-service messages. An explicit login still reports "already logged in". `config set user.username` also clears the default marker.
- `puda logout` clears only the user identity; NATS profiles, CA/key paths and other settings are kept. With no explicit login it reports "You are not logged in." and changes nothing. The next command creates a new default identity with a new user ID.
- Unreadable or unparseable global config files are no longer deleted by `login`; commands return an error and leave the file unchanged. Global config writes are atomic (temp file + rename, mode 0600).

### Fixed

- `puda init --help` now says it scaffolds `puda.config` (not `config.json`), matching the files actually created.

## 0.1.6-rc1 — 2026-11-17 (prerelease)

### Added

- `puda update` now performs a nonblocking Python SDK compatibility preflight before confirmation/replacement. Target policy comes from the exact resolved release tag's root `compatibility.json`, pinned to its commit via the existing fixed GitHub repository; bounded metadata failures never fall back to `main` or the installed map. Fresh live pongs identify affected machine IDs, reported SDK versions and target-supported upgrade/change choices, separating newly unsupported from existing out-of-range pairs. Unknown/dev versions, absent metadata/configuration, failed discovery and no responders remain unknown/not checked. Existing prompts, `--yes`, stdout and binary checksum/replacement behavior are unchanged; already-latest/background notifier checks do not ping edges. Shared pure policy evaluation, advisory formatting and fleet discovery are reused by list/info, healthcheck and update. See `apps/cli/docs/compatibility.md` for source trust and offline/late-edge limitations.

- Repository-root `compatibility.json` uses one `compatibility` array of inclusive CLI/`python_sdk` min/max rules: legacy CLI 0.0.0–0.0.36 with SDK 0.0.15–0.0.16 (user-declared, not runtime-tested), and modern CLI 0.1.0–0.1.6 with SDK 0.0.17–0.0.22. Both lower legacy bounds scope retained published history. Shared inspection/update evaluation compares stable versions numerically, unions matching rules, and leaves unmatched CLI versions, invalid bounds and prerelease/dev reports unknown. Range declaration is distinct from artifact qualification; unpublished SDK 0.0.20 is implied, not tested.
- `machine list`, `machine info`, and `healthcheck` emit nonblocking stderr advisories using the running edge's existing pong `sdk_version`, never local pip packages. Out-of-range stable versions have undeclared support; unknown/development/malformed versions, invalid rules and unmatched CLI versions report compatibility unknown. Stdout JSON, exit status, existing safety gates, and SDK wire formats are unchanged. No per-edge compatibility warning for nonresponders, and no compatibility-policy network fetch. Healthcheck adds a fresh bounded fleet ping and reports no responses or discovery errors as not checked on stderr, without changing NATS health status. See `apps/cli/docs/compatibility.md` for scope, isolated test evidence, and remaining qualification gates.

- `puda protocol note --run <run-id> --text <summary>` appends agent/operator context to an existing protocol-associated run. Notes receive a UTC recording timestamp; multiline text and Markdown links to reports, plots, logs, and exported data are preserved. The command returns JSON with `run_id` and the saved `notes`.
- `run.steps` stores the requested `--steps` expression verbatim. Newly recorded unrestricted runs use NULL. This is requested selection, not proof that commands completed; inspect command logs for actual execution.
- `run.notes` stores appended summaries. Concurrent append operations are atomic. Repeating a successful submission appends another note; inspect saved notes before retrying after an uncertain result.

### Skills source migration

- Seven PUDA agent skills now ship as ordinary files in `PUDAP/puda/skills`, aligned to the CLI release tag instead of the separate `PUDAP/skills` repository.
- `puda skills install` and `update` re-add this release's subtree; `--ref main` or `--ref v0.1.6` explicitly selects a simple branch/tag. Development binaries require an explicit ref, and missing tags fail without fallback.
- No automatic Streamlit installation or blanket update of unrelated skills. Same-name global skills replace the old source; back up customizations first. Legacy-only skills and project-local installs remain unchanged. See `apps/cli/docs/skills-migration.md`.

### Removed

- Removed the `machine ping` CLI alias. Use `machine info <machine_ids>` instead. Core NATS ping/pong transport remains unchanged, including fleet discovery.

### Compatibility and agent migration: 0.1.5 → 0.1.6

This CLI schema change is additive and non-breaking for existing named-column queries and records. No new tables, destructive migrations, or automatic Markdown imports are introduced. `SELECT * FROM run` now returns two additional nullable columns; positional consumers must use explicit column names.

1. Finish active protocol operations and stop all database writers for the full backup, migration, and readback window. Preserve the current configuration and old CLI binary. Locate the actual database using the project's configured database path (normally `puda.db`). Back it up with SQLite's backup facility, not a blind copy of a database with active WAL writers. For the default path, a one-time backup can be made with Python:

   ```python
   import sqlite3
   from pathlib import Path

   source = Path("puda.db")
   backup = Path("puda.db.before-0.1.6")
   if not source.is_file():
       raise SystemExit("Project database not found; check the configured path")
   with backup.open("xb"):
       pass  # Refuse to overwrite an existing backup.
   with sqlite3.connect(source) as src, sqlite3.connect(backup) as dst:
       src.backup(dst)
   ```

2. Install CLI 0.1.6 and check `puda --version`. From the intended project root, run:

   ```sh
   puda db exec "SELECT name, type FROM pragma_table_info('run') WHERE name IN ('steps', 'notes') ORDER BY name"
   ```

   Opening the database through the CLI automatically adds missing `steps TEXT` and `notes TEXT` columns in a transaction. The migration checks each column and is safe to repeat, including partially upgraded databases. This query triggers migration and verifies the persisted schema. `puda db schema` prints the bundled schema; it is not proof that an existing database has been migrated.

3. Verify existing records and retrieve new context using named columns:

   ```sh
   puda db exec "SELECT run_id, protocol_id, created_at, steps, notes FROM run ORDER BY created_at DESC LIMIT 20"
   ```

   Historical rows retain their original values and receive NULL in added columns. Historical NULL `steps` means the selection was not recorded, not proof that the full protocol ran. Do not rerun experiments to populate missing metadata.

4. Agents should save new run summaries with `puda protocol note`, including project-relative artifact links. The CLI saves text; it does not generate an interpretation. Read run notes and command logs before continuing or analyzing experiments. Notes' appended timestamps are recording times, not execution times; `run.created_at` remains unchanged.

5. Preserve existing `project.md` files and linked artifacts. Use `project.md` for project goals, durable decisions, and legacy history; new run summaries belong in the database. Unexecuted protocol authoring and project-level observations are not protocol-run notes. No migration deletes or rewrites Markdown.

Do not run `puda init` to upgrade an existing project. Do not manually execute ALTER statements through `puda db exec` (it accepts queries only). Existing SDK/NATS message formats and execution safety gates are not changed by this CLI feature.

### Separate SDK release

Python SDK 0.0.22 remains a separate, pending release and is not published by this CLI release. Its planned telemetry health/stream wire envelope `{timestamp, data}` is a separate consumer-facing breaking change, not a requirement of this SQLite migration. Upgrade telemetry consumers to accept both formats before deploying those SDK publishers. CLI 0.1.6 does not change SDK source or publish an SDK package.
