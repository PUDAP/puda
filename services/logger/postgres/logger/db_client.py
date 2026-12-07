"""PostgreSQL database client for PUDA platform."""

import calendar
import hashlib
import json
import os
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Optional
import psycopg
from psycopg.rows import dict_row


logger = logging.getLogger(__name__)

def _ns_backfill(table: str, column: str, required: bool = True) -> tuple[str, ...]:
    """Add <column>_ns BIGINT and fill it from the microsecond <column> of older rows."""
    statements = (
        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column}_ns BIGINT",
        f"UPDATE {table} SET {column}_ns = (EXTRACT(EPOCH FROM {column}) * 1000000)::BIGINT * 1000 "
        f"WHERE {column}_ns IS NULL AND {column} IS NOT NULL",
    )
    if required:
        statements += (f"ALTER TABLE {table} ALTER COLUMN {column}_ns SET NOT NULL",)
    return statements


# Idempotent schema migrations applied at logger startup (see README).
# init.sql only runs on a fresh database; these bring existing databases up to
# the same schema. Rows are never deleted; nanosecond columns of rows written
# before they existed are filled from the microsecond TIMESTAMP.
SCHEMA_MIGRATIONS = (
    # Edge Protocol 1.0 erratum E-11: header.command_id joins a command and its response.
    "ALTER TABLE command_log ADD COLUMN IF NOT EXISTS command_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_command_log_command_id ON command_log(command_id)",
    # Commands are logged as well as responses; message_type tells them apart.
    "ALTER TABLE command_log ADD COLUMN IF NOT EXISTS message_type TEXT",
    # Telemetry (§12); same statements as init.sql.
    "CREATE TABLE IF NOT EXISTS telemetry ( telemetry_id BIGSERIAL PRIMARY KEY, event_id TEXT NOT NULL, "
    "event_ns BIGINT NOT NULL, event_time TIMESTAMP NOT NULL, received_ns BIGINT NOT NULL, "
    "subject TEXT NOT NULL, machine_id TEXT NOT NULL, "
    "msg_type TEXT NOT NULL CHECK (msg_type IN ('telemetry', 'telemetry_stream')), topic TEXT NOT NULL, "
    "stream TEXT NOT NULL, data JSONB NOT NULL, raw_json TEXT NOT NULL )",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_machine_stream ON telemetry(machine_id, stream, event_ns)",
    # Entity events (Edge Protocol 1.0 §12.1); same statements as init.sql.
    "CREATE TABLE IF NOT EXISTS entity ( entity_id TEXT NOT NULL, version INTEGER NOT NULL, "
    "kind TEXT NOT NULL, label TEXT, attributes JSONB NOT NULL, username TEXT, "
    "created_at TIMESTAMP NOT NULL, created_at_ns BIGINT NOT NULL, PRIMARY KEY (entity_id, version) )",
    "CREATE TABLE IF NOT EXISTS entity_link ( link_id UUID PRIMARY KEY, entity_id TEXT NOT NULL, "
    "role TEXT NOT NULL CHECK (role IN ('input', 'output', 'subject', 'context')), "
    "run_id TEXT NOT NULL REFERENCES run(run_id), machine_id TEXT, command_id TEXT, "
    "source TEXT NOT NULL CHECK (source IN ('cli', 'edge', 'external')), username TEXT, "
    "retracts UUID, linked_at TIMESTAMP NOT NULL, linked_at_ns BIGINT NOT NULL )",
    "CREATE INDEX IF NOT EXISTS idx_entity_link_run ON entity_link(run_id)",
    # Run events (Edge Protocol 1.0 §12.2); same statements as init.sql.
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS started_at TIMESTAMP",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS username TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS user_id TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS steps TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS project_id TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS project_name TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS project_description TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS protocol_id TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS protocol_description TEXT",
    "ALTER TABLE run ADD COLUMN IF NOT EXISTS protocol_sha256 TEXT",
    "CREATE INDEX IF NOT EXISTS idx_run_protocol_sha256 ON run(protocol_sha256)",
    "CREATE TABLE IF NOT EXISTS protocol ( sha256 TEXT PRIMARY KEY, commands_json TEXT NOT NULL, "
    "first_seen TIMESTAMP NOT NULL, first_seen_ns BIGINT NOT NULL )",
    "CREATE TABLE IF NOT EXISTS run_note ( note_id UUID PRIMARY KEY, run_id TEXT NOT NULL REFERENCES run(run_id), "
    "noted_at TIMESTAMP NOT NULL, noted_at_ns BIGINT NOT NULL, username TEXT NOT NULL, user_id TEXT NOT NULL, "
    "text TEXT NOT NULL )",
    "CREATE TABLE IF NOT EXISTS run_end ( run_id TEXT NOT NULL REFERENCES run(run_id), ended_at TIMESTAMP NOT NULL, "
    "ended_at_ns BIGINT NOT NULL, username TEXT NOT NULL, user_id TEXT NOT NULL, "
    "status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'aborted')), error TEXT, last_step BIGINT, "
    "PRIMARY KEY (run_id, ended_at_ns) )",
    # Nanosecond event times: exact <name>_ns columns next to the
    # microsecond TIMESTAMPs, used by keys, indexes and ordering.
    *_ns_backfill("command_log", "created_at"),
    *_ns_backfill("entity", "created_at"),
    *_ns_backfill("entity_link", "linked_at"),
    *_ns_backfill("run", "started_at", required=False),
    *_ns_backfill("protocol", "first_seen"),
    *_ns_backfill("run_note", "noted_at"),
    *_ns_backfill("run_end", "ended_at"),
    "DROP INDEX IF EXISTS idx_command_log_created_at",
    "CREATE INDEX IF NOT EXISTS idx_command_log_created_at_ns ON command_log(created_at_ns)",
    "DROP INDEX IF EXISTS idx_entity_link_entity",
    "CREATE INDEX IF NOT EXISTS idx_entity_link_entity_ns ON entity_link(entity_id, linked_at_ns)",
    "DROP INDEX IF EXISTS idx_run_note_run",
    "CREATE INDEX IF NOT EXISTS idx_run_note_run_ns ON run_note(run_id, noted_at_ns)",
    # run_end was keyed on the microsecond ended_at, so two ends of the reused
    # "manual" run less than 1 us apart collided and one was dropped.
    """DO $$ BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint c JOIN pg_attribute a
              ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
            WHERE c.conrelid = 'run_end'::regclass AND c.contype = 'p' AND a.attname = 'ended_at_ns'
        ) THEN
            ALTER TABLE run_end DROP CONSTRAINT IF EXISTS run_end_pkey;
            ALTER TABLE run_end ADD PRIMARY KEY (run_id, ended_at_ns);
        END IF;
    END $$""",
)

