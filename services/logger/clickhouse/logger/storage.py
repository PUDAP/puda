"""PUDA wire messages to ClickHouse. No payloads or credentials in logs."""

import calendar
import hashlib
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from nats.js.api import RetentionPolicy, StorageType, StreamConfig
from nats.js.errors import NotFoundError
from puda import e2e

# Provisioner-owned response streams (Edge Protocol 1.0 §5). Never updated or deleted here.
RESPONSE_STREAMS = {
    "RESPONSE_QUEUE": "puda.*.cmd.response.queue",
    "RESPONSE_IMMEDIATE": "puda.*.cmd.response.immediate",
}
RESPONSE_MAX_AGE = 86400  # seconds; spec setting, used only when creating a missing stream
# Provisioner-owned entity stream (§5, §12.1); same ownership rules as above.
ENTITY_STREAM = "ENTITY_EVENTS"
ENTITY_SUBJECTS = ["puda.entity.link", "puda.entity.add"]
ENTITY_MAX_AGE = 30 * 86400  # seconds
ENTITY_DUPLICATE_WINDOW = 120  # seconds


@dataclass(repr=False)
class Config:
    servers: list[str]
    url: str
    user: str
    password: str
    database: str = "puda"
    command_table: str = "command_logs"
    telemetry_table: str = "telemetry"
    entity_link_table: str = "entity_links"
    entity_table: str = "entities"
    encrypted: bool = False
    connect_options: dict = field(default_factory=dict)
    max_ack_pending: int = 4096
    batch_size: int = 1000
    batch_interval: float = 1.0
    timeout: float = 30.0
    # Payload keys loaded once from PUDA_E2E_KEY_FILE; disabled for plaintext mode.
    context: e2e.Context = field(default_factory=e2e.Context)

    @classmethod
    def from_env(cls):
        def required(name):
            value = os.getenv(name, "")
            if not value or any(c in value for c in "\r\n\0"):
                raise ValueError(
                    f"{name} is required and must not contain control characters"
                )
            if name in ("CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD") and any(
                not 32 <= ord(c) <= 126 for c in value
            ):
                raise ValueError(
                    f"{name} must use printable ASCII for HTTP header authentication"
                )
            return value

        def number(name, default, kind, maximum):
            try:
                value = kind(os.getenv(name, str(default)))
                if not 0 < value <= maximum or not math.isfinite(value):
                    raise ValueError
                return value
            except ValueError:
                raise ValueError(
                    f"{name} must be positive and at most {maximum}"
                ) from None

        servers = [s.strip() for s in required("NATS_SERVERS").split(",") if s.strip()]
        ca, key = (
            os.getenv(k, "").strip() for k in ("PUDA_NATS_CA", "PUDA_E2E_KEY_FILE")
        )
        if bool(ca) != bool(key):
            raise ValueError("Set both PUDA_NATS_CA and PUDA_E2E_KEY_FILE, or neither")
        scheme = "tls" if ca else "nats"
        if not servers:
            raise ValueError("NATS_SERVERS is required")
        for server in servers:
            try:
                parsed = urlsplit(server)
                valid = (
                    parsed.scheme == scheme
                    and parsed.hostname
                    and parsed.port
                    and not parsed.query
                    and not parsed.fragment
                    and parsed.path in ("", "/")
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(
                    f"NATS_SERVERS requires valid {scheme}://host:port URLs"
                )
        if ca:
            if not Path(ca).is_file() or not Path(key).is_file():
                raise ValueError("TLS CA and E2EE key files must exist")
            if not os.access(key, os.W_OK) or not os.access(Path(key).parent, os.W_OK):
                raise ValueError(
                    "E2EE key file and directory must be writable for rotation"
                )
            try:
                context = e2e.Context(key)
            except Exception:
                raise ValueError(
                    "E2EE key file must contain a valid encrypt key"
                ) from None
        else:
            context = e2e.Context()
        try:
            options = e2e.connect_kwargs(servers, ca or None)
        except Exception:
            raise ValueError("Cannot load TLS CA") from None
        url = required("CLICKHOUSE_URL").rstrip("/")
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme in ("http", "https")
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
                and parsed.path == ""
            )
            _ = parsed.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(
                "CLICKHOUSE_URL must be an http(s) origin without credentials, path, query or fragment"
            )
        if "CLICKHOUSE_TABLE" in os.environ:
            raise ValueError(
                "Replace CLICKHOUSE_TABLE with CLICKHOUSE_COMMAND_TABLE and "
                "CLICKHOUSE_TELEMETRY_TABLE after migration"
            )
        identifiers = {}
        for name, default in (
            ("DATABASE", "puda"),
            ("COMMAND_TABLE", "command_logs"),
            ("TELEMETRY_TABLE", "telemetry"),
            ("ENTITY_LINK_TABLE", "entity_links"),
            ("ENTITY_TABLE", "entities"),
        ):
            value = os.getenv("CLICKHOUSE_" + name, default)
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", value):
                raise ValueError(f"CLICKHOUSE_{name} must be a SQL identifier")
            identifiers[name.lower()] = value
        if len({v for k, v in identifiers.items() if k != "database"}) != 4:
            raise ValueError("ClickHouse tables must differ")
        return cls(
            servers=servers,
            url=url,
            user=required("CLICKHOUSE_USER"),
            password=required("CLICKHOUSE_PASSWORD"),
            encrypted=bool(ca),
            connect_options=options,
            context=context,
            **identifiers,
            max_ack_pending=number("JS_MAX_ACK_PENDING", 4096, int, 100000),
            batch_size=number("BATCH_SIZE", 1000, int, 10000),
            batch_interval=number("BATCH_INTERVAL", 1, float, 5),
            timeout=number("CLICKHOUSE_TIMEOUT", 30, float, 45),
        )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ClickHouse:
    def __init__(self, config):
        self.config = config
        # Never forward database credentials through redirects or environment proxies.
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, query, body=b""):
        params = urlencode(dict(query=query, async_insert=0, wait_end_of_query=1))
        request = Request(
            self.config.url + "/?" + params,
            data=body,
            method="POST",
            headers={
                "X-ClickHouse-User": self.config.user,
                "X-ClickHouse-Key": self.config.password,
                "Content-Type": "application/x-ndjson",
            },
        )
        try:
            with self.opener.open(request, timeout=self.config.timeout) as response:
                result = response.read()
                if response.status != 200:
                    raise RuntimeError
                return result
        except Exception:
            # HTTP error bodies and URLs may contain raw data/credentials.
            raise RuntimeError("ClickHouse request failed") from None

    def write(self, rows):
        c = self.config
        groups = {c.command_table: [], c.telemetry_table: [], c.entity_link_table: [], c.entity_table: []}
        for row in rows:
            kind = row["msg_type"]
            if kind in ("command", "response"):
                groups[c.command_table].append(row)
            elif kind in ("telemetry", "telemetry_stream"):
                groups[c.telemetry_table].append(row)
            elif kind in ("entity_link", "entity"):
                # Routing key only; the entity tables have no msg_type column.
                table = c.entity_link_table if kind == "entity_link" else c.entity_table
                groups[table].append({k: v for k, v in row.items() if k != "msg_type"})
            else:
                raise ValueError("Unsupported row type")
        for table, batch in groups.items():
            if batch:
                self._write_table(table, batch)

    def _write_table(self, table, rows):
        body = b"".join(
            (
                json.dumps(
                    row, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                )
                + "\n"
            ).encode("utf-8")
            for row in rows
        )
        result = self.request(
            f"INSERT INTO `{self.config.database}`.`{table}` FORMAT JSONEachRow",
            body,
        )
        # INSERT success has an empty body. Even HTTP 200 can contain late errors.
        if result.strip():
            raise RuntimeError("ClickHouse insert was not confirmed")

    def check(self):
        # Fails fast on a pre-1.0 command table (no protocol_version) or one
        # missing command_id (rerun server/initdb/002-split-events.sql once).
        for table, column in (
            (self.config.command_table, "protocol_version"),
            (self.config.command_table, "command_id"),
            (self.config.telemetry_table, ""),
            # Added by server/initdb/003-entities.sql.
            (self.config.entity_link_table, ""),
            (self.config.entity_table, ""),
        ):
            if self.request(
                f"SELECT count({column}) FROM `{self.config.database}`.`{table}` WHERE 0"
            ).strip() != b"0":
                raise RuntimeError("ClickHouse schema check failed")


