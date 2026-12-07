-- Entity events (Edge Protocol 1.0 §12.1). Append-only; redelivered or
-- re-published events repeat the sorting key and ReplacingMergeTree removes them
-- at merge time, so queries use FINAL (or argMax). Existing volumes do not
-- rerun init scripts: run this file once with clickhouse-client --multiquery.

CREATE TABLE IF NOT EXISTS puda.entity_links
(
    link_id UUID,
    linked_at DateTime64(9, 'UTC'),
    entity_id String,
    role LowCardinality(String),
    run_id String,
    machine_id LowCardinality(String) DEFAULT '',
    command_id String DEFAULT '',
    source LowCardinality(String),
    username String DEFAULT '',
    retracts String DEFAULT '',
    INDEX idx_run run_id TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree
ORDER BY (entity_id, linked_at, link_id);

CREATE TABLE IF NOT EXISTS puda.entities
(
    entity_id String,
    version UInt32,
    kind LowCardinality(String),
    label String DEFAULT '',
    attributes String CODEC(ZSTD(3)),
    username String DEFAULT '',
    created_at DateTime64(9, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (entity_id, version);
