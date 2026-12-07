-- Run events (Edge Protocol 1.0 §12.2) from RUN_EVENTS: puda.run.start,
-- puda.run.note and puda.run.end. Append-only; redelivered or re-published
-- events repeat the sorting key and ReplacingMergeTree removes them at merge
-- time, so queries use FINAL (or argMin/argMax). Existing volumes do not rerun
-- init scripts: run this file once with clickhouse-client --multiquery.

-- One row per run_id. The run_id "manual" is reused by every manual session:
-- the FIRST RECEIVED start wins on merge, whatever its started_at. received_at
-- is set by the logger when it receives the event (never from the payload);
-- a redelivery is received later, so it never replaces the stored start.
CREATE TABLE IF NOT EXISTS puda.runs
(
    run_id String,
    started_at DateTime64(9, 'UTC'),
    username String,
    user_id String,
    steps Nullable(String),
    project_id String,
    project_name String,
    project_description Nullable(String),
    protocol_id Nullable(String),
    protocol_description Nullable(String),
    protocol_sha256 Nullable(String),
    received_at DateTime64(9, 'UTC'),
    keep_rank UInt64 MATERIALIZED toUInt64(9223372036854775807 - toUnixTimestamp64Nano(received_at)),
    INDEX idx_protocol_sha256 protocol_sha256 TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree(keep_rank)
ORDER BY run_id;

-- Exact protocol command lists, stored once per sha256 (SHA-256 of the UTF-8
-- bytes of commands_json, verified by the logger). first_seen is the
-- started_at of the earliest run that carried it.
CREATE TABLE IF NOT EXISTS puda.protocols
(
    sha256 String,
    commands_json String CODEC(ZSTD(3)),
    first_seen DateTime64(9, 'UTC'),
    keep_rank UInt64 MATERIALIZED toUInt64(9223372036854775807 - toUnixTimestamp64Nano(first_seen))
)
ENGINE = ReplacingMergeTree(keep_rank)
ORDER BY sha256;

CREATE TABLE IF NOT EXISTS puda.run_notes
(
    note_id UUID,
    run_id String,
    noted_at DateTime64(9, 'UTC'),
    username String,
    user_id String,
    text String
)
ENGINE = ReplacingMergeTree
ORDER BY (run_id, noted_at, note_id);

-- One row per (run_id, ended_at): every manual session's end is kept.
CREATE TABLE IF NOT EXISTS puda.run_ends
(
    run_id String,
    ended_at DateTime64(9, 'UTC'),
    username String,
    user_id String,
    status LowCardinality(String),
    error Nullable(String),
    last_step Nullable(Int64)
)
ENGINE = ReplacingMergeTree
ORDER BY (run_id, ended_at);
