-- Initialization script for SQLite database
-- This file is automatically executed when the database is first created

-- 0. THE PROJECT TABLE
-- Represents a project that can group protocols.
CREATE TABLE IF NOT EXISTS project (
    project_id TEXT PRIMARY KEY,
    name TEXT,
    description TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 1. THE PROTOCOL TABLE (one row per distinct command list)
-- sha256 is the lowercase hex SHA-256 of the UTF-8 bytes of commands, which is
-- exactly the commands_json text published in puda.run.start (Edge Protocol
-- §12.2). Rerunning the same commands reuses the row; any command change is a
-- new row. The protocol label and description belong to each run.
CREATE TABLE IF NOT EXISTS protocol (
    sha256 TEXT PRIMARY KEY,
    commands TEXT NOT NULL, -- JSON array of command requests, as hashed
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP -- first time these commands ran
);

-- 2. THE RUN TABLE (protocol runs and manual runs)
-- Manual runs (puda machine start/run/end) keep the protocol columns NULL.
-- status is NULL for runs recorded before the CLI tracked it.
CREATE TABLE IF NOT EXISTS run (
    run_id TEXT PRIMARY KEY,
    protocol_id TEXT, -- Protocol label from the file at run time
    protocol_sha256 TEXT REFERENCES protocol(sha256),
    protocol_description TEXT,
    username TEXT, -- PUDA login that started the run
    user_id TEXT,
    steps TEXT, -- Requested --steps selector; NULL means the full protocol, not completion
    notes TEXT, -- Append-only UTC-stamped narrative, including verbatim Markdown links
    status TEXT CHECK (status IN ('running', 'completed', 'failed', 'aborted')),
    ended_at TEXT, -- UTC ISO 8601 with nanoseconds; the latest end for a reused manual run ID
    error TEXT, -- Why the run failed or was aborted
    last_step INTEGER, -- Highest step number given to a puda machine run command
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 3. THE COMMAND_LOG TABLE
-- Logs all command responses received from machines via NATS
CREATE TABLE IF NOT EXISTS command_log (
    command_log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT REFERENCES run(run_id) ON DELETE CASCADE,
    step_number INTEGER,
    command_name TEXT,
    payload TEXT NOT NULL, -- JSON object
    machine_id TEXT,
    command_type TEXT CHECK (command_type IN ('queue', 'immediate')),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Create indexes for efficient querying
CREATE INDEX IF NOT EXISTS idx_command_log_machine_id ON command_log(machine_id);
CREATE INDEX IF NOT EXISTS idx_command_log_run_id ON command_log(run_id);
CREATE INDEX IF NOT EXISTS idx_command_log_step_number ON command_log(step_number);
CREATE INDEX IF NOT EXISTS idx_command_log_created_at ON command_log(created_at);

-- 4. THE ENTITY TABLE (Edge Protocol §12.1, puda.entity.add)
-- Append-only versions of registry entities; the highest version is current.
CREATE TABLE IF NOT EXISTS entity (
    entity_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    kind TEXT NOT NULL,
    label TEXT,
    attributes TEXT NOT NULL, -- JSON object
    username TEXT,
    created_at TEXT NOT NULL, -- UTC ISO 8601 with nanoseconds
    PRIMARY KEY (entity_id, version)
);

-- 5. THE ENTITY_LINK TABLE (Edge Protocol §12.1, puda.entity.link)
-- Append-only links between entities and runs. A row with retracts set
-- cancels the link it names; a link is active when neither applies.
CREATE TABLE IF NOT EXISTS entity_link (
    link_id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('input', 'output', 'subject', 'context')),
    run_id TEXT NOT NULL REFERENCES run(run_id),
    machine_id TEXT,
    command_id TEXT,
    source TEXT NOT NULL CHECK (source IN ('cli', 'edge', 'external')),
    username TEXT,
    retracts TEXT REFERENCES entity_link(link_id),
    linked_at TEXT NOT NULL -- UTC ISO 8601 with nanoseconds
);

CREATE INDEX IF NOT EXISTS idx_entity_link_entity ON entity_link(entity_id, linked_at);
CREATE INDEX IF NOT EXISTS idx_entity_link_run ON entity_link(run_id);
CREATE INDEX IF NOT EXISTS idx_entity_link_retracts ON entity_link(retracts);

-- 6. THE OUTBOX TABLE
-- Events the CLI could not publish, kept until a later command sends them
-- (oldest first) and deletes the row; normally empty. payload is the JSON
-- before sealing, so it is sealed with the lab key current at send time.
-- Only durable, idempotent JetStream records are queued (puda.run.note,
-- puda.run.end, puda.entity.add, puda.entity.link), never commands or
-- puda.run.start. msg_id is the event's Nats-Msg-Id.
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT NOT NULL,
    msg_id TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL, -- JSON object
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    attempts INTEGER NOT NULL DEFAULT 1, -- failed publishes so far
    last_error TEXT
);
