"""PUDA NATS input for Telegraf. stdout is exclusively Influx line protocol."""

import asyncio
import calendar
import hashlib
import json
import logging
import math
import os
import re
import signal
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

import nats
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

log = logging.getLogger("subscriber")
# Provisioned by the operator (Edge Protocol 1.0 §5, infra/nats/jetstream/streams);
# the logger only checks them (STREAM.INFO) and refuses to start if one is missing.
STREAMS = {
    name: StreamConfig(
        name=name,
        subjects=[f"puda.*.cmd.response.{name[9:].lower()}"],
        retention=RetentionPolicy.INTEREST,
        storage=StorageType.FILE,
        max_age=86400.0,
    )
    for name in ("RESPONSE_QUEUE", "RESPONSE_IMMEDIATE")
}
STREAMS["ENTITY_EVENTS"] = StreamConfig(
    name="ENTITY_EVENTS",
    subjects=["puda.entity.link", "puda.entity.add"],
    retention=RetentionPolicy.INTEREST,
    storage=StorageType.FILE,
    max_age=2592000.0,
    duplicate_window=120.0,
)
STREAMS["RUN_EVENTS"] = StreamConfig(
    name="RUN_EVENTS",
    subjects=["puda.run.start", "puda.run.note", "puda.run.end"],
    retention=RetentionPolicy.INTEREST,
    storage=StorageType.FILE,
    max_age=2592000.0,
    duplicate_window=120.0,
)
# Durable push queue consumer and its filter subject per stream.
CONSUMERS = {
    "RESPONSE_QUEUE": ("puda_logger_cmd_responses_queue", "puda.*.cmd.response.queue"),
    "RESPONSE_IMMEDIATE": (
        "puda_logger_cmd_responses_immediate",
        "puda.*.cmd.response.immediate",
    ),
    "ENTITY_EVENTS": ("puda_logger_entity_events", "puda.entity.*"),
    "RUN_EVENTS": ("puda_logger_run_events", "puda.run.*"),
}
PROTOCOL_VERSION = re.compile(r"\d+\.\d+")
# Entity events (spec §12.1, docs/edge-protocol/v1.0/schemas/entity*.schema.json).
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ENTITY_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}:[!-~]{1,128}")
UTC_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z"
)
MACHINE_ID = re.compile(r"[A-Za-z0-9_-]+")
COMMAND_ID = re.compile(r"[!-~]{1,128}")
LINK_KEYS = {
    "link_id", "linked_at", "entity_id", "role", "run_id",
    "machine_id", "command_id", "source", "username", "retracts",
}
ENTITY_KEYS = {
    "entity_id", "version", "kind", "label", "attributes", "username", "created_at",
}
# Run events (§12.2): exactly these keys, all required.
NOTE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
RUN_KEYS = {
    "puda.run.start": {
        "run_id", "started_at", "username", "user_id", "steps", "project", "protocol",
    },
    "puda.run.note": {"note_id", "run_id", "noted_at", "username", "user_id", "text"},
    "puda.run.end": {
        "run_id", "ended_at", "username", "user_id", "status", "error", "last_step",
    },
}
PROJECT_KEYS = {"project_id", "name", "description"}
PROTOCOL_KEYS = {"protocol_id", "description", "sha256", "commands_json"}
RUN_STATUSES = ("completed", "failed", "aborted")


class MissingStream(RuntimeError):
    """A required stream is absent: the logger refuses to start."""


def missing_stream_error(stream):
    return MissingStream(
        f"Stream {stream} does not exist. The logger never creates or updates streams; "
        "provision them with infra/nats/jetstream/setup_streams.sh (run it against this "
        "broker, for example by restarting the NATS deployment that runs it), then "
        "restart the logger."
    )


def is_e2e_frame(data):
    """True if data has the §13.1 E2E frame header (format 0x01)."""
    return len(data) >= 34 and data[0] == 0xE2 and data[1] == 0x01


