"""Run events (§12.2) from RUN_EVENTS: validation, entries and de-duplication.

A fake in-memory bucket stands in for ReductStore (write 409 on an occupied
timestamp, head read, label `$eq` query, 404 for a missing entry).
"""
import copy
import hashlib
import importlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nats.js.errors import NotFoundError
from puda import e2e
from reduct import ReductError

from reduct_client import ReductClient, to_microseconds
from test_logger import js_msg, keyed_env, plain_config  # noqa: F401  (keyed_env is a fixture)

with patch("dotenv.load_dotenv", return_value=False):
    main = importlib.import_module("main")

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


class FakeBucket:
    def __init__(self):
        self.entries = {}  # entry -> {timestamp_us: (data, labels)}

    async def write(self, entry, data, timestamp, labels, content_type):
        records = self.entries.setdefault(entry, {})
        if timestamp in records:
            raise ReductError(409, "conflict")
        records[timestamp] = (data, labels)

    @asynccontextmanager
    async def read(self, entry, timestamp, head):
        yield SimpleNamespace(labels=self.entries[entry][timestamp][1])

    async def query(self, entry, when, head):
        if entry not in self.entries:
            raise ReductError(404, "entry not found")
        limit = when.get("$limit")
        conditions = {k[1:]: v["$eq"] for k, v in when.items() if k.startswith("&")}
        found = 0
        for ts, (data, labels) in sorted(self.entries[entry].items()):
            if all(labels.get(k) == v for k, v in conditions.items()):
                yield SimpleNamespace(timestamp=ts, labels=labels)
                found += 1
                if limit is not None and found >= limit:
                    return

    def records(self, entry):
        return [(ts, json.loads(data) if entry != "protocols" else data, labels)
                for ts, (data, labels) in sorted(self.entries.get(entry, {}).items())]


def make_service(config=None):
    service = main.LoggerService(config or plain_config())
    service.db = ReductClient("http://unused", "t", "b")
    service.db._bucket = FakeBucket()
    return service


def run_msg(subject, payload):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return js_msg(subject, data, reply="$JS.ACK.RUN_EVENTS.c.1.1.1.1.0")


async def deliver(service, subject, payload):
    msg = run_msg(subject, payload)
    await service._on_run_event(msg)
    return msg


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


# --- storage -----------------------------------------------------------------------------


async def test_start_note_end_stored_in_their_entries():
    service = make_service()
    for subject, payload in (("puda.run.start", START), ("puda.run.note", NOTE), ("puda.run.end", END)):
        msg = await deliver(service, subject, payload)
        msg.ack.assert_awaited_once()
    bucket = service.db._bucket
    started_us = to_microseconds(main.parse_iso_timestamp(START["started_at"]))
    ((ts, body, labels),) = bucket.records("runs")
    assert ts == started_us and body == START
    assert labels == {"run_id": RUN_ID, "project_id": "p-1", "protocol_id": "proto-1",
                      "protocol_sha256": SHA}
    ((ts, body, labels),) = bucket.records("protocols")
    assert ts == started_us and body == COMMANDS.encode("utf-8")  # exact hashed bytes
    assert labels == {"sha256": SHA, "run_id": RUN_ID}
    ((_, body, labels),) = bucket.records("run_notes")
    assert body == NOTE and labels == {"run_id": RUN_ID, "note_id": NOTE["note_id"]}
    ((_, body, labels),) = bucket.records("run_ends")
    assert body == END
    assert labels == {"run_id": RUN_ID, "ended_at": END["ended_at"], "status": "failed", "last_step": "2"}


async def test_duplicate_redelivery_stored_once_and_acked():
    service = make_service()
    for _ in range(3):
        for subject, payload in (("puda.run.start", START), ("puda.run.note", NOTE), ("puda.run.end", END)):
            msg = await deliver(service, subject, payload)
            msg.ack.assert_awaited_once()
    bucket = service.db._bucket
    assert [len(bucket.records(e)) for e in ("runs", "protocols", "run_notes", "run_ends")] == [1, 1, 1, 1]


