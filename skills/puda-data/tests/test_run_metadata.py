"""Run metadata retrieval against disposable SQLite databases (no CLI required)."""
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import extractor


class RunMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "puda.db"
        self.path_patch = patch.object(extractor, "get_db_path", return_value=self.db)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def create_db(self, columns=("steps", "notes")):
        with sqlite3.connect(self.db) as conn:
            extras = "".join(f", {column} TEXT" for column in columns)
            conn.execute("CREATE TABLE run (run_id TEXT PRIMARY KEY, protocol_id TEXT, created_at TEXT" + extras + ")")
            conn.execute("CREATE TABLE command_log (run_id TEXT, step_number INTEGER, command_name TEXT, machine_id TEXT, created_at TEXT)")
            conn.executemany("INSERT INTO run (run_id, protocol_id, created_at) VALUES (?, ?, ?)", [
                ("partial", "protocol", "2026-01-01T00:00:00Z"),
                ("full", "protocol", "2026-01-02T00:00:00Z"),
            ])
            conn.executemany("INSERT INTO command_log VALUES (?, ?, ?, ?, ?)", [
                ("partial", 3, "OCV", "device", "2026-01-01T00:00:02Z"),
                ("partial", 1, "CV", None, "2026-01-01T00:00:01Z"),
            ])
            values = {"steps": "1,3-4", "notes": "[2026-01-01T00:01:00Z] Observed drift. [plot](reports/plot.png)\n[2026-01-01T00:02:00Z] Follow-up: Δ stable."}
            for column in columns:
                conn.execute(f"UPDATE run SET {column}=? WHERE run_id='partial'", (values[column],))
        return values

    def test_run_info_returns_text_and_preserves_command_shape(self):
        values = self.create_db()
        info = extractor.get_run_info("partial")
        absent = {name: None for name in extractor.RUN_METADATA_COLUMNS}
        self.assertEqual(info, {
            "run_id": "partial", "protocol_id": "protocol", "created_at": "2026-01-01T00:00:00Z",
            **absent, **values,
            "commands": [{"step": 1, "name": "CV", "device": "unknown"}, {"step": 3, "name": "OCV", "device": "device"}],
        })
        full = extractor.get_run_info("full")
        self.assertIsNone(full["steps"])
        self.assertIsNone(full["notes"])
        self.assertEqual(full["commands"], [])
        self.assertEqual(extractor.get_run_info("missing"), {})

    def test_listing_returns_metadata_without_changing_commands_or_limits(self):
        values = self.create_db()
        runs = extractor.list_all_runs()
        self.assertEqual([r["run_id"] for r in runs], ["full", "partial"])
        self.assertEqual(runs[1]["steps"], values["steps"])
        self.assertEqual(runs[1]["notes"], values["notes"])
        self.assertCountEqual(runs[1]["commands"], ["CV", "OCV"])
        self.assertEqual(runs[0]["commands"], [])
        self.assertIsNone(runs[0]["steps"])
        self.assertIsNone(runs[0]["notes"])
        self.assertEqual(extractor.list_all_runs(limit=1), runs[:1])
        self.assertEqual(extractor.list_all_runs(limit=0), [])
        self.assertEqual(extractor.get_runs_by_type("CV"), [("partial", 1, "2026-01-01T00:00:01Z")])

    def test_legacy_and_partially_upgraded_schemas_are_read_without_migration(self):
        for columns in ((), ("notes",), ("steps",)):
            with self.subTest(columns=columns):
                self.db.unlink(missing_ok=True)
                values = self.create_db(columns)
                before = self.db.read_bytes()
                info = extractor.get_run_info("partial")
                summary = extractor.list_all_runs()[1]
                for column in ("steps", "notes"):
                    expected = values[column] if column in columns else None
                    self.assertEqual(info[column], expected)
                    self.assertEqual(summary[column], expected)
                self.assertEqual(extractor.get_run_info("missing"), {})
                self.assertEqual(self.db.read_bytes(), before)


COMMANDS = '[{"name":"CV","params":{"cycles":1},"step_number":1,"machine_id":"biologic"}]'
EDITED = '[{"name":"CV","params":{"cycles":2},"step_number":1,"machine_id":"biologic"}]'


