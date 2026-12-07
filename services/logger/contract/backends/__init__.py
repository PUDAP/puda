"""One adapter per logger template: start its database (or output), start the
logger through its real entrypoint, and read stored data back in a common shape.

Normalized records (lists of dicts unless noted):
  commands      topic, msg_type, machine_id, protocol_version, command_id, event_ns
  telemetry     machine_id, stream, event_ns
  entity_links  link_id, event_ns
  entities      entity_id, version, event_ns
  runs          {run_id: {username, event_ns}}  (the start that won)
  protocols     sha256 (one item per stored protocol)
  run_notes     note_id, event_ns
  run_ends      run_id, event_ns, status
"""

from __future__ import annotations

from pathlib import Path

from harness import LOGGERS, LoggerProcess

KINDS = ("commands", "telemetry", "entity_links", "entities", "runs", "protocols", "run_notes", "run_ends")


class Backend:
    name = ""
    entry = ""
    durables: dict[str, str] = {}
    # Can the test make the store fail and recover (ack-after-persist)? None, or why not.
    no_outage_reason: str | None = None
    capture_stdout = False

    def __init__(self, engine, workdir: Path):
        self.engine = engine
        self.workdir = workdir

    @property
    def directory(self) -> Path:
        return LOGGERS / self.name / "logger"

    async def setup(self):
        """Create this test's isolated database/bucket."""

    async def teardown(self):
        pass

    def env(self) -> dict:
        raise NotImplementedError

    def start_logger(self, nats_env: dict) -> LoggerProcess:
        self.logger = LoggerProcess(
            self.directory, self.entry, {**nats_env, **self.env()},
            self.workdir / f"{self.name}-logger.log", capture_stdout=self.capture_stdout,
        )
        return self.logger

    async def read(self, kind: str):
        raise NotImplementedError

    async def break_store(self):
        raise NotImplementedError

    async def repair_store(self):
        raise NotImplementedError

