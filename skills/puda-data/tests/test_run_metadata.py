"""Run metadata and protocol lookup against databases built from the CLI's real
schemas: apps/cli/internal/db/init.sql (current) and the legacy schemas in
apps/cli/internal/db/testdata. Run from the repository root:

    uv run --no-project --with pandas --with pytest pytest -q skills/puda-data/tests
"""
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import extractor  # noqa: E402

CLI_DB = Path(__file__).resolve().parents[3] / "apps/cli/internal/db"
CURRENT = CLI_DB / "init.sql"
LEGACY = sorted((CLI_DB / "testdata").glob("*.sql"))  # protocol keyed by protocol_id
if not CURRENT.exists():
    pytest.skip("needs the PUDA repository (apps/cli/internal/db)", allow_module_level=True)

COMMANDS = '[{"name":"CV","params":{"cycles":1},"step_number":1,"machine_id":"biologic"}]'
EDITED = '[{"name":"CV","params":{"cycles":2},"step_number":1,"machine_id":"biologic"}]'
SHA, EDITED_SHA = (hashlib.sha256(c.encode()).hexdigest() for c in (COMMANDS, EDITED))
NOTES = "[2026-01-01T00:01:00Z] Observed drift. [plot](reports/plot.png)\n[2026-01-01T00:02:00Z] Δ stable."
RUN_COLUMNS = ("run_id, protocol_id, protocol_sha256, protocol_description, username, user_id, steps, notes, "
               "status, ended_at, error, created_at")


@pytest.fixture
def database(tmp_path, monkeypatch):
    """Build puda.db from a CLI schema file, then insert rows: [(sql, params), ...]."""
    path = tmp_path / "puda.db"
    monkeypatch.setattr(extractor, "get_db_path", lambda: path)

    def build(schema: Path, rows):
        with sqlite3.connect(path) as conn:
            conn.executescript(schema.read_text())
            for sql, params in rows:
                conn.execute(sql, params)
            conn.executemany(
                "INSERT INTO command_log (run_id, step_number, command_name, payload, machine_id, created_at) "
                "VALUES (?, ?, ?, '{}', ?, ?)",
                [("r1", 3, "OCV", "first", "2026-01-01T00:00:02Z"), ("r1", 1, "CV", None, "2026-01-01T00:00:01Z")],
            )
        return path

    return build


def test_current_schema_run_info_listing_and_protocol(database):
    protocol = "INSERT INTO protocol (sha256, commands, created_at) VALUES (?, ?, ?)"
    run = f"INSERT INTO run ({RUN_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
    database(CURRENT, [
        (protocol, (SHA, COMMANDS, "2026-01-01")),
        (protocol, (EDITED_SHA, EDITED, "2026-01-02")),
        (run, ("r1", "cv", SHA, "first", "zhao", "u1", "1,3-4", NOTES, "completed",
               "2026-01-01T00:10:00.000000000Z", None, "2026-01-01")),
        (run, ("r2", "cv", EDITED_SHA, "two cycles", "lee", "u2", None, None, "failed",
               "2026-01-02T00:10:00.000000000Z", "boom", "2026-01-02")),
        ("INSERT INTO run (run_id, username, user_id, status, created_at) VALUES (?,?,?,?,?)",
         ("manual", "zhao", "u1", "running", "2026-01-03")),
    ])
    assert extractor.get_run_info("r1") == {
        "run_id": "r1", "protocol_id": "cv", "created_at": "2026-01-01", "steps": "1,3-4", "notes": NOTES,
        "protocol_sha256": SHA, "protocol_description": "first", "username": "zhao", "user_id": "u1",
        "status": "completed", "ended_at": "2026-01-01T00:10:00.000000000Z", "error": None,
        "commands": [{"step": 1, "name": "CV", "device": "unknown"}, {"step": 3, "name": "OCV", "device": "first"}],
    }
    assert extractor.get_run_info("missing") == {}
    runs = extractor.list_all_runs()
    assert [(r["run_id"], r["status"]) for r in runs] == [("manual", "running"), ("r2", "failed"), ("r1", "completed")]
    assert sorted(runs[2]["commands"]) == ["CV", "OCV"] and runs[0]["commands"] == []
    assert extractor.list_all_runs(limit=1) == runs[:1] and extractor.list_all_runs(limit=0) == []
    assert extractor.get_runs_by_type("CV") == [("r1", 1, "2026-01-01T00:00:01Z")]
    # Commands come through protocol_sha256; label and description from the run.
    assert extractor.get_run_protocol("r1") == {
        "protocol_id": "cv", "description": "first", "sha256": SHA, "commands": json.loads(COMMANDS),
        "created_at": "2026-01-01", "username": "zhao", "user_id": "u1",
    }
    assert extractor.get_run_protocol("r2")["commands"] == json.loads(EDITED)
    assert extractor.get_protocol("cv")["sha256"] == EDITED_SHA  # the latest run with the label
    assert extractor.get_run_protocol("manual") == {} and extractor.get_run_protocol("missing") == {}


@pytest.mark.parametrize("schema", LEGACY, ids=lambda p: p.stem)
def test_legacy_schema_is_read_without_migration(database, schema):
    path = database(schema, [
        ("INSERT INTO protocol (protocol_id, user_id, username, description, commands, created_at) "
         "VALUES (?, ?, ?, ?, ?, ?)", ("cv", "u1", "zhao", "old", COMMANDS, "2026-01-01")),
        ("INSERT INTO run (run_id, protocol_id, steps, notes, created_at) VALUES (?, ?, ?, ?, ?)",
         ("r1", "cv", "1", NOTES, "2026-01-01")),
    ])
    before = path.read_bytes()
    info = extractor.get_run_info("r1")
    assert (info["steps"], info["notes"]) == ("1", NOTES)
    assert all(info[c] is None for c in ("protocol_sha256", "username", "status", "ended_at", "error"))
    assert extractor.list_all_runs()[0]["notes"] == NOTES
    # Protocol keyed by protocol_id: the commands stored under the label, hashed here.
    protocol = extractor.get_run_protocol("r1")
    assert (protocol["protocol_id"], protocol["description"], protocol["username"]) == ("cv", "old", "zhao")
    assert protocol["sha256"] == SHA and protocol["commands"] == json.loads(COMMANDS)
    assert extractor.get_protocol("cv") == protocol
    assert path.read_bytes() == before
