"""
Logger service that listens to NATS command, response, telemetry, entity and
run subjects and writes them to ReductStore.

Speaks PUDA Edge Protocol 1.0 (docs/edge-protocol/edge-protocol-v1.0.md) as
an observer: it never subscribes to `cmd.immediate`, `cmd.ping` or `update`,
and never updates or deletes the provisioned response, entity and run streams.
"""
from __future__ import annotations

import asyncio
import calendar
import hashlib
import json
import logging
import os
import re
import signal
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from nats.aio.client import Client as NATS
from nats.aio.msg import Msg
from nats.errors import NotJSMessageError
from nats.js.api import (
    AckPolicy,
    ConsumerConfig,
    DeliverPolicy,
    RetentionPolicy,
    StorageType,
    StreamConfig,
)
from nats.js.errors import NotFoundError
from puda import e2e

from reduct_client import (
    ENTRY_COMMANDS,
    ENTRY_ENTITIES,
    ENTRY_ENTITY_LINKS,
    ENTRY_PROTOCOLS,
    ENTRY_RUN_ENDS,
    ENTRY_RUN_NOTES,
    ENTRY_RUNS,
    ENTRY_TELEMETRY,
    ReductClient,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

NAMESPACE = "puda"
# Queued requests only. Immediate commands are recorded from RESPONSE_IMMEDIATE:
# subscribing to cmd.immediate would create interest and stop the broker from
# answering "no responders" for offline machines (spec §8.3).
CMD_QUEUE_SUBJECT = f"{NAMESPACE}.*.cmd.queue"
TELEMETRY_HEALTH_SUBJECT = f"{NAMESPACE}.*.tlm.health"
TELEMETRY_STREAM_SUBJECT = f"{NAMESPACE}.*.tlm.stream.>"
RESPONSE_QUEUE_SUBJECT = f"{NAMESPACE}.*.cmd.response.queue"
RESPONSE_IMMEDIATE_SUBJECT = f"{NAMESPACE}.*.cmd.response.immediate"
ENTITY_LINK_SUBJECT = f"{NAMESPACE}.entity.link"
ENTITY_ADD_SUBJECT = f"{NAMESPACE}.entity.add"
ENTITY_EVENTS_SUBJECT = f"{NAMESPACE}.entity.*"
RUN_START_SUBJECT = f"{NAMESPACE}.run.start"
RUN_NOTE_SUBJECT = f"{NAMESPACE}.run.note"
RUN_END_SUBJECT = f"{NAMESPACE}.run.end"
RUN_EVENTS_SUBJECT = f"{NAMESPACE}.run.*"

STREAM_RESPONSE_QUEUE = "RESPONSE_QUEUE"
STREAM_RESPONSE_IMMEDIATE = "RESPONSE_IMMEDIATE"
STREAM_ENTITY_EVENTS = "ENTITY_EVENTS"
STREAM_RUN_EVENTS = "RUN_EVENTS"
# Stream -> filter subject of this logger's durable consumer.
STREAMS = {
    STREAM_RESPONSE_QUEUE: RESPONSE_QUEUE_SUBJECT,
    STREAM_RESPONSE_IMMEDIATE: RESPONSE_IMMEDIATE_SUBJECT,
    STREAM_ENTITY_EVENTS: ENTITY_EVENTS_SUBJECT,
    STREAM_RUN_EVENTS: RUN_EVENTS_SUBJECT,
}
# Provisioned stream settings (spec §5, infra/nats/jetstream/streams/*.json),
# used only to report mismatches: the logger never creates streams.
RESPONSE_STREAM_MAX_AGE = 24 * 3600  # seconds
ENTITY_STREAM_MAX_AGE = 30 * 24 * 3600  # seconds
RUN_STREAM_MAX_AGE = 30 * 24 * 3600  # seconds
STREAM_CONFIGS = {
    STREAM_RESPONSE_QUEUE: StreamConfig(
        name=STREAM_RESPONSE_QUEUE,
        subjects=[RESPONSE_QUEUE_SUBJECT],
        retention=RetentionPolicy.INTEREST,
        storage=StorageType.FILE,
        max_age=RESPONSE_STREAM_MAX_AGE,
    ),
    STREAM_RESPONSE_IMMEDIATE: StreamConfig(
        name=STREAM_RESPONSE_IMMEDIATE,
        subjects=[RESPONSE_IMMEDIATE_SUBJECT],
        retention=RetentionPolicy.INTEREST,
        storage=StorageType.FILE,
        max_age=RESPONSE_STREAM_MAX_AGE,
    ),
    STREAM_ENTITY_EVENTS: StreamConfig(
        name=STREAM_ENTITY_EVENTS,
        subjects=[ENTITY_LINK_SUBJECT, ENTITY_ADD_SUBJECT],
        retention=RetentionPolicy.INTEREST,
        storage=StorageType.FILE,
        max_age=ENTITY_STREAM_MAX_AGE,
        duplicate_window=120,
    ),
    STREAM_RUN_EVENTS: StreamConfig(
        name=STREAM_RUN_EVENTS,
        subjects=[RUN_START_SUBJECT, RUN_NOTE_SUBJECT, RUN_END_SUBJECT],
        retention=RetentionPolicy.INTEREST,
        storage=StorageType.FILE,
        max_age=RUN_STREAM_MAX_AGE,
        duplicate_window=120,
    ),
}

QUEUE_CMD_REQUESTS = "reductstore_logger_cmd_requests"
QUEUE_TELEMETRY = "reductstore_logger_telemetry"
QUEUE_TELEMETRY_STREAM = "reductstore_logger_telemetry_stream"
DURABLE_RESP_QUEUE = "reductstore_logger_resp_queue"
DURABLE_RESP_IMMEDIATE = "reductstore_logger_resp_immediate"
DURABLE_ENTITY_EVENTS = "reductstore_logger_entity_events"
DURABLE_RUN_EVENTS = "reductstore_logger_run_events"
CONSUMERS = {
    STREAM_RESPONSE_QUEUE: DURABLE_RESP_QUEUE,
    STREAM_RESPONSE_IMMEDIATE: DURABLE_RESP_IMMEDIATE,
    STREAM_ENTITY_EVENTS: DURABLE_ENTITY_EVENTS,
    STREAM_RUN_EVENTS: DURABLE_RUN_EVENTS,
}

KEYRING_POLL_SECONDS = 2
# machine_id and telemetry stream names (spec §3, §12); safe as entry names.
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")

# Entity events (spec §12.1, entity-link / entity schemas).
ENTITY_ID_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,31}:[!-~]{1,128}")
REGISTRY_ID_PATTERN = re.compile(r"puda:[!-~]{1,128}")
UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
COMMAND_ID_PATTERN = re.compile(r"[!-~]{1,128}")
TIMESTAMP_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z")
LINK_KEYS = ("link_id", "linked_at", "entity_id", "role", "run_id", "machine_id",
             "command_id", "source", "username", "retracts")