async def test_protocol_stored_once_per_sha256():
    service = make_service()
    await deliver(service, "puda.run.start", START)
    await deliver(service, "puda.run.start", {**START, "run_id": "other", "started_at": "2026-12-05T00:00:00Z"})
    bucket = service.db._bucket
    assert [labels["run_id"] for _, _, labels in bucket.records("runs")] == [RUN_ID, "other"]
    assert [labels["run_id"] for _, _, labels in bucket.records("protocols")] == [RUN_ID]


async def test_manual_start_without_protocol_first_start_wins():
    service = make_service()
    first = await deliver(service, "puda.run.start", MANUAL)
    later = await deliver(service, "puda.run.start", {**MANUAL, "started_at": "2026-12-04T09:00:00Z",
                                                      "username": "other"})
    first.ack.assert_awaited_once()
    later.ack.assert_awaited_once()
    bucket = service.db._bucket
    ((_, body, labels),) = bucket.records("runs")
    assert body == MANUAL and labels == {"run_id": "manual", "project_id": "p-1"}
    assert bucket.records("protocols") == []


async def test_two_manual_ends_both_kept_even_in_the_same_microsecond():
    service = make_service()
    for ended_at in ("2026-12-04T06:00:00.000000001Z", "2026-12-04T06:00:00.000000002Z",
                     "2026-12-04T07:00:00Z", "2026-12-04T06:00:00.000000001Z"):
        await deliver(service, "puda.run.end", {**END, "run_id": "manual", "ended_at": ended_at})
    ends = service.db._bucket.records("run_ends")
    assert [labels["ended_at"] for _, _, labels in ends] == [
        "2026-12-04T06:00:00.000000001Z", "2026-12-04T06:00:00.000000002Z", "2026-12-04T07:00:00Z"]


async def test_note_and_end_before_start_are_accepted():
    service = make_service()
    for subject, payload in (("puda.run.end", END), ("puda.run.note", NOTE), ("puda.run.start", START)):
        msg = await deliver(service, subject, payload)
        msg.ack.assert_awaited_once()
    bucket = service.db._bucket
    assert [len(bucket.records(e)) for e in ("runs", "protocols", "run_notes", "run_ends")] == [1, 1, 1, 1]


async def test_hash_over_exact_utf8_and_mismatch_terminated_not_stored():
    commands = '[{"name":"note","params":{"text":"Größe ✓"}}]'
    protocol = {**START["protocol"], "commands_json": commands,
                "sha256": hashlib.sha256(commands.encode("utf-8")).hexdigest()}
    service = make_service()
    ok = await deliver(service, "puda.run.start", {**START, "protocol": protocol})
    ok.ack.assert_awaited_once()
    assert service.db._bucket.records("protocols")[0][1] == commands.encode("utf-8")
    service = make_service()
    protocol["commands_json"] = json.dumps(json.loads(commands))  # same JSON, other bytes
    bad = await deliver(service, "puda.run.start", {**START, "protocol": protocol})
    bad.term.assert_awaited_once()
    bad.ack.assert_not_awaited()
    assert service.db._bucket.entries == {}


async def test_store_failure_naks():
    service = make_service()
    service.db.write_first = AsyncMock(side_effect=RuntimeError("reductstore down"))
    msg = await deliver(service, "puda.run.start", START)
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_sealed_and_plaintext_payloads(keyed_env):  # noqa: F811
    plain = json.dumps(NOTE).encode()
    # Plaintext mode: plaintext stored.
    service = make_service()
    (await deliver(service, "puda.run.note", plain)).ack.assert_awaited_once()
    # E2E mode: sealed with the subject as AAD.
    service = make_service(main.Config.from_env())
    service.sync_keyring = AsyncMock()
    context = e2e.Context(str(keyed_env))
    good = await deliver(service, "puda.run.note", context.seal("puda.run.note", plain))
    good.ack.assert_awaited_once()
    assert service.db._bucket.records("run_notes")[0][1] == NOTE
    wrong_aad = await deliver(service, "puda.run.note", context.seal("puda.run.end", plain))
    wrong_aad.nak.assert_awaited_once()
    refused = await deliver(service, "puda.run.note", plain)  # plaintext when keyed: never readable
    refused.term.assert_awaited_once()
    assert len(service.db._bucket.records("run_notes")) == 1


