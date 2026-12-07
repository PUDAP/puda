-- Initialization script for PostgreSQL database
-- This file is automatically executed when the database is first created.
-- The logger applies the same schema to existing databases at startup
-- (SCHEMA_MIGRATIONS in logger/db_client.py).
--
-- Times: every event time is stored twice. <name>_ns BIGINT keeps the exact
-- nanoseconds since the Unix epoch (UTC) from the payload; keys, indexes and
-- ordering use it. <name> TIMESTAMP is the same instant truncated to
-- microseconds (PostgreSQL's precision), for date functions and reading.

-- 1. THE RUN TABLE
CREATE TABLE IF NOT EXISTS run (
    run_id TEXT PRIMARY KEY,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 2. THE COMMAND_LOG TABLE
-- Logs queued commands and all command responses seen on NATS
CREATE TABLE IF NOT EXISTS command_log (
    command_log_id SERIAL PRIMARY KEY,
    run_id TEXT REFERENCES run(run_id) ON DELETE CASCADE,
    step_number INTEGER,
    command_name TEXT,
    protocol_version TEXT NOT NULL,  -- header.protocol_version (PUDA Edge Protocol, e.g. '1.0')
    command_id TEXT,                 -- optional header.command_id (UUID, erratum E-11); NULL when absent
    message_type TEXT,               -- 'command' or 'response'
    payload JSONB,
    machine_id TEXT,
    command_type TEXT CHECK (command_type IN ('queue', 'immediate')),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,  -- header.timestamp (microseconds)
    created_at_ns BIGINT NOT NULL    -- header.timestamp (exact nanoseconds)
);

-- Create indexes for efficient querying
CREATE INDEX IF NOT EXISTS idx_command_log_machine_id ON command_log(machine_id);
CREATE INDEX IF NOT EXISTS idx_command_log_run_id ON command_log(run_id);
CREATE INDEX IF NOT EXISTS idx_command_log_step_number ON command_log(step_number);
CREATE INDEX IF NOT EXISTS idx_command_log_created_at_ns ON command_log(created_at_ns);
CREATE INDEX IF NOT EXISTS idx_command_log_command_id ON command_log(command_id);

-- 3. TELEMETRY (Edge Protocol 1.0 §12), from puda.*.tlm.health and
-- puda.*.tlm.stream.<name> (core NATS, best effort). Append-only.
CREATE TABLE IF NOT EXISTS telemetry (
    telemetry_id BIGSERIAL PRIMARY KEY,
    event_id TEXT NOT NULL,          -- SHA-256 of subject + NUL + payload: a content fingerprint, not unique
    event_ns BIGINT NOT NULL,        -- wrapper timestamp (exact nanoseconds)
    event_time TIMESTAMP NOT NULL,   -- wrapper timestamp (microseconds)
    received_ns BIGINT NOT NULL,     -- logger receive time
    subject TEXT NOT NULL,
    machine_id TEXT NOT NULL,
    msg_type TEXT NOT NULL CHECK (msg_type IN ('telemetry', 'telemetry_stream')),
    topic TEXT NOT NULL,             -- subject after puda.<machine_id>.tlm.
    stream TEXT NOT NULL,            -- 'health', or the stream name
    data JSONB NOT NULL,             -- the wrapper's data object, unwrapped once
    raw_json TEXT NOT NULL           -- the decrypted payload, unchanged
);

CREATE INDEX IF NOT EXISTS idx_telemetry_machine_stream ON telemetry(machine_id, stream, event_ns);

-- 4. ENTITY EVENTS (Edge Protocol 1.0 §12.1), append-only
-- Registry versions from puda.entity.add; the highest version is current.
CREATE TABLE IF NOT EXISTS entity (
    entity_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    kind TEXT NOT NULL,
    label TEXT,
    attributes JSONB NOT NULL,
    username TEXT,
    created_at TIMESTAMP NOT NULL,
    created_at_ns BIGINT NOT NULL,
    PRIMARY KEY (entity_id, version)
);

-- Links from puda.entity.link. A row with retracts set cancels the link it names
-- (no FK on retracts: events can arrive out of order).
CREATE TABLE IF NOT EXISTS entity_link (
    link_id UUID PRIMARY KEY,
    entity_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('input', 'output', 'subject', 'context')),
    run_id TEXT NOT NULL REFERENCES run(run_id),
    machine_id TEXT,
    command_id TEXT,
    source TEXT NOT NULL CHECK (source IN ('cli', 'edge', 'external')),
    username TEXT,
    retracts UUID,
    linked_at TIMESTAMP NOT NULL,
    linked_at_ns BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entity_link_entity_ns ON entity_link(entity_id, linked_at_ns);
CREATE INDEX IF NOT EXISTS idx_entity_link_run ON entity_link(run_id);

-- 5. RUN EVENTS (Edge Protocol 1.0 §12.2), from RUN_EVENTS
-- puda.run.start fills in the run row (the first received start wins; a row may
-- exist first as a bare placeholder, since events can arrive in any order).
ALTER TABLE run ADD COLUMN IF NOT EXISTS started_at TIMESTAMP;
ALTER TABLE run ADD COLUMN IF NOT EXISTS started_at_ns BIGINT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS username TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS user_id TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS steps TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS project_id TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS project_name TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS project_description TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS protocol_id TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS protocol_description TEXT;
ALTER TABLE run ADD COLUMN IF NOT EXISTS protocol_sha256 TEXT;
CREATE INDEX IF NOT EXISTS idx_run_protocol_sha256 ON run(protocol_sha256);

-- Exact protocol command lists, stored once per sha256 (SHA-256 of the UTF-8
-- bytes of commands_json, verified by the logger). TEXT keeps the exact bytes.
CREATE TABLE IF NOT EXISTS protocol (
    sha256 TEXT PRIMARY KEY,
    commands_json TEXT NOT NULL,
    first_seen TIMESTAMP NOT NULL,
    first_seen_ns BIGINT NOT NULL
);

-- Notes from puda.run.note.
CREATE TABLE IF NOT EXISTS run_note (
    note_id UUID PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES run(run_id),
    noted_at TIMESTAMP NOT NULL,
    noted_at_ns BIGINT NOT NULL,
    username TEXT NOT NULL,
    user_id TEXT NOT NULL,
    text TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_run_note_run_ns ON run_note(run_id, noted_at_ns);

-- Ends from puda.run.end, one row per (run_id, ended_at_ns): the reused "manual"
-- run ID keeps every session's end, even two ends less than a microsecond apart.
CREATE TABLE IF NOT EXISTS run_end (
    run_id TEXT NOT NULL REFERENCES run(run_id),
    ended_at TIMESTAMP NOT NULL,
    ended_at_ns BIGINT NOT NULL,
    username TEXT NOT NULL,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'aborted')),
    error TEXT,
    last_step BIGINT,
    PRIMARY KEY (run_id, ended_at_ns)
);
