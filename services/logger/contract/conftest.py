"""Fixtures: one nats-server per test, one real database engine per backend and
session, and the logger under test started through its real entrypoint.

Binaries: PUDA_NATS_SERVER (nats-server), CLICKHOUSE_BINARY (clickhouse),
REDUCTSTORE_BINARY (reductstore); each falls back to PATH. A backend whose
binary is missing is skipped with the reason; set PUDA_CONTRACT_REQUIRED=1 to
fail instead (CI).
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

import corpus
from backends.clickhouse import ClickHouse, ClickHouseEngine
from backends.influxdb import InfluxDB
from backends.postgres import Postgres, PostgresEngine
from backends.reductstore import ReductEngine, ReductStore
from harness import (CORE_SUBJECTS, NatsServer, Tls, binary, provision, settled, wait_for,
                     write_key)
from puda import e2e

BACKENDS = {"clickhouse": ClickHouse, "postgres": Postgres, "influxdb": InfluxDB, "reductstore": ReductStore}
REQUIRED = os.getenv("PUDA_CONTRACT_REQUIRED") == "1"


def unavailable(reason: str):
    if REQUIRED:
        pytest.fail(reason + " (PUDA_CONTRACT_REQUIRED=1)")
    pytest.skip(reason)


@pytest.fixture(scope="session")
def nats_exe():
    exe = binary("PUDA_NATS_SERVER", "nats-server")
    if not exe:
        unavailable("nats-server not found: set PUDA_NATS_SERVER")
    return exe


@pytest.fixture(scope="session")
def engines(tmp_path_factory):
    started = {}

    def get(name):
        if name not in started:
            directory = tmp_path_factory.mktemp(name)
            if name == "postgres":
                started[name] = PostgresEngine(directory / "pg")
            elif name == "clickhouse":
                exe = binary("CLICKHOUSE_BINARY", "clickhouse")
                if not exe:
                    unavailable("clickhouse binary not found: set CLICKHOUSE_BINARY")
                started[name] = ClickHouseEngine(exe, directory)
            elif name == "reductstore":
                exe = binary("REDUCTSTORE_BINARY", "reductstore")
                if not exe:
                    unavailable("reductstore binary not found: set REDUCTSTORE_BINARY")
                started[name] = ReductEngine(exe, directory)
            else:
                started[name] = None
        return started[name]

    yield get
    for engine in started.values():
        if engine is not None:
            engine.stop()


@pytest.fixture(params=sorted(BACKENDS))
async def backend(request, engines, tmp_path):
    instance = BACKENDS[request.param](engines(request.param), tmp_path)
    await instance.setup()
    yield instance
    await instance.teardown()


class Stack:
    """nats-server (+ TLS and keys in E2EE mode), provisioned streams, the logger."""

    def __init__(self, backend, nats_exe, tmp_path: Path, encrypted: bool):
        self.backend, self.tmp = backend, tmp_path
        self.encrypted = encrypted
        self.tls = Tls(tmp_path) if encrypted else None
        self.nats = NatsServer(nats_exe, tmp_path, self.tls)
        self.logger = None
        if encrypted:
            key = os.urandom(32)
            self.logger_key = write_key(tmp_path / "logger-key/e2e.key", key)
            self.context = e2e.Context(write_key(tmp_path / "publisher-key/e2e.key", key))

    async def connect(self):
        self.nc = await self.nats.connect()
        self.js = self.nc.jetstream()

    async def provision(self, **overrides):
        await provision(self.js, **overrides)

    def nats_env(self):
        env = {"NATS_SERVERS": self.nats.url}
        if self.encrypted:
            env.update(PUDA_NATS_CA=str(self.tls.ca), PUDA_E2E_KEY_FILE=str(self.logger_key))
        return env

    def start_logger(self):
        self.logger = self.backend.start_logger(self.nats_env())
        return self.logger

    async def ready(self):
        """The logger is subscribed: core taps exist and every durable is push-bound."""

        async def check():
            if self.logger.proc.poll() is not None:
                raise AssertionError("logger exited:\n" + self.logger.output()[-3000:])
            if not set(CORE_SUBJECTS) <= self.nats.subscriptions():
                return False
            for stream, durable in self.backend.durables.items():
                try:
                    info = await self.js.consumer_info(stream, durable)
                except Exception:
                    return False
                if not info.push_bound:
                    return False
            return True

        await wait_for(check, timeout=60, what=f"{self.backend.name} logger ready")

    async def start(self, **overrides):
        await self.connect()
        await self.provision(**overrides)
        self.start_logger()
        await self.ready()
        return self

    def seal(self, subject: str, data: bytes) -> bytes:
        return self.context.seal(subject, data)

    async def publish(self, kind: str, payload, *, msg_id: str | None = None, raw: bool = False,
                      seal_subject: str | None = None, sealer: e2e.Context | None = None):
        """Publish a corpus payload on its subject (sealed in E2EE mode unless raw, or by sealer)."""
        subject = corpus.SUBJECT[kind]
        data = corpus.dumps(payload)
        if sealer is not None:
            data = sealer.seal(seal_subject or subject, data)
        elif self.encrypted and not raw:
            data = self.seal(seal_subject or subject, data)
        if kind in ("command", "health", "stream"):
            await self.nc.publish(subject, data)
            await self.nc.flush()
        else:
            await self.js.publish(subject, data, headers={"Nats-Msg-Id": msg_id or uuid.uuid4().hex})

    async def read(self, kind: str):
        return await self.backend.read(kind)

    async def wait(self, kind: str, check, timeout=20, what=None):
        last = []

        async def poll():
            last[:] = [await self.read(kind)]
            return last[0] if check(last[0]) else None

        try:
            return await wait_for(poll, timeout=timeout, what=what or f"{kind} on {self.backend.name}")
        except AssertionError as exc:
            raise AssertionError(f"{exc}; read {last!r}; logger log tail:\n"
                                 + self.backend.logger.output()[-2000:]) from None

    async def settled(self):
        """All durables delivered and acked or terminated (nothing NAKed or pending)."""
        await wait_for(lambda: settled(self.js, self.backend.durables), timeout=20,
                       what=f"{self.backend.name} durables settled")

    async def close(self):
        if self.logger is not None:
            self.backend.logger.stop()
        try:
            await self.nc.close()
        except Exception:
            pass
        self.nats.stop()


@pytest.fixture
async def stack(backend, nats_exe, tmp_path):
    (tmp_path / "s").mkdir()
    s = Stack(backend, nats_exe, tmp_path / "s", encrypted=False)
    yield s
    await s.close()


@pytest.fixture
async def e2e_stack(backend, nats_exe, tmp_path):
    (tmp_path / "s").mkdir()
    s = Stack(backend, nats_exe, tmp_path / "s", encrypted=True)
    yield s
    await s.close()