async def ensure_response_streams(js, log):
    """Check provisioner-owned response streams; create only missing ones (§5)."""
    for stream, subject in RESPONSE_STREAMS.items():
        await ensure_stream(
            js, log, stream, [subject], RetentionPolicy.INTEREST, RESPONSE_MAX_AGE
        )


async def ensure_entity_stream(js, log):
    """Check the provisioner-owned ENTITY_EVENTS stream (§5, §12.1)."""
    await ensure_stream(
        js, log, ENTITY_STREAM, ENTITY_SUBJECTS, RetentionPolicy.INTEREST,
        ENTITY_MAX_AGE, ENTITY_DUPLICATE_WINDOW,
    )


async def ensure_stream(js, log, stream, subjects, retention, max_age, duplicate_window=0):
    """Never calls STREAM.UPDATE or STREAM.DELETE. A missing stream is created
    with the spec settings and a warning; an existing stream must carry the
    expected subjects and must not be a WorkQueue, other differences are only
    logged.
    """
    try:
        info = await js.stream_info(stream)
    except NotFoundError:
        log.warning(
            "Stream %s missing: broker is unprovisioned; creating it "
            "with Edge Protocol 1.0 settings (run setup_streams.sh)",
            stream,
        )
        try:
            await js.add_stream(
                config=StreamConfig(
                    name=stream,
                    subjects=list(subjects),
                    retention=retention,
                    storage=StorageType.FILE,
                    max_age=max_age,
                    duplicate_window=duplicate_window,
                )
            )
            return
        except Exception:
            # Created concurrently by another process: validate it instead.
            info = await js.stream_info(stream)
    config = info.config
    if not set(subjects) <= set(config.subjects or []):
        raise ValueError(f"Stream {stream} lacks subjects {subjects}")
    if config.retention == RetentionPolicy.WORK_QUEUE:
        raise ValueError(f"Stream {stream} uses WorkQueue retention; refusing")
    if (
        config.retention != retention
        or config.storage not in (None, StorageType.FILE)
        or not config.max_age
        or round(config.max_age) != max_age
        or (duplicate_window and round(config.duplicate_window or 0) != duplicate_window)
    ):
        log.warning(
            "Stream %s differs from Edge Protocol 1.0 provisioning; leaving it unchanged",
            stream,
        )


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

