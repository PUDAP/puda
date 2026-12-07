"""PostgreSQL database client for PUDA platform."""

import hashlib
import json
import os
import logging
import re
from datetime import datetime
from typing import Optional
import psycopg
from psycopg.rows import dict_row
from puda.models import NATSMessage


logger = logging.getLogger(__name__)

# Additive, idempotent schema migrations applied at logger startup (see README).
# init.sql only runs on a fresh database; these bring existing databases up to date.
# Never drop or rewrite tables here.
SCHEMA_MIGRATIONS = (
    # Edge Protocol 1.0 erratum E-11: header.command_id joins a command and its response.
    "ALTER TABLE command_log ADD COLUMN IF NOT EXISTS command_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_command_log_command_id ON command_log(command_id)",
    # Commands are logged as well as responses; header.message_type tells them apart.
    "ALTER TABLE command_log ADD COLUMN IF NOT EXISTS message_type TEXT",
    # Entity events (Edge Protocol 1.0 §12.1); same statements as init.sql.
    "CREATE TABLE IF NOT EXISTS entity ( entity_id TEXT NOT NULL, version INTEGER NOT NULL, "
    "kind TEXT NOT NULL, label TEXT, attributes JSONB NOT NULL, username TEXT, "
    "created_at TIMESTAMP NOT NULL, PRIMARY KEY (entity_id, version) )",
    "CREATE TABLE IF NOT EXISTS entity_link ( link_id UUID PRIMARY KEY, entity_id TEXT NOT NULL, "
    "role TEXT NOT NULL CHECK (role IN ('input', 'output', 'subject', 'context')), "
    "run_id TEXT NOT NULL REFERENCES run(run_id), machine_id TEXT, command_id TEXT, "
    "source TEXT NOT NULL CHECK (source IN ('cli', 'edge', 'external')), username TEXT, "
    "retracts UUID, linked_at TIMESTAMP NOT NULL )",
    "CREATE INDEX IF NOT EXISTS idx_entity_link_entity ON entity_link(entity_id, linked_at)",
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
    "first_seen TIMESTAMP NOT NULL )",
    "CREATE TABLE IF NOT EXISTS run_note ( note_id UUID PRIMARY KEY, run_id TEXT NOT NULL REFERENCES run(run_id), "
    "noted_at TIMESTAMP NOT NULL, username TEXT NOT NULL, user_id TEXT NOT NULL, text TEXT NOT NULL )",
    "CREATE INDEX IF NOT EXISTS idx_run_note_run ON run_note(run_id, noted_at)",
    "CREATE TABLE IF NOT EXISTS run_end ( run_id TEXT NOT NULL REFERENCES run(run_id), ended_at TIMESTAMP NOT NULL, "
    "username TEXT NOT NULL, user_id TEXT NOT NULL, "
    "status TEXT NOT NULL CHECK (status IN ('completed', 'failed', 'aborted')), error TEXT, last_step BIGINT, "
    "PRIMARY KEY (run_id, ended_at) )",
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
RUN_STATUSES = ("completed", "failed", "aborted")
MAX_BIGINT = 2**63 - 1  # PostgreSQL BIGINT
RUN_COLUMNS = ("run_id", "started_at", "username", "user_id", "steps", "project_id", "project_name",
               "project_description", "protocol_id", "protocol_description", "protocol_sha256")


def _check(ok: bool, field: str) -> None:
    if not ok:
        raise ValueError(f"invalid {field}")


def _is_str(value, pattern=None, max_len=None, nullable=False) -> bool:
    if value is None:
        return nullable
    return (isinstance(value, str) and (pattern is None or pattern.fullmatch(value) is not None)
            and (max_len is None or len(value) <= max_len))


def _is_timestamp(value) -> bool:
    if not _is_str(value, TIMESTAMP_RE):
        return False
    try:
        datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return True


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
            protocol={"sha256": protocol["sha256"], "commands_json": protocol["commands_json"]},
        )
    return row


def parse_run_note(payload: bytes) -> dict:
    """Parse and validate puda.run.note; raise ValueError if invalid."""
    note = _exact(json.loads(payload), RUN_NOTE_KEYS, "payload")
    _run_common(note)
    _check(_is_str(note["note_id"], NOTE_ID_RE), "note_id")
    _check(_is_timestamp(note["noted_at"]), "noted_at")
    _check(_is_str(note["text"]) and note["text"] != "", "text")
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
    return end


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