ENTITY_KEYS = ("entity_id", "version", "kind", "label", "attributes", "username", "created_at")
LINK_ROLES = ("input", "output", "subject", "context")
LINK_SOURCES = ("cli", "edge", "external")

# Run events (spec §12.2): exactly these keys, all required.
NOTE_ID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")  # UUIDv7
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
RUN_START_KEYS = ("run_id", "started_at", "username", "user_id", "steps", "project", "protocol")
PROJECT_KEYS = ("project_id", "name", "description")
PROTOCOL_KEYS = ("protocol_id", "description", "sha256", "commands_json")
RUN_NOTE_KEYS = ("note_id", "run_id", "noted_at", "username", "user_id", "text")
RUN_END_KEYS = ("run_id", "ended_at", "username", "user_id", "status", "error", "last_step")
RUN_STATUSES = ("completed", "failed", "aborted")



def valid_command_id(value):
    """header.command_id if usable, else None (erratum E-11).

    It is an optional matching field set by clients: a malformed one (not a
    string, empty, or not 1-128 printable ASCII characters without spaces) is
    ignored with a warning and the message is stored without it, so a bad
    client field never loses a command or its result.
    """
    if value is None:
        return None
    if isinstance(value, str) and 0 < len(value) <= 128 and all("!" <= ch <= "~" for ch in value):
        return value
    logging.getLogger(__name__).warning("Ignoring malformed header.command_id %r", value)
    return None