class RunProtocolTests(unittest.TestCase):
    """Protocol lookup on the hash-keyed schema and on unmigrated databases."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "puda.db"
        self.path_patch = patch.object(extractor, "get_db_path", return_value=self.db)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def test_commands_come_through_protocol_sha256_and_label_from_run(self):
        sha, edited = hashlib.sha256(COMMANDS.encode()).hexdigest(), hashlib.sha256(EDITED.encode()).hexdigest()
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
                CREATE TABLE protocol (sha256 TEXT PRIMARY KEY, commands TEXT NOT NULL, created_at TIMESTAMP);
                CREATE TABLE run (run_id TEXT PRIMARY KEY, protocol_id TEXT, protocol_sha256 TEXT, protocol_description TEXT,
                    username TEXT, user_id TEXT, steps TEXT, notes TEXT, status TEXT, ended_at TEXT, error TEXT, created_at TIMESTAMP);
                CREATE TABLE command_log (run_id TEXT, step_number INTEGER, command_name TEXT, machine_id TEXT, created_at TEXT);
            """)
            conn.executemany("INSERT INTO protocol VALUES (?, ?, ?)", [(sha, COMMANDS, "2026-01-01"), (edited, EDITED, "2026-01-02")])
            conn.executemany("INSERT INTO run VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
                ("r1", "cv", sha, "first", "zhao", "u1", None, None, "completed", "2026-01-01T00:10:00.000000000Z", None, "2026-01-01"),
                ("r2", "cv", edited, "two cycles", "lee", "u2", "1", None, "failed", "2026-01-02T00:10:00.000000000Z", "boom", "2026-01-02"),
                ("manual", None, None, None, "zhao", "u1", None, None, "running", None, None, "2026-01-03"),
            ])
        self.assertEqual(extractor.get_run_protocol("r1"), {
            "protocol_id": "cv", "description": "first", "sha256": sha,
            "commands": [{"name": "CV", "params": {"cycles": 1}, "step_number": 1, "machine_id": "biologic"}],
            "created_at": "2026-01-01", "username": "zhao", "user_id": "u1",
        })
        self.assertEqual(extractor.get_run_protocol("r2")["commands"][0]["params"], {"cycles": 2})
        self.assertEqual(extractor.get_protocol("cv")["sha256"], edited)  # latest run with the label
        self.assertEqual(extractor.get_run_protocol("manual"), {})
        self.assertEqual(extractor.get_run_protocol("missing"), {})
        info = extractor.get_run_info("r2")
        self.assertEqual((info["status"], info["error"], info["protocol_sha256"]), ("failed", "boom", edited))
        self.assertEqual([r["status"] for r in extractor.list_all_runs()], ["running", "failed", "completed"])

    def test_unmigrated_database_falls_back_to_protocol_id(self):
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
                CREATE TABLE protocol (protocol_id TEXT PRIMARY KEY, project_id TEXT, user_id TEXT, username TEXT,
                    description TEXT, commands TEXT, created_at TIMESTAMP);
                CREATE TABLE run (run_id TEXT PRIMARY KEY, protocol_id TEXT, steps TEXT, notes TEXT, created_at TIMESTAMP);
                CREATE TABLE command_log (run_id TEXT, step_number INTEGER, command_name TEXT, machine_id TEXT, created_at TEXT);
            """)
            conn.execute("INSERT INTO protocol VALUES ('cv', NULL, 'u1', 'zhao', 'old', ?, '2026-01-01')", (COMMANDS,))
            conn.execute("INSERT INTO run VALUES ('r1', 'cv', NULL, NULL, '2026-01-01')")
        before = self.db.read_bytes()
        protocol = extractor.get_run_protocol("r1")
        self.assertEqual((protocol["protocol_id"], protocol["description"], protocol["username"]), ("cv", "old", "zhao"))
        self.assertEqual(protocol["sha256"], hashlib.sha256(COMMANDS.encode()).hexdigest())
        self.assertEqual(extractor.get_protocol("cv"), protocol)
        self.assertIsNone(extractor.get_run_info("r1")["status"])
        self.assertEqual(self.db.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