# --- validation --------------------------------------------------------------------------


INVALID = [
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
    ("puda.run.end", END, ("last_step",), KeyError),
    ("puda.run.end", END, ("ended_at",), "2026-12-04T05:10:00.1234567890Z"),
]


@pytest.mark.parametrize("subject,base,path,value", INVALID)
async def test_invalid_run_event_terminated_not_stored(subject, base, path, value):
    service = make_service()
    msg = await deliver(service, subject, changed(base, path, value))
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()
    msg.nak.assert_not_awaited()
    assert service.db._bucket.entries == {}


@pytest.mark.parametrize("subject,payload", [
    ("puda.run.start", b"not json"), ("puda.run.note", b"[]"), ("puda.run.end", b"null"),
    ("puda.run.other", json.dumps(NOTE).encode()),
])
async def test_garbage_or_unknown_subject_terminated(subject, payload):
    service = make_service()
    msg = await deliver(service, subject, payload)
    msg.term.assert_awaited_once()
    assert service.db._bucket.entries == {}


# --- ReductClient.write_first --------------------------------------------------------------


async def test_write_first_checks_labels_at_any_timestamp():
    client = ReductClient("http://unused", "t", "b")
    client._bucket = FakeBucket()
    ts = main.parse_iso_timestamp("2026-12-04T05:00:00Z")
    later = main.parse_iso_timestamp("2026-12-04T06:00:00Z")
    assert await client.write_first("runs", b"{}", ts, {"run_id": "manual"}, ("run_id",))  # 404 entry
    assert not await client.write_first("runs", b"{}", later, {"run_id": "manual"}, ("run_id",))
    assert await client.write_first("runs", b"{}", ts, {"run_id": "other"}, ("run_id",))  # bumps 1 µs
    assert sorted(client._bucket.entries["runs"]) == [to_microseconds(ts), to_microseconds(ts) + 1]


async def test_write_first_other_errors_propagate():
    client = ReductClient("http://unused", "t", "b")

    async def query(*args, **kwargs):
        raise ReductError(500, "boom")
        yield  # pragma: no cover

    client._bucket = SimpleNamespace(query=query, write=AsyncMock())
    with pytest.raises(ReductError):
        await client.write_first("runs", b"{}", main.parse_iso_timestamp("2026-12-04T05:00:00Z"),
                                 {"run_id": "x"}, ("run_id",))
    client._bucket.write.assert_not_awaited()


# --- stream and consumer ------------------------------------------------------------------


async def test_run_stream_created_when_missing_and_consumer():
    service = make_service()
    service.js = MagicMock()
    service.js.stream_info = AsyncMock(side_effect=NotFoundError())
    service.js.add_stream = AsyncMock()
    service.ensure_consumer = AsyncMock()
    await service.ensure_streams()
    configs = {c.kwargs["config"].name: c.kwargs["config"] for c in service.js.add_stream.await_args_list}
    run = configs["RUN_EVENTS"]
    assert run.subjects == ["puda.run.start", "puda.run.note", "puda.run.end"]
    assert run.max_age == 30 * 24 * 3600 and run.duplicate_window == 120
    service.ensure_consumer.assert_any_await("RUN_EVENTS", "puda.run.*")

    service.js.consumer_info = AsyncMock(side_effect=NotFoundError())
    service.js.add_consumer = AsyncMock(side_effect=lambda stream, config: SimpleNamespace(config=config))
    config = await main.LoggerService.ensure_consumer(service, "RUN_EVENTS", "puda.run.*")
    assert config.durable_name == config.deliver_group == "reductstore_logger_run_events"
    assert config.deliver_subject == "reductstore_logger.deliver.run_events"
    assert config.filter_subject == "puda.run.*"