def timestamp_ns(value):
    if value is None:
        return time.time_ns()
    if not isinstance(value, str):
        raise ValueError("timestamp must be RFC3339")
    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
        value,
    )
    if not match:
        raise ValueError("timestamp must be RFC3339")
    dt = datetime.fromisoformat(match[1] + match[3].replace("Z", "+00:00"))
    result = calendar.timegm(dt.utctimetuple()) * 1_000_000_000 + int(
        (match[2] or "").ljust(9, "0")
    )
    # DateTime64(9) has a narrower range than other DateTime64 precisions.
    if not 0 <= result < 2**63:
        raise ValueError("timestamp outside supported nanosecond range")
    return result


UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ENTITY_ID = r"[a-z][a-z0-9_-]{0,31}:[!-~]{1,128}"


def utc_datetime64(value):
    """§12.1 UTC timestamp as ClickHouse DateTime64(9) text."""
    match = isinstance(value, str) and re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?Z",
        value,
    )
    if not match:
        raise ValueError("timestamp must be UTC ISO 8601")
    timestamp_ns(value)  # calendar and range check
    return f"{match[1]} {match[2]}.{(match[3] or '').ljust(9, '0')}"


def entity_row(subject, data):
    """Validate a §12.1 entity link or registry event and map it to its table."""

    def text(key, pattern=r"(?s).*", nullable=False):
        value = data[key]
        if value is None and nullable:
            return ""
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(f"invalid entity field {key}")
        return value

    if subject == "puda.entity.link":
        if data["role"] not in ("input", "output", "subject", "context"):
            raise ValueError("invalid entity role")
        if data["source"] not in ("cli", "edge", "external"):
            raise ValueError("invalid entity source")
        return dict(
            msg_type="entity_link",
            link_id=text("link_id", UUID),
            linked_at=utc_datetime64(data["linked_at"]),
            entity_id=text("entity_id", ENTITY_ID),
            role=data["role"],
            run_id=text("run_id", r"(?s).{1,128}"),
            machine_id=text("machine_id", r"[A-Za-z0-9_-]+", nullable=True),
            command_id=text("command_id", r"[!-~]{1,128}", nullable=True),
            source=data["source"],
            username=text("username", nullable=True),
            retracts=text("retracts", UUID, nullable=True),
        )
    version = data["version"]
    if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version < 2**32:
        raise ValueError("invalid entity version")
    if not isinstance(data["attributes"], dict):
        raise ValueError("entity attributes must be an object")
    return dict(
        msg_type="entity",
        entity_id=text("entity_id", r"puda:[!-~]{1,128}"),
        version=version,
        kind=text("kind", r"(?s).{1,64}"),
        label=text("label", r"(?s).{0,256}", nullable=True),
        attributes=json.dumps(
            data["attributes"], ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ),
        username=text("username", nullable=True),
        created_at=utc_datetime64(data["created_at"]),
    )


