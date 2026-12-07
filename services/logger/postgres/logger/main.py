"""
Logger service that logs queued commands, command responses, telemetry, entity
events and run events to PostgreSQL.

PUDA Edge Protocol 1.0 observer: it reads RESPONSE_QUEUE, RESPONSE_IMMEDIATE,
ENTITY_EVENTS and RUN_EVENTS through its own durable consumers and taps queued
commands (puda.*.cmd.queue) and telemetry (puda.*.tlm.health,
puda.*.tlm.stream.>) on core NATS in queue groups, so replicas store each once. It never
consumes COMMAND_QUEUE, never subscribes to puda.*.cmd.immediate, cmd.ping or
update subjects, and never creates, updates or deletes streams (they belong
to the provisioner).
"""
import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from nats.aio.msg import Msg
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy, RetentionPolicy
from nats.js.errors import NotFoundError
from puda import StreamSubscriber, e2e
from db_client import (
    DatabaseClient,
    ProtocolHashMismatch,
    parse_command,
    parse_entity,
    parse_telemetry,
    parse_entity_link,
    parse_run_end,
    parse_run_note,
    parse_run_start,
)

# Load environment variables from .env file
load_dotenv()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


# Configuration from environment variables
def get_required_env(key: str) -> str:
    """Get required environment variable or raise exception if missing."""
    value = os.getenv(key)
    if value is None:
        raise ValueError(f"Required environment variable '{key}' is not set")
    return value


@dataclass
class NatsConfig:
    """NATS connection settings: plaintext (nats://) or TLS + E2E (tls://)."""
    servers: list[str]
    ca_file: Optional[str] = None
    e2e_key_file: Optional[str] = None

    @property
    def encrypted(self) -> bool:
        return self.e2e_key_file is not None

    @classmethod
    def from_env(cls) -> "NatsConfig":
        """Validate NATS_SERVERS, PUDA_NATS_CA and PUDA_E2E_KEY_FILE.

        Both PUDA_* unset -> plaintext, all servers nats://.
        Both set -> TLS + payload encryption, all servers tls://.
        Anything else is a startup error.
        """
        servers = [s.strip() for s in os.getenv("NATS_SERVERS", "").split(",") if s.strip()]
        if not servers:
            raise ValueError("Required environment variable 'NATS_SERVERS' is not set")
        ca = os.getenv("PUDA_NATS_CA", "").strip()
        key = os.getenv("PUDA_E2E_KEY_FILE", "").strip()
        if bool(ca) != bool(key):
            raise ValueError("Set both PUDA_NATS_CA and PUDA_E2E_KEY_FILE, or neither")
        encrypted = bool(key)
        scheme = "tls://" if encrypted else "nats://"
        if any(not s.startswith(scheme) for s in servers):
            raise ValueError(
                f"{'E2E' if encrypted else 'Plaintext'} mode requires all NATS_SERVERS URLs to use {scheme}"
            )
        if encrypted:
            if not Path(ca).is_file() or not Path(key).is_file():
                raise ValueError("PUDA_NATS_CA and PUDA_E2E_KEY_FILE must reference existing files")
            try:
                e2e.Context(key)
            except Exception:
                raise ValueError("PUDA_E2E_KEY_FILE must contain a valid encrypt key") from None
            if not os.access(key, os.W_OK) or not os.access(Path(key).parent, os.W_OK):
                raise ValueError("Key file and its directory must be writable for key rotation")
            return cls(servers, ca, key)
        return cls(servers)


def is_e2e_frame(data: bytes) -> bool:
    """True if data has the §13.1 E2E frame header (format 0x01)."""
    return len(data) >= 34 and data[0] == 0xE2 and data[1] == 0x01


class MissingStream(RuntimeError):
    """A required stream is absent: the logger refuses to start."""


def missing_stream_error(stream: str) -> MissingStream:
    return MissingStream(
        f"Stream {stream} does not exist. The logger never creates or updates streams; "
        "provision them with infra/nats/jetstream/setup_streams.sh (run it against this "
        "broker, for example by restarting the NATS deployment that runs it), then "
        "restart the logger."
    )


# NATS stream names
STREAM_RESPONSE_QUEUE = "RESPONSE_QUEUE"
STREAM_RESPONSE_IMMEDIATE = "RESPONSE_IMMEDIATE"
STREAM_ENTITY_EVENTS = "ENTITY_EVENTS"
STREAM_RUN_EVENTS = "RUN_EVENTS"

