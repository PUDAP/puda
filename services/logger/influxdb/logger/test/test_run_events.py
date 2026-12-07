"""Run events (spec §12.2) from RUN_EVENTS mapped to line protocol."""
import copy
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nats.js.errors import NotFoundError
from puda import e2e

from e2e_context import ring_context
from subscriber import CONSUMERS, STREAMS, Config, Subscriber, timestamp_ns, to_line

RUN_ID = "0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e10"
COMMANDS = json.dumps([{"step_number": 1, "machine_id": "first", "name": "home", "params": {}}])
SHA = hashlib.sha256(COMMANDS.encode("utf-8")).hexdigest()
START = {
    "run_id": RUN_ID,
    "started_at": "2026-12-04T05:00:00.123456789Z",
    "username": "zhao",
    "user_id": "u-1",
    "steps": "1-3",
    "project": {"project_id": "p-1", "name": "Sintering", "description": None},
    "protocol": {"protocol_id": "proto-1", "description": "Home all axes", "sha256": SHA,
                 "commands_json": COMMANDS},
}
MANUAL = {**START, "run_id": "manual", "steps": None, "protocol": None}
NOTE = {
    "note_id": "0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e11",
    "run_id": RUN_ID,
    "noted_at": "2026-12-04T05:01:00.000000001Z",
    "username": "zhao",
    "user_id": "u-1",
    "text": "Sample looks cracked",
}
END = {
    "run_id": RUN_ID,
    "ended_at": "2026-12-04T05:10:00.000000000Z",
    "username": "zhao",
    "user_id": "u-1",
    "status": "failed",
    "error": "EXECUTION_ERROR on step 2",
    "last_step": 2,
}
STARTED_NS = timestamp_ns(START["started_at"])


def without_received_at(line):
    return re.sub(r",received_at=\d+i", "", line)


def lines(subject, data):
    return to_line(subject, json.dumps(data).encode()).split("\n")


def changed(data, path, value):
    data = copy.deepcopy(data)
    target = data
    for key in path[:-1]:
        target = target[key]
    if value is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return data


def message(subject, payload):
    return SimpleNamespace(subject=subject, data=payload, ack=AsyncMock(), nak=AsyncMock(),
                           term=AsyncMock())


def test_start_emits_run_and_verified_protocol_points():
    run, protocol = lines("puda.run.start", START)
    assert re.search(r",received_at=\d{19}i,", run)
    assert without_received_at(run) == (
        f"run,run_id={RUN_ID} "
        f'project_id="p-1",project_name="Sintering",protocol_description="Home all axes",'
        f'protocol_id="proto-1",protocol_sha256="{SHA}",steps="1-3",user_id="u-1",'
        f'username="zhao" {STARTED_NS}'
    )
    escaped = COMMANDS.replace('"', '\\"')
    assert protocol == f'protocol,sha256={SHA} commands_json="{escaped}" {STARTED_NS}'


def test_manual_start_has_no_protocol():
    (run,) = lines("puda.run.start", MANUAL)
    assert run.startswith("run,run_id=manual ")
    assert "protocol" not in run and "steps=" not in run and "project_description" not in run


def test_note_and_end_points():
    assert lines("puda.run.note", NOTE) == [
        f"run_note,note_id={NOTE['note_id']},run_id={RUN_ID} "
        f'text="Sample looks cracked",user_id="u-1",username="zhao" '
        f"{timestamp_ns(NOTE['noted_at'])}"
    ]
    assert lines("puda.run.end", END) == [
        f'run_end,run_id={RUN_ID} error="EXECUTION_ERROR on step 2",last_step=2i,'
        f'status="failed",user_id="u-1",username="zhao" {timestamp_ns(END["ended_at"])}'
    ]
    (line,) = lines("puda.run.end", {**END, "status": "completed", "error": None, "last_step": None})
    assert "error=" not in line and "last_step" not in line and 'status="completed"' in line


def test_redelivery_has_the_same_point_identity():
    # Same measurement, tags and time overwrite in InfluxDB: stored once. Only
    # a start's received_at (subscriber receive time) differs.
    for subject, data in (("puda.run.start", START), ("puda.run.note", NOTE), ("puda.run.end", END)):
        first, again = lines(subject, data), lines(subject, dict(reversed(data.items())))
        assert [without_received_at(x) for x in first] == [without_received_at(x) for x in again]


