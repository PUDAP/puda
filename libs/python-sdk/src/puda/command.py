"""Mark driver methods that may be advertised and invoked as remote commands.

``EdgeRunner`` only exposes methods decorated with ``@command``. Inherited
serial APIs and other undecorated public methods are neither advertised nor
callable over NATS. Drivers with no ``@command`` methods fail with
``SDK_UPDATE_ERROR``.

``@safety`` optionally attaches advisory safety context to a ``@command``
method. It is published in the machine command catalog for agents; it does
not change dispatch. ``@safety`` without ``@command`` is ignored.

Lifecycle hooks (``LIFECYCLE_HOOKS``: ``pause``, ``resume``, ``reset``,
``estop``, ``abort``, ``shutdown``) are methods marked ``@hook``. The edge
calls them itself as part of the matching protocol action; they are listed in
the catalog's ``hooks`` field, never as commands, and cannot be queued. A
misnamed, undecorated or ``@command``-decorated hook is a driver error
(``LifecycleHookError``), so a driver never runs without a hook its author
wrote.

Command failure is exception-based. A handler that does not succeed must
raise; returning ``False`` is still a successful PUDA response whose payload
is ``{"result": false}``.
"""
from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from .tlm_stream import validate_tlm_stream_name

logger = logging.getLogger(__name__)

_COMMAND_ATTR = "__puda_command__"
_CONCURRENT_ATTR = "__puda_concurrent__"
_HOOK_ATTR = "__puda_hook__"
_SAFETY_ATTR = "__puda_safety__"
_DATA_ATTR = "__puda_data__"

LIFECYCLE_HOOKS = ("pause", "resume", "reset", "estop", "abort", "shutdown")

MIN_COMMAND_SDK_VERSION = "0.0.17"
SDK_UPDATE_ERROR = f"Update SDK to {MIN_COMMAND_SDK_VERSION}"

F = TypeVar("F")


def _optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("@safety requires and forbidden_when must be strings")
    stripped = value.strip()
    return stripped or None


@dataclass(frozen=True)
class CommandSafety:
    """Advisory safety metadata published with a ``@command`` method."""

    summary: str
    hazards: tuple[str, ...] = ()
    requires: str | None = None
    forbidden_when: str | None = None
    confirm: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "hazards": list(self.hazards),
            "requires": self.requires,
            "forbidden_when": self.forbidden_when,
            "confirm": self.confirm,
        }

    def format_lines(self) -> list[str]:
        lines = ["    safety:", f"        {self.summary}"]
        if self.hazards:
            lines.append(f"        hazards: {', '.join(self.hazards)}")
        if self.requires:
            lines.append(f"        requires: {self.requires}")
        if self.forbidden_when:
            lines.append(f"        forbidden_when: {self.forbidden_when}")
        lines.append(f"        confirm: {str(self.confirm).lower()}")
        return lines


@dataclass(frozen=True)
class CommandData:
    """Description of the data a ``@command`` method produces."""

    summary: str
    format: str | None = None
    uses: tuple[str, ...] = ()
    stream: str | None = None
    stream_interval: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "format": self.format,
            "uses": list(self.uses),
            "stream": self.stream,
        }


def command(func: F | None = None, *, concurrent: bool = False) -> F | Callable[[F], F]:
    """Mark a driver method as a remotely callable PUDA command.

    The method must raise an exception to indicate failure. Returning
    ``False`` is treated as success and serialized as ``{"result": false}``.

    ``@command(concurrent=True)`` lets the command run at the same time as other
    concurrent commands of the same run, for example on two channels of one
    instrument. Each then runs in its own thread, so the driver must be safe for
    that, must raise when two commands conflict (such as two on one channel),
    and ``estop`` and ``abort`` must stop all of them. Other commands always
    have the machine to themselves.
    """

    def decorator(func: F) -> F:
        setattr(func, _COMMAND_ATTR, True)
        setattr(func, _CONCURRENT_ATTR, concurrent)
        return func

    return decorator if func is None else decorator(func)


def hook(func: F) -> F:
    """Mark a driver method as a lifecycle hook: a method the edge calls for you.

    The method name says which hook it is and must be one of
    ``LIFECYCLE_HOOKS``. Hooks are not commands: they cannot be queued or used
    as protocol steps.
    """
    name = getattr(func, "__name__", "")
    if name not in LIFECYCLE_HOOKS:
        raise LifecycleHookError(
            f"@hook on {getattr(func, '__qualname__', name)}: a hook must be named one of "
            f"{', '.join(LIFECYCLE_HOOKS)}"
        )
    setattr(func, _HOOK_ATTR, True)
    return func