@dataclass
class Config:
    servers: list[str]
    encrypted: bool
    connect_options: dict
    reductstore_url: str = "http://localhost:8383"
    reductstore_token: str = "reduct"
    reductstore_bucket: str = "puda"
    # Payload keys loaded once from PUDA_E2E_KEY_FILE; disabled in plaintext mode.
    context: e2e.Context = field(default_factory=e2e.Context)

    @classmethod
    def from_env(cls) -> "Config":
        servers = [
            s.strip() for s in os.getenv("NATS_SERVERS", "").split(",") if s.strip()
        ]
        if not servers:
            raise ValueError("Required environment variable 'NATS_SERVERS' is not set")
        ca = os.getenv("PUDA_NATS_CA", "").strip()
        key = os.getenv("PUDA_E2E_KEY_FILE", "").strip()
        if bool(ca) != bool(key):
            raise ValueError("Set both PUDA_NATS_CA and PUDA_E2E_KEY_FILE, or neither")
        encrypted = bool(ca)
        scheme = "tls://" if encrypted else "nats://"
        if any(not s.startswith(scheme) for s in servers):
            raise ValueError(f"This mode requires all NATS_SERVERS URLs to use {scheme}")
        if encrypted:
            if not Path(ca).is_file() or not Path(key).is_file():
                raise ValueError(
                    "PUDA_NATS_CA and PUDA_E2E_KEY_FILE must reference existing files"
                )
            try:
                context = e2e.Context(key)
            except Exception:
                raise ValueError(
                    "PUDA_E2E_KEY_FILE must contain a valid encrypt key"
                ) from None
            if not os.access(key, os.W_OK) or not os.access(Path(key).parent, os.W_OK):
                raise ValueError(
                    "Key file and its directory must be writable for key rotation"
                )
        else:
            context = e2e.Context()
        try:
            options = e2e.connect_kwargs(servers, ca or None)
        except Exception:
            raise ValueError("Cannot load NATS TLS CA certificate") from None
        return cls(
            servers=servers,
            encrypted=encrypted,
            connect_options=options,
            reductstore_url=os.getenv("REDUCTSTORE_URL", "http://localhost:8383"),
            reductstore_token=os.getenv("REDUCTSTORE_TOKEN", "reduct"),
            reductstore_bucket=os.getenv("REDUCTSTORE_BUCKET", "puda"),
            context=context,
        )


class InvalidMessage(ValueError):
    """A payload that does not match the protocol 1.0 shape; logged and dropped."""


class MissingStream(RuntimeError):
    """A required stream is absent: the logger refuses to start."""


def missing_stream_error(stream: str) -> MissingStream:
    return MissingStream(
        f"Stream {stream} does not exist. The logger never creates or updates streams; "
        "provision them with infra/nats/jetstream/setup_streams.sh (run it against this "
        "broker, for example by restarting the NATS deployment that runs it), then "
        "restart the logger."
    )


PROTOCOL_VERSION_PATTERN = re.compile(r"[0-9]+\.[0-9]+")


RFC3339_PATTERN = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})"
)


def timestamp_ns(value: Any) -> Optional[int]:
    """RFC 3339 text (`Z` or an offset, up to 9 fraction digits) to exact
    nanoseconds since the Unix epoch, or None if invalid."""
    match = isinstance(value, str) and RFC3339_PATTERN.fullmatch(value)
    if not match:
        return None
    try:
        moment = datetime.fromisoformat(match[1] + ("+00:00" if match[3] == "Z" else match[3]))
    except ValueError:
        return None
    ns = calendar.timegm(moment.utctimetuple()) * 1_000_000_000 + int((match[2] or "").ljust(9, "0"))
    # ReductStore record timestamps are unsigned microseconds.
    return ns if 0 <= ns < 2**63 else None


def machine_id_from_subject(subject: str) -> Optional[str]:
    parts = subject.split(".")
    if len(parts) >= 2 and parts[0] == NAMESPACE:
        return parts[1]
    return None


def topic_from_subject(subject: str) -> Optional[str]:
    """puda.first.cmd.response.queue -> response.queue"""
    marker = ".cmd."
    index = subject.find(marker)
    if index == -1:
        return None
    return subject[index + len(marker) :]


def stream_name_from_subject(subject: str) -> Optional[str]:
    """puda.first.tlm.stream.pos -> pos"""
    parts = subject.split(".")
    if len(parts) == 5 and parts[0] == NAMESPACE and parts[2:4] == ["tlm", "stream"]:
        return parts[4]
    return None


def telemetry_stream_entry(machine_id: str, stream: str) -> str:
    """One ReductStore entry per machine and telemetry stream."""
    return f"stream__{machine_id}__{stream}"


def unwrap_telemetry(payload: Any) -> tuple[int, dict]:
    """Return (timestamp, data) from the §12 `{timestamp, data}` wrapper."""
    if not isinstance(payload, dict):
        raise InvalidMessage("telemetry must be a JSON object")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise InvalidMessage("telemetry must use the {timestamp, data} wrapper")
    timestamp = timestamp_ns(payload.get("timestamp"))
    if timestamp is None:
        raise InvalidMessage("telemetry timestamp must be RFC 3339")
    return timestamp, data


# Grafana's ReductStore plugin only creates columns from JSON *leaves*, so the
# dashboard reads a string label. Same source as the Influx command log:
# response.message, else response.data, else response.code.
# Grafana queries ReductStore in batch form (`key=value,key=value`). Commas in a
# label value split into fake columns and crash the plugin, so replace them.
# Header values must be Latin-1, so use ASCII `;` rather than a Unicode comma.
RESPONSE_LABEL_MAX_CHARS = 4000


