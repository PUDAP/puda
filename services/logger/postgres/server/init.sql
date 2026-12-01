-- Initialization script for PostgreSQL database
-- This file is automatically executed when the database is first created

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
    message_type TEXT,               -- header.message_type: 'command' or 'response'
    payload JSONB,
    machine_id TEXT,
    command_type TEXT CHECK (command_type IN ('queue', 'immediate')),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Create indexes for efficient querying
CREATE INDEX IF NOT EXISTS idx_command_log_machine_id ON command_log(machine_id);
CREATE INDEX IF NOT EXISTS idx_command_log_run_id ON command_log(run_id);
CREATE INDEX IF NOT EXISTS idx_command_log_step_number ON command_log(step_number);
CREATE INDEX IF NOT EXISTS idx_command_log_created_at ON command_log(created_at);
CREATE INDEX IF NOT EXISTS idx_command_log_command_id ON command_log(command_id);