# Subject patterns to subscribe to (all machines)
NAMESPACE = "puda"
RESPONSE_QUEUE_PATTERN = f"{NAMESPACE}.*.cmd.response.queue"
RESPONSE_IMMEDIATE_PATTERN = f"{NAMESPACE}.*.cmd.response.immediate"
# Queued commands, tapped on core NATS. COMMAND_QUEUE is a work queue: consuming
# it would take commands away from the edges.
COMMAND_QUEUE_PATTERN = f"{NAMESPACE}.*.cmd.queue"
COMMAND_QUEUE_GROUP = "puda_logger_postgres_commands"
# Telemetry (§12), tapped on core NATS like the other loggers: best effort, no replay.
TELEMETRY_SUBSCRIPTIONS = (
    (f"{NAMESPACE}.*.tlm.health", "puda_logger_postgres_telemetry"),
    (f"{NAMESPACE}.*.tlm.stream.>", "puda_logger_postgres_telemetry_stream"),
)
# Entity events (§12.1): one durable consumer for both subjects of ENTITY_EVENTS.
ENTITY_LINK_SUBJECT = f"{NAMESPACE}.entity.link"
ENTITY_ADD_SUBJECT = f"{NAMESPACE}.entity.add"
ENTITY_EVENTS_PATTERN = f"{NAMESPACE}.entity.*"
ENTITY_EVENTS_DURABLE = "logger_entity_events"
# subject -> (payload validator, DatabaseClient insert method)
ENTITY_HANDLERS = {
    ENTITY_LINK_SUBJECT: (parse_entity_link, "insert_entity_link"),
    ENTITY_ADD_SUBJECT: (parse_entity, "insert_entity"),
}
# Run events (§12.2): one durable consumer for the three subjects of RUN_EVENTS.
RUN_START_SUBJECT = f"{NAMESPACE}.run.start"
RUN_NOTE_SUBJECT = f"{NAMESPACE}.run.note"
RUN_END_SUBJECT = f"{NAMESPACE}.run.end"
RUN_EVENTS_PATTERN = f"{NAMESPACE}.run.*"
RUN_EVENTS_DURABLE = "logger_run_events"
RUN_HANDLERS = {
    RUN_START_SUBJECT: (parse_run_start, "insert_run_start"),
    RUN_NOTE_SUBJECT: (parse_run_note, "insert_run_note"),
    RUN_END_SUBJECT: (parse_run_end, "insert_run_end"),
}
# Event stream -> (filter subject, durable consumer, subject handlers)
EVENT_STREAMS = {
    STREAM_ENTITY_EVENTS: (ENTITY_EVENTS_PATTERN, ENTITY_EVENTS_DURABLE, ENTITY_HANDLERS),
    STREAM_RUN_EVENTS: (RUN_EVENTS_PATTERN, RUN_EVENTS_DURABLE, RUN_HANDLERS),
}

# stream -> (subject, durable consumer, command_type)
SUBSCRIPTIONS = {
    STREAM_RESPONSE_QUEUE: (RESPONSE_QUEUE_PATTERN, "logger_resp_queue", "queue"),
    STREAM_RESPONSE_IMMEDIATE: (RESPONSE_IMMEDIATE_PATTERN, "logger_resp_immediate", "immediate"),
}

KEYRING_POLL_SECONDS = 2
NAK_DELAY_SECONDS = 5