def to_row(subject, payload):
    def reject_constant(_):
        raise ValueError("non-finite JSON number")

    data = json.loads(payload, parse_constant=reject_constant)
    if not isinstance(data, dict):
        raise ValueError("payload must be an object")
    # Also reject overflowing JSON numbers (1e999) and invalid UTF-8/surrogates.
    json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
    if subject in ENTITY_SUBJECTS:
        return entity_row(subject, data)
    parts = subject.split(".")
    if (
        len(parts) < 4
        or parts[0] != "puda"
        or any(not p or p in ("*", ">") for p in parts)
    ):
        raise ValueError("unsupported subject")
    row = dict(
        subject=subject,
        machine_id=parts[1],
        topic=".".join(parts[3:]),
        msg_type="",
        received_ns=time.time_ns(),
        raw_json=payload.decode("utf-8"),
        event_id=hashlib.sha256(subject.encode() + b"\0" + payload).hexdigest(),
    )
    if parts[2:] == ["tlm", "health"] or (
        len(parts) >= 5 and parts[2:4] == ["tlm", "stream"]
    ):
        row["msg_type"] = "telemetry" if parts[3] == "health" else "telemetry_stream"
        row["stream"] = "health" if parts[3] == "health" else ".".join(parts[4:])
        # Edge Protocol 1.0 §12: telemetry is always {timestamp, data:{...}}.
        if not isinstance(data.get("timestamp"), str) or not isinstance(
            data.get("data"), dict
        ):
            raise ValueError("telemetry requires the {timestamp, data} wrapper")
        row["event_ns"] = timestamp_ns(data["timestamp"])
        row["data"] = json.dumps(
            data["data"], ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        )
        return row
    if parts[2:] not in (
        ["cmd", "queue"],
        ["cmd", "response", "queue"],
        ["cmd", "response", "immediate"],
    ):
        raise ValueError("unsupported subject")
    header, command = data["header"], data["command"]
    if not isinstance(header, dict) or not isinstance(command, dict):
        raise ValueError("invalid command")
    for key, source, source_field in (
        ("machine_id", header, "machine_id"),
        ("run_id", header, "run_id"),
        ("username", header, "username"),
        ("user_id", header, "user_id"),
        # Required by 1.0 edges; an echoed malformed command may lack it ("").
        ("protocol_version", header, "protocol_version"),
        ("cmd_name", command, "name"),
    ):
        value = source.get(source_field)
        if value is None and key not in ("machine_id", "cmd_name"):
            value = ""
        if not isinstance(value, str):
            raise ValueError("invalid command string field")
        row[key] = value
    step = command["step_number"]
    if (
        isinstance(step, bool)
        or not isinstance(step, int)
        or not -(2**63) <= step < 2**63
    ):
        raise ValueError("step_number must be int64")
    row["step_number"] = step
    # Optional (erratum E-11): joins a queued command to its response.
    row["command_id"] = valid_command_id(header.get("command_id")) or ""
    row["event_ns"] = timestamp_ns(header["timestamp"])
    row["msg_type"] = "response" if len(parts) == 5 else "command"
    row["status"] = "sent"
    if row["msg_type"] == "response":
        response = data["response"]
        if not isinstance(response, dict) or not isinstance(
            response.get("status"), str
        ):
            raise ValueError("invalid response")
        row["status"] = response["status"]
    return row
