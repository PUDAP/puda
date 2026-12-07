# postgres-logger

Logs queued commands, all command responses, telemetry, entity events and run events seen on NATS to PostgreSQL.

Requires PUDA Edge Protocol 1.0 (puda SDK 0.1.0rc1+, CLI 0.2.0-rc1+). Every command and response
must carry `header.protocol_version` as `MAJOR.MINOR`; one without it is logged and dropped
(terminated). Any major is stored, so an edge's refusal of another major's command (§8.4) is kept.

## Overview

The logger subscribes to:
- `puda.*.cmd.response.queue` and `puda.*.cmd.response.immediate` (durable consumers, explicit acks)
- `puda.entity.link` and `puda.entity.add` on `ENTITY_EVENTS` (durable consumer, explicit acks; see
  [Entity events](#entity-events))
- `puda.run.start`, `puda.run.note` and `puda.run.end` on `RUN_EVENTS` (durable consumer, explicit acks;
  see [Run events](#run-events))
- `puda.*.cmd.queue` on core NATS, in the queue group `puda_logger_postgres_commands`, so replicas
  store each command once. `COMMAND_QUEUE` is a work queue and is never consumed. Core NATS has no
  redelivery: a command that arrives while the logger is down, or that cannot be stored, is skipped
  (logged); its response is still recorded.
- `puda.*.tlm.health` and `puda.*.tlm.stream.>` on core NATS, in the queue groups
  `puda_logger_postgres_telemetry` and `puda_logger_postgres_telemetry_stream` (see
  [Telemetry](#telemetry)). Like the other loggers, telemetry is a live, best-effort tap.

Commands and responses go to `command_log`, told apart by `message_type`. Each row's run is created
in `run` on first use (`command_log.run_id` references it).

### Timestamps

Every event time is stored twice: `<name>_ns BIGINT` holds the exact nanoseconds since the Unix
epoch (UTC) from the payload, and `<name> TIMESTAMP` the same instant truncated to microseconds
(PostgreSQL's precision) for date functions. Keys, indexes and ordering use the `_ns` column, so
events less than a microsecond apart stay distinct (for example two ends of the reused `manual`
run). Convert for display with `to_timestamp(x_ns / 1e9)` or read the `TIMESTAMP` column.

### `command_log` table

| Column | Type | Source |
|---|---|---|
| `command_log_id` | `SERIAL` PK | generated |
| `run_id` | `TEXT` FK `run(run_id)` | `header.run_id`; `NULL` for the empty run ID of pause/resume/reset |
| `step_number` | `INTEGER` | `command.step_number` |
| `command_name` | `TEXT` | `command.name` |
| `protocol_version` | `TEXT NOT NULL` | `header.protocol_version` |
| `command_id` | `TEXT` (nullable, indexed) | `header.command_id` (UUID, Edge Protocol 1.0 erratum E-11); `NULL` when absent |
| `message_type` | `TEXT` | `command` (`puda.*.cmd.queue`) or `response` (`puda.*.cmd.response.*`); `NULL` on rows written before it was added |
| `payload` | `JSONB` | full envelope, as received (decrypted) |
| `machine_id` | `TEXT` | `header.machine_id` |
| `command_type` | `TEXT` (`queue`/`immediate`) | queued command or immediate command |
| `created_at` | `TIMESTAMP NOT NULL` | `header.timestamp` (microseconds, UTC) |
| `created_at_ns` | `BIGINT NOT NULL` | `header.timestamp` (exact nanoseconds); `idx_command_log_created_at_ns` |

Clients set `header.command_id` on queued commands and edges echo it in the response, so rows for a
command and its response can be joined exactly on `command_id` (`idx_command_log_command_id`).
Messages without `command_id` (older clients/edges, immediate commands) are still stored with
`command_id = NULL`; never rely on it being present. A malformed value (not a string, empty, or not 1-128 printable ASCII characters without spaces) is ignored with a warning and the message is still stored, with `NULL`.

### Telemetry

`telemetry` has one row per sample, like ClickHouse's `telemetry` table. A sample must use the
`{timestamp, data: {...}}` wrapper (§12); anything else is logged and skipped. Core NATS has no
redelivery: a sample that arrives while the logger is down, or that cannot be stored, is lost.

| Column | Type | Source |
|---|---|---|
| `telemetry_id` | `BIGSERIAL` PK | generated |
| `event_id` | `TEXT` | SHA-256 of subject + NUL + payload (a content fingerprint, not unique) |
| `event_ns`, `event_time` | `BIGINT`, `TIMESTAMP` | wrapper `timestamp` (ns, and µs) |
| `received_ns` | `BIGINT` | logger receive time |
| `subject` | `TEXT` | NATS subject |
| `machine_id` | `TEXT` | second subject token |
| `msg_type` | `TEXT` | `telemetry` (health) or `telemetry_stream` |
| `topic` | `TEXT` | subject after `puda.<machine_id>.tlm.` (`health`, `stream.<name>`) |
| `stream` | `TEXT` | `health`, or the stream name |
| `data` | `JSONB` | the wrapper's `data` object, unwrapped once |
| `raw_json` | `TEXT` | the decrypted payload, unchanged |

Index: `idx_telemetry_machine_stream (machine_id, stream, event_ns)`.

```sql
SELECT event_time, (data ->> 'cpu')::float AS cpu, data ->> 'status' AS status
FROM telemetry WHERE machine_id = 'first' AND stream = 'health'
ORDER BY event_ns DESC LIMIT 10;
```

### Entity events

Entity events (Edge Protocol 1.0 §12.1) are read from `ENTITY_EVENTS` by the durable consumer
`logger_entity_events` (filter `puda.entity.*`). Payloads are opened like responses (E2E, subject as AAD)
and checked against the contract (required keys, entity ID pattern, enums, UUIDs, timestamps, `puda:`
for registry versions). Invalid payloads are terminated and not stored; failed decrypts and inserts are
redelivered; a message is acked after its insert commits. Both tables are append-only, and repeats are
ignored with `ON CONFLICT DO NOTHING`.

`entity_link` (from `puda.entity.link`, de-duplicated on `link_id`):

| Column | Type | Source |
|---|---|---|
| `link_id` | `UUID` PK | `link_id` |
| `entity_id` | `TEXT NOT NULL` | `entity_id` (`prefix:value`) |
| `role` | `TEXT NOT NULL` (`input`/`output`/`subject`/`context`) | `role` |
| `run_id` | `TEXT NOT NULL` FK `run(run_id)` | `run_id`; the run is created on first use, as for `command_log` |
| `machine_id`, `command_id` | `TEXT` | optional scope |
| `source` | `TEXT NOT NULL` (`cli`/`edge`/`external`) | `source` |
| `username` | `TEXT` | `username` |
| `retracts` | `UUID` (no FK: events can arrive out of order) | `link_id` of the link this row cancels |
| `linked_at`, `linked_at_ns` | `TIMESTAMP`, `BIGINT` | `linked_at` (µs and exact ns, UTC) |

Indexes: `idx_entity_link_entity_ns (entity_id, linked_at_ns)`, `idx_entity_link_run (run_id)`.

`entity` (from `puda.entity.add`, de-duplicated on `(entity_id, version)`; the highest version is current):
`entity_id TEXT`, `version INTEGER`, `kind TEXT`, `label TEXT`, `attributes JSONB`, `username TEXT`,
`created_at TIMESTAMP`, `created_at_ns BIGINT`, primary key `(entity_id, version)`.

Active links of an entity (not retractions, and not retracted):

```sql
SELECT l.*
FROM entity_link l
WHERE l.entity_id = 'puda:S-0412'
  AND l.retracts IS NULL
  AND NOT EXISTS (SELECT 1 FROM entity_link r WHERE r.retracts = l.link_id)
ORDER BY l.linked_at_ns;
```

### Run events

Run events (Edge Protocol 1.0 §12.2) are read from `RUN_EVENTS` by the durable consumer
`logger_run_events` (filter `puda.run.*`), opened like responses (E2E, subject as AAD) and checked
against the contract: exactly the contract's keys (no extra keys) at every level, UTC timestamps, a
non-empty `run_id`, a lowercase UUIDv7 `note_id`, non-empty note `text`, `status` one of
`completed`/`failed`/`aborted`, `last_step` an integer or null, and a `protocol` object or null
(manual runs). For a protocol, the logger recomputes SHA-256 over the UTF-8 bytes of `commands_json`
and terminates the message without storing anything if it differs from `sha256`. Like entity events,
invalid payloads are terminated, failed decrypts and inserts are redelivered, and a message is acked
after its insert commits. Events are accepted in any order: a note or end that arrives first creates
the bare `run` row (as `command_log` does), and the start fills it in later.

`run` (existing table; one row per run ID). `puda.run.start` fills these nullable columns. The first
received start wins: once `started_at_ns` is set, later starts for the same `run_id` (redeliveries, or the
`manual` run ID reused by every manual session) change nothing.

| Column | Type | Source |
|---|---|---|
| `run_id` | `TEXT` PK | `run_id` (`manual` for manual sessions) |
| `created_at` | `TIMESTAMP` | first time the logger saw the run |
| `started_at`, `started_at_ns` | `TIMESTAMP`, `BIGINT` | `started_at` (µs and exact ns; `NULL` until a start arrives) |
| `username`, `user_id` | `TEXT` | who started the run |
| `steps` | `TEXT` | `steps` (`NULL` if all) |
| `project_id`, `project_name`, `project_description` | `TEXT` | `project` |
| `protocol_id`, `protocol_description`, `protocol_sha256` | `TEXT` | `protocol` (`NULL` for manual runs); `idx_run_protocol_sha256` |

`protocol` (one row per `sha256`, `ON CONFLICT DO NOTHING`): `sha256 TEXT` PK, `commands_json TEXT`
(the exact command list as published, so its hash still verifies), `first_seen TIMESTAMP` and
`first_seen_ns BIGINT` (the `started_at` of the first stored run that carried it).

`run_note` (from `puda.run.note`, de-duplicated on `note_id`): `note_id UUID` PK, `run_id TEXT` FK
`run(run_id)`, `noted_at TIMESTAMP`, `noted_at_ns BIGINT`, `username TEXT`, `user_id TEXT`,
`text TEXT`; index `idx_run_note_run_ns (run_id, noted_at_ns)`.

`run_end` (from `puda.run.end`, primary key `(run_id, ended_at_ns)`, so every manual session's end is
kept, even two ends less than a microsecond apart): `run_id TEXT` FK `run(run_id)`,
`ended_at TIMESTAMP`, `ended_at_ns BIGINT`, `username TEXT`, `user_id TEXT`, `status TEXT`
(`completed`/`failed`/`aborted`), `error TEXT`, `last_step BIGINT`.

Everything about run X: its start, exact protocol commands, notes, ends and command log:

```sql
SELECT r.*, p.commands_json
FROM run r LEFT JOIN protocol p ON p.sha256 = r.protocol_sha256
WHERE r.run_id = 'run-1';

SELECT noted_at, username, user_id, text FROM run_note WHERE run_id = 'run-1' ORDER BY noted_at_ns;

SELECT ended_at, ended_at_ns, status, error, last_step, username, user_id
FROM run_end WHERE run_id = 'run-1' ORDER BY ended_at_ns;

SELECT created_at, machine_id, message_type, command_type, step_number, command_name, command_id,
       payload -> 'response' ->> 'status' AS status
FROM command_log WHERE run_id = 'run-1' ORDER BY created_at_ns, command_log_id;
```

All runs of these exact commands (one protocol `sha256`), with how each last ended:

```sql
SELECT r.run_id, r.started_at, r.username, r.project_name, r.protocol_id,
       e.status, e.ended_at, e.last_step, e.error
FROM run r
LEFT JOIN LATERAL (
    SELECT * FROM run_end WHERE run_end.run_id = r.run_id ORDER BY ended_at_ns DESC LIMIT 1
) e ON true
WHERE r.protocol_sha256 = '<64 lowercase hex characters>'
ORDER BY r.started_at_ns;
```

### Schema migrations

`../server/init.sql` only runs when the database is first created. On startup, before subscribing or
inserting, the logger applies idempotent migrations (`SCHEMA_MIGRATIONS` in `db_client.py`) that bring
an existing database to the same schema as `init.sql` (the contract suite checks they match); no row is
deleted:

```sql
ALTER TABLE command_log ADD COLUMN IF NOT EXISTS command_id TEXT;   -- erratum E-11
ALTER TABLE command_log ADD COLUMN IF NOT EXISTS message_type TEXT;
-- CREATE TABLE / CREATE INDEX IF NOT EXISTS for telemetry, entity, entity_link, protocol,
-- run_note and run_end, and ALTER TABLE run ADD COLUMN IF NOT EXISTS for the start columns.
-- Nanosecond times, for each <table>.<time> column:
ALTER TABLE run_end ADD COLUMN IF NOT EXISTS ended_at_ns BIGINT;
UPDATE run_end SET ended_at_ns = (EXTRACT(EPOCH FROM ended_at) * 1000000)::BIGINT * 1000
WHERE ended_at_ns IS NULL AND ended_at IS NOT NULL;
ALTER TABLE run_end ALTER COLUMN ended_at_ns SET NOT NULL;
-- then the indexes move to the _ns columns, and run_end's primary key becomes (run_id, ended_at_ns).
```

Rows written before the upgrade get `_ns` values filled from their microsecond `TIMESTAMP` (the
original nanoseconds were not stored). The first startup after the upgrade rewrites every row of
`command_log` and the event tables once and briefly blocks writes on them; later startups do nothing.
The logger's database user must own the tables (or have `ALTER`/`CREATE` rights) for this; otherwise
run the statements once as the owner.

Note: It never subscribes to `puda.*.cmd.immediate`, `cmd.ping` or `update` subjects; immediate commands are recorded from `RESPONSE_IMMEDIATE`.

The `RESPONSE_QUEUE`, `RESPONSE_IMMEDIATE`, `ENTITY_EVENTS` and `RUN_EVENTS` streams belong to the provisioner (`infra/nats/jetstream/setup_streams.sh`). The logger only checks them (`STREAM.INFO`) and never creates, updates or deletes a stream; startup fails if one is missing (the error names it and `setup_streams.sh`), lacks its subjects or uses WorkQueue retention (acking would delete messages other readers need). It uses one durable consumer per stream (`logger_resp_queue`, `logger_resp_immediate`, `logger_entity_events`, `logger_run_events`) with explicit acks, so interest retention keeps responses while the logger is down (up to the 24 h `max_age`); `ENTITY_EVENTS` and `RUN_EVENTS` use interest retention too (30-day `max_age`), so nothing is kept while no logger consumer exists. Failed decrypts or database inserts are redelivered; invalid envelopes are terminated.

## Upgrading to 0.2.x

- Breaking: only Edge Protocol 1.0 messages are logged; upgrade edges to puda SDK 0.1.0rc1+ and the CLI to 0.2.0-rc1+.
- `command_log` has a new `protocol_version TEXT NOT NULL` column. `init.sql` only runs on a fresh database, so migrate existing ones:
  `ALTER TABLE command_log ADD COLUMN protocol_version TEXT NOT NULL DEFAULT '0.0'; ALTER TABLE command_log ALTER COLUMN protocol_version DROP DEFAULT;`
- Provision streams with `setup_streams.sh` before starting the logger; it no longer works against an unprovisioned broker.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `NATS_SERVERS` | — | Comma-separated list of NATS server URLs (required) |
| `POSTGRES_HOST` | — | PostgreSQL host (required) |
| `POSTGRES_PORT` | — | PostgreSQL port (required) |
| `POSTGRES_DB` | — | PostgreSQL database name (required) |
| `POSTGRES_USER` | — | PostgreSQL user (required) |
| `POSTGRES_PASSWORD` | — | PostgreSQL password (required) |
| `PUDA_NATS_CA` | unset | TLS CA file for `tls://` servers; requires `PUDA_E2E_KEY_FILE` |
| `PUDA_E2E_KEY_FILE` | unset | Lab payload key file (`encrypt=<base64 32-byte key>`); requires `PUDA_NATS_CA` |

Copy `.env.example` to `.env` and adjust values as needed.

### E2E (TLS + payload encryption)

- Both `PUDA_NATS_CA` and `PUDA_E2E_KEY_FILE` unset: plaintext, all `NATS_SERVERS` must be `nats://`. A sealed payload is rejected (§13.4): logged and dropped (terminated, never retried).
- Both set: TLS + encrypted payloads, all `NATS_SERVERS` must be `tls://` (e.g. the pudadev broker). A plaintext payload is rejected (§13.4): logged and dropped (terminated, never retried).
- Setting only one, mixing URL schemes, or missing/invalid files is a startup error. Encryption never falls back to plaintext.
- Key rotation follows KV `E2E_KEYRING/current` (polled every 2 s and on a decrypt failure); the key file and its directory must be writable so rotated keys persist. Give the logger its own copy of the lab key (`chmod 600`).
- With Docker Compose, set the variables in `.env` to **host** paths; Compose mounts the CA read-only and the key file writable and passes the container paths.

## Running

### Docker Compose

```bash
docker compose up -d
```

The logger uses `network_mode: host` and connects to PostgreSQL via `POSTGRES_HOST` / `POSTGRES_PORT` in `.env`. Start the PostgreSQL server separately from `../server`.

### Local

```bash
pip install .
python main.py
```

### Tests

```bash
uv run --group dev pytest -q
```

Storage, delivery, E2EE, stream and schema-migration behaviour is tested against a real
PostgreSQL by the shared contract suite in [`../../contract`](../../contract/README.md).

## Dev

Building docker image and pushing to ghcr:

```bash
docker compose build
docker push ghcr.io/pudap/postgres-logger:latest
```

## Features

- **Durable subscriptions**: Uses durable consumers to ensure no messages are lost
- **Auto-reconnection**: Automatically reconnects to NATS if connection is lost
- **Error handling**: Gracefully handles parsing errors and continues logging
- **Indexed queries**: Database tables include indexes for efficient querying by machine_id, run_id, entity_id, protocol sha256 and timestamps
