# influxdb-logger

Streams PUDA NATS machine traffic to InfluxDB using a Python subscriber and
[Telegraf](https://docs.influxdata.com/telegraf/). The subscriber decrypts messages
when configured, maps them to Influx line protocol, and writes to Telegraf's
`inputs.execd` over a local pipe. Telegraf buffers, batches, and writes to InfluxDB.

Requires **PUDA Edge Protocol 1.0** (`docs/edge-protocol/edge-protocol-v1.0.md`):
puda SDK `0.1.0rc1`+ on the edges and CLI `0.2.0-rc1`+. Earlier SDKs and CLIs
are not supported; see [Upgrading to 0.2.x](#upgrading-to-02x).

## Measurements

| Measurement | NATS subjects | Description |
|---|---|---|
| `commands` | `puda.*.cmd.queue` (queued requests), `puda.*.cmd.response.*` (responses) | Command/response log |
| `telemetry` | `puda.*.tlm.health` | Machine health metrics (`cpu`, `mem`, `temp`), stored as a **60s mean** per machine |
| `telemetry_stream` | `puda.*.tlm.stream.>` | Driver telemetry samples, stored individually without averaging |
| `entity_link` | `puda.entity.link` | Append-only links between entities and runs (spec §12.1) |
| `entity` | `puda.entity.add` | Append-only `puda:` registry versions (spec §12.1) |
| `run` | `puda.run.start` | Who started which run, project, protocol (spec §12.2) |
| `protocol` | `puda.run.start` | Exact protocol command list (`commands_json`) per `sha256` (spec §12.2) |
| `run_note` | `puda.run.note` | Notes on a run (spec §12.2) |
| `run_end` | `puda.run.end` | How a run ended (spec §12.2) |

### `commands` fields and tags

| Kind | Name | Source |
|---|---|---|
| tag | `machine_id` | `header.machine_id` |
| tag | `topic` | parsed from NATS subject (`queue`, `response.immediate`, `response.queue`) |
| tag | `cmd_name` | `command.name` |
| tag | `msg_type` | static (`command` or `response`) |
| tag | `status` | `sent` for requests; `response.status` for responses |
| tag | `protocol_version` | `header.protocol_version` (`MAJOR.MINOR`, required) |
| tag | `command_id` | `header.command_id` (when present; spec §8.1, §8.4) |
| tag | `run_id` | `header.run_id` (when present) |
| tag | `username` | `header.username` (when present) |
| field | `user_id` | `header.user_id` |
| field | `step_number` | `command.step_number` |
| field | `response_code` | `response.code` (responses only) |
| field | `response_message` | `response.message`, or `response.data` when message is empty (responses only) |
| field | `started_at` | `response.started_at`, when the edge started the command (responses to queued commands that ran) |
| field | `completed_at` | `response.completed_at` (responses only) |

Every command and response must carry `header.protocol_version` as `MAJOR.MINOR`; a message without it (or with another shape) is invalid, logged and dropped (terminated). Any major is stored, so an edge's refusal of another major's command (spec §8.4) is recorded.
The tag records the version as sent, so a major mismatch stays visible. Immediate
commands appear only as `response.immediate` rows (§8.3).

`command_id` is the client-set UUID of a queued command, echoed unchanged by the edge in its response, so the `msg_type=command` row and its `msg_type=response` row share it: join on `command_id` to pair a command with its result. As a tag it is also part of the point identity, so two commands with the same timestamp and context are kept as separate rows. It is optional: older clients, immediate commands and an edge's reply to a malformed command may lack it, and those rows are stored without the tag (fall back to `run_id`, `machine_id`, `step_number` and `cmd_name`). A malformed value (not a string, empty, or not 1-128 printable ASCII characters without spaces) is ignored with a warning and the message is still stored, without the tag.

Tags identify the context used to group/filter commands, including `run_id` and `username`. A run ID is shared by the commands within a run, and a username can recur across runs. InfluxDB 3 does not have the same tag-cardinality limitation as older engines. The subscriber adds a `subject` tag internally and drops it on write (`tagexclude`).

This matches existing `commands` tables with `run_id` / `username` tags. If a deployment previously stored them as fields, migrate or use a new table/database before switching: InfluxDB 3 cannot change an existing field into a tag in place. Back up historical data before rebuilding any table.

### `telemetry_stream` fields and tags

Driver streams use the SDK's `puda.<machine_id>.tlm.stream.<name>` subjects,
including position on `tlm.stream.pos`. Each sample is stored without health
averaging, with `machine_id` and `stream` tags and a single `data` string field
containing the wrapper's complete `data` object. Nested objects, arrays, nulls, and
original JSON value types are preserved; empty objects are accepted. Invalid JSON and
non-finite numbers are rejected. Position, weight, and other streams can share
the table without conflicts between their payload field names or types.
This works identically with plaintext and E2EE payloads. Numeric charts must
extract values from `data`.

Telemetry always uses the protocol's `{timestamp, data: {...}}` wrapper (§12).
The RFC3339 `timestamp` supplies the point time. A message without the wrapper
(a missing or invalid `timestamp`, or a non-object `data`) is logged and dropped.

Existing tables with scalar columns (such as `x`, `y`, or `mass_g`) can keep their
historical rows. New samples populate `data`, leaving those old columns null;
historical rows are not backfilled. No table deletion is needed, provided an
existing `data` column is absent or already a string field (not a tag).

### `entity_link` and `entity` fields and tags

Entity events (spec §12.1) arrive from the `ENTITY_EVENTS` stream. A payload that
fails the schema (missing key, bad ID, UUID or timestamp, unknown `role`/`source`,
non-`puda:` registry ID) is terminated and not stored.

| Measurement | Kind | Name | Source |
|---|---|---|---|
| `entity_link` | time | | `linked_at` (ns) |
| `entity_link` | tag | `link_id`, `entity_id`, `role`, `run_id`, `source` | same-named keys |
| `entity_link` | tag | `machine_id` | `machine_id` (when set) |
| `entity_link` | field | `retracts` | retracted `link_id`, `""` when null |
| `entity_link` | field | `command_id`, `username` | same-named keys (when set) |
| `entity` | time | | `created_at` (ns) |
| `entity` | tag | `entity_id`, `kind` | same-named keys |
| `entity` | field | `version` | integer |
| `entity` | field | `attributes` | JSON string of the `attributes` object |
| `entity` | field | `label`, `username` | same-named keys (when set) |

An InfluxDB point with the same measurement, tags and time overwrites the earlier
one, and the conversion is deterministic, so redelivered or republished events are
stored once. `link_id` is a tag, like `command_id` in `commands`: two different
links with the same `linked_at` and context (for example two scans in the same
second, or a retraction with the original's time) stay separate rows. Every link is
then its own series; InfluxDB 3 handles this, and link volume is small compared to
telemetry. A registry version is identified by `entity_id` and `created_at`.

A link is active when its `retracts` is `""` and no other row retracts its
`link_id`. Active links of an entity (SQL):

```sql
SELECT l.time, l.link_id, l.role, l.run_id, l.machine_id, l.command_id, l.source, l.username
FROM entity_link l
WHERE l.entity_id = 'puda:S-0412'
  AND l.retracts = ''
  AND l.link_id NOT IN (
    SELECT retracts FROM entity_link WHERE entity_id = 'puda:S-0412' AND retracts <> ''
  )
ORDER BY l.time
```

The current registry version is the row with the highest `version` for an `entity_id`.

### `run`, `protocol`, `run_note` and `run_end` fields and tags

Run events (spec §12.2) arrive from the `RUN_EVENTS` stream. A payload must have
exactly the contract's keys (no extra keys, at every level) with valid types: UTC
timestamps, a non-empty `run_id`, a lowercase UUIDv7 `note_id`, non-empty note
`text`, `status` one of `completed`/`failed`/`aborted`, an integer or null
`last_step`, and a `protocol` object or null (manual runs). For a protocol the
subscriber recomputes SHA-256 over the UTF-8 bytes of `commands_json`; a mismatch,
like any invalid payload, is terminated and nothing is written.

| Measurement | Kind | Name | Source |
|---|---|---|---|
| `run` | time | | `started_at` (ns) |
| `run` | tag | `run_id` | `run_id` |
| `run` | field | `username`, `user_id`, `project_id`, `project_name` | same-named keys, `project.project_id`, `project.name` |
| `run` | field | `received_at` (integer, ns since the epoch) | the subscriber's receive time, never from the payload |
| `run` | field | `steps`, `project_description`, `protocol_id`, `protocol_description`, `protocol_sha256` | when set (protocol fields absent for manual runs) |
| `protocol` | time | | `started_at` of the run that carried it (ns) |
| `protocol` | tag | `sha256` | `protocol.sha256` (verified) |
| `protocol` | field | `commands_json` | `protocol.commands_json`, the exact string that was hashed |
| `run_note` | time | | `noted_at` (ns) |
| `run_note` | tag | `run_id`, `note_id` | same-named keys |
| `run_note` | field | `username`, `user_id`, `text` | same-named keys |
| `run_end` | time | | `ended_at` (ns) |
| `run_end` | tag | `run_id` | `run_id` |
| `run_end` | field | `username`, `user_id`, `status` | same-named keys |
| `run_end` | field | `error`, `last_step` (integer) | when set |

De-duplication is the point identity (measurement, tags, time): a redelivered start,
note or end overwrites its own point, so `run` is unique per (`run_id`,
`started_at`), `run_note` per `note_id`, and `run_end` per (`run_id`, `ended_at`).
Events may arrive in any order. The run ID `manual` is reused by every manual
session: each manual start is its own `run` point, and the first one received
(smallest `received_at`, whatever its `started_at`) is the run's start; every
manual session's notes and ends are kept. A start redelivered after it was
written (lost acknowledgment) overwrites its own point with a later
`received_at`, so it can lose to a start received in between. InfluxDB cannot
"insert if absent", so `protocol` holds one point per run that used the commands
(same `sha256`, same `commands_json`) rather than a single row; read any one of
them. A time-series store has no joins on write: combine the measurements in the
query (client-side, or with SQL joins in InfluxDB 3).

Everything about run X (start, exact protocol commands, notes, ends, command log):

```sql
SELECT * FROM run WHERE run_id = 'run-1' ORDER BY received_at LIMIT 1;

SELECT p.commands_json
FROM protocol p
WHERE p.sha256 = (SELECT protocol_sha256 FROM run WHERE run_id = 'run-1' ORDER BY received_at LIMIT 1)
LIMIT 1;

SELECT time, note_id, username, user_id, text FROM run_note WHERE run_id = 'run-1' ORDER BY time;

SELECT time, status, error, last_step, username, user_id FROM run_end WHERE run_id = 'run-1' ORDER BY time;

SELECT time, machine_id, msg_type, cmd_name, step_number, status, command_id
FROM commands WHERE run_id = 'run-1' ORDER BY time;
```

All runs of these exact commands (one protocol `sha256`), each run's first received
start; fetch each run's ends with the `run_end` query above, or join on `run_id`:

```sql
SELECT started_at, run_id, username, project_name, protocol_id
FROM (
  SELECT time AS started_at, run_id, username, project_name, protocol_id, protocol_sha256,
         row_number() OVER (PARTITION BY run_id ORDER BY received_at) AS n
  FROM run
) AS r
WHERE n = 1 AND protocol_sha256 = '<64 lowercase hex characters>'
ORDER BY started_at;
```

### `telemetry` fields and tags

The current SDK publishes host health every 5 seconds by default. Telegraf keeps that live subscription but **writes one aggregated point per machine per 60s** (`aggregators.basicstats` with `stats = ["mean"]` and `drop_original = true`). A rename processor removes the `_mean` suffix so field names stay `cpu` / `mem` / `temp`. Grafana queries do not need to change, but resolution is 1 minute and points appear shortly after each window closes.

| Kind | Name | Source |
|---|---|---|
| tag | `machine_id` | parsed from NATS subject |
| tag | `status` | `data.status` (string, when present). A tag so it survives mean aggregation; a status change inside the window emits one point per status |
| field | `cpu` | 60s mean of `data.cpu` (float, when present) |
| field | `mem` | 60s mean of `data.mem` (float, when present) |
| field | `temp` | 60s mean of `data.temp` (float, when present; omitted if JSON `null`) |
| field | `data` | raw message JSON, **only** if none of the fields above were present (not aggregated; dropped with the original health samples) |

Shared health scalars are extracted so Grafana can chart them without storing a duplicate JSON blob on every health sample. Machine-specific extras in health payloads are not stored; publish driver data on `tlm.stream.<name>` to retain it in `telemetry_stream`.

`connected` is not extracted or averaged from health messages. The current SDK's
host-health publisher sends only `cpu`, `mem`, and `temp`. Use heartbeat or
health-message freshness for availability; driver-specific connection state is
preserved unchanged inside telemetry stream JSON payloads.

NATS messages use the raw PUDA SDK wire format. The subscriber extracts fields before handing metrics to Telegraf.

## NATS subscription model

Queued command **requests** (`puda.*.cmd.queue`) use core NATS
subscriptions. Immediate commands are not tapped: they are core request/reply,
and any extra subscriber on `cmd.immediate` stops the broker answering "no
responders" for an offline machine; their `RESPONSE_IMMEDIATE` copy carries
the full command. They observe traffic without binding to or acknowledging the
machines' WorkQueue consumers. Health and driver telemetry also use core NATS.

Command **responses** use shared durable push queue consumers on `RESPONSE_QUEUE`
and `RESPONSE_IMMEDIATE`. Durable names and queue groups remain
`puda_logger_cmd_responses_queue` and `puda_logger_cmd_responses_immediate`.
**Entity events** use `puda_logger_entity_events` on `ENTITY_EVENTS` (filter
`puda.entity.*`, both `link` and `add`), with the same acknowledgment, E2E and
termination handling. **Run events** use `puda_logger_run_events` on `RUN_EVENTS`
(filter `puda.run.*`: `start`, `note` and `end`), likewise.
The subscriber never subscribes to `cmd.immediate`, `cmd.ping` or `update` subjects.

The streams belong to the provisioner (`infra/nats/jetstream/setup_streams.sh`,
§5): the response streams use interest retention, file storage and a 24h max age;
`ENTITY_EVENTS` and `RUN_EVENTS` use interest retention, file storage, a 30-day max age
and a 2-minute duplicate window. The subscriber never creates, updates or deletes a
stream. On startup it checks all four streams with `STREAM.INFO`:

- Missing: refuses to start and logs which stream is missing and how to provision it
  (run `setup_streams.sh` against the broker, for example by restarting the NATS
  deployment that runs it).
- Wrong subject or workqueue retention: refuses to start (acknowledging would delete
  messages other readers need).
- Other differences: logs the mismatch and leaves the stream unchanged.

It creates or updates only its own consumers, preserving existing delivery subjects
and acknowledgment positions, and sets the configurable acknowledgment window.

Responses published while the logger is offline are replayed within the 24h max age;
entity and run events within 30 days.
Acknowledgment follows stdout handoff, **not confirmation of an InfluxDB write**.
Crashes or exhausted Telegraf buffers can still lose data, and redelivery can produce
duplicates. Core command requests, health, and driver telemetry remain live-only.

`LOGGER_REPLICAS` controls Compose scaling; all replicas share queue groups.
Healthchecks query the durable acknowledgment windows using the configured TLS
settings, and the existing autoheal service restarts unhealthy replicas.
The separate `nats-stream-init` service is no longer required; stream checks and
consumer setup run in the subscriber. `/nats-init.sh` remains available inside the
image to run the same checks manually. With multiple replicas, health means cover each replica's samples;
queries should combine them by machine as in the upstream configuration.

Decryption failures are logged without payloads or keys. Responses are negatively
acknowledged with a five-second delay (at most five deliveries); malformed JSON or
schema errors terminate delivery. A plaintext payload while the logger has a key is
rejected (spec §13.4): logged and terminated, never retried; so is a sealed payload while
the logger has no key. Core messages cannot be replayed. NATS pending
queues and the Python queue are bounded; slow-consumer errors are logged. Telegraf
restarts a failed subscriber after ten seconds.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `INFLUXDB_URL` | `http://localhost:8181` | InfluxDB 3 Core URL |
| `INFLUXDB_TOKEN` | — | Auth token |
| `INFLUXDB_DATABASE` | `puda` | Target database (written as `bucket` in `outputs.influxdb_v2`) |
| `INFLUXDB_ORGANIZATION` | `bears` | Organization name for `outputs.influxdb_v2` |
| `LOGGER_REPLICAS` | `1` | Logger replicas sharing NATS queue groups |
| `JS_MAX_ACK_PENDING` | `20000` | Maximum outstanding response acknowledgments |
| `NATS_SERVERS` | — | Comma-separated NATS server URLs |
| `PUDA_NATS_CA` | unset | Optional TLS CA file path; requires the key file variable too |
| `PUDA_E2E_KEY_FILE` | unset | Optional shared PUDA key file path; requires the CA variable too |

There is no E2EE boolean. If both optional variables are unset or empty, use
`nats://` URLs and plaintext payloads. If both are set, use `tls://` URLs and
encrypted payloads. Setting only one, mixing URL schemes, or supplying missing or
invalid files fails startup. Encryption never silently falls back to plaintext.

The logger pins PUDA SDK `0.2.0rc5` (Edge Protocol 1.0) and reuses its framing,
subject authentication, and keyring functions. It polls `E2E_KEYRING/current`
every two seconds and refreshes again on a decryption failure. The shared key file
must be writable so rotated keys persist across restarts. Its runtime directory
must also be writable for the SDK's `.id` metadata. Give the logger its own copy
of the lab key file.

## Running

### Docker Compose

```bash
cp .env.example .env   # edit with your values
docker compose up -d --build   # first run, or after Dockerfile/entrypoint changes
```

The same Compose file supports both modes. For plaintext, leave both optional
variables unset; no certificate or key files are needed.

For E2EE, set `.env` to your TLS broker URLs and the **local machine paths** of the
broker CA and a copy of the shared lab key:

```dotenv
NATS_SERVERS=tls://your-broker:4222
PUDA_NATS_CA=/path/to/ca.pem
PUDA_E2E_KEY_FILE=/path/to/e2e.key
```

The key file contains `encrypt=<base64-encoded 32-byte key>`. Restrict its permissions
to the service user (for example, `chmod 600 /path/to/e2e.key`). Then run:

```bash
docker compose up -d --build
```

Compose mounts the CA read-only and the key file writable, and automatically
replaces the environment values with the corresponding container paths. Key
rotation updates the local key file in place. The SDK's `.id` metadata stays in
the container; this logger does not use it for registration. Missing source paths
fail instead of being created as directories. For plaintext mode, Compose uses
unused `/dev/null` mounts and passes empty environment values.

**Config changes:** `telegraf.conf.template` is mounted into the container. After editing it, restart without rebuilding:

```bash
docker compose restart influxdb-logger
```

### Local (without Docker)

Install Python 3.11+, `uv`, and Telegraf. Run `uv sync --frozen`, export your
environment variables, and configure Telegraf's `inputs.execd.command` with the
absolute paths to `.venv/bin/python` and `subscriber.py`. Use `signal = "none"`
and `data_format = "influx"`. Render the InfluxDB environment placeholders in the
template with `envsubst`, then run Telegraf with that configuration. For E2EE,
use the same local CA and key file paths as in the Docker setup.

To inspect the subscriber's line protocol directly:

```bash
NATS_SERVERS=nats://localhost:4222 uv run python subscriber.py
```

## Upgrading to 0.2.x

This is a breaking release for Edge Protocol 1.0; there is no backward compatibility.

- **Stream ownership:** the logger no longer forces limits retention or a max age on
  `RESPONSE_QUEUE`/`RESPONSE_IMMEDIATE`. Provision them with `setup_streams.sh`;
  existing limits streams are left as they are, with a logged mismatch.
- **Removed `JS_RESPONSE_MAX_AGE`:** retention age comes from provisioning (24h).
  Delete the variable from `.env`.
- **`protocol_version` tag:** `commands` rows carry `header.protocol_version`; a
  command or response without it is dropped.
- **Dropped `cmd_version`:** the 1.0 envelope has no `header.version` or
  `command.version`, so nothing is recorded for them.
- **Dropped legacy telemetry:** flattened `tlm.health`/`tlm.stream.*` messages without
  the `{timestamp, data}` wrapper are dropped. Stream `data` no longer includes the
  timestamp. Upgrade edges to SDK `0.1.0rc1`+.

## Development and tests

```bash
uv sync --frozen
uv run --group dev pytest -q
docker build -t puda-influxdb-e2ee-test:local .
RUN_DOCKER_TESTS=1 uv run pytest -q test/test_integration.py
```

Unit tests cover what is specific to this logger: the line protocol it writes
(golden lines, escaping, point identity for de-duplication and "first start
wins"), acknowledging only after the stdout handoff, and configuration.
`test_telegraf_output.py` runs only when a `telegraf` binary is on `PATH`.
Storage, validation, delivery, E2EE and stream behaviour shared by all loggers
is tested by [the contract suite](../../contract/README.md), which parses this
subscriber's real output.

Docker tests (opt-in, `RUN_DOCKER_TESTS=1`) create isolated NATS and logger
containers, disposable TLS/key files, and a local Influx-compatible HTTP test
endpoint. They cover the Compose/Telegraf deployment: Telegraf buffering during an
output outage, NATS reconnection and subscriber restarts. They remove their
containers afterwards. Requires Docker and OpenSSL.

`scripts/publish-samples.sh` publishes sample commands and telemetry to a test
broker by hand.

Docker and local development both install from `pyproject.toml` and `uv.lock`.
The Docker build uses `uv sync --frozen --no-dev`. After changing dependencies,
update the lockfile:

```bash
uv lock
```
