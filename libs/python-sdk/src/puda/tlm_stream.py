"""Mark driver methods that are polled and published as telemetry streams.

``EdgeRunner`` calls each ``@tlm_stream`` method every ``interval`` seconds
and publishes the returned dict to ``puda.{machine_id}.tlm.stream.{name}``.
Returning ``None`` skips that sample. Streams are advertised in the ping
reply as ``tlm_streams`` so ``puda machine info`` can list them.

A method may be both a ``@command`` and a ``@tlm_stream``.

A command publishes its own live data with :func:`publish_stream`.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar

_TLM_STREAM_ATTR = "__puda_tlm_stream__"
_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")

F = TypeVar("F")

# Set by the edge for the thread that runs a command.
_command_publisher: ContextVar[Callable[[str, dict[str, Any]], Any] | None] = ContextVar(
    "puda_command_publisher", default=None
)


def publish_stream(name: str, data: dict[str, Any]) -> None:
    """Publish live data of the running command on ``puda.{machine_id}.tlm.stream.{name}``.

    Call it from a ``@command`` method, or from code that method calls in the
    same thread. The edge adds ``run_id``, ``command_id`` (``None`` if the client
    sent none) and ``command``, the command's name, to *data*. It returns at once
    and a sample that cannot be sent is lost, so the command still returns its
    complete result. Outside an edge it does nothing.

    Pass new rows as ``{"rows": [...]}`` as soon as they arrive: the edge joins
    them and sends at most one message per ``@data(stream_interval=...)``.
    Data without a ``rows`` list is sent at once.

    Name the stream in ``@data(stream=...)`` so that clients can find it.
    """
    validate_tlm_stream_name(name)
    publish = _command_publisher.get()
    if publish is not None:
        publish(name, data)


class RowJoiner:
    """Joins the ``rows`` one command publishes, to send each stream at most once per *interval*.

    Runs on the event loop. Rows go out early if the rest of the data, e.g. the
    columns, changes: only rows can be joined without losing something.
    """

    def __init__(self, publish: Callable[[str, dict[str, Any]], Awaitable[Any]], interval: float) -> None:
        self._publish = publish
        self._interval = interval
        self._held: dict[str, dict[str, Any]] = {}
        self._sent_at: dict[str, float] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._sending: set[asyncio.Task] = set()
        self._closed = False

    def add(self, name: str, data: dict[str, Any]) -> None:
        held = self._held.get(name)
        if held is not None and {**held, "rows": None} != {**data, "rows": None}:
            self._send(name)
            held = None
        if not isinstance(data.get("rows"), list):
            self._start(name, data)
            return
        if held is not None:
            held["rows"] += data["rows"]
            return
        self._held[name] = {**data, "rows": list(data["rows"])}
        wait = self._sent_at.get(name, float("-inf")) + self._interval - time.monotonic()
        if wait <= 0 or self._closed:
            self._send(name)
        else:
            self._timers[name] = asyncio.get_running_loop().call_later(wait, self._send, name)

    async def close(self) -> None:
        """Send what is held. Rows added later, by a driver that is still stopping, are sent at once."""
        self._closed = True
        for name in list(self._held):
            self._send(name)
        if self._sending:
            await asyncio.wait(self._sending)

    def _send(self, name: str) -> None:
        if timer := self._timers.pop(name, None):
            timer.cancel()
        self._sent_at[name] = time.monotonic()
        self._start(name, self._held.pop(name))

    def _start(self, name: str, data: dict[str, Any]) -> None:
        task = asyncio.get_running_loop().create_task(self._publish(name, data))
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)


@dataclass(frozen=True)
class TlmStreamSpec:
    interval: float
    name: str | None = None


def validate_tlm_stream_name(name: str) -> str:
    """Return *name* if it is a single NATS subject token, else raise ``ValueError``."""
    if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name):
        raise ValueError(
            f"Invalid tlm stream name {name!r}: use letters, digits, '_' or '-'"
        )
    return name


def tlm_stream(interval: float = 1.0, *, name: str | None = None) -> Callable[[F], F]:
    """Publish the decorated method's return value every *interval* seconds.

    Args:
        interval: Seconds between samples. Must be positive. Defaults to 1.
        name: Stream name. Defaults to the method name.
    """
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval <= 0:
        raise ValueError("@tlm_stream interval must be a positive number of seconds")
    if name is not None:
        validate_tlm_stream_name(name)
    spec = TlmStreamSpec(interval=float(interval), name=name)

    def decorator(func: F) -> F:
        setattr(func, _TLM_STREAM_ATTR, spec)
        return func

    return decorator


def get_tlm_stream_spec(func: Any) -> TlmStreamSpec | None:
    """Return ``@tlm_stream`` metadata, or ``None`` if the method has none."""
    value = getattr(inspect.unwrap(func), _TLM_STREAM_ATTR, None)
    return value if isinstance(value, TlmStreamSpec) else None


def iter_tlm_stream_methods(driver: Any) -> list[tuple[str, Any, TlmStreamSpec]]:
    """Return ``(stream_name, function, spec)`` for ``@tlm_stream`` methods on *driver*."""
    streams: list[tuple[str, Any, TlmStreamSpec]] = []
    seen: dict[str, str] = {}
    for attr, func in inspect.getmembers(type(driver), predicate=inspect.isfunction):
        if attr.startswith("_"):
            continue
        spec = get_tlm_stream_spec(func)
        if spec is None:
            continue
        stream_name = validate_tlm_stream_name(spec.name or attr)
        if stream_name in seen:
            raise ValueError(
                f"Duplicate tlm stream name {stream_name!r} on {seen[stream_name]} and {attr}"
            )
        seen[stream_name] = attr
        streams.append((stream_name, func, spec))
    return streams


def tlm_stream_description(func: Any) -> str | None:
    """Return the first docstring paragraph collapsed to one line."""
    doc = inspect.getdoc(func)
    if not doc:
        return None
    first_paragraph, _, _ = doc.strip().partition("\n\n")
    return " ".join(first_paragraph.split()) or None
