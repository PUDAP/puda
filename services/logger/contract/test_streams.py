"""Streams belong to the provisioner (infra/nats/jetstream/setup_streams.sh): a
missing stream stops the logger with an error naming it and the fix, and no
stream is ever created or updated."""

import asyncio
import json

import corpus
from harness import OBSERVED_STREAMS, STREAM_SPECS, provision, stream_spec


async def stream_names(js):
    return {info.config.name for info in await js.streams_info()}


async def test_missing_stream_refuses_to_start_and_creates_nothing(stack):
    await stack.connect()
    await provision(stack.js, names=[s for s in OBSERVED_STREAMS if s != "RUN_EVENTS"])
    logger = stack.start_logger()
    for _ in range(600):
        if logger.proc.poll() is not None:
            break
        await asyncio.sleep(0.1)
    assert logger.proc.poll() not in (None, 0), "logger kept running without RUN_EVENTS"
    output = logger.output()
    assert "RUN_EVENTS" in output and "setup_streams.sh" in output, output[-2000:]
    assert await stream_names(stack.js) == set(OBSERVED_STREAMS) - {"RUN_EVENTS"}


async def test_existing_streams_are_never_updated(stack):
    # Provisioned with a different max age than the spec: logged, left unchanged.
    await stack.start(RESPONSE_QUEUE={"max_age": 3600 * 10**9})
    await stack.publish("response", corpus.RESPONSE)
    await stack.wait("commands", lambda rows: len(rows) == 1)
    for name in OBSERVED_STREAMS:
        config = (await stack.js.stream_info(name)).config
        expected = stream_spec(name, **({"max_age": 3600 * 10**9} if name == "RESPONSE_QUEUE" else {}))
        provisioned = json.loads((STREAM_SPECS / f"{name}.json").read_text())
        for key in ("subjects", "retention", "storage", "max_age", "duplicate_window"):
            if key in provisioned:
                assert getattr(config, key) == getattr(expected, key), (name, key)
    assert await stream_names(stack.js) == set(OBSERVED_STREAMS)
