"""Schemas on the real engines: the Postgres startup migrations bring a database
created by the previous release's init.sql to exactly the current init.sql
schema (keeping its rows); the ClickHouse init scripts are idempotent and add
command_id to an older table; the README query examples run."""

import re

import psycopg

from backends.clickhouse import INITDB, statements
from backends.postgres import INIT_SQL
from harness import LOGGERS

PREVIOUS_INIT = LOGGERS / "contract/fixtures/postgres-init-microseconds.sql"


def postgres_schema(conn):
    return (
        conn.execute("SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns "
                     "WHERE table_schema = 'public' ORDER BY 1, 2").fetchall(),
        conn.execute("SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint "
                     "WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2").fetchall(),
        conn.execute("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' "
                     "ORDER BY 1").fetchall(),
    )


def migrate(uri):
    import sys

    sys.path.insert(0, str(LOGGERS / "postgres/logger"))
    try:
        from db_client import SCHEMA_MIGRATIONS
    finally:
        sys.path.pop(0)
    with psycopg.connect(uri) as conn:
        for statement in SCHEMA_MIGRATIONS:
            conn.execute(statement)


def test_postgres_migrations_upgrade_the_previous_schema(engines):
    engine = engines("postgres")
    fresh = engine.create_database(INIT_SQL.read_text())
    old = engine.create_database(PREVIOUS_INIT.read_text())
    with psycopg.connect(engine.uri(old), autocommit=True) as conn:
        conn.execute("INSERT INTO run (run_id) VALUES ('manual')")
        conn.execute("INSERT INTO run_end VALUES ('manual', '2026-12-04 06:00:00.123456', 'u', 'u', "
                     "'completed', NULL, NULL)")
    for database in (fresh, old, old):  # idempotent
        migrate(engine.uri(database))
    with psycopg.connect(engine.uri(fresh)) as a, psycopg.connect(engine.uri(old)) as b:
        assert postgres_schema(a) == postgres_schema(b)
        assert b.execute("SELECT ended_at_ns FROM run_end").fetchall() == [(1796364000123456000,)]


def sql_blocks(readme):
    return re.findall(r"```sql\n(.*?)```", readme.read_text(), re.S)


def test_postgres_readme_queries_run(engines):
    engine = engines("postgres")
    database = engine.create_database(INIT_SQL.read_text())
    with psycopg.connect(engine.uri(database), autocommit=True) as conn:
        for block in sql_blocks(LOGGERS / "postgres/logger/README.md"):
            if "ALTER TABLE" in block:
                continue  # the migration excerpt
            for statement in statements(block.replace("<64 lowercase hex characters>", "0" * 64)):
                conn.execute(statement)


def test_clickhouse_init_scripts_are_idempotent(engines):
    engine = engines("clickhouse")
    database = engine.create_database()
    for path in INITDB:
        for statement in statements(path.read_text().replace("puda.", f"{database}.")
                                    .replace("DATABASE IF NOT EXISTS puda", f"DATABASE IF NOT EXISTS {database}")):
            engine.query(statement)
    tables = {r["name"] for r in engine.rows(f"SELECT name FROM system.tables WHERE database = '{database}'")}
    assert tables == {"command_logs", "telemetry", "entity_links", "entities", "runs", "protocols",
                      "run_notes", "run_ends"}

    # A command_logs table from before erratum E-11 gains command_id ('' for old rows).
    legacy = "t_legacy_" + database[2:]
    schema = (INITDB[0]).read_text()
    old_table = schema.split("CREATE TABLE IF NOT EXISTS puda.telemetry")[0]
    old_table = old_table.replace("    command_id String DEFAULT '',\n", "").replace("puda", legacy)
    for statement in statements(old_table):
        engine.query(statement)
    engine.query(f"INSERT INTO {legacy}.command_logs (event_id, event_ns, received_ns, cmd_name) "
                 "VALUES ('x', 0, 0, 'old')")
    for statement in statements(schema.replace("puda.", f"{legacy}.").replace("EXISTS puda", f"EXISTS {legacy}")):
        engine.query(statement)
    assert engine.rows(f"SELECT cmd_name, command_id FROM {legacy}.command_logs") == [
        {"cmd_name": "old", "command_id": ""}]
    # The README query examples run against the real schema.
    readme = LOGGERS / "clickhouse/server/README.md"
    examples = readme.read_text().split("## Query examples", 1)[1]
    for block in re.findall(r"```sql\n(.*?)```", examples, re.S):
        for statement in statements(block.replace("puda.", f"{database}.")
                                    .replace("<64 lowercase hex characters>", "0" * 64)):
            engine.query(statement)