# Entity event validation (docs/edge-protocol/v1.0/schemas/entity-link.schema.json, entity.schema.json)
ENTITY_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[!-~]{1,128}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?Z$")
MACHINE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
COMMAND_ID_RE = re.compile(r"^[!-~]{1,128}$")
LINK_KEYS = ("link_id", "linked_at", "entity_id", "role", "run_id", "machine_id", "command_id",
             "source", "username", "retracts")
ENTITY_KEYS = ("entity_id", "version", "kind", "label", "attributes", "username", "created_at")
LINK_COLUMNS = (*LINK_KEYS, "linked_at_ns")
ENTITY_COLUMNS = (*ENTITY_KEYS, "created_at_ns")
ROLES = ("input", "output", "subject", "context")
SOURCES = ("cli", "edge", "external")
MAX_INTEGER = 2**31 - 1  # PostgreSQL INTEGER

# Run event validation (§12.2): every key required, no extra keys.
NOTE_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")  # UUIDv7
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RUN_START_KEYS = ("run_id", "started_at", "username", "user_id", "steps", "project", "protocol")
PROJECT_KEYS = ("project_id", "name", "description")
PROTOCOL_KEYS = ("protocol_id", "description", "sha256", "commands_json")
RUN_NOTE_KEYS = ("note_id", "run_id", "noted_at", "username", "user_id", "text")
RUN_END_KEYS = ("run_id", "ended_at", "username", "user_id", "status", "error", "last_step")
RUN_NOTE_COLUMNS = (*RUN_NOTE_KEYS, "noted_at_ns")
RUN_END_COLUMNS = (*RUN_END_KEYS, "ended_at_ns")
RUN_STATUSES = ("completed", "failed", "aborted")
MAX_BIGINT = 2**63 - 1  # PostgreSQL BIGINT
RUN_COLUMNS = ("run_id", "started_at", "started_at_ns", "username", "user_id", "steps", "project_id", "project_name",
               "project_description", "protocol_id", "protocol_description", "protocol_sha256")