@dataclass
class Config:
    servers: list[str]
    encrypted: bool
    connect_options: dict
    max_ack_pending: int = 20000
    # Payload keys loaded once from PUDA_E2E_KEY_FILE; disabled for plaintext mode.
    context: e2e.Context = field(default_factory=e2e.Context)

    @classmethod
    def from_env(cls):
        servers = [
            s.strip() for s in os.getenv("NATS_SERVERS", "").split(",") if s.strip()
        ]
        if not servers:
            raise ValueError("NATS_SERVERS is required")
        ca = os.getenv("PUDA_NATS_CA", "").strip()
        key = os.getenv("PUDA_E2E_KEY_FILE", "").strip()
        if bool(ca) != bool(key):
            raise ValueError("Set both PUDA_NATS_CA and PUDA_E2E_KEY_FILE, or neither")
        encrypted = bool(ca)
        scheme = "tls://" if encrypted else "nats://"
        if any(not s.startswith(scheme) for s in servers):
            raise ValueError(
                f"This mode requires all NATS_SERVERS URLs to use {scheme}"
            )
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
        try:
            max_pending = int(os.getenv("JS_MAX_ACK_PENDING", "20000"))
            if max_pending <= 0:
                raise ValueError
        except ValueError:
            raise ValueError("JS_MAX_ACK_PENDING must be a positive integer") from None
        return cls(servers, encrypted, options, max_pending, context)


def timestamp_ns(value):
    if not isinstance(value, str):
        raise ValueError("timestamp must be RFC3339")
    match = re.fullmatch(r"(.{19})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", value)
    if not match:
        raise ValueError("timestamp must be RFC3339")
    dt = datetime.fromisoformat(match[1] + match[3].replace("Z", "+00:00"))
    seconds = calendar.timegm(dt.utctimetuple())
    return seconds * 1_000_000_000 + int((match[2] or "").ljust(9, "0"))


def tag_value(value):
    text = str(value)
    if any(c in text for c in "\r\n"):
        raise ValueError("invalid tag characters")
    return (
        text.replace("\\", "\\\\")
        .replace(" ", "\\ ")
        .replace(",", "\\,")
        .replace("=", "\\=")
    )


def field_value(value):
    if isinstance(value, str):
        return (
            '"'
            + value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            + '"'
        )
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and math.isfinite(value):
        # json_v2's untyped JSON numbers are floats; step_number is handled separately.
        return repr(float(value))
    raise ValueError("unsupported field value")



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


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def optional_text(value, max_length=None):
    return value is None or (
        isinstance(value, str) and (max_length is None or len(value) <= max_length)
    )


def entity_point(subject, data):
    """Validate an entity event (§12.1); return measurement, tags, fields, time."""
    if subject == "puda.entity.link":
        if not LINK_KEYS <= data.keys() or not (
            matches(UUID, data["link_id"])
            and matches(UTC_TIME, data["linked_at"])
            and matches(ENTITY_ID, data["entity_id"])
            and data["role"] in ("input", "output", "subject", "context")
            and isinstance(data["run_id"], str)
            and 0 < len(data["run_id"]) <= 128
            and (data["machine_id"] is None or matches(MACHINE_ID, data["machine_id"]))
            and (data["command_id"] is None or matches(COMMAND_ID, data["command_id"]))
            and data["source"] in ("cli", "edge", "external")
            and optional_text(data["username"])
            and (data["retracts"] is None or matches(UUID, data["retracts"]))
        ):
            raise ValueError("invalid entity link")
        # link_id is a tag: it keeps links with equal time and context distinct.
        tags = {
            name: data[name]
            for name in ("link_id", "entity_id", "role", "run_id", "source", "machine_id")
            if data[name] is not None
        }
        fields = {"retracts": field_value(data["retracts"] or "")}
        for name in ("command_id", "username"):
            if data[name] is not None:
                fields[name] = field_value(data[name])
        return "entity_link", tags, fields, timestamp_ns(data["linked_at"])
    if subject == "puda.entity.add":
        version = data.get("version")
        if not ENTITY_KEYS <= data.keys() or not (
            matches(ENTITY_ID, data["entity_id"])
            and data["entity_id"].startswith("puda:")
            and isinstance(version, int)
            and not isinstance(version, bool)
            and 1 <= version < 2**63
            and isinstance(data["kind"], str)
            and 0 < len(data["kind"]) <= 64
            and optional_text(data["label"], 256)
            and isinstance(data["attributes"], dict)
            and optional_text(data["username"])
            and matches(UTC_TIME, data["created_at"])
        ):
            raise ValueError("invalid entity")
        tags = {"entity_id": data["entity_id"], "kind": data["kind"]}
        fields = {
            "version": f"{version}i",
            "attributes": field_value(
                json.dumps(data["attributes"], separators=(",", ":"), allow_nan=False)
            ),
        }
        for name in ("label", "username"):
            if data[name] is not None:
                fields[name] = field_value(data[name])
        return "entity", tags, fields, timestamp_ns(data["created_at"])
    raise ValueError("unsupported entity subject")


