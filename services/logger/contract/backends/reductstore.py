"""ReductStore via its release binary (RS_DATA_PATH / RS_PORT / RS_API_TOKEN)."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path

from reduct import Client, ReductError

from backends import Backend
from harness import free_port

TOKEN = "contract-token"


class ReductEngine:
    def __init__(self, exe: str, directory: Path):
        self.exe, self.directory, self.port = exe, directory, free_port()
        self.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self):
        self.log = open(self.directory / "reductstore.log", "a")
        env = {**os.environ, "RS_DATA_PATH": str(self.directory / "data"), "RS_PORT": str(self.port),
               "RS_HOST": "127.0.0.1", "RS_API_TOKEN": TOKEN}
        self.proc = subprocess.Popen([self.exe], env=env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(self.url + "/api/v1/alive", timeout=1)
                return
            except Exception:
                if self.proc.poll() is not None:
                    raise RuntimeError("reductstore exited; see " + str(self.directory))
                time.sleep(0.1)
        raise RuntimeError("reductstore did not start")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


class ReductStore(Backend):
    name = "reductstore"
    entry = "main.py"
    durables = {
        "RESPONSE_QUEUE": "reductstore_logger_resp_queue",
        "RESPONSE_IMMEDIATE": "reductstore_logger_resp_immediate",
        "ENTITY_EVENTS": "reductstore_logger_entity_events",
        "RUN_EVENTS": "reductstore_logger_run_events",
    }

    async def setup(self):
        self.bucket = "t_" + uuid.uuid4().hex[:12]

    def env(self):
        return dict(REDUCTSTORE_URL=self.engine.url, REDUCTSTORE_TOKEN=TOKEN, REDUCTSTORE_BUCKET=self.bucket)

    async def records(self, entry: str, body=False):
        async with Client(self.engine.url, api_token=TOKEN) as client:
            try:
                bucket = await client.get_bucket(self.bucket)
                return [(r.labels, json.loads(await r.read_all()) if body else None)
                        async for r in bucket.query(entry)]
            except ReductError as exc:
                if exc.status_code == 404:
                    return []
                raise

    async def entries(self) -> list[str]:
        async with Client(self.engine.url, api_token=TOKEN) as client:
            try:
                bucket = await client.get_bucket(self.bucket)
            except ReductError as exc:
                if exc.status_code == 404:
                    return []
                raise
            return [e.name for e in await bucket.get_entry_list()]

    async def read(self, kind):
        if kind == "commands":
            return [dict(topic=l["topic"], msg_type=l["msg_type"], machine_id=l["machine_id"],
                         protocol_version=l["protocol_version"], command_id=l.get("command_id"),
                         event_ns=int(l["event_ns"]))
                    for l, _ in await self.records("commands")]
        if kind == "telemetry":
            result = [dict(machine_id=l["machine_id"], stream="health", event_ns=int(l["event_ns"]))
                      for l, _ in await self.records("telemetry")]
            for entry in await self.entries():
                if entry.startswith("stream__"):
                    result += [dict(machine_id=l["machine_id"], stream=l["stream"], event_ns=int(l["event_ns"]))
                               for l, _ in await self.records(entry)]
            return result
        if kind == "entity_links":
            return [dict(link_id=l["link_id"], event_ns=int(l["event_ns"]))
                    for l, _ in await self.records("entity_links")]
        if kind == "entities":
            return [dict(entity_id=l["entity_id"], version=int(l["version"]), event_ns=int(l["event_ns"]))
                    for l, _ in await self.records("entities")]
        if kind == "runs":
            return {l["run_id"]: dict(username=b["username"], event_ns=int(l["event_ns"]))
                    for l, b in await self.records("runs", body=True)}
        if kind == "protocols":
            return [l["sha256"] for l, _ in await self.records("protocols")]
        if kind == "run_notes":
            return [dict(note_id=l["note_id"], event_ns=int(l["event_ns"]))
                    for l, _ in await self.records("run_notes")]
        if kind == "run_ends":
            return [dict(run_id=l["run_id"], event_ns=int(l["event_ns"]), status=l["status"])
                    for l, _ in await self.records("run_ends")]
        raise KeyError(kind)

    async def break_store(self):
        self.engine.stop()

    async def repair_store(self):
        self.engine.start()
