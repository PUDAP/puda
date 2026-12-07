"""A durable message is acknowledged only after it is persisted: while the store
fails it stays unacknowledged (NAK, redelivered later), and it is stored once
the store recovers."""

import asyncio

import pytest

import corpus


async def test_ack_only_after_persist(stack):
    if stack.backend.no_outage_reason:
        pytest.skip(f"{stack.backend.name}: {stack.backend.no_outage_reason}")
    await stack.start()
    stream, durable = "RESPONSE_QUEUE", stack.backend.durables["RESPONSE_QUEUE"]
    await stack.backend.break_store()
    try:
        await stack.publish("response", corpus.RESPONSE)
        await asyncio.sleep(2)
        info = await stack.js.consumer_info(stream, durable)
        assert info.num_ack_pending == 1 and info.num_pending == 0, info
    finally:
        await stack.backend.repair_store()
    # NAKed with a 5 s delay, then redelivered and stored.
    await stack.wait("commands", lambda rows: len(rows) == 1, timeout=30)
    await stack.settled()
    info = await stack.js.consumer_info(stream, durable)
    assert info.delivered.consumer_seq > info.delivered.stream_seq  # it was redelivered
    assert "contract-password" not in stack.backend.logger.output()
