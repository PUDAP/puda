"""ReductStore client for PUDA NATS logs."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from reduct import Client, ReductError

logger = logging.getLogger(__name__)

ENTRY_COMMANDS = "commands"
ENTRY_TELEMETRY = "telemetry"
ENTRY_ENTITY_LINKS = "entity_links"
ENTRY_ENTITIES = "entities"
ENTRY_RUNS = "runs"
ENTRY_PROTOCOLS = "protocols"
ENTRY_RUN_NOTES = "run_notes"
ENTRY_RUN_ENDS = "run_ends"


def string_labels(labels: dict[str, Any]) -> dict[str, str]:
    """Labels as strings; missing, null and empty values are not written."""
    return {
        key: str(value)
        for key, value in labels.items()
        if value is not None and value != ""
    }


def record_labels(labels: dict[str, Any], timestamp_ns: int) -> dict[str, str]:
    """String labels plus `event_ns`: the exact event time in nanoseconds.

    ReductStore record timestamps are microseconds (and may be bumped by 1 µs
    on a collision), so the exact time is kept as a label.
    """
    return string_labels({**labels, "event_ns": timestamp_ns})


class ReductClient:
    """Thin wrapper around reduct-py for writing labeled JSON records."""

    def __init__(self, url: str, token: str, bucket: str):
        self.url = url
        self.token = token
        self.bucket_name = bucket
        self._client: Optional[Client] = None
        self._bucket = None
        self._last_ts: dict[str, int] = {
            ENTRY_COMMANDS: 0,
            ENTRY_TELEMETRY: 0,
        }
        self._locks: dict[str, asyncio.Lock] = {
            ENTRY_COMMANDS: asyncio.Lock(),
            ENTRY_TELEMETRY: asyncio.Lock(),
        }

    async def connect(self) -> None:
        """Open the HTTP client and ensure the target bucket exists."""
        self._client = Client(self.url, api_token=self.token)
        self._bucket = await self._client.create_bucket(
            self.bucket_name,
            exist_ok=True,
        )
        logger.info(
            "Connected to ReductStore at %s (bucket=%s)",
            self.url,
            self.bucket_name,
        )

    async def close(self) -> None:
        """Drop the HTTP client.

        reduct-py's Client has no close(): outside ``async with`` it opens a
        session per request, so there is nothing left to release.
        """
        if self._client is not None:
            self._client = None
            self._bucket = None
            logger.info("Closed ReductStore connection")

    async def write(
        self,
        entry: str,
        data: bytes,
        timestamp_ns: int,
        labels: dict[str, Any],
    ) -> None:
        """Write a JSON record, bumping the timestamp on uniqueness conflicts."""
        if self._bucket is None:
            raise RuntimeError("ReductStore client is not connected")

        labels = record_labels(labels, timestamp_ns)
        ts = timestamp_ns // 1000
        lock = self._locks.setdefault(entry, asyncio.Lock())

        async with lock:
            last = self._last_ts.get(entry, 0)
            if ts <= last:
                ts = last + 1

            for _ in range(100):
                try:
                    await self._bucket.write(
                        entry,
                        data,
                        timestamp=ts,
                        labels=labels,
                        content_type="application/json",
                    )
                    self._last_ts[entry] = ts
                    return
                except ReductError as exc:
                    if exc.status_code != 409:
                        raise
                    ts += 1

            raise RuntimeError(
                f"Could not find a unique timestamp for entry '{entry}'"
            )


    async def write_once(
        self,
        entry: str,
        data: bytes,
        timestamp_ns: int,
        labels: dict[str, Any],
        key: tuple[str, ...],
    ) -> bool:
        """Write a record unless one with the same `key` labels is stored.

        Starts at the event's own timestamp (no bump past the last write), so a
        redelivered event meets its earlier record. On 409 the record at that
        timestamp is read: same key labels means already stored (returns
        False); otherwise another event holds that microsecond, so try +1 µs.
        """
        if self._bucket is None:
            raise RuntimeError("ReductStore client is not connected")

        labels = record_labels(labels, timestamp_ns)
        lock = self._locks.setdefault(entry, asyncio.Lock())

        async with lock:
            return await self._write_once(entry, data, timestamp_ns, labels, key)

    async def write_first(
        self,
        entry: str,
        data: bytes,
        timestamp_ns: int,
        labels: dict[str, Any],
        key: tuple[str, ...],
    ) -> bool:
        """Write a record unless the entry already has one with the same `key`
        labels at ANY timestamp (returns False then): the first record wins.

        For run starts (one per run_id, including the reused "manual" run ID)
        and protocols (one per sha256). Checked and written under the entry
        lock; concurrent logger replicas could still both write.
        """
        if self._bucket is None:
            raise RuntimeError("ReductStore client is not connected")

        labels = record_labels(labels, timestamp_ns)
        lock = self._locks.setdefault(entry, asyncio.Lock())

        async with lock:
            if await self.exists(entry, {k: labels[k] for k in key}):
                return False
            return await self._write_once(entry, data, timestamp_ns, labels, key)

    async def exists(self, entry: str, labels: dict[str, str]) -> bool:
        """True if `entry` has a record with all these label values."""
        when = {f"&{k}": {"$eq": v} for k, v in labels.items()}
        try:
            async for _ in self._bucket.query(entry, when={**when, "$limit": 1}, head=True):
                return True
        except ReductError as exc:
            if exc.status_code != 404:  # entry not created yet
                raise
        return False

    async def _write_once(
        self,
        entry: str,
        data: bytes,
        timestamp_ns: int,
        record_labels: dict[str, str],
        key: tuple[str, ...],
    ) -> bool:
        ts = timestamp_ns // 1000
        for _ in range(100):
            try:
                await self._bucket.write(
                    entry,
                    data,
                    timestamp=ts,
                    labels=record_labels,
                    content_type="application/json",
                )
                return True
            except ReductError as exc:
                if exc.status_code != 409:
                    raise
            async with self._bucket.read(entry, timestamp=ts, head=True) as record:
                if all(record.labels.get(k) == record_labels.get(k) for k in key):
                    return False
            ts += 1

        raise RuntimeError(
            f"Could not find a unique timestamp for entry '{entry}'"
        )
