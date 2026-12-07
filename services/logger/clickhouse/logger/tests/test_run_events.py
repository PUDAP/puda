"""Run events (Edge Protocol 1.0 §12.2) from RUN_EVENTS."""
import base64
import copy
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from nats.js.errors import NotFoundError
from puda import e2e

from storage import ClickHouse, Config, to_row
from test_http import http_server  # noqa: F401  (fixture)
from test_subscriber import message, service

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
    "protocol": {
        "protocol_id": "proto-1",
        "description": "Home all axes",
        "sha256": SHA,
        "commands_json": COMMANDS,
    },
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


def row(subject, data):
    return to_row(subject, json.dumps(data).encode())


def test_start_maps_to_runs_row_with_verified_protocol():
    result = row("puda.run.start", START)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{9}", result.pop("received_at"))
    assert result == {
        "msg_type": "run", "run_id": RUN_ID, "started_at": "2026-12-04 05:00:00.123456789",
        "username": "zhao", "user_id": "u-1", "steps": "1-3", "project_id": "p-1",
        "project_name": "Sintering", "project_description": None, "protocol_id": "proto-1",
        "protocol_description": "Home all axes", "protocol_sha256": SHA,
        "protocol": {"sha256": SHA, "commands_json": COMMANDS,
                     "first_seen": "2026-12-04 05:00:00.123456789"},
    }


def test_manual_start_has_no_protocol():
    result = row("puda.run.start", MANUAL)
    assert result["run_id"] == "manual" and result["steps"] is None
    assert result["protocol"] is None
    assert result["protocol_id"] is result["protocol_sha256"] is result["protocol_description"] is None


def test_note_and_end_rows():
    assert row("puda.run.note", NOTE) == {
        "msg_type": "run_note", "note_id": NOTE["note_id"], "noted_at": "2026-12-04 05:01:00.000000001",
        "run_id": RUN_ID, "username": "zhao", "user_id": "u-1", "text": "Sample looks cracked",
    }
    assert row("puda.run.end", END) == {
        "msg_type": "run_end", "ended_at": "2026-12-04 05:10:00.000000000", "run_id": RUN_ID,
        "username": "zhao", "user_id": "u-1", "status": "failed",
        "error": "EXECUTION_ERROR on step 2", "last_step": 2,
    }
    ok = row("puda.run.end", {**END, "status": "completed", "error": None, "last_step": None})
    assert (ok["status"], ok["error"], ok["last_step"]) == ("completed", None, None)


def test_hash_is_over_the_exact_utf8_commands_json():
    commands = '[{"name":"note","params":{"text":"Größe ✓"}}]'
    protocol = {**START["protocol"], "commands_json": commands,
                "sha256": hashlib.sha256(commands.encode("utf-8")).hexdigest()}
    assert row("puda.run.start", {**START, "protocol": protocol})["protocol"]["commands_json"] == commands
    # Re-serialised (semantically equal) JSON has another hash: rejected.
    protocol["commands_json"] = json.dumps(json.loads(commands))
    with pytest.raises(ValueError, match="sha256"):
        row("puda.run.start", {**START, "protocol": protocol})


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
    ("puda.run.end", END, ("status",), None),
    ("puda.run.end", END, ("error",), 7),
    ("puda.run.end", END, ("last_step",), 2.0),
    ("puda.run.end", END, ("last_step",), True),
    ("puda.run.end", END, ("last_step",), 2**63),
    ("puda.run.end", END, ("last_step",), KeyError),
    ("puda.run.end", END, ("ended_at",), "2026-12-04T05:10:00.1234567890Z"),
]


@pytest.mark.parametrize("subject,base,path,value", INVALID)
def test_invalid_run_event_is_rejected(subject, base, path, value):
    with pytest.raises((ValueError, KeyError)):
        row(subject, changed(base, path, value))


@pytest.mark.parametrize("subject", ["puda.run.start", "puda.run.note", "puda.run.end"])
@pytest.mark.parametrize("payload", [b"[]", b"null", b"not json", b'"x"'])
def test_garbage_run_payload_is_rejected(subject, payload):
    with pytest.raises(ValueError):
        to_row(subject, payload)


