# ClickHouse backend

Requires **PUDA Edge Protocol 1.0**: Python SDK `puda` 0.1.0rc1 or later on the
edges and CLI 0.2.0-rc1 or later. Older edges and clients (CLI 0.1.x, SDK 0.0.x) are not supported.

- [Server](server/README.md): local, authenticated ClickHouse with persistent data.
- [Logger](logger/README.md): independent NATS subscriptions, E2EE rotation, batched inserts.

Start the server first. Configure and start the logger separately only when ready
to connect to your NATS broker. No NATS endpoint or lab credentials are bundled.

## Upgrading to 0.2.x

Breaking release, no backward compatibility:

- Upgrade edges and clients to Edge Protocol 1.0 first (SDK 0.1.0rc1+, CLI 0.2.0-rc1+).
- Schema: `command_logs` gains `protocol_version` (from `header.protocol_version`;
  there is no per-command version). The legacy `puda.events` table and the
  backfill converter are removed. Use a fresh database; see
  [server/MIGRATION.md](server/MIGRATION.md).
- Telemetry must use the `{timestamp, data}` wrapper; flattened messages are dropped.
- Erratum E-11: `command_logs` gains `command_id` (`String DEFAULT ''`, from the
  optional `header.command_id` that clients set on queued commands and edges
  echo in responses), so a command row and its response row join exactly on it.
  Existing databases must run
  [server/initdb/002-split-events.sql](server/initdb/002-split-events.sql) once
  (idempotent; it adds the column) before upgrading the logger (see [server/MIGRATION.md](server/MIGRATION.md)).
- Entity events (§12.1): `puda.entity.link` and `puda.entity.add` are stored in
  `entity_links` and `entities` from `ENTITY_EVENTS`. Existing databases must run
  [server/initdb/003-entities.sql](server/initdb/003-entities.sql) once before
  upgrading the logger.
- Immediate commands are recorded only from `RESPONSE_IMMEDIATE`; the logger never
  subscribes to `cmd.immediate`, `cmd.ping` or `update` subjects.
- Response streams and `ENTITY_EVENTS` belong to the provisioner (`setup_streams.sh`).
  The logger never updates or deletes them; a missing one is created with the
  spec settings and a warning.
