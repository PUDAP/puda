"""PostgreSQL database client for PUDA platform."""

import os
import logging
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
)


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


    def insert_measurement(self, measurement: dict) -> None:
        """Insert a measurement into the database."""
        self.query(
            "INSERT INTO measurements (measurement_id, measurement_name, measurement_value) VALUES (%(measurement_id)s, %(measurement_name)s, %(measurement_value)s)",
            measurement
        )

    def insert_sample(self, sample: dict) -> None:
        """Insert a sample into the database."""
        self.query(
            "INSERT INTO samples (sample_id, sample_name, sample_value) VALUES (%(sample_id)s, %(sample_name)s, %(sample_value)s)",
            sample
        )
    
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
        
