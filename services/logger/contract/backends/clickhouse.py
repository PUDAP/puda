"""ClickHouse via the official single `clickhouse` binary (HTTP on loopback)."""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from backends import Backend
from harness import LOGGERS, free_port

INITDB = sorted((LOGGERS / "clickhouse/server/initdb").glob("*.sql"))
USER, PASSWORD = "puda", "contract-password"


def statements(sql: str):
    # Comments contain semicolons: drop them before splitting.
    text = "\n".join(re.sub(r"(^|\s)--.*$", "", line) for line in sql.splitlines())
    return [s.strip() for s in text.split(";") if s.strip()]


class ClickHouseEngine:
    def __init__(self, exe: str, directory: Path):
        self.exe, self.directory = exe, directory
        self.port = free_port()
        (directory / "users.xml").write_text(f"""<clickhouse>
  <users><{USER}><password>{PASSWORD}</password><networks><ip>127.0.0.1</ip></networks>
    <profile>default</profile><quota>default</quota><access_management>1</access_management></{USER}></users>
  <profiles><default/></profiles><quotas><default/></quotas>
</clickhouse>
""")
        (directory / "config.xml").write_text(f"""<clickhouse>
  <logger><level>warning</level><console>0</console><log>{directory}/ch.log</log>
    <errorlog>{directory}/ch.err</errorlog></logger>
  <listen_host>127.0.0.1</listen_host>
  <http_port>{self.port}</http_port>
  <tcp_port>{free_port()}</tcp_port>
  <path>{directory}/data/</path>
  <tmp_path>{directory}/data/tmp/</tmp_path>
  <user_files_path>{directory}/data/user_files/</user_files_path>
  <users_config>{directory}/users.xml</users_config>
  <mark_cache_size>268435456</mark_cache_size>
</clickhouse>
""")
        self.log = open(directory / "server.out", "w")
        self.proc = subprocess.Popen([exe, "server", f"--config-file={directory / 'config.xml'}"],
                                     stdout=self.log, stderr=subprocess.STDOUT, cwd=directory)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                self.query("SELECT 1")
                return
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError("clickhouse server exited; see " + str(directory))
                time.sleep(0.2)
        raise RuntimeError("clickhouse server did not start")

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def query(self, sql: str, body: bytes = b"") -> str:
        request = urllib.request.Request(
            self.url + "/?" + urllib.parse.urlencode({"query": sql}), data=body or None,
            headers={"X-ClickHouse-User": USER, "X-ClickHouse-Key": PASSWORD},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read().decode()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"{sql[:200]!r}: {exc.read().decode()[:500]}") from None

    def rows(self, sql: str) -> list[dict]:
        text = self.query(sql + " FORMAT JSONEachRow")
        return [json.loads(line) for line in text.splitlines() if line]

    def create_database(self) -> str:
        name = "t_" + uuid.uuid4().hex[:12]
        for path in INITDB:
            for statement in statements(path.read_text().replace("puda.", f"{name}.")
                                        .replace("DATABASE IF NOT EXISTS puda", f"DATABASE IF NOT EXISTS {name}")):
                self.query(statement)
        return name

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


class ClickHouse(Backend):
    name = "clickhouse"
    entry = "subscriber.py"
    durables = {
        "RESPONSE_QUEUE": "clickhouse_logger_responses_queue",
        "RESPONSE_IMMEDIATE": "clickhouse_logger_responses_immediate",
        "ENTITY_EVENTS": "clickhouse_logger_entity_events",
        "RUN_EVENTS": "clickhouse_logger_run_events",
    }

    async def setup(self):
        self.database = self.engine.create_database()

    def env(self):
        return dict(CLICKHOUSE_URL=self.engine.url, CLICKHOUSE_USER=USER, CLICKHOUSE_PASSWORD=PASSWORD,
                    CLICKHOUSE_DATABASE=self.database, BATCH_INTERVAL="0.2")

    async def read(self, kind):
        db = self.database
        rows = self.engine.rows
        if kind == "commands":
            return [dict(topic=r["topic"], msg_type=r["msg_type"], machine_id=r["machine_id"],
                         protocol_version=r["protocol_version"], command_id=r["command_id"] or None,
                         event_ns=int(r["event_ns"]))
                    for r in rows(f"SELECT * FROM {db}.command_logs")]
        if kind == "telemetry":
            return [dict(machine_id=r["machine_id"], stream=r["stream"], event_ns=int(r["event_ns"]))
                    for r in rows(f"SELECT * FROM {db}.telemetry")]
        if kind == "entity_links":
            return [dict(link_id=r["link_id"], event_ns=int(r["ns"])) for r in rows(
                f"SELECT link_id, toUnixTimestamp64Nano(linked_at) AS ns FROM {db}.entity_links FINAL")]
        if kind == "entities":
            return [dict(entity_id=r["entity_id"], version=r["version"], event_ns=int(r["ns"])) for r in rows(
                f"SELECT entity_id, version, toUnixTimestamp64Nano(created_at) AS ns FROM {db}.entities FINAL")]
        if kind == "runs":
            return {r["run_id"]: dict(username=r["username"], event_ns=int(r["ns"])) for r in rows(
                f"SELECT run_id, username, toUnixTimestamp64Nano(started_at) AS ns FROM {db}.runs FINAL")}
        if kind == "protocols":
            return [r["sha256"] for r in rows(f"SELECT sha256 FROM {db}.protocols FINAL")]
        if kind == "run_notes":
            return [dict(note_id=r["note_id"], event_ns=int(r["ns"])) for r in rows(
                f"SELECT note_id, toUnixTimestamp64Nano(noted_at) AS ns FROM {db}.run_notes FINAL")]
        if kind == "run_ends":
            return [dict(run_id=r["run_id"], event_ns=int(r["ns"]), status=r["status"]) for r in rows(
                f"SELECT run_id, status, toUnixTimestamp64Nano(ended_at) AS ns FROM {db}.run_ends FINAL")]
        raise KeyError(kind)

    async def break_store(self):
        self.engine.query(f"RENAME TABLE {self.database}.command_logs TO {self.database}.command_logs_broken")

    async def repair_store(self):
        self.engine.query(f"RENAME TABLE {self.database}.command_logs_broken TO {self.database}.command_logs")
