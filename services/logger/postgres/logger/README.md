# postgres-logger

Logs queued commands and all command responses seen on NATS to PostgreSQL.

Requires PUDA Edge Protocol 1.0 (puda SDK 0.1.0rc1+, CLI 0.2.0-rc1+). Messages without a
supported `header.protocol_version` (major `1`) are rejected and not stored.

## Overview

The logger subscribes to:
- `puda.*.cmd.response.queue` and `puda.*.cmd.response.immediate` (durable consumers, explicit acks)
- `puda.*.cmd.queue` on core NATS, in the queue group `puda_logger_postgres_commands`, so replicas
  store each command once. `COMMAND_QUEUE` is a work queue and is never consumed. Core NATS has no
  redelivery: a command that arrives while the logger is down, or that cannot be stored, is skipped
  (logged); its response is still recorded.

It stores both in `command_log`, told apart by `message_type`. Each row's run is created in `run`
on first use (`command_log.run_id` references it).

### `command_log` table

| Column | Type | Source |
|---|---|---|
| `command_log_id` | `SERIAL` PK | generated |
| `run_id` | `TEXT` FK `run(run_id)` | `header.run_id`; `NULL` for the empty run ID of pause/resume/reset |
| `step_number` | `INTEGER` | `command.step_number` |
| `command_name` | `TEXT` | `command.name` |
| `protocol_version` | `TEXT NOT NULL` | `header.protocol_version` |
| `command_id` | `TEXT` (nullable, indexed) | `header.command_id` (UUID, Edge Protocol 1.0 erratum E-11); `NULL` when absent |
| `message_type` | `TEXT` | `header.message_type`: `command` or `response` (`NULL` on rows written before it was added) |
| `payload` | `JSONB` | full envelope |
| `machine_id` | `TEXT` | `header.machine_id` |
| `command_type` | `TEXT` (`queue`/`immediate`) | queued command or immediate command |
| `created_at` | `TIMESTAMP NOT NULL` | `header.timestamp` |

Clients set `header.command_id` on queued commands and edges echo it in the response, so rows for a
command and its response can be joined exactly on `command_id` (`idx_command_log_command_id`).
Messages without `command_id` (older clients/edges, immediate commands) are still stored with
`command_id = NULL`; never rely on it being present. A malformed value (not a string, empty, or not 1-128 printable ASCII characters without spaces) is ignored with a warning and the message is still stored, with `NULL`.

### Schema migrations

`../server/init.sql` only runs when the database is first created. On startup, before subscribing or
inserting, the logger applies additive, idempotent migrations (`SCHEMA_MIGRATIONS` in `db_client.py`)
so existing databases are upgraded in place; no table is dropped or rewritten:

```sql
ALTER TABLE command_log ADD COLUMN IF NOT EXISTS command_id TEXT;
CREATE INDEX IF NOT EXISTS idx_command_log_command_id ON command_log(command_id);
ALTER TABLE command_log ADD COLUMN IF NOT EXISTS message_type TEXT;
```

The logger's database user must own `command_log` (or have `ALTER`/`CREATE` rights) for this; otherwise
run the two statements once as the owner. Building the index briefly blocks writes on a large table.

Note: It never subscribes to `puda.*.cmd.immediate`, `cmd.ping` or `update` subjects; immediate commands are recorded from `RESPONSE_IMMEDIATE`.

The `RESPONSE_QUEUE` and `RESPONSE_IMMEDIATE` streams belong to the provisioner (`infra/nats/jetstream/setup_streams.sh`). The logger only checks them (`STREAM.INFO`) and never creates, updates or deletes a stream; startup fails if one is missing. It uses one durable consumer per stream (`logger_resp_queue`, `logger_resp_immediate`) with explicit acks, so interest retention keeps messages while the logger is down (up to the 24 h `max_age`). Failed decrypts or database inserts are redelivered; invalid envelopes are terminated.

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

- Both `PUDA_NATS_CA` and `PUDA_E2E_KEY_FILE` unset: plaintext, all `NATS_SERVERS` must be `nats://`.
- Both set: TLS + encrypted payloads, all `NATS_SERVERS` must be `tls://` (e.g. the pudadev broker). Plaintext payloads are refused.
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

Unit tests mock NATS and PostgreSQL:

```bash
uv run --group dev pytest -q
```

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
- **Indexed queries**: Database tables include indexes for efficient querying by machine_id, run_id, and timestamps
