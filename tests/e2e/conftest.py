"""Fixtures for the PUDA e2e suite: a real nats-server, test-edge SDK edges and the built CLI.

Every dependency is required: a missing nats-server, Go toolchain or openssl
fails the session instead of skipping it.

- ``stack``: one broker per variant for the whole session, provisioned from
  ``infra/nats/jetstream/streams/*.json`` the way ``setup_streams.sh`` does
  (that script needs the ``nats`` CLI, so the harness applies the same JSON
  with nats-py). ``plain`` is ``nats://``; ``encrypted`` is ``tls://`` with a
  throwaway CA plus a lab key file shared by the CLI profile and the edges.
- ``e2e``: per test, fresh machine IDs, edges launched through the SDK
  integration launcher (``edge_driver.py`` -> ``tests/edge/driver.py``), a CLI
  with its own HOME/XDG_CONFIG_HOME, a profile for the broker and a project
  created with ``puda init --name e2e``, and a run-event log.
- ``run_log``: where stored run events are read. Today it is a durable
  RUN_EVENTS consumer standing in for a logger; a real logger can replace it
  behind the same interface (``wait``/``events``).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
HARNESS_DIR = REPO / "libs" / "python-sdk" / "tests" / "integration"
SCHEMAS = REPO / "docs" / "edge-protocol" / "v1.0" / "schemas"
DEFAULT_NATS_SERVER = "/home/puda/.hermes/cache/scratch/nats-2.15.3/nats-server-v2.15.3-linux-amd64/nats-server"
DEFAULT_GO = Path.home() / ".local" / "go1.26.2" / "bin" / "go"

NATS_SERVER = (os.environ.get("PUDA_NATS_SERVER")
               or (DEFAULT_NATS_SERVER if Path(DEFAULT_NATS_SERVER).exists() else shutil.which("nats-server"))
               or DEFAULT_NATS_SERVER)
os.environ["PUDA_NATS_SERVER"] = NATS_SERVER  # read by nats_harness.Broker
sys.path.insert(0, str(HARNESS_DIR))

import nats  # noqa: E402
from jsonschema import Draft202012Validator  # noqa: E402
from nats.js.api import ConsumerConfig, DeliverPolicy, StreamConfig  # noqa: E402

from nats_harness import STREAMS_DIR, Broker, Edge, write_key_file  # noqa: E402
from puda import e2e as crypto  # noqa: E402


def wait_until(check: Callable[[], Any], timeout: float = 15, what: str = "condition") -> Any:
    """Poll ``check`` until it returns a truthy value; fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.05)


# --------------------------------------------------------------------------- asyncio