def test_run_rows_route_to_run_tables_with_protocol_once(http_server):  # noqa: F811
    server, records = http_server
    client = ClickHouse(Config([], f"http://127.0.0.1:{server.server_port}", "test", "fake"))
    second = {**START, "run_id": "other-run", "started_at": "2026-12-05T05:00:00Z"}
    client.write([row("puda.run.start", START), row("puda.run.start", second),
                  row("puda.run.start", MANUAL), row("puda.run.note", NOTE),
                  row("puda.run.end", END)])
    tables = {}
    for path, _, body in records:
        sql = parse_qs(urlsplit(path).query)["query"][0]
        tables[sql.split("`")[3]] = [json.loads(line) for line in body.splitlines()]
    # Protocols are inserted before the runs that reference them.
    assert list(tables) == ["protocols", "runs", "run_notes", "run_ends"]
    assert tables["protocols"] == [{"sha256": SHA, "commands_json": COMMANDS,
                                    "first_seen": "2026-12-04 05:00:00.123456789"}]
    assert [r["run_id"] for r in tables["runs"]] == [RUN_ID, "other-run", "manual"]
    assert [r["protocol_sha256"] for r in tables["runs"]] == [SHA, SHA, None]
    assert not any("msg_type" in r or "protocol" in r for rows in tables.values() for r in rows)
    assert tables["run_notes"][0]["note_id"] == NOTE["note_id"]
    assert tables["run_ends"][0]["last_step"] == 2


async def run_batch(sub, messages):
    rows = []

    def write(batch):
        assert not any(m.ack.called for m, _ in messages)
        rows.extend(batch)

    sub.sink.write = write
    await sub.process_batch(messages)
    return rows


async def test_valid_events_written_then_acked():
    sub = service()
    msgs = [message(s, json.dumps(d).encode())
            for s, d in (("puda.run.start", START), ("puda.run.note", NOTE), ("puda.run.end", END))]
    rows = await run_batch(sub, [(m, True) for m in msgs])
    assert [r["msg_type"] for r in rows] == ["run", "run_note", "run_end"]
    for m in msgs:
        m.ack.assert_awaited_once()
        m.term.assert_not_called()


async def test_note_and_end_before_start_are_accepted():
    sub = service()
    msgs = [message("puda.run.end", json.dumps(END).encode()),
            message("puda.run.note", json.dumps(NOTE).encode())]
    rows = await run_batch(sub, [(m, True) for m in msgs])
    assert [r["msg_type"] for r in rows] == ["run_end", "run_note"]
    for m in msgs:
        m.ack.assert_awaited_once()


async def test_duplicate_redelivery_repeats_the_replacing_key():
    # ReplacingMergeTree collapses rows with equal sorting keys (runs: run_id,
    # protocols: sha256, run_notes: (run_id, noted_at, note_id), run_ends:
    # (run_id, ended_at)); a redelivery yields an identical row.
    sub = service()
    events = (("puda.run.start", START), ("puda.run.note", NOTE), ("puda.run.end", END))
    first = await run_batch(sub, [(message(s, json.dumps(d).encode()), True) for s, d in events])
    again = await run_batch(sub, [(message(s, json.dumps(d).encode()), True) for s, d in events])
    # Only the logger's receive time differs; the later one never wins.
    assert first[0].pop("received_at") < again[0].pop("received_at")
    assert first == again