class LoggerService(StreamSubscriber):
    """Service that logs command responses to PostgreSQL."""

    def __init__(self, nats_config: Optional[NatsConfig] = None, db_client: Optional[DatabaseClient] = None):
        self.nats_config = nats_config or NatsConfig.from_env()
        # Initialize StreamSubscriber with NATS servers (TLS CA + E2E key when configured)
        super().__init__(
            servers=self.nats_config.servers,
            ca_file=self.nats_config.ca_file,
            e2e_key_file=self.nats_config.e2e_key_file,
        )

        # Initialize database client
        self.db_client = db_client or DatabaseClient(
            host=get_required_env("POSTGRES_HOST"),
            port=int(get_required_env("POSTGRES_PORT")),
            database=get_required_env("POSTGRES_DB"),
            user=get_required_env("POSTGRES_USER"),
            password=get_required_env("POSTGRES_PASSWORD"),
        )
        self._key_lock = asyncio.Lock()
        self._key_task: Optional[asyncio.Task] = None
        # Set when on_start fails (e.g. a missing stream): the process exits non-zero.
        self.startup_error: Optional[Exception] = None

    async def connect_db(self):
        """Connect to PostgreSQL and apply idempotent schema migrations."""
        try:
            self.db_client.connect()
            logger.info("Connected to PostgreSQL database")
            # Additive, idempotent migrations before any insert (e.g. command_log.command_id)
            self.db_client.ensure_schema()
        except Exception as e:
            logger.error("Failed to connect to PostgreSQL: %s", e)
            raise

    async def connect(self) -> bool:
        """Connect once; nats-py reconnects (and restores subscriptions) by itself."""
        if self.nc is not None and not self.nc.is_closed:
            self._is_connected = True
            return True
        return await super().connect()

    # ==================== Streams (provisioner-owned) ====================

    async def check_streams(self):
        """Check the provisioned response, entity and run streams with STREAM.INFO only.

        Never creates, updates or deletes a stream. A missing stream, a missing
        subject or WorkQueue retention is a startup error; any other mismatch is
        left unchanged and logged.
        """
        streams = [(stream, [subject], RetentionPolicy.INTEREST) for stream, (subject, _, _) in SUBSCRIPTIONS.items()]
        for stream, (_, _, handlers) in EVENT_STREAMS.items():
            streams.append((stream, list(handlers), RetentionPolicy.INTEREST))
        for stream, subjects, retention in streams:
            try:
                info = await self.js.stream_info(stream)
            except NotFoundError:
                error = missing_stream_error(stream)
                logger.error("%s", error)
                raise error from None
            for subject in subjects:
                if subject not in (info.config.subjects or []):
                    raise RuntimeError(f"Stream {stream} does not include subject {subject}")
            if info.config.retention == RetentionPolicy.WORK_QUEUE:
                # Acking from a WorkQueue stream would delete messages other readers need.
                raise RuntimeError(f"Stream {stream} uses workqueue retention; refusing to consume it")
            if info.config.retention != retention:
                logger.warning(
                    "Stream %s retention is %s, expected %s; leaving it unchanged",
                    stream, info.config.retention, retention.value,
                )

    async def subscribe_stream(self, stream: str):
        """Bind (or create) this logger's durable push consumer on a response, entity or run stream.

        Uses manual acks: the SDK's StreamSubscriber.subscribe auto-acks after the
        callback even when decryption or the database insert failed, and deletes
        the durable when it is "already bound" (dropping interest on an interest
        stream), so it is not used here.
        """
        if stream in EVENT_STREAMS:
            subject, durable, _ = EVENT_STREAMS[stream]
        else:
            subject, durable, _ = SUBSCRIPTIONS[stream]
        try:
            info = await self.js.consumer_info(stream, durable)
        except NotFoundError:
            info = None
        if info is not None:
            cfg = info.config
            if (cfg.filter_subject or subject) != subject or cfg.ack_policy != AckPolicy.EXPLICIT \
                    or not cfg.deliver_subject:
                raise RuntimeError(
                    f"Incompatible existing consumer {durable} on {stream}; remove it with "
                    f"'nats consumer rm {stream} {durable}'"
                )
            config = None
        else:
            config = ConsumerConfig(
                durable_name=durable,
                filter_subject=subject,
                ack_policy=AckPolicy.EXPLICIT,
                deliver_policy=DeliverPolicy.ALL,
                ack_wait=60,
            )

        async def callback(msg: Msg):
            if stream == STREAM_ENTITY_EVENTS:
                await self.handle_entity_event(msg)
            elif stream == STREAM_RUN_EVENTS:
                await self.handle_run_event(msg)
            else:
                await self.handle_message(msg, stream, subject)

        sub = await self.js.subscribe(
            subject, stream=stream, durable=durable, config=config,
            cb=callback, manual_ack=True,
        )
        self._subscriptions.append(sub)
        logger.info("Subscribed to stream=%s, subject=%s, durable=%s", stream, subject, durable)

    # ==================== E2E keyring ====================

    async def sync_keyring(self):
        """Adopt the rotation record in KV E2E_KEYRING/current (no-op in plaintext mode)."""
        if not self.encryption.enabled():
            return
        async with self._key_lock:
            try:
                kv = await self.js.key_value(e2e.KEYRING_BUCKET)
            except NotFoundError:
                return
            try:
                entry = await kv.get(e2e.KEYRING_KEY)
            except NotFoundError:
                self.encryption.drop_previous()
                return
            plain = self.encryption.open_payload(
                e2e.kv_aad(e2e.KEYRING_BUCKET, e2e.KEYRING_KEY), entry.value
            )
            if self.encryption.adopt_record(plain):
                logger.info("Adopted E2E keyring rotation")

    async def _watch_keys(self):
        while True:
            await asyncio.sleep(KEYRING_POLL_SECONDS)
            try:
                await self.sync_keyring()
            except Exception as exc:
                logger.error("Keyring refresh failed (%s); retaining current keys", type(exc).__name__)

    def never_readable(self, msg: Msg) -> bool:
        """§13.4: plaintext while keyed, or a sealed frame without a key, is rejected and never retried."""
        if self.encryption.enabled() and not is_e2e_frame(msg.data):
            logger.error("Dropping plaintext payload on %s: E2EE is enabled (Edge Protocol §13.4)",
                         msg.subject)
            return True
        if not self.encryption.enabled() and is_e2e_frame(msg.data):
            logger.error("Dropping sealed payload on %s: this logger has no E2EE key "
                         "(set PUDA_E2E_KEY_FILE and PUDA_NATS_CA)", msg.subject)
            return True
        return False

    async def open_payload(self, msg: Msg) -> bytes:
        """Open a payload; plaintext is refused when keyed and frames when unkeyed."""
        try:
            return self.encryption.open_payload(msg.subject, msg.data)
        except e2e.E2EError:
            if not self.encryption.enabled():
                raise
            # A newly rotated message may arrive before the periodic keyring refresh.
            await self.sync_keyring()
            return self.encryption.open_payload(msg.subject, msg.data)

    # ==================== Messages ====================

    async def handle_message(self, msg: Msg, stream: str, subject: str):
        """
        Handle an incoming message from any subscribed stream.

        Ack on success, nak (redeliver) on decrypt/database failure, term on
        plaintext while keyed, a sealed payload without a key or an invalid
        envelope (including a missing header.protocol_version).
        """
        if stream not in SUBSCRIPTIONS:
            logger.error("Unknown stream: %s", stream)
            await msg.term()
            return
        if self.never_readable(msg):
            await msg.term()
            return
        try:
            payload = await self.open_payload(msg)
        except Exception as exc:
            logger.error("Cannot decrypt message on %s (%s)", msg.subject, type(exc).__name__)
            await msg.nak(delay=NAK_DELAY_SECONDS)
            return
        try:
            row = parse_command(msg.subject, payload)
        except (ValueError, UnicodeDecodeError) as e:
            logger.error("Invalid message on %s: %s", msg.subject, e)
            await msg.term()
            return
        try:
            self.db_client.insert_command_log(row)
        except Exception:
            logger.exception("Database insert failed; message will be redelivered")
            await msg.nak(delay=NAK_DELAY_SECONDS)
            return
        await msg.ack()

    async def handle_entity_event(self, msg: Msg):
        """Store an entity link or registry version from ENTITY_EVENTS (§12.1).

        Ack after the insert commits (a repeat is ignored by ON CONFLICT DO NOTHING),
        nak (redeliver) on decrypt/database failure, term on an invalid payload.
        """
        await self._handle_event(msg, STREAM_ENTITY_EVENTS, ENTITY_HANDLERS)

    async def handle_run_event(self, msg: Msg):
        """Store a run start, note or end from RUN_EVENTS (§12.2).

        Same rules as entity events. A start whose protocol sha256 does not match
        its commands_json is terminated and nothing is stored.
        """
        await self._handle_event(msg, STREAM_RUN_EVENTS, RUN_HANDLERS)

    async def _handle_event(self, msg: Msg, stream: str, handlers: dict):
        handler = handlers.get(msg.subject)
        if handler is None:
            logger.error("Unexpected subject on %s: %s", stream, msg.subject)
            await msg.term()
            return
        parse, insert = handler
        if self.never_readable(msg):
            await msg.term()
            return
        try:
            payload = await self.open_payload(msg)
        except Exception as exc:
            logger.error("Cannot decrypt message on %s (%s)", msg.subject, type(exc).__name__)
            await msg.nak(delay=NAK_DELAY_SECONDS)
            return
        try:
            event = parse(payload)
        except ProtocolHashMismatch as e:
            logger.error("Rejected %s: %s", msg.subject, e)
            await msg.term()
            return
        except ValueError as e:
            logger.error("Invalid message on %s: %s", msg.subject, e)
            await msg.term()
            return
        try:
            getattr(self.db_client, insert)(event)
        except Exception:
            logger.exception("Database insert failed; message will be redelivered")
            await msg.nak(delay=NAK_DELAY_SECONDS)
            return
        await msg.ack()

    async def handle_command(self, msg: Msg):
        """Store a queued command seen on puda.*.cmd.queue.

        Core NATS has no redelivery: a command that cannot be opened, parsed or
        stored is logged and skipped. Its response is still recorded from
        RESPONSE_QUEUE (malformed commands are answered there when correlatable).
        """
        if self.never_readable(msg):
            return
        try:
            payload = await self.open_payload(msg)
            row = parse_command(msg.subject, payload)
        except Exception as exc:
            logger.error("Skipping unreadable command on %s (%s)", msg.subject, type(exc).__name__)
            return
        try:
            self.db_client.insert_command_log(row)
        except Exception:
            logger.exception("Database insert failed; command on %s not stored", msg.subject)

    async def handle_telemetry(self, msg: Msg):
        """Store a health or stream sample (core NATS: no redelivery, so a sample
        that cannot be opened, parsed or stored is logged and skipped)."""
        if self.never_readable(msg):
            return
        try:
            payload = await self.open_payload(msg)
            row = parse_telemetry(msg.subject, payload)
        except Exception as exc:
            logger.error("Skipping invalid telemetry on %s (%s: %s)", msg.subject, type(exc).__name__, exc)
            return
        try:
            self.db_client.insert_telemetry(row)
        except Exception:
            logger.exception("Database insert failed; telemetry on %s not stored", msg.subject)

    async def subscribe_commands(self):
        """Tap queued commands and telemetry (core subscriptions, restored by nats-py on reconnect)."""
        sub = await self.nc.subscribe(COMMAND_QUEUE_PATTERN, queue=COMMAND_QUEUE_GROUP, cb=self.handle_command)
        self._subscriptions.append(sub)
        logger.info("Subscribed to %s (queue group %s)", COMMAND_QUEUE_PATTERN, COMMAND_QUEUE_GROUP)
        for subject, group in TELEMETRY_SUBSCRIPTIONS:
            sub = await self.nc.subscribe(subject, queue=group, cb=self.handle_telemetry)
            self._subscriptions.append(sub)
            logger.info("Subscribed to %s (queue group %s)", subject, group)

    async def on_start(self):
        """Check streams, load keys and set up subscriptions."""
        try:
            await self._start()
        except Exception as exc:
            # StreamSubscriber.run logs and returns; remember the failure for main().
            self.startup_error = exc
            raise

    async def _start(self):
        await self.check_streams()
        await self.sync_keyring()
        if self.encryption.enabled():
            self._key_task = asyncio.create_task(self._watch_keys())
        for stream in [*SUBSCRIPTIONS, *EVENT_STREAMS]:
            await self.subscribe_stream(stream)
        await self.subscribe_commands()
        logger.info("Logger ready (%s)", "E2EE" if self.encryption.enabled() else "plaintext")

    async def _resubscribe_all(self):
        """No-op: nats-py restores push subscriptions on reconnect and the durables
        keep their position server-side. Re-subscribing would hit "already bound"."""

    async def disconnect(self):
        """Disconnect from NATS and close database connection."""
        # Call parent disconnect to handle NATS cleanup
        await super().disconnect()

        # Close database connection
        self.db_client.close()
        logger.info("Disconnected from NATS and PostgreSQL")

    async def on_stop(self):
        """Cleanup when the service stops."""
        # Database cleanup is handled in disconnect()
        if self._key_task is not None:
            self._key_task.cancel()
            self._key_task = None

    async def run(self, health_check_interval: float = 1.0):
        """
        Run the logger service.

        Args:
            health_check_interval: Interval in seconds to check connection health
        """
        # Connect to database first
        await self.connect_db()

        # Use parent's run() method which handles NATS connection and health monitoring
        await super().run(health_check_interval=health_check_interval)


async def main():
    """Main entry point."""
    service = LoggerService()
    await service.run()
    if service.startup_error is not None:
        raise SystemExit(f"Logger did not start: {service.startup_error}")


if __name__ == "__main__":
    asyncio.run(main())