def test_first_received_manual_start_has_smallest_received_at(monkeypatch):
    # Readers take the point with the smallest received_at, so the start
    # received first wins even though its started_at is later.
    clock = iter([1_796_000_000_000_000_001, 1_796_000_000_000_000_002])
    monkeypatch.setattr("subscriber.time.time_ns", lambda: next(clock))
    later = {**MANUAL, "started_at": "2026-12-04T06:00:00Z", "username": "first-received"}
    earlier = {**MANUAL, "started_at": "2026-12-04T04:00:00Z", "username": "second-received"}
    (first,) = lines("puda.run.start", later)
    (second,) = lines("puda.run.start", earlier)
    assert "received_at=1796000000000000001i" in first and 'username="first-received"' in first
    assert "received_at=1796000000000000002i" in second
    assert first.endswith(f" {timestamp_ns(later['started_at'])}")
    assert second.endswith(f" {timestamp_ns(earlier['started_at'])}")  # earlier start, still loses


def test_two_manual_ends_are_distinct_points():
    first = lines("puda.run.end", {**END, "run_id": "manual"})[0]
    second = lines("puda.run.end", {**END, "run_id": "manual", "ended_at": "2026-12-04T05:10:00.000000001Z"})[0]
    assert first.split(" ")[0] == second.split(" ")[0] == "run_end,run_id=manual"
    assert first.split(" ")[-1] != second.split(" ")[-1]


def test_hash_is_over_the_exact_utf8_commands_json():
    commands = '[{"name":"note","params":{"text":"Größe ✓"}}]'
    protocol = {**START["protocol"], "commands_json": commands,
                "sha256": hashlib.sha256(commands.encode("utf-8")).hexdigest()}
    assert len(lines("puda.run.start", {**START, "protocol": protocol})) == 2
    protocol["commands_json"] = json.dumps(json.loads(commands))
    with pytest.raises(ValueError, match="sha256"):
        lines("puda.run.start", {**START, "protocol": protocol})


@pytest.mark.parametrize("subject,base,path,value", [
    ("puda.run.start", START, ("protocol", "sha256"), "0" * 64),
    ("puda.run.start", START, ("protocol", "sha256"), SHA.upper()),
    ("puda.run.start", START, ("protocol", "commands_json"), COMMANDS + " "),
    ("puda.run.start", START, ("protocol", "commands_json"), json.loads(COMMANDS)),
    ("puda.run.start", START, ("protocol", "description"), KeyError),
    ("puda.run.start", START, ("protocol", "extra"), 1),
    ("puda.run.start", START, ("protocol",), "proto-1"),
    ("puda.run.start", START, ("protocol",), KeyError),
    ("puda.run.start", START, ("project",), None),
    ("puda.run.start", START, ("project", "name"), None),
    ("puda.run.start", START, ("project", "extra"), "x"),
    ("puda.run.start", START, ("run_id",), ""),
    ("puda.run.start", START, ("run_id",), None),
    ("puda.run.start", START, ("run_id",), "bad\nrun"),
    ("puda.run.start", START, ("started_at",), "2026-12-04T13:00:00.123456789+08:00"),
    ("puda.run.start", START, ("started_at",), "2026-12-04 05:00:00Z"),
    ("puda.run.start", START, ("started_at",), "2026-02-30T05:00:00Z"),
    ("puda.run.start", START, ("steps",), 3),
    ("puda.run.start", START, ("username",), None),
    ("puda.run.start", START, ("user_id",), KeyError),
    ("puda.run.start", START, ("extra",), None),
    ("puda.run.note", NOTE, ("note_id",), "not-a-uuid"),
    ("puda.run.note", NOTE, ("note_id",), NOTE["note_id"].upper()),
    ("puda.run.note", NOTE, ("note_id",), "0193a8f2-7c4e-4b3a-9d1e-5f2a8c6b4e11"),  # v4
    ("puda.run.note", NOTE, ("text",), ""),
    ("puda.run.note", NOTE, ("text",), None),
    ("puda.run.note", NOTE, ("noted_at",), "yesterday"),
    ("puda.run.note", NOTE, ("run_id",), KeyError),
    ("puda.run.end", END, ("status",), "succeeded"),
    ("puda.run.end", END, ("error",), 7),
    ("puda.run.end", END, ("last_step",), 2.0),
    ("puda.run.end", END, ("last_step",), True),
    ("puda.run.end", END, ("last_step",), 2**63),
    ("puda.run.end", END, ("last_step",), KeyError),
    ("puda.run.end", END, ("ended_at",), "2026-12-04T05:10:00.1234567890Z"),
])
def test_invalid_run_event_is_rejected(subject, base, path, value):
    with pytest.raises(ValueError):
        lines(subject, changed(base, path, value))