def safety(
    *,
    summary: str,
    hazards: Sequence[str] | None = None,
    requires: str | None = None,
    forbidden_when: str | None = None,
    confirm: bool = False,
) -> Callable[[F], F]:
    """Attach advisory safety context to a ``@command`` method.

    All five fields are keyword-only. ``confirm`` defaults to ``False``.
    Set ``confirm=True`` so agents must prompt the operator before executing
    the command. This does not block edge dispatch. ``requires`` and
    ``forbidden_when`` are natural-language context.
    """
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("@safety requires a non-empty summary")

    meta = CommandSafety(
        summary=summary.strip(),
        hazards=tuple(hazards or ()),
        requires=_optional_text(requires),
        forbidden_when=_optional_text(forbidden_when),
        confirm=bool(confirm),
    )

    def decorator(func: F) -> F:
        setattr(func, _SAFETY_ATTR, meta)
        return func

    return decorator


def _validate_stream_template(stream: str, func: Any) -> None:
    if not isinstance(stream, str):
        raise TypeError("@data stream must be a string")
    unknown = set(re.findall(r"{(\w+)}", stream)) - set(inspect.signature(func).parameters)
    if unknown:
        raise ValueError(f"@data stream {stream!r} names unknown parameters: {', '.join(sorted(unknown))}")
    validate_tlm_stream_name(re.sub(r"{\w+}", "x", stream))


def data(
    *,
    summary: str,
    format: str | None = None,
    uses: Sequence[str] | None = None,
    stream: str | None = None,
    stream_interval: float = 1.0,
) -> Callable[[F], F]:
    """Describe the data a ``@command`` method produces.

    ``summary`` says what the data is and means, ``format`` names its form
    (free text, e.g. ``csv``, ``png``, ``xy``, ``mpr``, ``json``), and
    ``uses`` lists what it can be used for. ``stream`` names the telemetry
    stream on which the command publishes this data while it runs (see
    ``publish_stream``); ``{parameter}`` stands for the value of one of the
    command's parameters, e.g. ``ch{channel}``. ``stream_interval`` is the least time in seconds between
    two messages on that stream: the edge joins the ``rows`` published in
    between. All fields are keyword-only.
    """
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("@data requires a non-empty summary")
    if format is not None and not isinstance(format, str):
        raise TypeError("@data format must be a string")
    if isinstance(uses, str):
        raise TypeError("@data uses must be a list of strings")
    if isinstance(stream_interval, bool) or not isinstance(stream_interval, (int, float)) or stream_interval <= 0:
        raise ValueError("@data stream_interval must be a positive number of seconds")

    meta = CommandData(
        summary=summary.strip(),
        format=(format or "").strip() or None,
        uses=tuple(uses or ()),
        stream=stream,
        stream_interval=float(stream_interval),
    )

    def decorator(func: F) -> F:
        if stream is not None:
            _validate_stream_template(stream, func)
        setattr(func, _DATA_ATTR, meta)
        return func

    return decorator


def is_command(func: Any) -> bool:
    """Return True if *func* was decorated with :func:`command`."""
    return bool(getattr(inspect.unwrap(func), _COMMAND_ATTR, False))


def get_safety(func: Any) -> CommandSafety | None:
    """Return ``@safety`` metadata, or ``None`` if the method has none."""
    value = getattr(inspect.unwrap(func), _SAFETY_ATTR, None)
    return value if isinstance(value, CommandSafety) else None


def get_data(func: Any) -> CommandData | None:
    """Return ``@data`` metadata, or ``None`` if the method has none."""
    value = getattr(inspect.unwrap(func), _DATA_ATTR, None)
    return value if isinstance(value, CommandData) else None


def iter_command_methods(driver: Any) -> list[tuple[str, Any]]:
    """Return ``(name, function)`` pairs for ``@command`` methods on *driver*."""
    cls = type(driver)
    return [
        (name, func)
        for name, func in inspect.getmembers(cls, predicate=inspect.isfunction)
        if not name.startswith("_") and is_command(func)
    ]


def is_concurrent(func: Any) -> bool:
    """Return True if *func* was decorated with ``@command(concurrent=True)``."""
    return bool(getattr(inspect.unwrap(func), _CONCURRENT_ATTR, False))


