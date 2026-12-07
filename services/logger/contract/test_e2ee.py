"""E2EE (§13): payloads sealed with the subject as AAD are opened and stored; a
wrong AAD is retried (NAK) and never stored; plaintext while the logger has a
key is terminated (§13.4), and so is a sealed payload while it has none; a KV
keyring rotation is adopted."""

import asyncio
import base64
import json
import os

import corpus
from corpus import END, LINK, NOTE, RESPONSE
from harness import write_key
from puda import e2e


async def test_sealed_payloads_aad_plaintext_and_rotation(e2e_stack):
    stack = e2e_stack
    await stack.connect()
    await stack.provision()
    kv = await stack.js.create_key_value(bucket=e2e.KEYRING_BUCKET)
    stack.start_logger()
    await stack.ready()

    await stack.publish("command", corpus.COMMAND)
    await stack.publish("response", RESPONSE)
    await stack.publish("link", LINK)
    await stack.publish("end", END)
    await stack.wait("run_ends", lambda ends: len(ends) == 1)
    await stack.wait("commands", lambda rows: len(rows) == 2)

    # Plaintext while keyed: terminated, never stored or retried.
    await stack.publish("response", corpus.response(command_id="plain"), raw=True)
    # Sealed for another subject: authentication fails; retried, never stored.
    await stack.publish("note", NOTE, seal_subject="puda.run.end")
    await stack.publish("response", corpus.response(command_id="after"))
    await stack.wait("commands", lambda rows: {r["command_id"] for r in rows} >= {"after"})
    await asyncio.sleep(1)
    queue = await stack.js.consumer_info("RESPONSE_QUEUE", stack.backend.durables["RESPONSE_QUEUE"])
    assert queue.num_ack_pending == 0 and queue.num_pending == 0, queue
    assert queue.delivered.consumer_seq == queue.delivered.stream_seq  # plaintext was not NAKed
    runs = await stack.js.consumer_info("RUN_EVENTS", stack.backend.durables["RUN_EVENTS"])
    assert runs.num_ack_pending == 1, runs  # the wrong-AAD note awaits redelivery
    assert "plain" not in {r["command_id"] for r in await stack.read("commands")}
    assert await stack.read("run_notes") == []

    # Rotation: the keyring record (sealed with the current key) names a new key.
    old = base64.b64decode(stack.logger_key.read_text().split("=", 1)[1])
    new = os.urandom(32)
    record = json.dumps({"new_key": base64.b64encode(new).decode(), "old_key": base64.b64encode(old).decode(),
                         "encrypt_kid": e2e.kid_for(new).hex()}).encode()
    await kv.put(e2e.KEYRING_KEY, stack.context.seal(e2e.kv_aad(e2e.KEYRING_BUCKET, e2e.KEYRING_KEY), record))
    stack.context = e2e.Context(write_key(stack.tmp / "publisher-new/e2e.key", new))
    rotated = {**LINK, "link_id": "0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e99"}
    await stack.publish("link", rotated)
    await stack.wait("entity_links", lambda links: len(links) == 2)
    # The logger persisted the rotated key for restarts.
    assert base64.b64encode(new).decode() in stack.logger_key.read_text()


async def test_sealed_payloads_without_a_logger_key_are_dropped(stack):
    """§13.4: a logger with no key can never open a sealed frame: it logs why and
    terminates it (never NAKs it), and keeps storing plaintext."""
    await stack.start()
    sealer = e2e.Context(write_key(stack.tmp / "publisher-key/e2e.key", os.urandom(32)))
    for _, kind, payload in corpus.SEALED_WITHOUT_KEY:
        await stack.publish(kind, payload, sealer=sealer)
    await stack.publish("response", corpus.response(command_id="after"))
    await stack.wait("commands", lambda rows: {r["command_id"] for r in rows} >= {"after"})
    await stack.settled()
    await asyncio.sleep(1)
    for stream, durable in stack.backend.durables.items():
        info = await stack.js.consumer_info(stream, durable)
        assert info.num_ack_pending == 0 and info.num_pending == 0, info
        assert info.delivered.consumer_seq == info.delivered.stream_seq, info  # never redelivered
    assert [r["command_id"] for r in await stack.read("commands")] == ["after"]
    assert await stack.read("run_notes") == []
    assert await stack.read("entity_links") == []
    assert await stack.read("telemetry") == []
    assert stack.backend.logger.output().count("this logger has no E2EE key") >= len(corpus.SEALED_WITHOUT_KEY)
