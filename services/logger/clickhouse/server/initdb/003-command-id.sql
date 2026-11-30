-- Edge Protocol 1.0 erratum E-11: header.command_id joins a queued command
-- row to its response row. Additive and idempotent: a no-op on a fresh volume
-- (002 already creates the column), and operators run it with clickhouse-client --multiquery
-- on an existing volume. Existing rows and
-- tables are kept unchanged.
ALTER TABLE puda.command_logs
    ADD COLUMN IF NOT EXISTS command_id String DEFAULT '' AFTER protocol_version;
