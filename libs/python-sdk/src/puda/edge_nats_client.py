"""
NATS client for machine edge services.

Connects to NATS, publishes telemetry/events, and subscribes to commands.
Subject pattern: puda.{machine_id}.{category}.{sub_category}

Command handling lives on CommandProcessor (command_processor.py). The
puda.{machine_id}.update subject is subscribed by EdgeUpdater.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import time
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Awaitable, Callable, Dict, Optional

import nats
from nats.aio.msg import Msg
from nats.js.api import ConsumerConfig, StreamConfig
from nats.js.client import JetStreamContext
from nats.errors import TimeoutError as NATSTimeoutError
from nats.js.errors import KeyNotFoundError, NotFoundError
from nats.js.kv import KeyValue

from . import e2e
from .constants import (
    KV_BUCKET_COMMANDS,
    KV_BUCKET_STATE,
    NAMESPACE,
    PROTOCOL_VERSION,
    STREAM_COMMAND_QUEUE,
    STREAM_RESPONSE_IMMEDIATE,
    STREAM_RESPONSE_QUEUE,
)
from .command_processor import CommandProcessor
from .models import CommandResponse, MachineState, NATSMessage, _get_current_timestamp
from .host_addresses import HostAddresses, discover_host_addresses
from .tlm_stream import validate_tlm_stream_name

logger = logging.getLogger(__name__)

_REQUIRED_STREAMS = (
    (STREAM_COMMAND_QUEUE, f"{NAMESPACE}.*.cmd.queue", "workqueue"),
    (STREAM_RESPONSE_QUEUE, f"{NAMESPACE}.*.cmd.response.queue", "interest"),
    (STREAM_RESPONSE_IMMEDIATE, f"{NAMESPACE}.*.cmd.response.immediate", "interest"),
)

# Settings of a stream the edge creates on an unprovisioned broker, matching
# infra/nats/jetstream/streams/*.json (a test keeps them equal).
COMMAND_QUEUE_PER_MACHINE = 10  # queued commands per machine, the running one included
_STREAM_DEFAULTS = {
    # A full per-machine queue refuses the new command (error 10077) instead
    # of deleting the oldest one, which may be the command that is running.
    STREAM_COMMAND_QUEUE: {
        "storage": "file",
        "discard": "new",
        "max_msgs_per_subject": COMMAND_QUEUE_PER_MACHINE,
        "discard_new_per_subject": True,
    },
    STREAM_RESPONSE_QUEUE: {"storage": "file", "max_age": 24 * 3600 * 10**9},  # ns, as on the wire
    STREAM_RESPONSE_IMMEDIATE: {"storage": "file", "max_age": 24 * 3600 * 10**9},
}


def _sdk_version() -> str:
    try:
        return version("puda")
    except PackageNotFoundError:
        return "unknown"


def _normalize_description(value: Optional[str]) -> Optional[str]:
    if not isinstance(value, str):
        return None
    collapsed = " ".join(value.split())
    return collapsed or None


@dataclass
class _TlmStream:
    name: str
    subject: str
    interval: Optional[float]
    description: Optional[str]
    throttle: bool
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_at: Optional[float] = None

    def advertised(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "subject": self.subject,
            "interval": self.interval,
            "description": self.description,
        }


class _FetchInterrupted(Exception):
    """A queue fetch was cancelled by nats-py itself, not by the edge."""


async def _fetch(sub) -> list:
    """``sub.fetch(1)``, in its own task so a reconnect cannot end the pull loop.

    On a reconnect nats-py 2.17 cancels in-flight fetches, and the
    CancelledError can escape ``fetch()``. Raised straight into the pull loop
    it reads as the edge shutting down, so the loop would exit quietly and
    the edge would stop taking queued commands. Only a cancel of the loop
    itself is treated as shutdown here.
    """
    fetch = asyncio.ensure_future(sub.fetch(batch=1, timeout=1.0))
    try:
        await asyncio.wait({fetch})
    except asyncio.CancelledError:
        fetch.cancel()
        raise
    if fetch.cancelled():
        raise _FetchInterrupted
    return fetch.result()


class EdgeNatsClient:
    """
    NATS client used by the machine edge.

    - Telemetry / events: core NATS (fire-and-forget)
    - Commands: JetStream WorkQueue (COMMAND_QUEUE pull); immediate commands as
      core NATS request/reply on puda.<id>.cmd.immediate
    - Command responses: JetStream Interest (RESPONSE_QUEUE, RESPONSE_IMMEDIATE)
    """

    HEARTBEAT_INTERVAL = 5.0  # seconds
    POSITION_INTERVAL = 3.0  # seconds

    def __init__(
        self,
        servers: list[str],
        machine_id: str,
        description: Optional[str] = None,
        *,
        ca_file: str | None = None,
        e2e_key_file: str | None = None,
    ):
        """
        Args:
            servers: NATS server URLs.
            machine_id: Machine identifier (e.g. "opentron").
            description: Optional one-sentence summary advertised on ping.
                EdgeRunner fills this from the driver class docstring when omitted.
            ca_file: CA certificate path, required for tls:// servers.
                URLs are never rewritten. Environment variables are not read.
            e2e_key_file: Payload key path, independent of TLS. None or ""
                disables encryption for this client; no environment lookup.
        """
        self.servers = servers
        self._connect_kwargs = e2e.connect_kwargs(servers, ca_file)
        self.encryption = e2e.Context(e2e_key_file)
        self.machine_id = machine_id
        self.description = _normalize_description(description)
        self.sdk_version = _sdk_version()
        self._started_at = time.monotonic()
        self.nc: Optional[nats.NATS] = None
        self.js: Optional[JetStreamContext] = None
        self.kv_state: Optional[KeyValue] = None
        self.kv_commands: Optional[KeyValue] = None
        self.state_handler: Optional[Callable[[], Dict[str, Any]]] = None
        self.runtime_status_handler: Callable[[], str] = lambda: "idle"

        self._init_subjects()

        self._cmd_queue_sub = None
        self._cmd_queue_task = None
        self._immediate_tasks: set[asyncio.Task] = set()
        self._cmd_immediate_sub = None
        self._ping_sub: Any = None
        self._ping_broadcast_sub: Any = None

        self._is_connected = False
        self._queue_handler = None
        self._immediate_handler = None
        self._keyring_listener: Optional[Callable[[], Awaitable[None]]] = None
        self._keyring_task: Optional[asyncio.Task] = None

        self._heartbeat_lock = asyncio.Lock()
        self._last_heartbeat_at: float | None = None
        self._tlm_streams: dict[str, _TlmStream] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._host_addresses_lock = asyncio.Lock()
        self._host_addresses_loaded = False
        self._cached_host_addresses = HostAddresses()

        self.commands = CommandProcessor(self)

    def set_state_handler(self, state_handler: Callable[[], Dict[str, Any]] | None) -> None:
        """Set optional machine-specific state fields to include in KV state updates."""
        self.state_handler = state_handler

    def set_runtime_status_handler(self, handler: Callable[[], str]) -> None:
        """Set the in-memory runtime status provider used by ping responses."""
        self.runtime_status_handler = handler

    def set_description(self, description: Optional[str]) -> None:
        """Set the one-sentence summary included in ping pong replies."""
        self.description = _normalize_description(description)

    def _init_subjects(self) -> None:
        mid = self.machine_id.replace(".", "-")
        prefix = f"{NAMESPACE}.{mid}"

        self.tlm_heartbeat = f"{prefix}.tlm.heartbeat"
        self.tlm_stream_prefix = f"{prefix}.tlm.stream"
        self.tlm_pos = f"{self.tlm_stream_prefix}.pos"
        self.tlm_health = f"{prefix}.tlm.health"

        self.cmd_queue = f"{prefix}.cmd.queue"
        self.cmd_immediate = f"{prefix}.cmd.immediate"
        self.ping = f"{prefix}.cmd.ping"
        self.ping_broadcast = f"{NAMESPACE}.cmd.ping"

        self.response_queue = f"{prefix}.cmd.response.queue"
        self.response_immediate = f"{prefix}.cmd.response.immediate"

        self.evt_log = f"{prefix}.evt.log"
        self.evt_alert = f"{prefix}.evt.alert"
        self.evt_media = f"{prefix}.evt.media"

        self.update = f"{prefix}.update"
        self.update_response = f"{prefix}.update.response"

        self.kv_bucket_state = KV_BUCKET_STATE
        self.kv_bucket_commands = KV_BUCKET_COMMANDS

    _format_timestamp = staticmethod(_get_current_timestamp)

    async def _publish(self, subject: str, data: Dict[str, Any]) -> bool:
        """Publish a timestamped message to core NATS (fire-and-forget)."""
        if not self.nc:
            logger.warning("NATS not connected, skipping %s", subject)
            return False
        try:
            message = {"timestamp": self._format_timestamp(), **data}
            payload = self.encryption.seal(subject, json.dumps(message).encode())
            await self.nc.publish(subject=subject, payload=payload)
            logger.debug("Published to %s", subject)
            return True
        except Exception as e:
            logger.error("Error publishing to %s: %s", subject, e)
            return False

    async def _publish_throttled(
        self,
        lock: asyncio.Lock,
        last_at: float | None,
        interval: float,
        subject: str,
        data: Dict[str, Any],
    ) -> tuple[bool, float | None]:
        async with lock:
            now = time.monotonic()
            if last_at is not None and now - last_at < interval:
                return False, last_at
            published = await self._publish(subject, data)
            return published, now if published else last_at

    async def _ensure_stream(self, stream_name: str, subject_pattern: str, retention: str) -> None:
        """Create the stream if it is missing; never modify an existing one.

        Streams are provisioned by infra/nats/jetstream/setup_streams.sh (replicas,
        limits, discard policy). Creating a missing one keeps local brokers usable
        without provisioning; updating one could overwrite those settings, so a
        mismatch is only logged.
        """
        if not self.js:
            return
        try:
            existing = (await self.js.stream_info(stream_name)).config
        except NotFoundError:
            logger.warning(
                "Stream %s is missing; creating it with the default settings (subject=%s, retention=%s). "
                "Provision the broker with infra/nats/jetstream/setup_streams.sh for production.",
                stream_name, subject_pattern, retention,
            )
            await self.js.add_stream(
                StreamConfig.from_response({
                    "name": stream_name,
                    "subjects": [subject_pattern],
                    "retention": retention,
                    **_STREAM_DEFAULTS.get(stream_name, {}),
                })
            )
            return
        retention_value = getattr(getattr(existing, "retention", None), "value", getattr(existing, "retention", None))
        if subject_pattern not in (existing.subjects or []) or retention_value != retention:
            logger.error(
                "Stream %s does not match the protocol (subjects=%s, retention=%s; expected %s, %s). "
                "Leaving it unchanged; fix the provisioning.",
                stream_name, existing.subjects, retention_value, subject_pattern, retention,
            )

    async def _ensure_all_streams(self) -> None:
        """Ensure streams exist with the subject patterns and retention in infra/nats."""
        for stream_name, subject_pattern, retention in _REQUIRED_STREAMS:
            await self._ensure_stream(stream_name, subject_pattern, retention)

    async def _get_or_create_kv_bucket(self, bucket: str) -> KeyValue:
        if not self.js:
            raise RuntimeError("JetStream not available")
        try:
            return await self.js.key_value(bucket)
        except NotFoundError:
            logger.warning(
                "KV bucket %s is missing; creating it (history 1). Provision the broker "
                "with infra/nats/jetstream/setup_streams.sh for production.",
                bucket,
            )
            return await self.js.create_key_value(bucket=bucket, history=1)

    async def _safe_unsubscribe(self, sub) -> None:
        if sub is None:
            return
        try:
            await sub.unsubscribe()
        except Exception:
            pass

    async def _cleanup_subscriptions(self) -> None:
        if self._cmd_queue_task:
            self._cmd_queue_task.cancel()
            try:
                await self._cmd_queue_task
            except (asyncio.CancelledError, Exception):
                pass
            self._cmd_queue_task = None

        await self._safe_unsubscribe(self._cmd_queue_sub)
        self._cmd_queue_sub = None
        await self._safe_unsubscribe(self._cmd_immediate_sub)
        self._cmd_immediate_sub = None
        await self._safe_unsubscribe(self._ping_sub)
        self._ping_sub = None
        await self._safe_unsubscribe(self._ping_broadcast_sub)
        self._ping_broadcast_sub = None

    def _reset_connection_state(self) -> None:
        if self._keyring_task is not None:
            self._keyring_task.cancel()
            self._keyring_task = None
        self._is_connected = False
        self.js = None
        self.kv_state = None
        self.kv_commands = None
        # The pull loop keeps running (a command may be executing); it idles
        # until subscribe_queue rebinds _cmd_queue_sub on the new connection.
        self._cmd_queue_sub = None
        # Core subscriptions (immediate, ping) survive reconnects inside nats-py;
        # their handles are kept so they are not subscribed twice.
        self._last_heartbeat_at = None
        for stream in self._tlm_streams.values():
            stream.last_at = None
        self._host_addresses_loaded = False

    async def _setup_jetstream(self) -> None:
        self.js = self.nc.jetstream()
        await self._ensure_all_streams()
        self.kv_state = await self._get_or_create_kv_bucket(self.kv_bucket_state)
        self.kv_commands = await self._get_or_create_kv_bucket(self.kv_bucket_commands)

    async def connect(self) -> bool:
        """Connect to NATS and initialize JetStream with auto-reconnection."""
        try:
            self.nc = await nats.connect(
                servers=self.servers,
                connect_timeout=10,
                reconnect_time_wait=2,
                max_reconnect_attempts=-1,
                error_cb=self._error_callback,
                disconnected_cb=self._disconnected_callback,
                reconnected_cb=self._reconnected_callback,
                closed_cb=self._closed_callback,
                **self._connect_kwargs,
            )
            await self._setup_jetstream()
            self._is_connected = True
            self._loop = asyncio.get_running_loop()
            self._start_keyring_watch()
            self._schedule_host_addresses_refresh()
            logger.info("Connected to NATS servers: %s", self.servers)
            return True
        except Exception as e:
            logger.error("Failed to connect to NATS: %s", e)
            self._reset_connection_state()
            return False

    async def _error_callback(self, error: Exception) -> None:
        logger.error("NATS error: %s", error)

    async def _disconnected_callback(self) -> None:
        logger.warning("Disconnected from NATS servers")
        self._reset_connection_state()

    async def _reconnected_callback(self) -> None:
        logger.info("Reconnected to NATS servers")
        self._is_connected = True
        self._schedule_host_addresses_refresh()
        if self.nc:
            await self._setup_jetstream()
            self._start_keyring_watch()
            await self._resubscribe_handlers()

    async def _resubscribe_handlers(self) -> None:
        if self._queue_handler:
            await self.subscribe_queue(self._queue_handler)

    def set_keyring_listener(self, listener: Callable[[], Awaitable[None]]) -> None:
        """Run after the shared keyring record changes the local keys."""
        self._keyring_listener = listener

    def _start_keyring_watch(self) -> None:
        if self._keyring_task is not None:
            self._keyring_task.cancel()
        if self._loop is None:
            return
        self._keyring_task = self._loop.create_task(self._watch_keyring())

    async def _watch_keyring(self) -> None:
        if not self.encryption.enabled() or self.js is None:
            return
        try:
            kv = await self._get_or_create_kv_bucket(e2e.KEYRING_BUCKET)
            await self._apply_keyring(kv)
            watcher = await kv.watch(e2e.KEYRING_KEY)
            while True:
                try:
                    entry = await watcher.updates(timeout=30)
                except (asyncio.TimeoutError, NATSTimeoutError):
                    continue
                if entry is None or getattr(entry, "operation", None) in ("DEL", "PURGE"):
                    if entry is not None:
                        self.encryption.drop_previous()
                    continue
                await self._apply_keyring_entry(entry)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Keyring watch stopped: %s", exc)

    async def _apply_keyring(self, kv: KeyValue) -> None:
        try:
            entry = await kv.get(e2e.KEYRING_KEY)
        except NotFoundError:
            self.encryption.drop_previous()
            return
        await self._apply_keyring_entry(entry)

    async def _apply_keyring_entry(self, entry: Any) -> None:
        value = getattr(entry, "value", None)
        if value is None:
            self.encryption.drop_previous()
            return
        try:
            plain = self.encryption.open_payload(e2e.kv_aad(e2e.KEYRING_BUCKET, e2e.KEYRING_KEY), value)
            changed = self.encryption.adopt_record(plain)
        except e2e.E2EError as exc:
            logger.error("Failed to adopt keyring: %s", exc)
            return
        if changed and self._keyring_listener is not None:
            await self._keyring_listener()

    async def _closed_callback(self) -> None:
        logger.info("NATS connection closed")
        self._reset_connection_state()

    async def disconnect(self) -> None:
        await self._cleanup_subscriptions()
        if self.nc:
            await self.nc.close()
            self._reset_connection_state()
            logger.info("Disconnected from NATS")

    def _schedule_host_addresses_refresh(self) -> None:
        """Invalidate cached host addresses and prefetch so ping replies stay fast."""
        self._host_addresses_loaded = False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._host_addresses())

    async def _host_addresses(self) -> HostAddresses:
        async with self._host_addresses_lock:
            if self._host_addresses_loaded:
                return self._cached_host_addresses
            loop = asyncio.get_running_loop()
            try:
                self._cached_host_addresses = await loop.run_in_executor(
                    None, discover_host_addresses
                )
            except Exception:
                logger.debug("Host address discovery failed", exc_info=True)
                self._cached_host_addresses = HostAddresses()
            self._host_addresses_loaded = True
            return self._cached_host_addresses

    async def subscribe_ping(self) -> None:
        """Subscribe to direct and fleet-wide Core NATS ping subjects."""
        if self.nc is None:
            raise RuntimeError("NATS not connected")
        await self._safe_unsubscribe(self._ping_sub)
        await self._safe_unsubscribe(self._ping_broadcast_sub)
        self._ping_sub = await self.nc.subscribe(subject=self.ping, cb=self._handle_ping)
        self._ping_broadcast_sub = await self.nc.subscribe(
            subject=self.ping_broadcast,
            cb=self._handle_ping,
        )
        await self.nc.flush()
        logger.info(
            "Subscribed to Core NATS ping requests: direct=%s broadcast=%s",
            self.ping,
            self.ping_broadcast,
        )

    async def _pong_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "pong",
            "machine_id": self.machine_id,
            "timestamp": self._format_timestamp(),
            "protocol_version": PROTOCOL_VERSION,
            "sdk_version": self.sdk_version,
            "uptime_seconds": round(max(0.0, time.monotonic() - self._started_at), 3),
            "run_status": self.runtime_status_handler(),
        }
        if self.description:
            payload["description"] = self.description
        payload["tlm_streams"] = [s.advertised() for s in self._tlm_streams.values()]
        addresses = await self._host_addresses()
        if addresses.local_ip:
            payload["local_ip"] = addresses.local_ip
        if addresses.tailscale_ip:
            payload["tailscale_ip"] = addresses.tailscale_ip
        if addresses.magicdns:
            payload["magicdns"] = addresses.magicdns
        ring = self.encryption.current()
        if ring is not None:
            payload["e2e_encrypt_kid"] = e2e.kid_hex(ring.encrypt_kid())
            payload["e2e_decrypt_kids"] = [e2e.kid_hex(item) for item in ring.decrypt_kids()]
            payload["e2e_persist"] = ring.persistent
        return payload

    async def _handle_ping(self, msg: Msg) -> None:
        """Reply to ping with a structured pong payload."""
        try:
            plain = self.encryption.open_payload(msg.subject, msg.data)
        except e2e.E2EError as exc:
            logger.error("Failed to open ping on %s: %s", msg.subject, exc)
            return
        if plain.strip().lower() == b"ping":
            payload = await self._pong_payload()
        else:
            payload = {
                "status": "error",
                "machine_id": self.machine_id,
                "timestamp": self._format_timestamp(),
                "message": "expected ping",
            }
        try:
            body = self.encryption.seal(msg.reply or msg.subject, json.dumps(payload).encode())
            await msg.respond(body)
        except Exception as e:
            logger.error("Failed to reply to ping on %s: %s", self.ping, e)

    async def publish_heartbeat(self) -> bool:
        """Publish at most one heartbeat every HEARTBEAT_INTERVAL seconds."""
        published, self._last_heartbeat_at = await self._publish_throttled(
            self._heartbeat_lock,
            self._last_heartbeat_at,
            self.HEARTBEAT_INTERVAL,
            self.tlm_heartbeat,
            {},
        )
        return published

    def declare_tlm_stream(
        self,
        name: str,
        interval: Optional[float] = None,
        description: Optional[str] = None,
        throttle: bool = False,
    ) -> None:
        """Register a telemetry stream on puda.{machine_id}.tlm.stream.{name}.

        Declared streams are advertised in ping replies as ``tlm_streams``.
        ``interval`` is advertised; it only limits publishing when ``throttle``
        is True.
        """
        validate_tlm_stream_name(name)
        self._tlm_streams[name] = _TlmStream(
            name=name,
            subject=f"{self.tlm_stream_prefix}.{name}",
            interval=interval,
            description=_normalize_description(description),
            throttle=throttle,
        )

    async def publish_tlm_stream(self, name: str, data: Dict[str, Any]) -> bool:
        """Publish one sample; undeclared names are declared without an interval."""
        # Only telemetry uses the {timestamp, data} wire envelope. Keep caller
        # dictionaries (including their own timestamp/data keys) intact inside it.
        data = {"data": data}
        stream = self._tlm_streams.get(name)
        if stream is None:
            self.declare_tlm_stream(name)
            stream = self._tlm_streams[name]
        if not (stream.throttle and stream.interval):
            return await self._publish(stream.subject, data)
        published, stream.last_at = await self._publish_throttled(
            stream.lock, stream.last_at, stream.interval, stream.subject, data
        )
        return published

    def publish_tlm_stream_threadsafe(
        self, name: str, data: Dict[str, Any]
    ) -> Optional[concurrent.futures.Future]:
        """Schedule publish_tlm_stream from a non-event-loop thread (e.g. a driver reader)."""
        if self._loop is None or self._loop.is_closed():
            logger.debug("Event loop not available, skipping tlm stream %s", name)
            return None
        return asyncio.run_coroutine_threadsafe(self.publish_tlm_stream(name, data), self._loop)

    async def publish_position(self, coords: Dict[str, float]) -> bool:
        """Publish position telemetry at most once every POSITION_INTERVAL seconds."""
        if "pos" not in self._tlm_streams:
            self.declare_tlm_stream(
                "pos", self.POSITION_INTERVAL, "Machine position", throttle=True
            )
        return await self.publish_tlm_stream("pos", coords)

    async def publish_health(self, vitals: Dict[str, Any]) -> None:
        """Publish system health vitals (CPU, memory, temperature, etc.)."""
        await self._publish(self.tlm_health, {"data": vitals})

    async def publish_state(self, data: Dict[str, Any]) -> None:
        """Overwrite machine state in the NATS KV store."""
        if not self.kv_state:
            logger.warning("KV store not available, skipping state update")
            return
        try:
            message = {"timestamp": self._format_timestamp(), **data}
            if self.state_handler is not None:
                message.update(self.state_handler())
            # SDK-owned (§10): the queued command that has started, if any.
            message.pop("running", None)
            marker = self.commands.running_marker()
            if marker is not None:
                message["running"] = marker
            if isinstance(message.get("state"), MachineState):
                message["state"] = message["state"].value
            await self.kv_state.put(
                self.machine_id,
                self.encryption.seal(e2e.kv_aad(self.kv_bucket_state, self.machine_id), json.dumps(message).encode()),
            )
            logger.info("Updated state in KV store: %s", message)
            self._last_state_data = dict(data)
        except Exception as e:
            logger.error("Error updating status in KV store: %s", e)

    async def read_previous_state(self) -> Optional[Dict[str, Any]]:
        """The state the previous edge process left in MACHINE_STATE.

        ``{}`` when there is none; None when it cannot be read or opened (then
        the edge cannot tell which redelivered command may have run).
        """
        if not self.kv_state:
            return None
        try:
            entry = await self.kv_state.get(self.machine_id)
        except KeyNotFoundError:
            return {}
        except Exception as e:
            logger.warning("Cannot read previous state: %s", e)
            return None
        if entry is None or not entry.value:
            return {}
        try:
            plain = self.encryption.open_payload(e2e.kv_aad(self.kv_bucket_state, self.machine_id), entry.value)
            state = json.loads(plain)
        except Exception as e:
            logger.warning("Cannot open previous state: %s", e)
            return None
        return state if isinstance(state, dict) else None

    async def republish_state(self) -> None:
        """Write the last state again after the lab key changes."""
        data = getattr(self, "_last_state_data", None)
        if data is None:
            return
        await self.publish_state(dict(data))

    async def publish_commands(self, data: Dict[str, Any]) -> None:
        """Publish the command catalog to the KV store."""
        if not self.kv_commands:
            logger.warning("KV store not available, skipping command update")
            return
        try:
            await self.kv_commands.put(
                self.machine_id,
                self.encryption.seal(e2e.kv_aad(self.kv_bucket_commands, self.machine_id), json.dumps(data).encode()),
            )
            logger.info("Published commands to KV store")
        except Exception as e:
            logger.error("Error publishing command to KV store: %s", e)

    async def _delete_consumer(self, stream: str, durable_name: str, *, retry_if_bound: bool = False) -> None:
        try:
            await self.js.delete_consumer(stream, durable_name)
            logger.info("Deleted consumer: %s", durable_name)
        except NotFoundError:
            logger.debug("Consumer %s does not exist, will be created", durable_name)
        except Exception as e:
            error_msg = str(e).lower()
            if retry_if_bound and ("bound" in error_msg or "in use" in error_msg):
                logger.warning("Consumer %s is bound. Retrying delete...", durable_name)
                await asyncio.sleep(0.5)
                try:
                    await self.js.delete_consumer(stream, durable_name)
                    logger.info("Deleted bound consumer: %s", durable_name)
                except Exception as delete_error:
                    logger.warning("Could not delete bound consumer %s: %s", durable_name, delete_error)
            else:
                logger.warning("Error deleting consumer %s: %s", durable_name, e)

    async def _verify_or_recreate_consumer(self, durable_name: str) -> None:
        """Delete the durable consumer if its config does not match this machine."""
        try:
            info = await self.js.consumer_info(STREAM_COMMAND_QUEUE, durable_name)
            config = info.config
            expected = {
                "filter_subject": self.cmd_queue,
                "ack_policy": "explicit",
                "deliver_policy": "all",
            }
            mismatches = [
                attr for attr, want in expected.items() if getattr(config, attr, None) != want
            ]
            if mismatches:
                logger.info("Consumer config mismatch (%s), recreating: %s", mismatches, durable_name)
                await self._delete_consumer(STREAM_COMMAND_QUEUE, durable_name)
            else:
                logger.info(
                    "Consumer exists with correct config - pending: %d, delivered: %d, ack_pending: %d",
                    info.num_pending,
                    info.delivered.consumer_seq,
                    info.num_ack_pending,
                )
        except NotFoundError:
            logger.debug("Durable consumer %s does not exist, will be created", durable_name)

    async def _pull_queue_loop(self, handler: Callable[[NATSMessage], Awaitable[CommandResponse]]) -> None:
        try:
            while True:
                # Pause holds the queue: stop pulling until resume (or estop).
                await self.commands.wait_until_runnable()
                sub = self._cmd_queue_sub
                if sub is None:  # reconnecting; subscribe_queue rebinds it
                    await asyncio.sleep(0.5)
                    continue
                try:
                    msgs = await _fetch(sub)
                    if msgs:
                        logger.debug("Pulled message from queue")
                        await self.commands.process_queue(msgs[0], handler)
                except asyncio.TimeoutError:
                    continue
                except _FetchInterrupted:
                    logger.warning("Queue fetch interrupted by a reconnect; pulling again")
                    await asyncio.sleep(0.5)
                except Exception as e:
                    logger.error("Error pulling queue messages: %s", e, exc_info=True)
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            logger.debug("Queue pull task cancelled")
            raise

    async def pending_queue_count(self) -> int:
        """Queued commands not yet answered (in the stream or delivered, unacked)."""
        info = await self.js.consumer_info(STREAM_COMMAND_QUEUE, f"cmd_queue_{self.machine_id}")
        return int(info.num_pending or 0) + int(info.num_ack_pending or 0)

    async def subscribe_queue(self, handler: Callable[[NATSMessage], Awaitable[CommandResponse]]) -> None:
        """Subscribe to queue commands with a durable pull consumer."""
        if not self.js:
            logger.error("JetStream not available for queue subscription")
            return

        self._queue_handler = handler
        await self._ensure_all_streams()
        durable_name = f"cmd_queue_{self.machine_id}"
        await self._verify_or_recreate_consumer(durable_name)

        try:
            self._cmd_queue_sub = await self.js.pull_subscribe(
                subject=self.cmd_queue,
                durable=durable_name,
                stream=STREAM_COMMAND_QUEUE,
                config=ConsumerConfig(
                    durable_name=durable_name,
                    filter_subject=self.cmd_queue,
                    ack_policy="explicit",
                    deliver_policy="all",
                ),
            )
            try:
                info = await self.js.consumer_info(STREAM_COMMAND_QUEUE, durable_name)
                logger.info(
                    "Pull subscription created - subject: %s, durable: %s, pending: %d, ack_pending: %d",
                    self.cmd_queue, durable_name, info.num_pending, info.num_ack_pending,
                )
            except Exception as e:
                logger.warning("Could not get consumer info after subscription: %s", e)

            # One pull loop for the life of the client: after a reconnect only the
            # subscription is rebound, which the loop reads on every fetch.
            if self._cmd_queue_task is None or self._cmd_queue_task.done():
                self._cmd_queue_task = asyncio.create_task(self._pull_queue_loop(handler))
                logger.info("Started background task for pulling queue messages")
        except NotFoundError:
            logger.error(
                "Stream %s not found when subscribing to %s (pattern %s.*.cmd.queue)",
                STREAM_COMMAND_QUEUE, self.cmd_queue, NAMESPACE,
            )
            raise

        logger.info(
            "Subscribed to queue commands: %s (durable: %s, pull consumer)",
            self.cmd_queue, durable_name,
        )

    async def subscribe_immediate(self, handler: Callable[[NATSMessage], Awaitable[CommandResponse]]) -> None:
        """Answer immediate commands as core NATS request/reply on cmd.immediate."""
        if self.nc is None:
            raise RuntimeError("NATS not connected")
        self._immediate_handler = handler

        async def message_handler(msg: Msg) -> None:
            # nats-py runs one subscription's callbacks one at a time; a task per
            # request lets estop overtake a slow driver hook (see process_immediate).
            task = asyncio.create_task(self.commands.process_immediate(msg, self._immediate_handler))
            self._immediate_tasks.add(task)
            task.add_done_callback(self._immediate_tasks.discard)

        await self._safe_unsubscribe(self._cmd_immediate_sub)
        self._cmd_immediate_sub = await self.nc.subscribe(subject=self.cmd_immediate, cb=message_handler)
        await self.nc.flush()
        logger.info("Subscribed to immediate commands: %s (core request/reply)", self.cmd_immediate)

    async def publish_log(self, log_level: str, msg: str, **kwargs) -> None:
        """Publish a log event (core NATS, fire-and-forget)."""
        await self._publish(self.evt_log, {"log_level": log_level, "msg": msg, **kwargs})

    async def publish_alert(self, alert_type: str, severity: str, **kwargs) -> None:
        """Publish an alert event for critical issues."""
        await self._publish(self.evt_alert, {"type": alert_type, "severity": severity, **kwargs})

    async def publish_media(self, media_url: str, media_type: str = "image", **kwargs) -> None:
        """Publish a media event after uploading to object storage."""
        await self._publish(
            self.evt_media,
            {"media_url": media_url, "media_type": media_type, **kwargs},
        )