class ProtocolHashMismatch(ValueError):
    """protocol.sha256 is not the SHA-256 of commands_json; never stored."""


def run_points(subject, data):
    """Validate a run event (§12.2); return its points (measurement, tags, fields, time).

    A start with a protocol also returns a `protocol` point carrying the exact
    commands_json, after checking its SHA-256.
    """
    keys = RUN_KEYS.get(subject)
    if keys is None:
        raise ValueError("unsupported run subject")
    if data.keys() != keys or not (
        isinstance(data["run_id"], str)
        and data["run_id"] != ""
        and isinstance(data["username"], str)
        and isinstance(data["user_id"], str)
    ):
        raise ValueError("invalid run event")
    common = {
        "username": field_value(data["username"]),
        "user_id": field_value(data["user_id"]),
    }
    tags = {"run_id": data["run_id"]}
    if subject == "puda.run.note":
        if not (
            matches(NOTE_ID, data["note_id"])
            and matches(UTC_TIME, data["noted_at"])
            and isinstance(data["text"], str)
            and data["text"] != ""
        ):
            raise ValueError("invalid run note")
        # note_id is a tag: notes with the same time stay separate rows.
        tags["note_id"] = data["note_id"]
        fields = {**common, "text": field_value(data["text"])}
        return [("run_note", tags, fields, timestamp_ns(data["noted_at"]))]
    if subject == "puda.run.end":
        step = data["last_step"]
        if not (
            matches(UTC_TIME, data["ended_at"])
            and data["status"] in RUN_STATUSES
            and optional_text(data["error"])
            and (
                step is None
                or (isinstance(step, int) and not isinstance(step, bool)
                    and -(2**63) <= step < 2**63)
            )
        ):
            raise ValueError("invalid run end")
        # Series key run_id + time ended_at: one point per (run_id, ended_at).
        fields = {**common, "status": field_value(data["status"])}
        if data["error"] is not None:
            fields["error"] = field_value(data["error"])
        if step is not None:
            fields["last_step"] = f"{step}i"
        return [("run_end", tags, fields, timestamp_ns(data["ended_at"]))]
    project, protocol = data["project"], data["protocol"]
    if not (
        matches(UTC_TIME, data["started_at"])
        and optional_text(data["steps"])
        and isinstance(project, dict)
        and project.keys() == PROJECT_KEYS
        and isinstance(project["project_id"], str)
        and isinstance(project["name"], str)
        and optional_text(project["description"])
        and (
            protocol is None
            or (
                isinstance(protocol, dict)
                and protocol.keys() == PROTOCOL_KEYS
                and isinstance(protocol["protocol_id"], str)
                and optional_text(protocol["description"])
                and matches(SHA256, protocol["sha256"])
                and isinstance(protocol["commands_json"], str)
            )
        )
    ):
        raise ValueError("invalid run start")
    started = timestamp_ns(data["started_at"])
    fields = {
        **common,
        "project_id": field_value(project["project_id"]),
        "project_name": field_value(project["name"]),
        # Logger receive time (ns), never from the payload: readers take the
        # run_id's point with the smallest received_at (first received start wins).
        "received_at": f"{time.time_ns()}i",
    }
    optional = {"steps": data["steps"], "project_description": project["description"]}
    points = []
    if protocol is not None:
        sha256 = protocol["sha256"]
        if hashlib.sha256(protocol["commands_json"].encode("utf-8")).hexdigest() != sha256:
            raise ProtocolHashMismatch("protocol.sha256 does not match commands_json")
        optional.update(
            protocol_id=protocol["protocol_id"],
            protocol_description=protocol["description"],
            protocol_sha256=sha256,
        )
        # Identical content for every run of the same commands; time = this
        # run's start, so a redelivered start overwrites its own point.
        points.append((
            "protocol",
            {"sha256": sha256},
            {"commands_json": field_value(protocol["commands_json"])},
            started,
        ))
    for name, value in optional.items():
        if value is not None:
            fields[name] = field_value(value)
    return [("run", tags, fields, started), *points]


def format_line(measurement, tags, fields, timestamp):
    tag_text = ",".join(
        f"{key}={tag_value(value)}"
        for key, value in sorted(tags.items())
        if value != ""
    )
    field_text = ",".join(
        f"{tag_value(key)}={value}" for key, value in sorted(fields.items())
    )
    return f"{measurement},{tag_text} {field_text} {timestamp}"


