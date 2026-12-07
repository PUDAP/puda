# Edge Protocol 1.0 schema (fresh database)

Logger 1.0 speaks PUDA Edge Protocol 1.0 only and has no migration path from
the 0.1.x release line (CLI 0.1.x, SDK 0.0.x). `initdb/002-split-events.sql` creates the 1.0 schema, `puda.command_logs`
(with `protocol_version`) and `puda.telemetry`, on a **new** data volume. The
legacy `puda.events` table and the history backfill converter were removed.

- Existing volumes do not rerun init scripts, and `CREATE TABLE IF NOT EXISTS`
  does not alter a pre-1.0 `command_logs`. The logger's `--healthcheck`/startup
  check fails against such a table (missing `protocol_version`).
- To upgrade: stop every old logger replica, keep the old volume (or database)
  as read-only history, and start ClickHouse on a fresh volume, or create a new
  database from `002-split-events.sql` and set `CLICKHOUSE_DATABASE`. Then grant
  the writer `INSERT, SELECT` on both tables (see [README](README.md)).
- Old rows are not converted. Pre-1.0 telemetry (flattened) and commands
  (`header.version`/`command.version`) are not valid 1.0 messages; query the old
  history separately if needed.
- Never delete volumes to upgrade; back up before switching.

## Adding `command_id` (Edge Protocol 1.0 erratum E-11)

`command_logs.command_id` (`String DEFAULT ''`) stores the optional
`header.command_id` of queued commands and their responses. New volumes get it
from `002-split-events.sql`. Existing 1.0 volumes do not rerun init scripts, so
run `002-split-events.sql` once before starting the new logger. Its `CREATE TABLE
IF NOT EXISTS` statements do nothing there, and its final `ALTER TABLE ... ADD
COLUMN IF NOT EXISTS` adds the column:

```sh
docker compose exec -T clickhouse sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --multiquery' < initdb/002-split-events.sql
```

It is idempotent and changes nothing else; existing rows keep
their data and read `command_id = ''`. The logger's `--healthcheck`/startup check
fails until the column exists (it does not alter the schema itself; the writer
needs only `INSERT, SELECT`). Native ingestion views created before the
migration keep inserting `''`; recreate them from the current
`native_sql.py` to populate `command_id`.

## Adding the entity tables (Edge Protocol 1.0 §12.1)

New volumes get `puda.entity_links` and `puda.entities` from
`initdb/003-entities.sql`. On an existing volume run it once (idempotent,
`CREATE TABLE IF NOT EXISTS` only) before starting the new logger, whose
startup check fails until both tables exist, and grant the writer
`INSERT, SELECT` on them (see [README](README.md)):

```sh
docker compose exec -T clickhouse sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --multiquery' < initdb/003-entities.sql
```

## Adding the run tables (Edge Protocol 1.0 §12.2)

New volumes get `puda.runs`, `puda.protocols`, `puda.run_notes` and
`puda.run_ends` from `initdb/004-runs.sql`. On an existing volume run it once
(idempotent, `CREATE TABLE IF NOT EXISTS` only) before starting the new logger,
whose startup check fails until all four tables exist, and grant the writer
`INSERT, SELECT` on them (see [README](README.md)). Make sure `RUN_EVENTS` is
provisioned (`infra/nats/jetstream/setup_streams.sh`); a missing stream is
created by the logger with the same settings and a warning.

```sh
docker compose exec -T clickhouse sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --multiquery' < initdb/004-runs.sql
```
