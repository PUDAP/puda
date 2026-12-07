"""ClickHouse-specific batching; shared delivery rules are in services/logger/contract."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_logger import command


def message(subject="puda.robot.cmd.response.queue", data=None):
    return SimpleNamespace(
        subject=subject,
        data=json.dumps(command()).encode() if data is None else data,
        ack=AsyncMock(),
        nak=AsyncMock(),
        term=AsyncMock(),
    )


def service():
    from subscriber import Config, Subscriber

    return Subscriber(
        Config(
            ["nats://127.0.0.1:14222"], "http://127.0.0.1:18123", "test", "fake-secret"
        )
    )


@pytest.mark.asyncio
async def test_invalid_response_terminated_but_valid_batch_persists(caplog):
    sub = service()
    bad, good = message(data=b'{"secret-payload":'), message()
    rows = []
    sub.sink.write = rows.extend
    await sub.process_batch([(bad, True), (good, True)])
    bad.term.assert_awaited_once()
    bad.ack.assert_not_called()
    good.ack.assert_awaited_once()
    assert len(rows) == 1 and "secret-payload" not in caplog.text


@pytest.mark.asyncio
async def test_batch_flushes_on_threshold_and_timer():
    sub = service()
    sub.config.batch_size = 2
    sub.config.batch_interval = 0.05
    writes, event = [], asyncio.Event()

    async def process(batch):
        writes.append(batch)
        event.set()

    sub.process_batch = process
    worker = asyncio.create_task(sub.worker())
    try:
        await sub.receive(message())
        await asyncio.sleep(0.01)
        assert not writes
        await sub.receive(message())
        await asyncio.wait_for(event.wait(), 1)
        assert len(writes[0]) == 2
        event.clear()
        await sub.receive(message())
        await asyncio.wait_for(event.wait(), 1)
        assert len(writes[1]) == 1
        await asyncio.wait_for(sub.queue.join(), 1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