def to_line(subject: str, payload: bytes) -> str:
    """Map raw PUDA wire payloads to Influx measurements."""
    data = json.loads(payload)
    if not isinstance(data, dict):
        raise ValueError("payload must be an object")
    if subject.startswith("puda.entity."):
        return format_line(*entity_point(subject, data))
    if subject.startswith("puda.run."):
        # One or two lines (run + protocol), written and acknowledged together.
        return "\n".join(format_line(*point) for point in run_points(subject, data))
    parts = subject.split(".")
    if len(parts) < 4 or parts[0] != "puda":
        raise ValueError("unsupported subject")
    tags = {"subject": subject}
    telemetry = parts[2] == "tlm"
    if telemetry:
        # Protocol 1.0 §12: samples always use the {timestamp, data} wrapper.
        if "timestamp" not in data or not isinstance(data.get("data"), dict):
            raise ValueError("telemetry must use the {timestamp, data} wrapper")
        values = data["data"]
    if parts[2:] == ["tlm", "health"]:
        measurement = "telemetry"
        tags["machine_id"] = parts[1]
        fields = {}
        for name in ("cpu", "mem", "temp"):
            value = values.get(name)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            ):
                fields[name] = field_value(float(value))
        if isinstance(values.get("status"), str) and values["status"]:
            tags["status"] = values["status"]
        if not fields:
            fields["data"] = field_value(payload.decode("utf-8"))
        timestamp = timestamp_ns(data["timestamp"])
    elif len(parts) >= 5 and parts[2:4] == ["tlm", "stream"]:
        measurement = "telemetry_stream"
        tags.update(machine_id=parts[1], stream=".".join(parts[4:]))
        fields = {
            "data": field_value(json.dumps(values, separators=(",", ":"), allow_nan=False))
        }
        timestamp = timestamp_ns(data["timestamp"])
    elif telemetry:
        raise ValueError("unsupported telemetry subject")
    else:
        # Immediate requests are never tapped (§8.3); they arrive via RESPONSE_IMMEDIATE.
        if parts[2:] not in (
            ["cmd", "queue"],
            ["cmd", "response", "queue"],
            ["cmd", "response", "immediate"],
        ):
            raise ValueError("unsupported command subject")
        measurement = "commands"
        response = len(parts) == 5
        header, command = data["header"], data["command"]
        if not isinstance(header, dict) or not isinstance(command, dict):
            raise ValueError("header and command must be objects")
        # Required on every command and response (§2): a message without a
        # MAJOR.MINOR header.protocol_version is invalid and dropped. Any major is
        # stored, so an edge's refusal of another major's command is recorded.
        version = header.get("protocol_version")
        if not isinstance(version, str) or not PROTOCOL_VERSION.fullmatch(version):
            raise ValueError("header.protocol_version must be MAJOR.MINOR")
        tags["protocol_version"] = version
        # Optional client-set ID echoed by the edge (spec 8.1, 8.4, E-11): a tag, so it
        # joins a command to its response and keeps same-timestamp rows distinct.
        command_id = valid_command_id(header.get("command_id"))
        if command_id is not None:
            tags["command_id"] = command_id
        tags.update(
            machine_id=header["machine_id"],
            cmd_name=command["name"],
            topic=".".join(parts[3:]),
            msg_type="response" if response else "command",
        )
        for name in ("run_id", "username"):
            value = header.get(name)
            if value is not None:
                tags[name] = value
        step = command["step_number"]
        if (
            isinstance(step, bool)
            or not isinstance(step, int)
            or not -(2**63) <= step < 2**63
        ):
            raise ValueError("step_number must be an int64")
        fields = {"step_number": f"{step}i"}
        for name, value in (
            ("user_id", header.get("user_id")),
        ):
            if value is not None:
                fields[name] = field_value(value)
        if response:
            result = data["response"]
            if not isinstance(result, dict):
                raise ValueError("response must be an object")
            if result.get("status") is not None:
                tags["status"] = result["status"]
            for source, target in (
                ("code", "response_code"),
                ("message", "response_message"),
                ("completed_at", "completed_at"),
            ):
                value = result.get(source)
                if source == "message" and value in (None, ""):
                    extra = result.get("data")
                    if extra not in (None, "", "null"):
                        value = (
                            extra
                            if isinstance(extra, str)
                            else json.dumps(extra, separators=(",", ":"))
                        )
                if value is not None:
                    fields[target] = field_value(
                        str(value) if source == "code" else value
                    )
        else:
            tags["status"] = "sent"
        timestamp = timestamp_ns(header["timestamp"])
    return format_line(measurement, tags, fields, timestamp)


