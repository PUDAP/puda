"""Streams belong to the provisioner (infra/nats/jetstream/setup_streams.sh): a
missing stream stops the logger with an error naming it and the fix, and no
stream is ever created or updated."""

import asyncio
import json

from nats.js.api import AckPolicy, ConsumerConfig, RetentionPolicy

import corpus
from harness import OBSERVED_STREAMS, STREAM_SPECS, provision, stream_spec


async def stream_names(js):
    return {info.config.name for info in await js.streams_info()}


async def refused_to_start(stack) -> str:
    """Start the logger, expect it to exit non-zero, return its log."""
    logger = stack.start_logger()
    for _ in range(600):
        if logger.proc.poll() is not None:
            break
        await asyncio.sleep(0.1)
    assert logger.proc.poll() not in (None, 0), "logger kept running:\n" + logger.output()[-2000:]
    return logger.output()


async def test_missing_stream_refuses_to_start_and_creates_nothing(stack):
    await stack.connect()
    await provision(stack.js, names=[s for s in OBSERVED_STREAMS if s != "RUN_EVENTS"])
    output = await refused_to_start(stack)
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


async def test_workqueue_stream_is_refused_and_left_unchanged(stack):
    # Acking from a WorkQueue stream would delete messages other readers need.
    await stack.connect()
    await stack.provision(RESPONSE_QUEUE={"retention": "workqueue"})
    await refused_to_start(stack)
    info = await stack.js.stream_info("RESPONSE_QUEUE")
    assert info.config.retention == RetentionPolicy.WORK_QUEUE


async def test_incompatible_durable_is_an_error_and_left_in_place(stack):
    await stack.connect()
    await stack.provision()
    durable = stack.backend.durables["RUN_EVENTS"]
    # A pull consumer under the logger's durable name (e.g. created by hand).
    await stack.js.add_consumer("RUN_EVENTS", ConsumerConfig(durable_name=durable, ack_policy=AckPolicy.EXPLICIT))
    await refused_to_start(stack)
    info = await stack.js.consumer_info("RUN_EVENTS", durable)
    assert info.config.deliver_subject is None


async def test_command_queue_consumer_still_receives_every_command(stack):
    """The logger taps cmd.queue on core NATS and never consumes COMMAND_QUEUE."""
    await stack.connect()
    await provision(stack.js, names=[*OBSERVED_STREAMS, "COMMAND_QUEUE"])
    machine = await stack.js.pull_subscribe(corpus.SUBJECT["command"], durable="machine", stream="COMMAND_QUEUE")
    stack.start_logger()
    await stack.ready()
    await stack.js.publish(corpus.SUBJECT["command"], corpus.dumps(corpus.COMMAND))
    await stack.wait("commands", lambda rows: len(rows) == 1)
    messages = await machine.fetch(1, timeout=5)
    assert len(messages) == 1
    await messages[0].ack()