def concurrent_command_names(driver: Any) -> frozenset[str]:
    """Return the names of the concurrent commands on *driver*."""
    return frozenset(name for name, func in iter_command_methods(driver) if is_concurrent(func))


def resolve_command_names(driver: Any) -> frozenset[str]:
    """Return the names of ``@command`` methods on *driver*."""
    return frozenset(name for name, _ in iter_command_methods(driver))


class LifecycleHookError(TypeError):
    """A lifecycle hook is misnamed, not marked ``@hook``, or marked ``@command``."""


def _is_marked(func: Any, attr: str) -> bool:
    return bool(getattr(inspect.unwrap(func), attr, False)) if callable(func) else False


def _is_puda_class(cls: type) -> bool:
    """Whether *cls* itself marks any method ``@command`` or ``@hook``."""
    return any(
        _is_marked(member, _COMMAND_ATTR) or _is_marked(member, _HOOK_ATTR)
        for member in vars(cls).values()
    )


def resolve_hook_names(driver: Any) -> frozenset[str]:
    """Return the ``@hook`` methods *driver* implements.

    A method with a hook's name but no ``@hook`` raises ``LifecycleHookError``
    when the driver class, or a base class written for PUDA, defines it. One
    inherited from any other class, such as a vendor SDK's ``reset``, is not a
    hook; it is logged and ignored.
    """
    cls = type(driver)
    hooks: set[str] = set()
    undecorated: list[str] = []
    for name in LIFECYCLE_HOOKS:
        owner = next((c for c in cls.__mro__ if name in vars(c)), None)
        member = vars(owner)[name] if owner else getattr(driver, name, None)
        if not callable(member):
            continue
        if _is_marked(member, _HOOK_ATTR):
            hooks.add(name)
        elif owner and (owner is cls or _is_puda_class(owner)):
            undecorated.append(f"{owner.__name__}.{name}")
        else:
            logger.warning(
                "%s.%s comes from outside the driver without @hook; it is not used as a lifecycle hook",
                cls.__name__,
                name,
            )
    if undecorated:
        raise LifecycleHookError(
            f"{', '.join(undecorated)}: decorate lifecycle hooks with @hook (from puda import hook), "
            "or rename the method if the edge should not call it."
        )
    return frozenset(hooks)


def require_command_names(driver: Any) -> frozenset[str]:
    """Return ``@command`` names; raise if there are none or a hook is one."""
    names = resolve_command_names(driver)
    hook_commands = sorted(names & set(LIFECYCLE_HOOKS))
    if hook_commands:
        cls = type(driver).__name__
        methods = ", ".join(f"{cls}.{name}" for name in hook_commands)
        raise LifecycleHookError(
            f"{methods}: lifecycle hooks are not commands. Use @hook instead of @command; "
            "the edge calls them itself."
        )
    if not names:
        raise RuntimeError(SDK_UPDATE_ERROR)
    return names


def _split_doc(doc: str | None) -> tuple[list[str], list[str]]:
    """Split a docstring into the lead description and the remaining body."""
    if not doc:
        return [], []
    lines = doc.split("\n")
    for i, line in enumerate(lines):
        if line.strip() == "":
            return lines[:i], lines[i + 1 :]
    return lines, []


def build_command_catalog(driver: Any) -> tuple[str, list[dict[str, Any]]]:
    """Return advertised command text and a structured catalog for *driver*."""
    methods = iter_command_methods(driver)
    lines: list[str] = []
    catalog: list[dict[str, Any]] = []
    for i, (name, func) in enumerate(methods):
        signature = str(inspect.signature(func))
        doc = inspect.getdoc(func)
        meta = get_safety(func)
        data_meta = get_data(func)
        summary, body = _split_doc(doc)
        lines.append(f"{name}{signature}")
        for line in summary:
            lines.append(f"    {line}")
        if is_concurrent(func):
            lines.append("    concurrent: can run at the same time as other concurrent commands")
        if meta:
            lines.extend(meta.format_lines())
        if body:
            lines.append("")
            for line in body:
                lines.append(f"    {line}")
        if i < len(methods) - 1:
            lines.append("")
        catalog.append(
            {
                "name": name,
                "signature": signature,
                "doc": doc,
                "safety": meta.to_dict() if meta else None,
                "data": data_meta.to_dict() if data_meta else None,
                "concurrent": is_concurrent(func),
            }
        )
    return "\n".join(lines), catalog