def header_command_id(message: NATSMessage) -> Optional[str]:
    """Return the optional header.command_id (extra field on MessageHeader), else None."""
    extra = message.header.model_extra or {}
    return valid_command_id(extra.get("command_id", getattr(message.header, "command_id", None)))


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

    def insert_command_log(self, message: NATSMessage, command_type: str) -> None:
        """Insert a command log entry into the database.
        
        Args:
            message: NATSMessage to store in the database
            command_type: Type of command being logged
        """
        if self._conn is None:
            self.connect()
        elif getattr(self._conn, 'closed', False):
            self.connect()

        if self._conn is None or getattr(self._conn, 'closed', False):
            raise RuntimeError("Failed to establish database connection")
        
        # Extract fields from NATSMessage. An empty run_id (pause, resume, reset)
        # is stored as NULL; the payload keeps the original.
        run_id = message.header.run_id or None
        machine_id = message.header.machine_id
        created_at = message.header.timestamp
        step_number = message.command.step_number if message.command else None
        command_name = message.command.name if message.command else None
        protocol_version = message.header.protocol_version
        command_id = header_command_id(message)  # optional (erratum E-11); absent -> NULL
        message_type = getattr(message.header.message_type, "value", message.header.message_type)
        payload = message.model_dump_json()
        
        conn = self._conn
        if conn is None:
            raise RuntimeError("Failed to establish database connection")
        
        try:
            with conn.cursor() as cur:  # type: ignore[attr-defined]  # pylint: disable=no-member
                if run_id is not None:
                    # command_log.run_id references run; nothing else creates runs.
                    cur.execute(
                        "INSERT INTO run (run_id) VALUES (%(run_id)s) ON CONFLICT (run_id) DO NOTHING",
                        {'run_id': run_id},
                    )
                cur.execute(
                    """
                    INSERT INTO command_log (run_id, created_at, step_number, command_name, protocol_version, command_id, message_type, payload, machine_id, command_type)
                    VALUES (%(run_id)s, %(created_at)s, %(step_number)s, %(command_name)s, %(protocol_version)s, %(command_id)s, %(message_type)s, %(payload)s::jsonb, %(machine_id)s, %(command_type)s)
                    """,
                    {
                        'run_id': run_id,
                        'machine_id': machine_id,
                        'command_type': command_type,
                        'created_at': created_at,
                        'step_number': step_number,
                        'command_name': command_name,
                        'protocol_version': protocol_version,
                        'command_id': command_id,
                        'message_type': message_type,
                        'payload': payload
                    }
                )
            conn.commit()  # type: ignore[attr-defined]  # pylint: disable=no-member
            logger.info("Inserted command log entry into the database")
        except psycopg.errors.ForeignKeyViolation:
            conn.rollback()  # type: ignore[attr-defined]  # pylint: disable=no-member
            logger.warning("Skipping command log for unknown run_id=%s", run_id)
        except Exception:
            conn.rollback()  # type: ignore[attr-defined]  # pylint: disable=no-member
            logger.exception("Failed to insert command log for run_id=%s; transaction rolled back", run_id)
            raise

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

    def insert_entity_link(self, link: dict) -> None:
        """Insert a validated entity link (parse_entity_link); a repeated link_id is ignored.

        entity_link.run_id references run, so the run is created first, as for command_log.
        """
        self._write([
            ("INSERT INTO run (run_id) VALUES (%(run_id)s) ON CONFLICT (run_id) DO NOTHING",
             {'run_id': link['run_id']}),
            (
                """
                INSERT INTO entity_link (link_id, entity_id, role, run_id, machine_id, command_id, source, username, retracts, linked_at)
                VALUES (%(link_id)s, %(entity_id)s, %(role)s, %(run_id)s, %(machine_id)s, %(command_id)s, %(source)s, %(username)s, %(retracts)s, %(linked_at)s)
                ON CONFLICT (link_id) DO NOTHING
                """,
                {key: link[key] for key in LINK_KEYS},
            ),
        ])
        logger.info("Inserted entity link %s", link['link_id'])

    def insert_entity(self, entity: dict) -> None:
        """Insert a validated registry version (parse_entity); a repeated (entity_id, version) is ignored."""
        params = {key: entity[key] for key in ENTITY_KEYS}
        params['attributes'] = json.dumps(entity['attributes'])
        self._write([(
            """
            INSERT INTO entity (entity_id, version, kind, label, attributes, username, created_at)
            VALUES (%(entity_id)s, %(version)s, %(kind)s, %(label)s, %(attributes)s::jsonb, %(username)s, %(created_at)s)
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
                "INSERT INTO protocol (sha256, commands_json, first_seen) "
                "VALUES (%(sha256)s, %(commands_json)s, %(first_seen)s) ON CONFLICT (sha256) DO NOTHING",
                {**start['protocol'], 'first_seen': start['started_at']},
            ))
        columns = ", ".join(RUN_COLUMNS)
        values = ", ".join(f"%({column})s" for column in RUN_COLUMNS)
        updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in RUN_COLUMNS[1:])
        statements.append((
            f"INSERT INTO run ({columns}) VALUES ({values}) "
            f"ON CONFLICT (run_id) DO UPDATE SET {updates} WHERE run.started_at IS NULL",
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
                "INSERT INTO run_note (note_id, run_id, noted_at, username, user_id, text) "
                "VALUES (%(note_id)s, %(run_id)s, %(noted_at)s, %(username)s, %(user_id)s, %(text)s) "
                "ON CONFLICT (note_id) DO NOTHING",
                {key: note[key] for key in RUN_NOTE_KEYS},
            ),
        ])
        logger.info("Inserted run note %s", note['note_id'])

    def insert_run_end(self, end: dict) -> None:
        """Insert a validated end (parse_run_end); a repeated (run_id, ended_at) is ignored."""
        self._write([
            ("INSERT INTO run (run_id) VALUES (%(run_id)s) ON CONFLICT (run_id) DO NOTHING",
             {'run_id': end['run_id']}),
            (
                "INSERT INTO run_end (run_id, ended_at, username, user_id, status, error, last_step) "
                "VALUES (%(run_id)s, %(ended_at)s, %(username)s, %(user_id)s, %(status)s, %(error)s, "
                "%(last_step)s) ON CONFLICT (run_id, ended_at) DO NOTHING",
                {key: end[key] for key in RUN_END_KEYS},
            ),
        ])
        logger.info("Inserted run end %s at %s", end['run_id'], end['ended_at'])