class Aio:
    """An event loop on a background thread, so sync tests can drive nats-py."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro, timeout: float = 30) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


# --------------------------------------------------------------------------- dependencies


def _fail(message: str) -> None:
    pytest.fail(message, pytrace=False)


@pytest.fixture(scope="session")
def aio():
    loop = Aio()
    yield loop
    loop.close()


@pytest.fixture(scope="session")
def cli_binary(tmp_path_factory) -> Path:
    """Build the CLI once per session from apps/cli."""
    go = os.environ.get("PUDA_GO") or (str(DEFAULT_GO) if DEFAULT_GO.exists() else shutil.which("go"))
    if not go or not (Path(go).is_file() and os.access(go, os.X_OK)):
        _fail(f"Go toolchain not found (got {go!r}; set PUDA_GO or install it at {DEFAULT_GO})")
    out = tmp_path_factory.mktemp("cli") / "puda"
    build = subprocess.run([go, "build", "-o", str(out), "./cmd/puda"], cwd=REPO / "apps" / "cli",
                           capture_output=True, text=True, timeout=600)
    if build.returncode != 0:
        _fail(f"go build failed:\n{build.stderr}")
    return out


@pytest.fixture(scope="session")
def _deps() -> None:
    if not (Path(NATS_SERVER).is_file() and os.access(NATS_SERVER, os.X_OK)):
        _fail(f"nats-server not found at {NATS_SERVER} (set PUDA_NATS_SERVER)")
    if shutil.which("openssl") is None:
        _fail("openssl is required for the encrypted (tls://) broker")


# --------------------------------------------------------------------------- broker stack


@dataclass
class Stack:
    """One broker variant and the lab key its clients share."""

    name: str
    broker: Broker
    aio: Aio
    key_file: Path | None

    @property
    def encrypted(self) -> bool:
        return self.key_file is not None

    def open(self, subject: str, data: bytes) -> bytes:
        return crypto.Context(self.key_file).open_payload(subject, data)

    async def _js(self):
        nc = await nats.connect(self.broker.url, **self.broker.connect_kwargs())
        return nc, nc.jetstream()

    def delete_stream(self, name: str) -> None:
        async def go():
            nc, js = await self._js()
            try:
                await js.delete_stream(name)
            finally:
                await nc.close()
        self.aio.run(go())

    def restore_stream(self, name: str) -> None:
        async def go():
            nc, js = await self._js()
            try:
                config = json.loads((STREAMS_DIR / f"{name}.json").read_text())
                await js.add_stream(StreamConfig.from_response(config))
            finally:
                await nc.close()
        self.aio.run(go())

    def queued(self, machine_id: str) -> int:
        """Commands waiting in COMMAND_QUEUE for ``machine_id``."""
        async def go():
            nc, js = await self._js()
            try:
                info = await js.stream_info("COMMAND_QUEUE", subjects_filter=f"puda.{machine_id}.cmd.queue")
                return (info.state.subjects or {}).get(f"puda.{machine_id}.cmd.queue", 0)
            finally:
                await nc.close()
        return self.aio.run(go())


@pytest.fixture(scope="session")
def _stacks(_deps, aio):
    made: dict[str, Stack] = {}

    def get(name: str) -> Stack:
        if name not in made:
            broker = Broker(tls=name == "encrypted")
            broker.start()
            aio.run(broker.provision())
            key = write_key_file(broker.dir / "e2e.key") if name == "encrypted" else None
            made[name] = Stack(name, broker, aio, key)
        return made[name]

    yield get
    for stack in made.values():
        stack.broker.cleanup()


@pytest.fixture(params=["plain", "encrypted"])
def stack(request, _stacks) -> Stack:
    return _stacks(request.param)


plain_only = pytest.mark.parametrize("stack", ["plain"], indirect=True)


# --------------------------------------------------------------------------- CLI


@dataclass
class Result:
    args: tuple[str, ...]
    code: int
    out: str
    err: str

    @property
    def json(self) -> Any:
        return json.loads(self.out)

    def __str__(self) -> str:
        return f"puda {' '.join(self.args)} -> {self.code}\nstdout:\n{self.out}\nstderr:\n{self.err}"


class Proc:
    """A CLI process running in the background; output goes to files."""

    def __init__(self, args: tuple[str, ...], popen: subprocess.Popen, out: Path, err: Path) -> None:
        self.args, self.popen, self._out, self._err = args, popen, out, err

    def out(self) -> str:
        return self._out.read_text(errors="replace")

    def err(self) -> str:
        return self._err.read_text(errors="replace")

    def signal(self, sig: int) -> None:
        self.popen.send_signal(sig)

    def wait(self, timeout: float = 60) -> Result:
        try:
            code = self.popen.wait(timeout)
        except subprocess.TimeoutExpired:
            self.popen.kill()
            self.popen.wait(5)
            raise AssertionError(f"puda {' '.join(self.args)} still running after {timeout}s\n{self.err()}")
        return Result(self.args, code, self.out(), self.err())

    def kill(self) -> None:
        if self.popen.poll() is None:
            self.popen.kill()
            self.popen.wait(5)


class Cli:
    """The built CLI with an isolated HOME, run from ``cwd``."""

    def __init__(self, binary: Path, home: Path, cwd: Path) -> None:
        self.binary, self.home, self.cwd = binary, home, cwd
        self.procs: list[Proc] = []
        cwd.mkdir(parents=True, exist_ok=True)
        self.env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "PUDA_NO_UPDATE_NOTIFIER": "1",
            "PATH": os.environ.get("PATH", ""),
            "TMPDIR": str(home / "tmp"),
        }
        (home / "tmp").mkdir(parents=True, exist_ok=True)

    def __call__(self, *args: str, input: str = "", ok: bool | None = True, timeout: float = 90) -> Result:
        proc = subprocess.run([str(self.binary), *args], cwd=self.cwd, env=self.env, input=input,
                              capture_output=True, text=True, timeout=timeout)
        result = Result(args, proc.returncode, proc.stdout, proc.stderr)
        if ok is True:
            assert result.code == 0, str(result)
        elif ok is False:
            assert result.code != 0, str(result)
        return result

    def start(self, *args: str) -> Proc:
        tag = uuid.uuid4().hex[:8]
        out, err = self.home / f"proc-{tag}.out", self.home / f"proc-{tag}.err"
        popen = subprocess.Popen([str(self.binary), *args], cwd=self.cwd, env=self.env,
                                 stdin=subprocess.DEVNULL, stdout=open(out, "wb"), stderr=open(err, "wb"))
        proc = Proc(args, popen, out, err)
        self.procs.append(proc)
        return proc

    def add_profile(self, stack: Stack) -> None:
        args = ["profile", "add", "e2e", "--servers", stack.broker.url]
        if stack.encrypted:
            args += ["--ca", str(stack.broker.ca), "--key", str(stack.key_file)]
        self(*args)

    def db(self, sql: str) -> list[dict[str, Any]]:
        result = self("db", "exec", sql).json
        assert result["status"] == "success", result
        return result.get("data") or []

    def state(self, machine_id: str) -> dict[str, Any]:
        return self("machine", "state", machine_id).json

    def close(self) -> None:
        for proc in self.procs:
            proc.kill()


# --------------------------------------------------------------------------- run events


_VALIDATORS = {
    subject: Draft202012Validator(json.loads((SCHEMAS / f"{schema}.schema.json").read_text()))
    for subject, schema in (("puda.run.start", "run-start"), ("puda.run.note", "run-note"),
                            ("puda.run.end", "run-end"))
}


@dataclass
class RunEvent:
    subject: str
    data: dict[str, Any]
    msg_id: str | None

    @property
    def kind(self) -> str:
        return self.subject.removeprefix("puda.")


class RunLog:
    """Stored run events, read from a durable RUN_EVENTS consumer (a logger stand-in).

    Every event is opened with the stack's key and validated against the spec
    schema. Swap in a real logger behind ``events``/``wait`` when one can run here.
    """

    def __init__(self, stack: Stack) -> None:
        self.stack = stack
        self.durable = f"e2e-{uuid.uuid4().hex[:10]}"
        self.received: list[RunEvent] = []
        self.nc: Any = None
        self.sub: Any = None
        stack.aio.run(self._connect())

    async def _connect(self) -> None:
        if self.nc is None:
            self.nc = await nats.connect(self.stack.broker.url, **self.stack.broker.connect_kwargs())
        js = self.nc.jetstream()
        self.sub = await js.pull_subscribe(
            "puda.run.>", durable=self.durable, stream="RUN_EVENTS",
            config=ConsumerConfig(deliver_policy=DeliverPolicy.NEW, ack_wait=30))

    def reattach(self) -> None:
        """Recreate the consumer, e.g. after RUN_EVENTS was deleted and restored."""
        self.stack.aio.run(self._connect())

    async def _fetch(self, timeout: float) -> list[RunEvent]:
        try:
            msgs = await self.sub.fetch(50, timeout=timeout)
        except nats.errors.TimeoutError:
            return []
        out = []
        for msg in msgs:
            await msg.ack()
            data = json.loads(self.stack.open(msg.subject, msg.data))
            errors = sorted(e.message for e in _VALIDATORS[msg.subject].iter_errors(data))
            assert not errors, f"{msg.subject} does not match its schema: {errors}\n{data}"
            out.append(RunEvent(msg.subject, data, (msg.headers or {}).get("Nats-Msg-Id")))
        return out

    def poll(self, timeout: float = 0.2) -> list[RunEvent]:
        self.received += self.stack.aio.run(self._fetch(timeout), timeout + 10)
        return self.received

    def events(self, run_id: str | None = None, kind: str | None = None) -> list[RunEvent]:
        return [e for e in self.received
                if (run_id is None or e.data.get("run_id") == run_id) and (kind is None or e.kind == kind)]

    def wait(self, kind: str, run_id: str | None = None, timeout: float = 30,
             where: Callable[[RunEvent], bool] = lambda e: True) -> RunEvent:
        def found():
            self.poll()
            return next((e for e in self.events(run_id, kind) if where(e)), None)
        return wait_until(found, timeout, f"{kind} for run {run_id}")

    def settle(self, quiet: float = 1.0) -> list[RunEvent]:
        """Fetch until nothing new arrives for ``quiet`` seconds (to count events)."""
        while self.stack.aio.run(self._fetch(quiet), quiet + 10):
            pass
        return self.received

    def close(self) -> None:
        async def go():
            try:
                await self.nc.jetstream().delete_consumer("RUN_EVENTS", self.durable)
            except Exception:
                pass
            await self.nc.close()
        self.stack.aio.run(go())


@pytest.fixture
def run_log(stack: Stack):
    log = RunLog(stack)
    yield log
    log.close()


# --------------------------------------------------------------------------- per-test world


class CmdTap:
    """Records every subject published under ``puda.<machine>.cmd.`` (what reached the edge)."""

    def __init__(self, stack: Stack, machine_id: str) -> None:
        self.stack, self.subjects = stack, []

        async def go():
            self.nc = await nats.connect(stack.broker.url, **stack.broker.connect_kwargs())

            async def record(msg):
                if ".cmd.response." not in msg.subject:
                    self.subjects.append(msg.subject)
            await self.nc.subscribe(f"puda.{machine_id}.cmd.>", cb=record)
            await self.nc.flush()
        stack.aio.run(go())

    def close(self) -> None:
        self.stack.aio.run(self.nc.close())


@dataclass
class World:
    stack: Stack
    cli: Cli
    run_log: RunLog
    tmp: Path
    binary: Path
    edges: list[Edge] = field(default_factory=list)
    taps: list[CmdTap] = field(default_factory=list)
    others: list[Cli] = field(default_factory=list)

    def edge(self, kind: str = "full", machine_id: str | None = None, extra_args: tuple[str, ...] = ()) -> Edge:
        machine_id = machine_id or f"e2e-{uuid.uuid4().hex[:8]}"
        edge = Edge(self.stack.broker, machine_id, kind, key_file=self.stack.key_file, extra_args=extra_args)
        edge.start()
        self.edges.append(edge)
        self.wait_online(edge)
        return edge

    def wait_online(self, edge: Edge, timeout: float = 30) -> None:
        def online():
            result = self.cli("machine", "info", edge.machine_id, "--timeout", "300ms", ok=None)
            return result.code == 0 and result.json["responded"] == 1
        wait_until(online, timeout, f"edge {edge.machine_id} online")
        # The catalog and the first state land right after the pong starts answering.
        wait_until(lambda: self.cli("machine", "state", edge.machine_id, ok=None).code == 0, timeout,
                   f"state of {edge.machine_id}")

    def tap(self, machine_id: str) -> CmdTap:
        tap = CmdTap(self.stack, machine_id)
        self.taps.append(tap)
        return tap

    def other_cli(self, name: str = "other", project: bool = False) -> Cli:
        """Another operator: its own HOME and profile, optionally its own project."""
        cli = Cli(self.binary, self.tmp / name, self.tmp / name / "project")
        cli.add_profile(self.stack)
        if project:
            cli("init", "--name", f"e2e-{name}")
        self.others.append(cli)
        return cli

    def protocol(self, commands: list[dict[str, Any]], protocol_id: str | None = None) -> tuple[Path, str]:
        protocol_id = protocol_id or f"p-{uuid.uuid4().hex[:8]}"
        path = self.cli.cwd / f"{protocol_id}.json"
        path.write_text(json.dumps({"protocol_id": protocol_id, "description": "e2e protocol",
                                    "commands": commands}))
        return path, protocol_id


@pytest.fixture
def e2e(stack: Stack, run_log: RunLog, cli_binary: Path, tmp_path: Path):
    cli = Cli(cli_binary, tmp_path / "home", tmp_path / "home" / "project")
    cli.add_profile(stack)
    cli("init", "--name", "e2e")
    world = World(stack, cli, run_log, tmp_path, cli_binary)
    yield world
    for c in [cli, *world.others]:
        c.close()
    for edge in world.edges:
        edge.stop()
    for tap in world.taps:
        tap.close()


def wait_log(edge: Edge, text: str, timeout: float = 15, count: int = 1) -> None:
    wait_until(lambda: edge.output().count(text) >= count, timeout, f"{text!r} x{count} in the {edge.machine_id} log")


