"""Run and entity events: redelivery is stored once, the first received start wins,
every end of the reused "manual" run is kept (even 1 ns apart), events are
accepted in any order and a protocol is stored once per sha256."""

import corpus
from corpus import END, ENTITY, LINK, MANUAL, NOTE, START, ns


async def test_redelivery_with_a_new_msg_id_is_stored_once(stack):
    await stack.start()
    # A publisher retry outside the broker's duplicate window carries a new Nats-Msg-Id.
    for _ in range(2):
        for kind, payload in (("link", LINK), ("entity", ENTITY), ("note", NOTE), ("end", END), ("start", START)):
            await stack.publish(kind, payload)
    await stack.wait("runs", lambda runs: START["run_id"] in runs)
    await stack.settled()
    assert len(await stack.read("entity_links")) == 1
    assert len(await stack.read("entities")) == 1
    assert len(await stack.read("run_notes")) == 1
    assert len(await stack.read("run_ends")) == 1
    assert await stack.read("protocols") == [START["protocol"]["sha256"]]


async def test_note_and_end_before_start_and_protocol_once_per_sha256(stack):
    await stack.start()
    await stack.publish("note", NOTE)
    await stack.publish("end", END)
    await stack.wait("run_ends", lambda ends: len(ends) == 1)
    await stack.publish("start", START)
    other = {**START, "run_id": "other-run", "started_at": "2026-12-05T00:00:00Z"}
    await stack.publish("start", other)
    await stack.wait("runs", lambda runs: len(runs) == 2)
    await stack.settled()
    assert await stack.read("protocols") == [START["protocol"]["sha256"]]
    assert len(await stack.read("run_notes")) == 1


async def test_first_received_start_wins_and_two_manual_ends_are_kept(stack):
    await stack.start()
    first = {**MANUAL, "username": "first", "started_at": "2026-12-04T06:00:00Z"}
    # Received later but started earlier: must not replace the first start.
    later = {**MANUAL, "username": "later", "started_at": "2026-12-04T04:00:00Z"}
    await stack.publish("start", first)
    await stack.wait("runs", lambda runs: "manual" in runs)
    await stack.publish("start", later)
    end1 = {**END, "run_id": "manual", "ended_at": "2026-12-04T06:00:00.000000001Z", "status": "aborted"}
    end2 = {**end1, "ended_at": "2026-12-04T06:00:00.000000002Z", "status": "completed"}
    for end in (end1, end2, end1):
        await stack.publish("end", end)
    await stack.wait("run_ends", lambda ends: len(ends) >= 2)
    await stack.settled()
    runs = await stack.read("runs")
    assert runs["manual"] == dict(username="first", event_ns=ns(first["started_at"]))
    ends = sorted((e["event_ns"], e["status"]) for e in await stack.read("run_ends"))
    assert ends == [(ns(end1["ended_at"]), "aborted"), (ns(end2["ended_at"]), "completed")]
