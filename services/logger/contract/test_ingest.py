"""Valid traffic is stored with its exact nanosecond times, and invalid traffic is
terminated (JetStream) or dropped (core) without being stored."""

import corpus
from corpus import COMMAND, END, ENTITY, HEALTH, IMMEDIATE, LINK, MACHINE, MANUAL, NOTE, START, STREAM_POS, ns

PRECISE = "2026-12-04T05:00:00.123456789Z"


async def test_every_subject_is_stored_with_exact_nanoseconds(stack):
    await stack.start()
    command_id = "6f1c2a4e-9b7d-4c3e-8a21-5d0f7e9b3c11"
    await stack.publish("command", corpus.with_(COMMAND, "header.timestamp", PRECISE))
    await stack.publish("response", corpus.response(command_id=command_id, timestamp=PRECISE))
    await stack.publish("immediate", IMMEDIATE)
    # An edge's refusal of another major's command (§8.4) is recorded, not dropped.
    await stack.publish("response", corpus.MISMATCH_RESPONSE)
    await stack.publish("health", corpus.with_(HEALTH, "timestamp", PRECISE))
    # Offsets are honoured: 13:24:17.000000001+08:00 is 05:24:17.000000001Z.
    await stack.publish("stream", corpus.with_(STREAM_POS, "timestamp", "2026-11-23T13:24:17.000000001+08:00"))
    for kind, payload in (("link", LINK), ("entity", ENTITY), ("note", NOTE), ("end", END),
                          ("start", START), ("start", MANUAL)):
        await stack.publish(kind, payload)

    commands = await stack.wait("commands", lambda rows: len(rows) == 4)
    by_topic = {(r["topic"], r["protocol_version"]): r for r in commands}
    queued = by_topic[("queue", "1.0")]
    assert queued["msg_type"] == "command" and queued["machine_id"] == MACHINE
    assert queued["event_ns"] == ns(PRECISE)
    answered = by_topic[("response.queue", "1.0")]
    assert answered["msg_type"] == "response" and answered["command_id"] == command_id
    assert answered["event_ns"] == ns(PRECISE)
    assert by_topic[("response.immediate", "1.0")]["command_id"] is None
    assert ("response.queue", "2.0") in by_topic

    telemetry = await stack.wait("telemetry", lambda rows: len(rows) == 2)
    assert sorted((t["stream"], t["machine_id"], t["event_ns"]) for t in telemetry) == [
        ("health", MACHINE, ns(PRECISE)),
        ("pos", MACHINE, ns("2026-11-23T05:24:17.000000001Z")),
    ]
    await stack.wait("runs", lambda runs: len(runs) == 2)
    await stack.settled()
    assert await stack.read("entity_links") == [dict(link_id=LINK["link_id"], event_ns=ns(LINK["linked_at"]))]
    assert await stack.read("entities") == [
        dict(entity_id=ENTITY["entity_id"], version=1, event_ns=ns(ENTITY["created_at"]))]
    assert await stack.read("run_notes") == [dict(note_id=NOTE["note_id"], event_ns=ns(NOTE["noted_at"]))]
    assert await stack.read("run_ends") == [
        dict(run_id=END["run_id"], event_ns=ns(END["ended_at"]), status="completed")]
    runs = await stack.read("runs")
    assert runs[START["run_id"]] == dict(username="zhao", event_ns=ns(START["started_at"]))
    assert runs["manual"]["event_ns"] == ns(MANUAL["started_at"])  # ...00.000000001Z
    assert await stack.read("protocols") == [START["protocol"]["sha256"]]


async def test_invalid_payloads_are_terminated_and_not_stored(stack):
    await stack.start()
    for _, kind, payload in corpus.INVALID_DURABLE:
        await stack.publish(kind, payload)
    for _, kind, payload in corpus.INVALID_CORE:
        await stack.publish(kind, payload)
    # Sentinels published after the invalid messages: once they are stored, every
    # invalid message before them has been handled.
    await stack.publish("command", COMMAND)
    await stack.publish("health", HEALTH)
    await stack.publish("response", corpus.RESPONSE)
    await stack.publish("link", LINK)
    await stack.publish("end", END)
    await stack.wait("commands", lambda rows: len(rows) == 2)
    await stack.wait("telemetry", lambda rows: len(rows) == 1)
    await stack.wait("run_ends", lambda rows: len(rows) == 1)
    # Terminated, not NAKed: nothing is pending or awaiting redelivery.
    await stack.settled()
    for kind, expected in (("commands", 2), ("telemetry", 1), ("entity_links", 1), ("entities", 0),
                           ("run_notes", 0), ("run_ends", 1), ("protocols", 0)):
        assert len(await stack.read(kind)) == expected, kind
    assert await stack.read("runs") == {}
    for stream, durable in stack.backend.durables.items():
        info = await stack.js.consumer_info(stream, durable)
        # Each message was delivered once: nothing was NAKed and redelivered.
        assert info.delivered.consumer_seq == info.delivered.stream_seq, (stream, info)