def compact_label(value: Any) -> str:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    text = (
        value.replace("\r", " ")
        .replace("\n", " ")
        .replace(",", ";")
        .encode("ascii", "replace")
        .decode("ascii")
    )
    if len(text) > RESPONSE_LABEL_MAX_CHARS:
        text = text[: RESPONSE_LABEL_MAX_CHARS - 1] + "..."
    return text


def response_column_value(response: dict) -> Optional[str]:
    """Match bears-first: COALESCE(response_message, response_code, '')."""
    message = response.get("message")
    if message not in (None, "", "null"):
        return compact_label(message)
    data = response.get("data")
    if data not in (None, "", "null"):
        return compact_label(data)
    code = response.get("code")
    if code not in (None, ""):
        return compact_label(code)
    return None


def command_labels(subject: str, payload: Any, msg_type: str) -> tuple[int, dict]:
    """Map a protocol 1.0 command/response envelope (§8.1, §8.4) to labels."""
    if not isinstance(payload, dict):
        raise InvalidMessage("envelope must be a JSON object")
    header = payload.get("header")
    command = payload.get("command")
    if not isinstance(header, dict) or not isinstance(command, dict):
        raise InvalidMessage("envelope requires header and command objects")
    response = payload.get("response")
    if msg_type == "response" and not isinstance(response, dict):
        raise InvalidMessage("response envelope requires a response object")
    response = response if isinstance(response, dict) else {}
    # Required on every command and response (§2): without a MAJOR.MINOR
    # header.protocol_version the message is dropped. Any major is stored, so
    # an edge's refusal of another major's command is recorded.
    version = header.get("protocol_version")
    if not isinstance(version, str) or not PROTOCOL_VERSION_PATTERN.fullmatch(version):
        raise InvalidMessage("header.protocol_version must be MAJOR.MINOR")
    step = command.get("step_number")
    if not isinstance(step, int) or isinstance(step, bool) or not -(2**63) <= step < 2**63:
        raise InvalidMessage("command.step_number must be an int64")

    timestamp = timestamp_ns(header.get("timestamp"))
    if timestamp is None:
        raise InvalidMessage("header.timestamp must be RFC 3339")
    labels = {
        "machine_id": header.get("machine_id") or machine_id_from_subject(subject),
        "topic": topic_from_subject(subject),
        "cmd_name": command.get("name"),
        "msg_type": msg_type,
        "status": response.get("status") if msg_type == "response" else "sent",
        "protocol_version": version,
        "username": header.get("username"),
        "run_id": header.get("run_id"),
        # Optional client-set UUID echoed by the edge (§8.1, §8.4, E-11): joins a
        # command record to its response. Absent/empty -> no label.
        "command_id": valid_command_id(header.get("command_id")),
        "subject": subject,
        "user_id": header.get("user_id"),
        "step_number": command.get("step_number"),
    }
    if msg_type == "response":
        labels["response_code"] = response.get("code")
        labels["started_at"] = response.get("started_at")
        labels["completed_at"] = response.get("completed_at")
        response_text = response_column_value(response)
        if response_text:
            labels["response"] = response_text
    return timestamp, labels


def _require(payload: Any, keys: tuple[str, ...], what: str) -> dict:
    if not isinstance(payload, dict):
        raise InvalidMessage(f"{what} must be a JSON object")
    missing = [key for key in keys if key not in payload]
    if missing:
        raise InvalidMessage(f"{what} is missing {', '.join(missing)}")
    return payload


