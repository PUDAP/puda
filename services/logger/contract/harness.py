"""Processes and broker helpers for the contract suite: nats-server, logger subprocesses,
stream provisioning from infra/nats/jetstream/streams, TLS material and E2E keys."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import nats
from nats.js.api import StreamConfig
from nats.js.errors import NotFoundError
from puda import e2e

LOGGERS = Path(__file__).resolve().parent.parent
REPO = LOGGERS.parent.parent
STREAM_SPECS = REPO / "infra/nats/jetstream/streams"
OBSERVED_STREAMS = ("RESPONSE_QUEUE", "RESPONSE_IMMEDIATE", "ENTITY_EVENTS", "RUN_EVENTS")
CORE_SUBJECTS = ("puda.*.cmd.queue", "puda.*.tlm.health", "puda.*.tlm.stream.>")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def binary(env_name: str, name: str) -> str | None:
    """Path of a test binary from $env_name, else from PATH."""
    path = os.getenv(env_name) or shutil.which(name)
    return path if path and os.access(path, os.X_OK) else None


async def wait_for(check, timeout=20.0, interval=0.1, what="condition"):
    """Poll an (async) callable until it returns a truthy value."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = check()
        if asyncio.iscoroutine(last):
            last = await last
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"timed out waiting for {what} (last: {last!r})")


class Tls:
    """A throwaway CA and a 127.0.0.1 server certificate (trustme)."""

    def __init__(self, directory: Path):
        import trustme

        ca = trustme.CA()
        cert = ca.issue_cert("127.0.0.1", "localhost")
        self.ca = directory / "ca.pem"
        self.cert = directory / "server.pem"
        self.key = directory / "server.key"
        ca.cert_pem.write_to_path(str(self.ca))
        cert.cert_chain_pems[0].write_to_path(str(self.cert))
        cert.private_key_pem.write_to_path(str(self.key))


def write_key(path: Path, key: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("encrypt=" + base64.b64encode(key).decode() + "\n")
    path.chmod(0o600)
    return path


class NatsServer:
    """A nats-server with JetStream on random loopback ports (TLS when given)."""

    def __init__(self, exe: str, directory: Path, tls: Tls | None = None):
        self.port, self.monitor = free_port(), free_port()
        self.tls = tls
        conf = directory / "nats.conf"
        lines = [
            f"listen: 127.0.0.1:{self.port}",
            f"http: 127.0.0.1:{self.monitor}",
            f'jetstream {{ store_dir: "{directory / "js"}" }}',
        ]
        if tls:
            lines.append(f'tls {{ cert_file: "{tls.cert}", key_file: "{tls.key}" }}')
        conf.write_text("\n".join(lines) + "\n")
        self.log = open(directory / "nats.log", "w")
        self.proc = subprocess.Popen([exe, "-c", str(conf)], stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.monitor}/healthz", timeout=1)
                return
            except Exception:
                time.sleep(0.05)
        raise RuntimeError("nats-server did not start")

    @property
    def url(self) -> str:
        return f"{'tls' if self.tls else 'nats'}://127.0.0.1:{self.port}"

    async def connect(self):
        options = e2e.connect_kwargs([self.url], str(self.tls.ca) if self.tls else None)
        return await nats.connect(servers=[self.url], **options)

    def subscriptions(self) -> set[str]:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.monitor}/subsz?subs=1&limit=10000", timeout=2
        ) as response:
            data = json.load(response)
        return {s["subject"] for s in data.get("subscriptions_list") or []}

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


def stream_spec(name: str, **overrides) -> StreamConfig:
    """The provisioned stream config from infra/nats/jetstream/streams/<name>.json."""
    spec = json.loads((STREAM_SPECS / f"{name}.json").read_text())
    spec.update(overrides)
    return StreamConfig.from_response(spec)


async def provision(js, names=OBSERVED_STREAMS, **overrides_by_name):
    """Create streams as setup_streams.sh would (replicas 1)."""
    for name in names:
        await js.add_stream(config=stream_spec(name, **overrides_by_name.get(name, {})))


class LoggerProcess:
    """A logger template started through its real entrypoint with `uv run`."""

    def __init__(self, directory: Path, entry: str, env: dict, log_path: Path, capture_stdout=False):
        self.lines: list[str] = []
        self.log_path = log_path
        self.log = open(log_path, "w")
        base = {k: v for k, v in os.environ.items() if not k.startswith(("NATS_", "PUDA_", "POSTGRES_",
                                                                         "CLICKHOUSE_", "REDUCTSTORE_"))}
        base.pop("VIRTUAL_ENV", None)
        self.proc = subprocess.Popen(
            ["uv", "run", "--frozen", "--no-dev", "--quiet", "python", entry],
            cwd=directory,
            env={**base, "PYTHONUNBUFFERED": "1", **env},
            stdout=subprocess.PIPE if capture_stdout else self.log,
            stderr=self.log,
            text=True,
        )
        if capture_stdout:
            threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.append(line.rstrip("\n"))

    def output(self) -> str:
        self.log.flush()
        return self.log_path.read_text()

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.log.close()


async def consumer_state(js, stream: str, durable: str):
    try:
        info = await js.consumer_info(stream, durable)
    except NotFoundError:
        return None
    return info


async def settled(js, durables: dict[str, str]) -> bool:
    """Every durable has delivered everything and has nothing awaiting an ack."""
    for stream, durable in durables.items():
        info = await consumer_state(js, stream, durable)
        if info is None or info.num_pending or info.num_ack_pending:
            return False
    return True