class Subscriber:
    def __init__(self, config):
        self.config = config
        self.nc = None
        self.js = None
        self.queue = asyncio.Queue(maxsize=128)
        self.key_lock = asyncio.Lock()

    async def sync_keyring(self):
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
            self.config.context.adopt_record(plain)

    async def watch_keys(self):
        while True:
            await asyncio.sleep(2)
            try:
                await self.sync_keyring()
            except Exception as exc:
                log.error(
                    "Keyring refresh failed (%s); retaining current keys",
                    type(exc).__name__,
                )
                await asyncio.sleep(8)

    async def ensure_streams(self):
        """Check the provisioned streams; never create, update or delete them."""
        for name, spec in STREAMS.items():
            try:
                info = await self.js.stream_info(name)
            except NotFoundError:
                error = missing_stream_error(name)
                log.error("%s", error)
                raise error from None
            else:
                if not set(spec.subjects) <= set(info.config.subjects or []):
                    raise ValueError(f"{name} does not include the expected subjects")
                if info.config.retention == RetentionPolicy.WORK_QUEUE:
                    # Acking from a WorkQueue stream would delete other readers' data.
                    raise ValueError(f"{name} uses workqueue retention; refusing to consume")
                if (
                    info.config.retention != spec.retention
                    or info.config.storage != spec.storage
                    or info.config.max_age != spec.max_age
                ):
                    log.warning(
                        "Stream %s does not match the provisioning spec "
                        "(retention=%s, storage=%s, max_age=%ss); leaving it unchanged",
                        name,
                        getattr(info.config.retention, "value", info.config.retention),
                        getattr(info.config.storage, "value", info.config.storage),
                        info.config.max_age,
                    )
            consumer, subject = CONSUMERS[name]
            try:
                info = await self.js.consumer_info(name, consumer)
            except NotFoundError:
                config = ConsumerConfig(
                    durable_name=consumer,
                    deliver_group=consumer,
                    deliver_subject=f"puda.logger.influxdb.deliver.{name.lower()}",
                    filter_subject=subject,
                    ack_policy=AckPolicy.EXPLICIT,
                    deliver_policy=DeliverPolicy.ALL,
                    ack_wait=60,
                    max_deliver=5,
                    max_ack_pending=self.config.max_ack_pending,
                )
            else:
                config = info.config
                if (
                    config.deliver_group != consumer
                    or config.filter_subject != subject
                    or not config.deliver_subject
                    or config.ack_policy != AckPolicy.EXPLICIT
                ):
                    raise ValueError(f"Incompatible existing consumer {consumer}")
                config = replace(
                    config,
                    ack_wait=60,
                    max_deliver=5,
                    max_ack_pending=self.config.max_ack_pending,
                )
            # Updating the existing durable preserves its delivery subject and cursor.
            await self.js.add_consumer(name, config=config)

    async def maintenance(self, healthcheck=False):
        async with await nats.connect(
            servers=self.config.servers, **self.config.connect_options
        ) as nc:
            self.nc = nc
            self.js = nc.jetstream()
            if healthcheck:
                for stream, (consumer, _) in CONSUMERS.items():
                    info = await self.js.consumer_info(stream, consumer)
                    if (
                        info.config.max_ack_pending > 0
                        and info.num_ack_pending >= info.config.max_ack_pending
                    ):
                        raise ValueError(
                            f"Consumer {consumer} acknowledgment window saturated"
                        )
            else:
                await self.ensure_streams()

    async def receive(self, msg):
        await self.queue.put((msg, False))

    async def receive_jetstream(self, msg):
        await self.queue.put((msg, True))

    async def process(self, msg, jetstream=False):
        if self.config.encrypted and not is_e2e_frame(msg.data):
            # §13.4: plaintext is rejected while keyed; it never becomes readable.
            log.error(
                "Dropping plaintext payload on %s: E2EE is enabled (Edge Protocol §13.4)",
                msg.subject,
            )
            if jetstream:
                await msg.term()
            return
        if not self.config.encrypted and is_e2e_frame(msg.data):
            # §13.4: without a key a sealed frame can never be opened; never retried.
            log.error(
                "Dropping sealed payload on %s: this logger has no E2EE key "
                "(set PUDA_E2E_KEY_FILE and PUDA_NATS_CA)",
                msg.subject,
            )
            if jetstream:
                await msg.term()
            return
        try:
            try:
                plain = self.config.context.open_payload(msg.subject, msg.data)
            except e2e.E2EError:
                # A newly rotated message may arrive before the periodic keyring refresh.
                await self.sync_keyring()
                plain = self.config.context.open_payload(msg.subject, msg.data)
        except Exception as exc:
            log.error(
                "Cannot decrypt message on %s (%s)", msg.subject, type(exc).__name__
            )
            if jetstream:
                await msg.nak(delay=5)
            return
        try:
            line = to_line(msg.subject, plain)
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            log.error("Invalid message on %s (%s)", msg.subject, type(exc).__name__)
            if jetstream:
                await msg.term()
            return
        # Await the pipe write without blocking NATS heartbeats/keyring polling.
        await asyncio.to_thread(self.emit, line)
        if jetstream:
            await msg.ack()

    @staticmethod
    def emit(line):
        print(line, flush=True)

    async def worker(self):
        while True:
            msg, jetstream = await self.queue.get()
            try:
                await self.process(msg, jetstream)
            finally:
                self.queue.task_done()

    async def run(self):
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)

        async def on_error(exc):
            log.error("NATS error (%s)", type(exc).__name__)

        async def disconnected():
            log.warning("NATS disconnected; reconnecting")

        async def reconnected():
            log.info("NATS reconnected")

        async def closed():
            stop.set()

        tasks = []
        subscriptions = []
        try:
            self.nc = await nats.connect(
                servers=self.config.servers,
                name="puda-influxdb-logger",
                max_reconnect_attempts=-1,
                error_cb=on_error,
                disconnected_cb=disconnected,
                reconnected_cb=reconnected,
                closed_cb=closed,
                **self.config.connect_options,
            )
            self.js = self.nc.jetstream()
            await self.ensure_streams()
            await self.sync_keyring()
            worker = asyncio.create_task(self.worker())
            tasks.append(worker)
            if self.config.encrypted:
                tasks.append(asyncio.create_task(self.watch_keys()))
            limits = dict(
                pending_msgs_limit=self.config.max_ack_pending,
                pending_bytes_limit=64 * 1024 * 1024,
            )
            # Core subscriptions never attach to the machines' WorkQueue consumers.
            for subject, group in (
                ("puda.*.cmd.queue", "puda_logger_cmd_requests"),
                ("puda.*.tlm.health", "puda_logger_telemetry"),
                ("puda.*.tlm.stream.>", "puda_logger_telemetry_stream"),
            ):
                subscriptions.append(
                    await self.nc.subscribe(
                        subject, queue=group, cb=self.receive, **limits
                    )
                )
            for stream, (consumer, subject) in CONSUMERS.items():
                subscriptions.append(
                    await self.js.subscribe(
                        subject,
                        stream=stream,
                        durable=consumer,
                        queue=consumer,
                        cb=self.receive_jetstream,
                        manual_ack=True,
                        **limits,
                    )
                )
            await self.nc.flush()
            log.info(
                "Subscriber ready (%s)",
                "E2EE" if self.config.encrypted else "plaintext",
            )
            waiter = asyncio.create_task(stop.wait())
            tasks.append(waiter)
            done, _ = await asyncio.wait(
                [worker, waiter], return_when=asyncio.FIRST_COMPLETED
            )
            if worker in done:
                await worker
            async with asyncio.timeout(10):
                for subscription in subscriptions:
                    await subscription.drain()
                await self.queue.join()
                await self.nc.drain()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.nc is not None and not self.nc.is_closed:
                await self.nc.close()


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(levelname).1s! %(message)s", stream=sys.stderr
    )
    try:
        config = Config.from_env()
    except Exception as exc:
        log.error("%s", str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        return 1
    if "--check-config" not in sys.argv:
        try:
            subscriber = Subscriber(config)
            if "--healthcheck" in sys.argv:
                asyncio.run(subscriber.maintenance(healthcheck=True))
            elif "--init-streams" in sys.argv:
                asyncio.run(subscriber.maintenance())
            else:
                asyncio.run(subscriber.run())
        except MissingStream as exc:
            log.error("Subscriber stopped: %s", exc)
            return 1
        except Exception as exc:
            log.error("Subscriber stopped (%s)", type(exc).__name__)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