async def test_first_received_manual_start_wins_even_if_started_later(monkeypatch):
    # runs.keep_rank ranks by received_at (logger receive time), not started_at:
    # the start received first wins even though its started_at is later.
    clock = iter([1_796_000_000_000_000_001, 1_796_000_000_000_000_002])
    monkeypatch.setattr("storage.time.time_ns", lambda: next(clock))
    later = {**MANUAL, "started_at": "2026-12-04T06:00:00Z", "username": "first-received"}
    earlier = {**MANUAL, "started_at": "2026-12-04T04:00:00Z", "username": "second-received"}
    sub = service()
    rows = await run_batch(sub, [(message("puda.run.start", json.dumps(d).encode()), True)
                                 for d in (later, earlier)])
    assert [(r["username"], r["received_at"]) for r in rows] == [
        ("first-received", "2026-11-30 00:53:20.000000001"),
        ("second-received", "2026-11-30 00:53:20.000000002"),
    ]
    runs = (Path(__file__).parents[2] / "server/initdb/004-runs.sql").read_text()
    assert "ReplacingMergeTree(keep_rank)" in runs
    assert ("keep_rank UInt64 MATERIALIZED toUInt64(9223372036854775807 - "
            "toUnixTimestamp64Nano(received_at))") in runs


async def test_two_manual_ends_are_both_kept():
    sub = service()
    ends = [{**END, "run_id": "manual", "ended_at": at, "status": "completed", "error": None}
            for at in ("2026-12-04T06:00:00.000000000Z", "2026-12-04T07:00:00.000000000Z")]
    rows = await run_batch(sub, [(message("puda.run.end", json.dumps(e).encode()), True) for e in ends])
    assert {(r["run_id"], r["ended_at"]) for r in rows} == {
        ("manual", "2026-12-04 06:00:00.000000000"), ("manual", "2026-12-04 07:00:00.000000000")}


async def test_hash_mismatch_and_invalid_payloads_terminated_not_stored():
    sub = service()
    bad_hash = changed(START, ("protocol", "sha256"), hashlib.sha256(b"other").hexdigest())
    msgs = [
        message("puda.run.start", json.dumps(bad_hash).encode()),
        message("puda.run.end", json.dumps({**END, "status": "done"}).encode()),
        message("puda.run.note", b"{}"),
        message("puda.run.other", json.dumps(NOTE).encode()),
    ]
    good = message("puda.run.start", json.dumps(MANUAL).encode())
    rows = await run_batch(sub, [(m, True) for m in msgs] + [(good, True)])
    assert [r["run_id"] for r in rows] == ["manual"]
    good.ack.assert_awaited_once()
    for m in msgs:
        m.term.assert_awaited_once()
        m.ack.assert_not_called()


async def test_write_failure_naks_run_events():
    sub = service()
    msg = message("puda.run.start", json.dumps(START).encode())

    def failed(_):
        raise RuntimeError("down")

    sub.sink.write = failed
    await sub.process_batch([(msg, True)])
    msg.ack.assert_not_called()
    msg.nak.assert_awaited_once_with(delay=5)


async def test_sealed_and_plaintext_run_events(tmp_path):
    payload = json.dumps(START).encode()
    # Plaintext mode stores plaintext payloads.
    plain = service()
    rows = await run_batch(plain, [(message("puda.run.start", payload), True)])
    assert len(rows) == 1
    # E2EE mode opens payloads sealed with the subject as AAD.
    sub = service()
    keyfile = tmp_path / "e2e.key"
    keyfile.write_text("encrypt=" + base64.b64encode(b"k" * 32).decode() + "\n")
    sub.config.encrypted = True
    sub.config.context = e2e.Context(keyfile)
    sub.js = SimpleNamespace(key_value=AsyncMock(side_effect=NotFoundError))
    good = message("puda.run.start", sub.config.context.seal("puda.run.start", payload))
    wrong_aad = message("puda.run.start", sub.config.context.seal("puda.run.end", payload))
    unsealed = message("puda.run.start", payload)
    rows = []
    sub.sink.write = rows.extend
    await sub.process_batch([(good, True), (wrong_aad, True), (unsealed, True)])
    assert [{**r, "received_at": None} for r in rows] == [
        {**row("puda.run.start", START), "received_at": None}]
    good.ack.assert_awaited_once()
    wrong_aad.nak.assert_awaited_once_with(delay=5)
    unsealed.term.assert_awaited_once()
    for msg in (wrong_aad, unsealed):
        msg.ack.assert_not_called()