def _match(pattern: re.Pattern, value: Any, name: str, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise InvalidMessage(f"invalid {name}")


def _optional_str(value: Any, name: str, max_length: int = 0) -> None:
    if value is not None and (not isinstance(value, str) or (max_length and len(value) > max_length)):
        raise InvalidMessage(f"invalid {name}")


def event_timestamp(value: Any, name: str) -> int:
    """A §4.3 UTC timestamp (`Z`, up to 9 fractional digits) in nanoseconds."""
    _match(TIMESTAMP_PATTERN, value, name)
    timestamp = timestamp_ns(value)
    if timestamp is None:
        raise InvalidMessage(f"invalid {name}")
    return timestamp


def link_labels(payload: Any) -> tuple[int, dict]:
    """Validate a `puda.entity.link` event (§12.1) and map it to labels."""
    link = _require(payload, LINK_KEYS, "entity link")
    _match(UUID_PATTERN, link["link_id"], "link_id")
    timestamp = event_timestamp(link["linked_at"], "linked_at")
    _match(ENTITY_ID_PATTERN, link["entity_id"], "entity_id")
    if link["role"] not in LINK_ROLES:
        raise InvalidMessage("invalid role")
    run_id = link["run_id"]
    if not isinstance(run_id, str) or not 0 < len(run_id) <= 128:
        raise InvalidMessage("invalid run_id")
    _match(ID_PATTERN, link["machine_id"], "machine_id", nullable=True)
    _match(COMMAND_ID_PATTERN, link["command_id"], "command_id", nullable=True)
    if link["source"] not in LINK_SOURCES:
        raise InvalidMessage("invalid source")
    _optional_str(link["username"], "username")
    _match(UUID_PATTERN, link["retracts"], "retracts", nullable=True)
    labels = {
        key: link[key]
        for key in ("link_id", "entity_id", "role", "run_id", "source",
                    "machine_id", "command_id", "retracts")
    }
    return timestamp, labels


def entity_labels(payload: Any) -> tuple[int, dict]:
    """Validate a `puda.entity.add` registry version (§12.1) and map it to labels."""
    entity = _require(payload, ENTITY_KEYS, "entity")
    _match(REGISTRY_ID_PATTERN, entity["entity_id"], "entity_id")
    version = entity["version"]
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise InvalidMessage("invalid version")
    kind = entity["kind"]
    if not isinstance(kind, str) or not 0 < len(kind) <= 64:
        raise InvalidMessage("invalid kind")
    _optional_str(entity["label"], "label", max_length=256)
    if not isinstance(entity["attributes"], dict):
        raise InvalidMessage("invalid attributes")
    _optional_str(entity["username"], "username")
    timestamp = event_timestamp(entity["created_at"], "created_at")
    labels = {
        "entity_id": entity["entity_id"],
        "version": version,
        "kind": compact_label(kind),
    }
    return timestamp, labels


class ProtocolHashMismatch(InvalidMessage):
    """protocol.sha256 is not the SHA-256 of commands_json; never stored."""


def _exact(payload: Any, keys: tuple[str, ...], what: str) -> dict:
    payload = _require(payload, keys, what)
    extra = sorted(set(payload) - set(keys))
    if extra:
        raise InvalidMessage(f"{what} has unexpected keys {', '.join(extra)}")
    return payload


def _str(value: Any, name: str, non_empty: bool = False) -> str:
    if not isinstance(value, str) or (non_empty and not value):
        raise InvalidMessage(f"invalid {name}")
    return value


def _run_common(event: dict) -> None:
    _str(event["run_id"], "run_id", non_empty=True)
    _str(event["username"], "username")
    _str(event["user_id"], "user_id")


def run_start_records(payload: Any) -> tuple[int, dict, Optional[tuple[bytes, dict]]]:
    """Validate `puda.run.start` (§12.2): (timestamp, run labels, protocol record).

    The protocol record is (exact commands_json UTF-8 bytes, labels), or None
    for a manual run. Raises ProtocolHashMismatch if sha256 does not match.
    """
    start = _exact(payload, RUN_START_KEYS, "run start")
    _run_common(start)
    timestamp = event_timestamp(start["started_at"], "started_at")
    _optional_str(start["steps"], "steps")
    project = _exact(start["project"], PROJECT_KEYS, "project")
    _str(project["project_id"], "project.project_id")
    _str(project["name"], "project.name")
    _optional_str(project["description"], "project.description")
    labels = {
        "run_id": start["run_id"],
        "project_id": compact_label(project["project_id"]),
    }
    protocol = start["protocol"]
    if protocol is None:
        return timestamp, labels, None
    _exact(protocol, PROTOCOL_KEYS, "protocol")
    _str(protocol["protocol_id"], "protocol.protocol_id")
    _optional_str(protocol["description"], "protocol.description")
    _match(SHA256_PATTERN, protocol["sha256"], "protocol.sha256")
    commands = _str(protocol["commands_json"], "protocol.commands_json").encode("utf-8")
    if hashlib.sha256(commands).hexdigest() != protocol["sha256"]:
        raise ProtocolHashMismatch("protocol.sha256 does not match commands_json")
    labels.update(
        protocol_id=compact_label(protocol["protocol_id"]),
        protocol_sha256=protocol["sha256"],
    )
    return timestamp, labels, (commands, {"sha256": protocol["sha256"], "run_id": start["run_id"]})


def run_note_labels(payload: Any) -> tuple[int, dict]:
    """Validate `puda.run.note` (§12.2) and map it to labels."""
    note = _exact(payload, RUN_NOTE_KEYS, "run note")
    _run_common(note)
    _match(NOTE_ID_PATTERN, note["note_id"], "note_id")
    timestamp = event_timestamp(note["noted_at"], "noted_at")
    _str(note["text"], "text", non_empty=True)
    return timestamp, {"run_id": note["run_id"], "note_id": note["note_id"]}


def run_end_labels(payload: Any) -> tuple[int, dict]:
    """Validate `puda.run.end` (§12.2) and map it to labels."""
    end = _exact(payload, RUN_END_KEYS, "run end")
    _run_common(end)
    timestamp = event_timestamp(end["ended_at"], "ended_at")
    if end["status"] not in RUN_STATUSES:
        raise InvalidMessage("invalid status")
    _optional_str(end["error"], "error")
    step = end["last_step"]
    if step is not None and (not isinstance(step, int) or isinstance(step, bool)):
        raise InvalidMessage("invalid last_step")
    # With run_id, the exact event_ns label (added to every record) is the
    # end's identity, finer than the record's microsecond timestamp.
    return timestamp, {
        "run_id": end["run_id"],
        "ended_at": end["ended_at"],
        "status": end["status"],
        "last_step": step,
    }


def is_e2e_frame(data: bytes) -> bool:
    return len(data) >= 34 and data[:2] == b"\xe2\x01"


class LoggerService:
    """Subscribe to PUDA NATS traffic and persist it in ReductStore."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.nc = NATS()
        self.js: Any = None
        self.db = ReductClient(
            url=config.reductstore_url,
            token=config.reductstore_token,
            bucket=config.reductstore_bucket,
        )
        self.key_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        await self.db.connect()
        await self.nc.connect(
            servers=self.config.servers,
            name="puda-reductstore-logger",
            max_reconnect_attempts=-1,
            reconnect_time_wait=2,
            disconnected_cb=self._on_disconnected,
            reconnected_cb=self._on_reconnected,
            error_cb=self._on_error,
            **self.config.connect_options,
        )
        logger.info(
            "Connected to NATS at %s (%s)",
            ", ".join(self.config.servers),
            "E2EE" if self.config.encrypted else "plaintext",
        )
        self.js = self.nc.jetstream()
        await self.ensure_streams()
        await self.sync_keyring()
        if self.config.encrypted:
            self._tasks.append(asyncio.create_task(self._watch_keys()))
        await self._subscribe()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.nc.is_connected:
            await self.nc.drain()
        await self.db.close()
        logger.info("Disconnected from NATS and ReductStore")

    # --- E2E keyring (§13.5) -------------------------------------------------

    async def sync_keyring(self) -> None:
        if not self.config.encrypted:
            return
        async with self.key_lock:
            try:
                kv = await self.js.key_value(e2e.KEYRING_BUCKET)
            except NotFoundError:
                return
            try:
                entry = await kv.get(e2e.KEYRING_KEY)
            except NotFoundError:
                self.config.context.drop_previous()
                return
            plain = self.config.context.open_payload(
                e2e.kv_aad(e2e.KEYRING_BUCKET, e2e.KEYRING_KEY), entry.value
            )
            if self.config.context.adopt_record(plain):
                logger.info("Adopted rotated E2E keyring")

    async def _watch_keys(self) -> None:
        while True:
            await asyncio.sleep(KEYRING_POLL_SECONDS)
            try:
                await self.sync_keyring()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(
                    "Keyring refresh failed (%s); retaining current keys",
                    type(exc).__name__,
                )
                await asyncio.sleep(8)

    # --- JetStream objects (§5) ----------------------------------------------

    async def ensure_streams(self) -> None:
        """Check the observed streams; never create, update or delete one."""
        for name, subject in STREAMS.items():
            spec = STREAM_CONFIGS[name]
            try:
                info = await self.js.stream_info(name)
            except NotFoundError:
                error = missing_stream_error(name)
                logger.error("%s", error)
                raise error from None
            else:
                cfg = info.config
                if cfg.retention == RetentionPolicy.WORK_QUEUE:
                    raise ValueError(
                        f"Stream {name} uses workqueue retention; a logger consumer "
                        "would steal messages from other consumers. Reprovision it "
                        f"with {spec.retention.value} retention"
                    )
                if (
                    not set(spec.subjects) <= set(cfg.subjects or [])
                    or cfg.retention != spec.retention
                    or cfg.storage != spec.storage
                    or cfg.max_age != spec.max_age
                ):
                    logger.warning(
                        "Stream %s does not match the provisioned settings "
                        "(subjects=%s retention=%s storage=%s max_age=%s); "
                        "leaving it unchanged",
                        name,
                        cfg.subjects,
                        cfg.retention,
                        cfg.storage,
                        cfg.max_age,
                    )
            await self.ensure_consumer(name, subject)

    async def ensure_consumer(self, stream: str, subject: str) -> ConsumerConfig:
        """Create this logger's durable push consumer if missing and return it."""
        durable = CONSUMERS[stream]
        try:
            info = await self.js.consumer_info(stream, durable)
        except NotFoundError:
            config = ConsumerConfig(
                durable_name=durable,
                deliver_group=durable,
                deliver_subject=f"reductstore_logger.deliver.{stream.lower()}",
                filter_subject=subject,
                ack_policy=AckPolicy.EXPLICIT,
                deliver_policy=DeliverPolicy.ALL,
            )
            info = await self.js.add_consumer(stream, config=config)
            logger.info("Created durable consumer %s on %s", durable, stream)
        config = info.config
        if (
            config.deliver_group != durable
            or config.filter_subject != subject
            or not config.deliver_subject
            or config.ack_policy != AckPolicy.EXPLICIT
        ):
            raise ValueError(
                f"Incompatible existing consumer {durable} on {stream}; delete it "
                "to let the logger recreate it"
            )
        return config

    # --- Subscriptions -------------------------------------------------------

    async def _subscribe(self) -> None:
        # Core subscriptions: the queued-command subscription observes publishes
        # to COMMAND_QUEUE without competing with the machine's WorkQueue
        # consumer. No cmd.immediate, cmd.ping or update subscriptions (§8.3).
        for subject, group, cb in (
            (CMD_QUEUE_SUBJECT, QUEUE_CMD_REQUESTS, self._on_command_request),
            (TELEMETRY_HEALTH_SUBJECT, QUEUE_TELEMETRY, self._on_telemetry),
            (TELEMETRY_STREAM_SUBJECT, QUEUE_TELEMETRY_STREAM, self._on_telemetry_stream),
        ):
            await self.nc.subscribe(subject, queue=group, cb=cb)

        # Bind to the explicitly created durables; subscribe_bind never creates
        # streams or consumers implicitly.
        for stream, subject in STREAMS.items():
            config = await self.ensure_consumer(stream, subject)
            await self.js.subscribe_bind(
                stream=stream,
                config=config,
                consumer=CONSUMERS[stream],
                cb={
                    STREAM_ENTITY_EVENTS: self._on_entity_event,
                    STREAM_RUN_EVENTS: self._on_run_event,
                }.get(stream, self._on_response),
                manual_ack=True,
            )
        logger.info(
            "Subscribed to %s, %s, %s, %s, %s, %s, %s",
            CMD_QUEUE_SUBJECT,
            TELEMETRY_HEALTH_SUBJECT,
            TELEMETRY_STREAM_SUBJECT,
            RESPONSE_QUEUE_SUBJECT,
            RESPONSE_IMMEDIATE_SUBJECT,
            ENTITY_EVENTS_SUBJECT,
            RUN_EVENTS_SUBJECT,
        )

    async def _on_command_request(self, msg: Msg) -> None:
        await self._write_command(msg, msg_type="command")

    async def _on_response(self, msg: Msg) -> None:
        await self._write_command(msg, msg_type="response")

    async def _on_entity_event(self, msg: Msg) -> None:
        async def write(payload: Any, raw: bytes) -> None:
            if msg.subject == ENTITY_LINK_SUBJECT:
                timestamp, labels = link_labels(payload)
                entry, key = ENTRY_ENTITY_LINKS, ("link_id",)
            elif msg.subject == ENTITY_ADD_SUBJECT:
                timestamp, labels = entity_labels(payload)
                entry, key = ENTRY_ENTITIES, ("entity_id", "version")
            else:
                raise InvalidMessage("unsupported entity subject")
            # Redeliveries and publish retries repeat events (§12.1): an event
            # already stored is acked without a second record.
            if not await self.db.write_once(entry, raw, timestamp, labels, key):
                logger.info("Entity event on %s already stored", msg.subject)

        await self._handle(msg, "entity event", write)

    async def _on_run_event(self, msg: Msg) -> None:
        async def write(payload: Any, raw: bytes) -> None:
            if msg.subject == RUN_START_SUBJECT:
                timestamp, labels, protocol = run_start_records(payload)
                if protocol is not None:
                    # commands_json once per sha256 (first run that carried it),
                    # before the run that references it.
                    commands, protocol_labels = protocol
                    await self.db.write_first(
                        ENTRY_PROTOCOLS, commands, timestamp, protocol_labels, ("sha256",)
                    )
                # One start per run_id: the first stored wins ("manual" is reused).
                stored = await self.db.write_first(ENTRY_RUNS, raw, timestamp, labels, ("run_id",))
            elif msg.subject == RUN_NOTE_SUBJECT:
                timestamp, labels = run_note_labels(payload)
                stored = await self.db.write_once(
                    ENTRY_RUN_NOTES, raw, timestamp, labels, ("note_id",)
                )
            elif msg.subject == RUN_END_SUBJECT:
                timestamp, labels = run_end_labels(payload)
                stored = await self.db.write_once(
                    ENTRY_RUN_ENDS, raw, timestamp, labels, ("run_id", "event_ns")
                )
            else:
                raise InvalidMessage("unsupported run subject")
            if not stored:
                logger.info("Run event on %s already stored", msg.subject)

        await self._handle(msg, "run event", write)

    async def _on_telemetry(self, msg: Msg) -> None:
        async def write(payload: Any, raw: bytes) -> None:
            timestamp, body = unwrap_telemetry(payload)
            labels = {
                "machine_id": machine_id_from_subject(msg.subject),
                "subject": msg.subject,
            }
            for field_name in ("cpu", "mem", "temp", "status"):
                value = body.get(field_name)
                if value is not None:
                    labels[field_name] = value
            await self.db.write(ENTRY_TELEMETRY, raw, timestamp, labels)

        await self._handle(msg, "telemetry", write)

    async def _on_telemetry_stream(self, msg: Msg) -> None:
        async def write(payload: Any, raw: bytes) -> None:
            machine_id = machine_id_from_subject(msg.subject) or ""
            stream = stream_name_from_subject(msg.subject) or ""
            if not ID_PATTERN.fullmatch(machine_id) or not ID_PATTERN.fullmatch(stream):
                raise InvalidMessage("unsupported telemetry stream subject")
            timestamp, _ = unwrap_telemetry(payload)
            labels = {"machine_id": machine_id, "stream": stream, "subject": msg.subject}
            await self.db.write(
                telemetry_stream_entry(machine_id, stream),
                raw,
                timestamp,
                labels,
            )

        await self._handle(msg, "telemetry stream", write)

    async def _write_command(self, msg: Msg, msg_type: str) -> None:
        async def write(payload: Any, raw: bytes) -> None:
            timestamp, labels = command_labels(msg.subject, payload, msg_type)
            await self.db.write(ENTRY_COMMANDS, raw, timestamp, labels)

        await self._handle(msg, msg_type, write)

    async def _handle(self, msg: Msg, kind: str, write) -> None:
        """Open, decode and store one message; ack/nak/term JetStream deliveries."""
        if self.config.encrypted and not is_e2e_frame(msg.data):
            # §13.4: plaintext is rejected while keyed; it never becomes readable.
            logger.error(
                "Dropping plaintext %s on %s: E2EE is enabled (Edge Protocol §13.4)",
                kind, msg.subject,
            )
            await self._finish(msg, "term")
            return
        if not self.config.encrypted and is_e2e_frame(msg.data):
            # §13.4: without a key a sealed frame can never be opened; never retried.
            logger.error(
                "Dropping sealed payload on %s: this logger has no E2EE key "
                "(set PUDA_E2E_KEY_FILE and PUDA_NATS_CA)",
                msg.subject,
            )
            await self._finish(msg, "term")
            return
        try:
            plain = await self._open(msg)
        except Exception as exc:
            logger.error(
                "Cannot decrypt %s on %s (%s)", kind, msg.subject, type(exc).__name__
            )
            # A sealed frame may be readable after the next keyring refresh.
            retry = self.config.encrypted and is_e2e_frame(msg.data)
            await self._finish(msg, "nak" if retry else "term")
            return
        try:
            payload = json.loads(plain.decode("utf-8"))
            # Store the opened (plaintext) JSON so records stay readable.
            await write(payload, plain)
        except (UnicodeDecodeError, json.JSONDecodeError, InvalidMessage) as exc:
            logger.error("Dropping invalid %s on %s: %s", kind, msg.subject, exc)
            await self._finish(msg, "term")
            return
        except Exception:
            logger.exception("Failed to log %s from %s", kind, msg.subject)
            await self._finish(msg, "nak")
            return
        await self._finish(msg, "ack")

    async def _open(self, msg: Msg) -> bytes:
        context = self.config.context
        try:
            return context.open_payload(msg.subject, msg.data)
        except e2e.E2EError:
            if not self.config.encrypted:
                raise
            # A newly rotated message may arrive before the periodic refresh.
            await self.sync_keyring()
            return context.open_payload(msg.subject, msg.data)

    async def _finish(self, msg: Msg, action: str) -> None:
        # Only JetStream deliveries are acked. Core messages never carry a
        # JetStream ack subject; replying to them would confuse requesters.
        if not (msg.reply or "").startswith("$JS.ACK."):
            return
        try:
            if action == "ack":
                await msg.ack()
            elif action == "term":
                await msg.term()
            else:
                await msg.nak(delay=5)
        except NotJSMessageError:
            return

    async def _on_disconnected(self) -> None:
        logger.warning("Disconnected from NATS")

    async def _on_reconnected(self) -> None:
        logger.info("Reconnected to NATS")

    async def _on_error(self, exc: Exception) -> None:
        logger.error("NATS error: %s", exc)


async def main() -> None:
    config = Config.from_env()
    service = LoggerService(config)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    await service.start()
    logger.info("reductstore-logger is running")
    await stop.wait()
    await service.stop()


if __name__ == "__main__":
    asyncio.run(main())
