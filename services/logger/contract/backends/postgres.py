"""PostgreSQL via pgserver (a real postgres binary, unix socket, no root)."""

from __future__ import annotations

import urllib.parse
import uuid
from pathlib import Path

import psycopg

from backends import Backend
from harness import LOGGERS

INIT_SQL = LOGGERS / "postgres/server/init.sql"


class PostgresEngine:
    def __init__(self, directory: Path):
        import pgserver

        self.server = pgserver.get_server(directory, cleanup_mode="stop")
        query = urllib.parse.urlparse(self.server.get_uri()).query
        self.host = urllib.parse.parse_qs(query)["host"][0]
        self.port = next(p.name.rsplit(".", 1)[1] for p in Path(self.host).glob(".s.PGSQL.*")
                         if not p.name.endswith(".lock"))

    def uri(self, database="postgres") -> str:
        return self.server.get_uri(database)

    def create_database(self, sql: str | None = None) -> str:
        name = "t_" + uuid.uuid4().hex[:12]
        with psycopg.connect(self.uri(), autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {name}")
        if sql:
            with psycopg.connect(self.uri(name), autocommit=True) as conn:
                conn.execute(sql)
        return name

    def stop(self):
        self.server.cleanup()


class Postgres(Backend):
    name = "postgres"
    entry = "main.py"
    durables = {
        "RESPONSE_QUEUE": "logger_resp_queue",
        "RESPONSE_IMMEDIATE": "logger_resp_immediate",
        "ENTITY_EVENTS": "logger_entity_events",
        "RUN_EVENTS": "logger_run_events",
    }

    async def setup(self):
        self.database = self.engine.create_database(INIT_SQL.read_text())

    def env(self):
        return dict(
            POSTGRES_HOST=self.engine.host, POSTGRES_PORT=self.engine.port, POSTGRES_DB=self.database,
            POSTGRES_USER="postgres", POSTGRES_PASSWORD="",
        )

    def query(self, sql: str):
        with psycopg.connect(self.engine.uri(self.database), autocommit=True) as conn:
            cursor = conn.execute(sql)
            return cursor.fetchall() if cursor.description else []

    async def read(self, kind):
        q = self.query
        if kind == "commands":
            return [
                dict(topic=("queue" if m == "command" else f"response.{t}"), msg_type=m, machine_id=mid,
                     protocol_version=v, command_id=c, event_ns=ns)
                for m, t, mid, v, c, ns in q(
                    "SELECT message_type, command_type, machine_id, protocol_version, command_id, "
                    "created_at_ns FROM command_log ORDER BY command_log_id")
            ]
        if kind == "telemetry":
            return [dict(machine_id=m, stream=s, event_ns=ns)
                    for m, s, ns in q("SELECT machine_id, stream, event_ns FROM telemetry")]
        if kind == "entity_links":
            return [dict(link_id=str(i), event_ns=ns)
                    for i, ns in q("SELECT link_id, linked_at_ns FROM entity_link")]
        if kind == "entities":
            return [dict(entity_id=i, version=v, event_ns=ns)
                    for i, v, ns in q("SELECT entity_id, version, created_at_ns FROM entity")]
        if kind == "runs":
            return {r: dict(username=u, event_ns=ns) for r, u, ns in q(
                "SELECT run_id, username, started_at_ns FROM run WHERE started_at_ns IS NOT NULL")}
        if kind == "protocols":
            return [s for (s,) in q("SELECT sha256 FROM protocol")]
        if kind == "run_notes":
            return [dict(note_id=str(i), event_ns=ns) for i, ns in q("SELECT note_id, noted_at_ns FROM run_note")]
        if kind == "run_ends":
            return [dict(run_id=r, event_ns=ns, status=s)
                    for r, ns, s in q("SELECT run_id, ended_at_ns, status FROM run_end")]
        raise KeyError(kind)

    async def break_store(self):
        self.query("ALTER TABLE command_log RENAME TO command_log_broken")

    async def repair_store(self):
        self.query("ALTER TABLE command_log_broken RENAME TO command_log")