def test_unknown_run_subject_rejected():
    with pytest.raises(ValueError):
        lines("puda.run.other", NOTE)


async def test_valid_events_emitted_then_acked_note_before_start():
    subscriber = Subscriber(Config([], False, {}))
    emitted = []
    subscriber.emit = emitted.append
    for subject, data in (("puda.run.end", END), ("puda.run.note", NOTE),
                          ("puda.run.start", START), ("puda.run.start", MANUAL)):
        msg = message(subject, json.dumps(data).encode())
        await subscriber.process(msg, True)
        msg.ack.assert_awaited_once()
    assert [line.split(",")[0] for line in emitted] == ["run_end", "run_note", "run", "run"]
    assert emitted[2].split("\n")[1].startswith("protocol,sha256=")


@pytest.mark.parametrize("subject,payload", [
    ("puda.run.start", json.dumps(changed(START, ("protocol", "sha256"), "f" * 64)).encode()),
    ("puda.run.end", json.dumps({**END, "status": "done"}).encode()),
    ("puda.run.note", b"{}"),
    ("puda.run.note", b"not json"),
])
async def test_hash_mismatch_or_invalid_terminated_not_emitted(subject, payload):
    subscriber = Subscriber(Config([], False, {}))
    subscriber.emit = Mock()
    msg = message(subject, payload)
    await subscriber.process(msg, True)
    subscriber.emit.assert_not_called()
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_sealed_run_event_uses_subject_aad_and_plaintext_refused():
    context = ring_context(e2e.Ring(encrypt=b"a" * 32))
    subscriber = Subscriber(Config([], True, {}, context=context))
    subscriber.sync_keyring = AsyncMock()
    subscriber.emit = Mock()
    payload = json.dumps(NOTE).encode()
    good = message("puda.run.note", context.seal("puda.run.note", payload))
    await subscriber.process(good, True)
    good.ack.assert_awaited_once()
    assert subscriber.emit.call_args.args[0] == to_line("puda.run.note", payload)
    for data in (context.seal("puda.run.end", payload), payload):  # wrong AAD, plaintext
        msg = message("puda.run.note", data)
        await subscriber.process(msg, True)
        msg.nak.assert_awaited_once_with(delay=5)
        msg.ack.assert_not_awaited()
    subscriber.emit.assert_called_once()


async def test_run_stream_and_consumer_created_when_missing():
    subscriber = Subscriber(Config([], False, {}))
    subscriber.js = Mock(
        stream_info=AsyncMock(side_effect=NotFoundError),
        add_stream=AsyncMock(),
        consumer_info=AsyncMock(side_effect=NotFoundError),
        add_consumer=AsyncMock(),
    )
    await subscriber.ensure_streams()
    created = {c.kwargs["config"].name: c.kwargs["config"] for c in subscriber.js.add_stream.await_args_list}
    run = created["RUN_EVENTS"]
    assert run.subjects == ["puda.run.start", "puda.run.note", "puda.run.end"]
    assert run.max_age == 2592000.0 and run.duplicate_window == 120.0
    call = subscriber.js.add_consumer.await_args_list[-1]
    assert call.args == ("RUN_EVENTS",)
    config = call.kwargs["config"]
    assert config.durable_name == config.deliver_group == "puda_logger_run_events"
    assert config.filter_subject == "puda.run.*"
    assert config.deliver_subject == "puda.logger.influxdb.deliver.run_events"
    assert config.ack_policy.value == "explicit"
    assert CONSUMERS["RUN_EVENTS"] == ("puda_logger_run_events", "puda.run.*")
    assert set(CONSUMERS) == set(STREAMS)
