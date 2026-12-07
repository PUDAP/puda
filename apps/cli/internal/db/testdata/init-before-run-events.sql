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

-- 1. THE PROTOCOL TABLE (a project can have multiple protocols)
-- Represents a protocol definition with commands and metadata.
CREATE TABLE IF NOT EXISTS protocol (
    protocol_id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES project(project_id) ON DELETE SET NULL,
    user_id TEXT,
    username TEXT,
    description TEXT,
    commands TEXT, -- JSON array of command requests
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 2. THE RUN TABLE (when protocols are executed, they create runs)
CREATE TABLE IF NOT EXISTS run (
    run_id TEXT PRIMARY KEY,
    protocol_id TEXT REFERENCES protocol(protocol_id) ON DELETE SET NULL,
    steps TEXT, -- Requested --steps selector; NULL means the full protocol, not completion
    notes TEXT, -- Append-only UTC-stamped narrative, including verbatim Markdown links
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