def _check(ok: bool, field: str) -> None:
    if not ok:
        raise ValueError(f"invalid {field}")


def _is_str(value, pattern=None, max_len=None, nullable=False) -> bool:
    if value is None:
        return nullable
    return (isinstance(value, str) and (pattern is None or pattern.fullmatch(value) is not None)
            and (max_len is None or len(value) <= max_len))


def timestamp_ns(value) -> int:
    """RFC 3339 text (`Z` or an offset, up to 9 fraction digits) to exact
    nanoseconds since the Unix epoch; raise ValueError if invalid."""
    match = isinstance(value, str) and re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", value)
    if not match:
        raise ValueError("timestamp must be RFC 3339")
    moment = datetime.fromisoformat(match[1] + ("+00:00" if match[3] == "Z" else match[3]))
    ns = calendar.timegm(moment.utctimetuple()) * 1_000_000_000 + int((match[2] or "").ljust(9, "0"))
    if not -2**63 <= ns < 2**63:
        raise ValueError("timestamp outside the BIGINT nanosecond range")
    return ns


def ns_timestamp(ns: int) -> datetime:
    """Nanoseconds since the epoch as a naive UTC datetime, truncated to microseconds."""
    return datetime(1970, 1, 1) + timedelta(microseconds=ns // 1000)


def _is_timestamp(value) -> bool:
    """A §4.3 event timestamp: UTC with `Z`, up to 9 fraction digits."""
    if not _is_str(value, TIMESTAMP_RE):
        return False
    try:
        timestamp_ns(value)
    except ValueError:
        return False
    return True


def _set_time(event: dict, key: str) -> None:
    """Store a validated event time as exact `<key>_ns` plus the microsecond `<key>`."""
    ns = timestamp_ns(event[key])
    event[f"{key}_ns"] = ns
    event[key] = ns_timestamp(ns)


def parse_entity_link(payload: bytes) -> dict:
    """Parse and validate a puda.entity.link payload; raise ValueError if invalid."""
    link = json.loads(payload)
    _check(isinstance(link, dict), "payload")
    missing = [key for key in LINK_KEYS if key not in link]
    _check(not missing, f"payload, missing {missing}")
    _check(_is_str(link["link_id"], UUID_RE), "link_id")
    _check(_is_timestamp(link["linked_at"]), "linked_at")
    _check(_is_str(link["entity_id"], ENTITY_ID_RE), "entity_id")
    _check(link["role"] in ROLES, "role")
    _check(_is_str(link["run_id"]) and 0 < len(link["run_id"]) <= 128, "run_id")
    _check(_is_str(link["machine_id"], MACHINE_ID_RE, nullable=True), "machine_id")
    _check(_is_str(link["command_id"], COMMAND_ID_RE, nullable=True), "command_id")
    _check(link["source"] in SOURCES, "source")
    _check(_is_str(link["username"], nullable=True), "username")
    _check(_is_str(link["retracts"], UUID_RE, nullable=True), "retracts")
    _set_time(link, "linked_at")
    return link


def parse_entity(payload: bytes) -> dict:
    """Parse and validate a puda.entity.add payload (puda: registry only); raise ValueError if invalid."""
    entity = json.loads(payload)
    _check(isinstance(entity, dict), "payload")
    missing = [key for key in ENTITY_KEYS if key not in entity]
    _check(not missing, f"payload, missing {missing}")
    _check(_is_str(entity["entity_id"], ENTITY_ID_RE) and entity["entity_id"].startswith("puda:"), "entity_id")
    version = entity["version"]
    _check(isinstance(version, int) and not isinstance(version, bool) and 1 <= version <= MAX_INTEGER, "version")
    _check(_is_str(entity["kind"], max_len=64) and entity["kind"] != "", "kind")
    _check(_is_str(entity["label"], max_len=256, nullable=True), "label")
    _check(isinstance(entity["attributes"], dict), "attributes")
    _check(_is_str(entity["username"], nullable=True), "username")
    _check(_is_timestamp(entity["created_at"]), "created_at")
    _set_time(entity, "created_at")
    return entity


class ProtocolHashMismatch(ValueError):
    """protocol.sha256 is not the SHA-256 of the UTF-8 bytes of commands_json."""


def _exact(obj, keys: tuple, what: str) -> dict:
    _check(isinstance(obj, dict), what)
    _check(set(obj) == set(keys), f"{what}, expected exactly the keys {list(keys)} (got {sorted(obj)})")
    return obj


def _run_common(event: dict) -> None:
    _check(_is_str(event["run_id"]) and event["run_id"] != "", "run_id")
    _check(_is_str(event["username"]), "username")
    _check(_is_str(event["user_id"]), "user_id")


def parse_run_start(payload: bytes) -> dict:
    """Parse and validate puda.run.start; return a flat run row plus "protocol"
    ({sha256, commands_json} or None). Raise ValueError (ProtocolHashMismatch for a
    wrong sha256) if invalid."""
    start = _exact(json.loads(payload), RUN_START_KEYS, "payload")
    _run_common(start)
    _check(_is_timestamp(start["started_at"]), "started_at")
    _check(_is_str(start["steps"], nullable=True), "steps")
    project = _exact(start["project"], PROJECT_KEYS, "project")
    _check(_is_str(project["project_id"]), "project.project_id")
    _check(_is_str(project["name"]), "project.name")
    _check(_is_str(project["description"], nullable=True), "project.description")
    row = {
        "run_id": start["run_id"], "started_at": start["started_at"], "username": start["username"],
        "user_id": start["user_id"], "steps": start["steps"], "project_id": project["project_id"],
        "project_name": project["name"], "project_description": project["description"],
        "protocol_id": None, "protocol_description": None, "protocol_sha256": None, "protocol": None,
    }
    _set_time(row, "started_at")
    protocol = start["protocol"]
    if protocol is not None:
        _exact(protocol, PROTOCOL_KEYS, "protocol")
        _check(_is_str(protocol["protocol_id"]), "protocol.protocol_id")
        _check(_is_str(protocol["description"], nullable=True), "protocol.description")
        _check(_is_str(protocol["sha256"], SHA256_RE), "protocol.sha256")
        _check(_is_str(protocol["commands_json"]), "protocol.commands_json")
        if hashlib.sha256(protocol["commands_json"].encode("utf-8")).hexdigest() != protocol["sha256"]:
            raise ProtocolHashMismatch("protocol.sha256 does not match commands_json")
        row.update(
            protocol_id=protocol["protocol_id"], protocol_description=protocol["description"],
            protocol_sha256=protocol["sha256"],
            protocol={"sha256": protocol["sha256"], "commands_json": protocol["commands_json"],
                      "first_seen": row["started_at"], "first_seen_ns": row["started_at_ns"]},
        )
    return row


def parse_run_note(payload: bytes) -> dict:
    """Parse and validate puda.run.note; raise ValueError if invalid."""
    note = _exact(json.loads(payload), RUN_NOTE_KEYS, "payload")
    _run_common(note)
    _check(_is_str(note["note_id"], NOTE_ID_RE), "note_id")
    _check(_is_timestamp(note["noted_at"]), "noted_at")
    _check(_is_str(note["text"]) and note["text"] != "", "text")
    _set_time(note, "noted_at")
    return note


def parse_run_end(payload: bytes) -> dict:
    """Parse and validate puda.run.end; raise ValueError if invalid."""
    end = _exact(json.loads(payload), RUN_END_KEYS, "payload")
    _run_common(end)
    _check(_is_timestamp(end["ended_at"]), "ended_at")
    _check(end["status"] in RUN_STATUSES, "status")
    _check(_is_str(end["error"], nullable=True), "error")
    step = end["last_step"]
    _check(step is None or (isinstance(step, int) and not isinstance(step, bool)
                            and -MAX_BIGINT - 1 <= step <= MAX_BIGINT), "last_step")
    _set_time(end, "ended_at")
    return end


PROTOCOL_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+$")
# subject suffix after puda.<machine_id> -> (command_type, message_type)
COMMAND_SUBJECTS = {
    ("cmd", "queue"): ("queue", "command"),
    ("cmd", "response", "queue"): ("queue", "response"),
    ("cmd", "response", "immediate"): ("immediate", "response"),
}


def _reject_constant(_):
    raise ValueError("non-finite JSON number")


def _json_object(payload: bytes) -> dict:
    data = json.loads(payload, parse_constant=_reject_constant)
    _check(isinstance(data, dict), "payload")
    return data


def parse_command(subject: str, payload: bytes) -> dict:
    """Parse a queued command or a response (§8.1, §8.4) into a command_log row.

    header.protocol_version is required on every command and response (§2) and
    must be MAJOR.MINOR; any major is stored, so an edge's refusal of another
    major's command is recorded. Raise ValueError if invalid.
    """
    parts = subject.split(".")
    kind = COMMAND_SUBJECTS.get(tuple(parts[2:]))
    _check(len(parts) >= 4 and parts[0] == "puda" and kind is not None, "subject")
    command_type, message_type = kind
    data = _json_object(payload)
    header, command = data.get("header"), data.get("command")
    _check(isinstance(header, dict) and isinstance(command, dict), "envelope")
    _check(_is_str(header.get("protocol_version"), PROTOCOL_VERSION_RE), "header.protocol_version")
    _check(_is_str(header.get("machine_id")), "header.machine_id")
    _check(_is_str(header.get("run_id"), nullable=True), "header.run_id")
    try:
        created_ns = timestamp_ns(header.get("timestamp"))
    except ValueError:
        raise ValueError("invalid header.timestamp") from None
    _check(_is_str(command.get("name")), "command.name")
    step = command.get("step_number")
    _check(isinstance(step, int) and not isinstance(step, bool) and -MAX_INTEGER - 1 <= step <= MAX_INTEGER,
           "command.step_number")
    if message_type == "response":
        response = data.get("response")
        _check(isinstance(response, dict) and isinstance(response.get("status"), str), "response")
    return {
        # An empty run_id (pause, resume, reset) is stored as NULL; the payload keeps it.
        "run_id": header["run_id"] or None,
        "machine_id": header["machine_id"],
        "created_at": ns_timestamp(created_ns),
        "created_at_ns": created_ns,
        "step_number": step,
        "command_name": command["name"],
        "protocol_version": header["protocol_version"],
        "command_id": valid_command_id(header.get("command_id")),  # optional (erratum E-11)
        "message_type": message_type,
        "command_type": command_type,
        "payload": payload.decode("utf-8"),
    }


def parse_telemetry(subject: str, payload: bytes, received_ns: Optional[int] = None) -> dict:
    """Parse puda.<machine>.tlm.health or puda.<machine>.tlm.stream.<name> (§12) into a
    telemetry row. The payload must be the {timestamp, data: {...}} wrapper; raise
    ValueError if invalid."""
    parts = subject.split(".")
    _check(len(parts) >= 4 and parts[0] == "puda" and parts[2] == "tlm"
           and all(p and p not in ("*", ">") for p in parts), "subject")
    if parts[3:] == ["health"]:
        msg_type, stream = "telemetry", "health"
    else:
        _check(len(parts) >= 5 and parts[3] == "stream", "subject")
        msg_type, stream = "telemetry_stream", ".".join(parts[4:])
    data = _json_object(payload)
    _check(isinstance(data.get("timestamp"), str) and isinstance(data.get("data"), dict),
           "telemetry, expected the {timestamp, data} wrapper")
    event_ns = timestamp_ns(data["timestamp"])
    return {
        "event_id": hashlib.sha256(subject.encode() + b"\0" + payload).hexdigest(),
        "event_ns": event_ns,
        "event_time": ns_timestamp(event_ns),
        "received_ns": time.time_ns() if received_ns is None else received_ns,
        "subject": subject,
        "machine_id": parts[1],
        "msg_type": msg_type,
        "topic": ".".join(parts[3:]),
        "stream": stream,
        "data": json.dumps(data["data"], ensure_ascii=False, allow_nan=False, separators=(",", ":")),
        "raw_json": payload.decode("utf-8"),
    }


def valid_command_id(value):
    """header.command_id if usable, else None (erratum E-11).

    It is an optional matching field set by clients: a malformed one (not a
    string, empty, or not 1-128 printable ASCII characters without spaces) is
    ignored with a warning and the message is stored without it, so a bad
    client field never loses a command or its result.
    """
    if value is None:
        return None
    if isinstance(value, str) and 0 < len(value) <= 128 and all("!" <= ch <= "~" for ch in value):
        return value
    logging.getLogger(__name__).warning("Ignoring malformed header.command_id %r", value)
    return None


class DatabaseClient:
    """Client for interacting with PostgreSQL database."""

    def __init__(
        self,
        host: str,
        port: int = 5432,
        database: Optional[str] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
    ):
        """Initialize database client.

        Args:
            host: Database host
            port: Database port (default: 5432)
            database: Database name (defaults to POSTGRES_DB env var, or "puda" if not set)
            user: Database user (defaults to POSTGRES_USER env var, or "puda" if not set)
            password: Database password (defaults to POSTGRES_PASSWORD env var, or None if not set)
        """
        self.host = host
        self.port = port
        self.database = database or os.getenv("POSTGRES_DB", "puda")
        self.user = user or os.getenv("POSTGRES_USER", "puda")
        self.password = password or os.getenv("POSTGRES_PASSWORD")
        self._conn: Optional[psycopg.Connection] = None

    def connect(self) -> None:
        """Establish connection to the database."""
        if self._conn is None or getattr(self._conn, 'closed', False):
            self._conn = psycopg.connect(
                host=self.host,
                port=self.port,
                dbname=self.database,
                user=self.user,
                password=self.password,
                row_factory=dict_row,
            )

    def ensure_schema(self) -> None:
        """Apply SCHEMA_MIGRATIONS (idempotent, additive) in one transaction."""
        self.connect()
        conn = self._conn
        if conn is None:
            raise RuntimeError("Failed to establish database connection")
        try:
            with conn.cursor() as cur:  # type: ignore[attr-defined]  # pylint: disable=no-member
                for statement in SCHEMA_MIGRATIONS:
                    cur.execute(statement)
            conn.commit()  # type: ignore[attr-defined]  # pylint: disable=no-member
            logger.info("Database schema is up to date")
        except Exception:
            conn.rollback()  # type: ignore[attr-defined]  # pylint: disable=no-member
            logger.exception("Schema migration failed; transaction rolled back")
            raise

    def close(self) -> None:
        """Close the database connection."""
        logger.info("Closing database connection")
        if self._conn is not None and not getattr(self._conn, 'closed', False):
            self._conn.close()  # type: ignore[attr-defined]  # pylint: disable=no-member
            self._conn = None
            logger.info("Closed database connection")

    def __enter__(self):
        """Context manager entry."""
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()

    def query(self, sql: str, params: Optional[dict] = None) -> list[dict]:
        """Execute a SQL query and return results.

        Args:
            sql: SQL query statement
            params: Optional query parameters as a dictionary

        Returns:
            List of result rows as dictionaries
        """
        logger.info("Executing SQL query: %s", sql)
        if self._conn is None:
            self.connect()
        elif getattr(self._conn, 'closed', False):
            self.connect()
        
        conn = self._conn
        if conn is None:
            raise RuntimeError("Failed to establish database connection")
        
        with conn.cursor() as cur:  # type: ignore[attr-defined]  # pylint: disable=no-member
            cur.execute(sql, params)
            return cur.fetchall()

    def insert_command_log(self, row: dict) -> None:
        """Insert a parsed command or response (parse_command).

        command_log.run_id references run, so the run is created first.
        """
        statements = []
        if row['run_id'] is not None:
            statements.append((
                "INSERT INTO run (run_id) VALUES (%(run_id)s) ON CONFLICT (run_id) DO NOTHING",
                {'run_id': row['run_id']},
            ))
        statements.append((
            """
            INSERT INTO command_log (run_id, created_at, created_at_ns, step_number, command_name, protocol_version, command_id, message_type, payload, machine_id, command_type)
            VALUES (%(run_id)s, %(created_at)s, %(created_at_ns)s, %(step_number)s, %(command_name)s, %(protocol_version)s, %(command_id)s, %(message_type)s, %(payload)s::jsonb, %(machine_id)s, %(command_type)s)
            """,
            row,
        ))
        self._write(statements)
        logger.info("Inserted %s on %s", row['message_type'], row['machine_id'])

    def _write(self, statements: list[tuple[str, dict]]) -> None:
        """Execute (sql, params) statements in one transaction; roll back and raise on failure."""
        if self._conn is None or getattr(self._conn, 'closed', False):
            self.connect()
        conn = self._conn
        if conn is None:
            raise RuntimeError("Failed to establish database connection")
        try:
            with conn.cursor() as cur:  # type: ignore[attr-defined]  # pylint: disable=no-member
                for sql, params in statements:
                    cur.execute(sql, params)
            conn.commit()  # type: ignore[attr-defined]  # pylint: disable=no-member
        except Exception:
            conn.rollback()  # type: ignore[attr-defined]  # pylint: disable=no-member
            raise

    def insert_telemetry(self, row: dict) -> None:
        """Insert a parsed telemetry sample (parse_telemetry)."""
        self._write([(
            "INSERT INTO telemetry (event_id, event_ns, event_time, received_ns, subject, machine_id, "
            "msg_type, topic, stream, data, raw_json) VALUES (%(event_id)s, %(event_ns)s, %(event_time)s, "
            "%(received_ns)s, %(subject)s, %(machine_id)s, %(msg_type)s, %(topic)s, %(stream)s, "
            "%(data)s::jsonb, %(raw_json)s)",
            row,
        )])

    def insert_entity_link(self, link: dict) -> None:
        """Insert a validated entity link (parse_entity_link); a repeated link_id is ignored.

        entity_link.run_id references run, so the run is created first, as for command_log.
        """
        self._write([
            ("INSERT INTO run (run_id) VALUES (%(run_id)s) ON CONFLICT (run_id) DO NOTHING",
             {'run_id': link['run_id']}),
            (
                """
                INSERT INTO entity_link (link_id, entity_id, role, run_id, machine_id, command_id, source, username, retracts, linked_at, linked_at_ns)
                VALUES (%(link_id)s, %(entity_id)s, %(role)s, %(run_id)s, %(machine_id)s, %(command_id)s, %(source)s, %(username)s, %(retracts)s, %(linked_at)s, %(linked_at_ns)s)
                ON CONFLICT (link_id) DO NOTHING
                """,
                {key: link[key] for key in LINK_COLUMNS},
            ),
        ])
        logger.info("Inserted entity link %s", link['link_id'])

    def insert_entity(self, entity: dict) -> None:
        """Insert a validated registry version (parse_entity); a repeated (entity_id, version) is ignored."""
        params = {key: entity[key] for key in ENTITY_COLUMNS}
        params['attributes'] = json.dumps(entity['attributes'])
        self._write([(
            """
            INSERT INTO entity (entity_id, version, kind, label, attributes, username, created_at, created_at_ns)
            VALUES (%(entity_id)s, %(version)s, %(kind)s, %(label)s, %(attributes)s::jsonb, %(username)s, %(created_at)s, %(created_at_ns)s)
            ON CONFLICT (entity_id, version) DO NOTHING
            """,
            params,
        )])
        logger.info("Inserted entity %s version %s", entity['entity_id'], entity['version'])

    # ---- Run events (§12.2): any order; the run row may already exist as a placeholder ----

    def insert_run_start(self, start: dict) -> None:
        """Insert a validated start (parse_run_start).

        The protocol's commands_json is stored once per sha256. The run row may
        already exist as a bare placeholder (created by a command, link, note or
        end that arrived first): it is filled in. Once a start is stored, later
        starts for the same run_id (redeliveries, or the reused "manual" run ID)
        change nothing: the first start wins.
        """
        statements = []
        if start['protocol'] is not None:
            statements.append((
                "INSERT INTO protocol (sha256, commands_json, first_seen, first_seen_ns) "
                "VALUES (%(sha256)s, %(commands_json)s, %(first_seen)s, %(first_seen_ns)s) "
                "ON CONFLICT (sha256) DO NOTHING",
                start['protocol'],
            ))
        columns = ", ".join(RUN_COLUMNS)
        values = ", ".join(f"%({column})s" for column in RUN_COLUMNS)
        updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in RUN_COLUMNS[1:])
        statements.append((
            f"INSERT INTO run ({columns}) VALUES ({values}) "
            f"ON CONFLICT (run_id) DO UPDATE SET {updates} WHERE run.started_at_ns IS NULL",
            {column: start[column] for column in RUN_COLUMNS},
        ))
        self._write(statements)
        logger.info("Inserted run start %s", start['run_id'])

    def insert_run_note(self, note: dict) -> None:
        """Insert a validated note (parse_run_note); a repeated note_id is ignored."""
        self._write([
            ("INSERT INTO run (run_id) VALUES (%(run_id)s) ON CONFLICT (run_id) DO NOTHING",
             {'run_id': note['run_id']}),
            (
                "INSERT INTO run_note (note_id, run_id, noted_at, noted_at_ns, username, user_id, text) "
                "VALUES (%(note_id)s, %(run_id)s, %(noted_at)s, %(noted_at_ns)s, %(username)s, %(user_id)s, "
                "%(text)s) ON CONFLICT (note_id) DO NOTHING",
                {key: note[key] for key in RUN_NOTE_COLUMNS},
            ),
        ])
        logger.info("Inserted run note %s", note['note_id'])

    def insert_run_end(self, end: dict) -> None:
        """Insert a validated end (parse_run_end); a repeated (run_id, ended_at_ns) is ignored."""
        self._write([
            ("INSERT INTO run (run_id) VALUES (%(run_id)s) ON CONFLICT (run_id) DO NOTHING",
             {'run_id': end['run_id']}),
            (
                "INSERT INTO run_end (run_id, ended_at, ended_at_ns, username, user_id, status, error, last_step) "
                "VALUES (%(run_id)s, %(ended_at)s, %(ended_at_ns)s, %(username)s, %(user_id)s, %(status)s, "
                "%(error)s, %(last_step)s) ON CONFLICT (run_id, ended_at_ns) DO NOTHING",
                {key: end[key] for key in RUN_END_COLUMNS},
            ),
        ])
        logger.info("Inserted run end %s at %s", end['run_id'], end['ended_at_ns'])
