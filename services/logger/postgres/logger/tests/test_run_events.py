"""Run events (Edge Protocol 1.0 §12.2) from RUN_EVENTS (no live NATS or PostgreSQL)."""

import copy
import hashlib
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from nats.js.api import AckPolicy
from nats.js.errors import NotFoundError
from puda import e2e

import main
from db_client import (
    SCHEMA_MIGRATIONS,
    ProtocolHashMismatch,
    parse_run_end,
    parse_run_note,
    parse_run_start,
)
from test_logger import (
    INIT_SQL,
    all_streams,
    assert_streams_untouched,
    fake_msg,
    key_file,
    mock_client,
    mock_js,
    normalize_sql,
    service,
)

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
INSERTS = {"puda.run.start": "insert_run_start", "puda.run.note": "insert_run_note",
           "puda.run.end": "insert_run_end"}


def raw(data):
    return json.dumps(data).encode()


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


# ---------------- Validation ----------------

def test_start_is_flattened_with_verified_protocol():
    assert parse_run_start(raw(START)) == {
        "run_id": RUN_ID, "started_at": START["started_at"], "username": "zhao", "user_id": "u-1",
        "steps": "1-3", "project_id": "p-1", "project_name": "Sintering", "project_description": None,
        "protocol_id": "proto-1", "protocol_description": "Home all axes", "protocol_sha256": SHA,
        "protocol": {"sha256": SHA, "commands_json": COMMANDS},
    }


def test_manual_start_has_no_protocol():
    start = parse_run_start(raw(MANUAL))
    assert start["run_id"] == "manual" and start["protocol"] is None
    assert start["protocol_id"] is start["protocol_sha256"] is start["protocol_description"] is None


def test_note_and_end_are_returned_unchanged():
    assert parse_run_note(raw(NOTE)) == NOTE
    assert parse_run_end(raw(END)) == END
    ok = {**END, "status": "aborted", "error": None, "last_step": None}
    assert parse_run_end(raw(ok)) == ok


def test_hash_is_over_the_exact_utf8_commands_json():
    commands = '[{"name":"note","params":{"text":"Größe ✓"}}]'
    protocol = {**START["protocol"], "commands_json": commands,
                "sha256": hashlib.sha256(commands.encode("utf-8")).hexdigest()}
    assert parse_run_start(raw({**START, "protocol": protocol}))["protocol"]["commands_json"] == commands
    protocol["commands_json"] = json.dumps(json.loads(commands))  # same JSON, other bytes
    with pytest.raises(ProtocolHashMismatch):
        parse_run_start(raw({**START, "protocol": protocol}))


@pytest.mark.parametrize("parse,base,path,value", [
    (parse_run_start, START, ("protocol", "sha256"), "0" * 64),
    (parse_run_start, START, ("protocol", "sha256"), SHA.upper()),
    (parse_run_start, START, ("protocol", "commands_json"), COMMANDS + " "),
    (parse_run_start, START, ("protocol", "commands_json"), json.loads(COMMANDS)),
    (parse_run_start, START, ("protocol", "description"), KeyError),
    (parse_run_start, START, ("protocol", "extra"), 1),
    (parse_run_start, START, ("protocol",), "proto-1"),
    (parse_run_start, START, ("protocol",), KeyError),
    (parse_run_start, START, ("project",), None),
    (parse_run_start, START, ("project", "name"), None),
    (parse_run_start, START, ("project", "extra"), "x"),
    (parse_run_start, START, ("run_id",), ""),
    (parse_run_start, START, ("run_id",), None),
    (parse_run_start, START, ("started_at",), "2026-12-04T13:00:00.123456789+08:00"),
    (parse_run_start, START, ("started_at",), "2026-12-04 05:00:00Z"),
    (parse_run_start, START, ("started_at",), "2026-13-04T05:00:00Z"),
    (parse_run_start, START, ("steps",), 3),
    (parse_run_start, START, ("username",), None),
    (parse_run_start, START, ("user_id",), KeyError),
    (parse_run_start, START, ("extra",), None),
    (parse_run_note, NOTE, ("note_id",), "not-a-uuid"),
    (parse_run_note, NOTE, ("note_id",), NOTE["note_id"].upper()),
    (parse_run_note, NOTE, ("note_id",), "0193a8f2-7c4e-4b3a-9d1e-5f2a8c6b4e11"),  # v4
    (parse_run_note, NOTE, ("text",), ""),
    (parse_run_note, NOTE, ("text",), None),
    (parse_run_note, NOTE, ("noted_at",), "yesterday"),
    (parse_run_note, NOTE, ("run_id",), KeyError),
    (parse_run_note, NOTE, ("extra",), 1),
    (parse_run_end, END, ("status",), "succeeded"),
    (parse_run_end, END, ("error",), 7),
    (parse_run_end, END, ("last_step",), 2.0),
    (parse_run_end, END, ("last_step",), True),
    (parse_run_end, END, ("last_step",), 2**63),
    (parse_run_end, END, ("last_step",), KeyError),
    (parse_run_end, END, ("ended_at",), "2026-12-04T05:10:00.1234567890Z"),
])
def test_invalid_run_event_is_rejected(parse, base, path, value):
    with pytest.raises(ValueError):
        parse(raw(changed(base, path, value)))


@pytest.mark.parametrize("parse", [parse_run_start, parse_run_note, parse_run_end])
@pytest.mark.parametrize("payload", [b"not json", b"[]", b"\xff", b"null"])
def test_garbage_run_payloads_are_rejected(parse, payload):
    with pytest.raises(ValueError):
        parse(payload)


# ---------------- Storage ----------------

def test_insert_run_start_stores_protocol_once_then_fills_the_run():
    client, conn, cursor = mock_client()
    start = parse_run_start(raw(START))
    client.insert_run_start(start)
    (protocol_sql, protocol_params), (run_sql, run_params) = [c.args for c in cursor.execute.call_args_list]
    assert protocol_sql.startswith("INSERT INTO protocol") and "ON CONFLICT (sha256) DO NOTHING" in protocol_sql
    assert protocol_params == {"sha256": SHA, "commands_json": COMMANDS, "first_seen": START["started_at"]}
    # A placeholder run (from an earlier command, link, note or end) is filled
    # in; an existing start (redelivery, reused "manual" ID) is kept: first wins.
    assert run_sql.startswith("INSERT INTO run (run_id, started_at")
    assert "ON CONFLICT (run_id) DO UPDATE SET" in run_sql and run_sql.endswith("WHERE run.started_at IS NULL")
    assert "run_id = EXCLUDED.run_id" not in run_sql
    assert run_params == {k: v for k, v in start.items() if k != "protocol"}
    for column in run_params:
        assert f"%({column})s" in run_sql
    conn.commit.assert_called_once()


def test_insert_manual_start_has_no_protocol_statement():
    client, conn, cursor = mock_client()
    client.insert_run_start(parse_run_start(raw(MANUAL)))
    (run_sql, params), = [c.args for c in cursor.execute.call_args_list]
    assert run_sql.startswith("INSERT INTO run") and params["protocol_sha256"] is None


@pytest.mark.parametrize("insert,parse,data,table,conflict", [
    ("insert_run_note", parse_run_note, NOTE, "run_note", "ON CONFLICT (note_id) DO NOTHING"),
    ("insert_run_end", parse_run_end, END, "run_end", "ON CONFLICT (run_id, ended_at) DO NOTHING"),
])
def test_note_and_end_create_the_run_placeholder_and_dedup(insert, parse, data, table, conflict):
    client, conn, cursor = mock_client()
    getattr(client, insert)(parse(raw(data)))
    (run_sql, run_params), (sql, params) = [c.args for c in cursor.execute.call_args_list]
    # Accepted before the start: the run row is created bare, as for command_log.
    assert run_sql.startswith("INSERT INTO run") and "ON CONFLICT (run_id) DO NOTHING" in run_sql
    assert run_params == {"run_id": data["run_id"]}
    assert f"INSERT INTO {table} " in sql and conflict in sql
    assert params == data
    for column in params:
        assert f"%({column})s" in sql
    conn.commit.assert_called_once()


def test_run_insert_failure_rolls_back_and_raises():
    client, conn, cursor = mock_client()
    cursor.execute.side_effect = RuntimeError("db down")
    with pytest.raises(RuntimeError):
        client.insert_run_start(parse_run_start(raw(START)))
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


# ---------------- Service ----------------

@pytest.mark.parametrize("subject,data", [
    ("puda.run.start", START), ("puda.run.start", MANUAL), ("puda.run.note", NOTE), ("puda.run.end", END),
])
async def test_valid_run_event_is_stored_and_acked(subject, data):
    svc = service()
    msg = fake_msg(raw(data), subject)
    await svc.handle_run_event(msg)
    getattr(svc.db_client, INSERTS[subject]).assert_called_once()
    for other in set(INSERTS.values()) - {INSERTS[subject]}:
        getattr(svc.db_client, other).assert_not_called()
    msg.ack.assert_awaited_once()


async def test_note_and_end_before_start_are_accepted():
    svc = service()
    for subject, data in (("puda.run.end", END), ("puda.run.note", NOTE), ("puda.run.start", START)):
        msg = fake_msg(raw(data), subject)
        await svc.handle_run_event(msg)
        msg.ack.assert_awaited_once()


async def test_duplicate_redelivery_is_acked_and_relies_on_on_conflict():
    svc = service()
    for _ in range(2):
        msg = fake_msg(raw(NOTE), "puda.run.note")
        await svc.handle_run_event(msg)
        msg.ack.assert_awaited_once()
    # Both deliveries reach the insert; ON CONFLICT (note_id) DO NOTHING stores one row.
    assert svc.db_client.insert_run_note.call_count == 2


async def test_two_manual_ends_are_both_stored():
    svc = service()
    for at in ("2026-12-04T06:00:00.000000000Z", "2026-12-04T07:00:00.000000000Z"):
        await svc.handle_run_event(fake_msg(raw({**END, "run_id": "manual", "ended_at": at}), "puda.run.end"))
    stored = [c.args[0] for c in svc.db_client.insert_run_end.call_args_list]
    assert [(e["run_id"], e["ended_at"]) for e in stored] == [
        ("manual", "2026-12-04T06:00:00.000000000Z"), ("manual", "2026-12-04T07:00:00.000000000Z")]


@pytest.mark.parametrize("subject, data", [
    ("puda.run.start", raw(changed(START, ("protocol", "sha256"), hashlib.sha256(b"x").hexdigest()))),
    ("puda.run.start", b"not json"),
    ("puda.run.start", raw(NOTE)),
    ("puda.run.note", raw({**NOTE, "text": ""})),
    ("puda.run.end", raw({**END, "status": "done"})),
    ("puda.run.other", raw(NOTE)),
])
async def test_invalid_run_event_or_hash_mismatch_is_terminated(subject, data):
    svc = service()
    msg = fake_msg(data, subject)
    await svc.handle_run_event(msg)
    for insert in INSERTS.values():
        getattr(svc.db_client, insert).assert_not_called()
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()
    msg.nak.assert_not_awaited()


async def test_run_database_failure_naks_for_redelivery():
    svc = service()
    svc.db_client.insert_run_start.side_effect = RuntimeError("db down")
    msg = fake_msg(raw(START), "puda.run.start")
    await svc.handle_run_event(msg)
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_run_event_sealed_with_subject_as_aad(tmp_path):
    key = key_file(tmp_path)
    svc = service(key=str(key))
    svc.js = MagicMock()
    svc.js.key_value = AsyncMock(side_effect=NotFoundError)
    context = e2e.Context(str(key))
    good = fake_msg(context.seal("puda.run.start", raw(START)), "puda.run.start")
    await svc.handle_run_event(good)
    svc.db_client.insert_run_start.assert_called_once()
    good.ack.assert_awaited_once()
    wrong_aad = fake_msg(context.seal("puda.run.end", raw(START)), "puda.run.start")
    await svc.handle_run_event(wrong_aad)
    wrong_aad.nak.assert_awaited_once()
    plaintext = fake_msg(raw(START), "puda.run.start")
    await svc.handle_run_event(plaintext)
    plaintext.term.assert_awaited_once()
    svc.db_client.insert_run_start.assert_called_once()


async def test_plaintext_mode_stores_plaintext_run_event():
    svc = service()
    msg = fake_msg(raw(END), "puda.run.end")
    await svc.handle_run_event(msg)
    svc.db_client.insert_run_end.assert_called_once_with(END)
    msg.ack.assert_awaited_once()


# ---------------- Streams and schema ----------------

async def test_missing_run_stream_is_error_not_created():
    svc = service()
    streams = all_streams()
    del streams["RUN_EVENTS"]
    svc.js = mock_js(streams)
    with pytest.raises(RuntimeError, match="RUN_EVENTS"):
        await svc.check_streams()
    assert_streams_untouched(svc.js)


async def test_run_stream_missing_subject_is_error():
    svc = service()
    streams = all_streams()
    streams["RUN_EVENTS"].config.subjects = ["puda.run.start", "puda.run.note"]
    svc.js = mock_js(streams)
    with pytest.raises(RuntimeError, match="puda.run.end"):
        await svc.check_streams()


async def test_subscribe_run_events_creates_durable_with_manual_ack():
    svc = service()
    svc.js = mock_js({})
    svc.js.consumer_info = AsyncMock(side_effect=NotFoundError)
    svc.js.subscribe = AsyncMock(return_value=MagicMock())
    await svc.subscribe_stream("RUN_EVENTS")
    call = svc.js.subscribe.await_args
    assert call.args[0] == "puda.run.*"
    assert call.kwargs["stream"] == "RUN_EVENTS" and call.kwargs["durable"] == "logger_run_events"
    assert call.kwargs["manual_ack"] is True
    cfg = call.kwargs["config"]
    assert cfg.durable_name == "logger_run_events" and cfg.filter_subject == "puda.run.*"
    assert cfg.ack_policy == AckPolicy.EXPLICIT
    svc.handle_run_event = AsyncMock()
    msg = fake_msg(raw(NOTE), "puda.run.note")
    await call.kwargs["cb"](msg)
    svc.handle_run_event.assert_awaited_once_with(msg)
    assert_streams_untouched(svc.js)


async def test_on_start_subscribes_to_every_stream():
    svc = service()
    svc.check_streams = AsyncMock()
    svc.sync_keyring = AsyncMock()
    svc.subscribe_stream = AsyncMock()
    svc.subscribe_commands = AsyncMock()
    await svc.on_start()
    assert [c.args[0] for c in svc.subscribe_stream.await_args_list] == [
        "RESPONSE_QUEUE", "RESPONSE_IMMEDIATE", "ENTITY_EVENTS", "RUN_EVENTS"]


def test_run_migrations_match_init_sql():
    init = normalize_sql(INIT_SQL.read_text())
    run_statements = [s for s in SCHEMA_MIGRATIONS
                      if "TABLE run " in s or " protocol " in s or "run_note" in s or "run_end" in s
                      or "idx_run_" in s]
    assert len(run_statements) == 15
    for statement in run_statements:
        assert normalize_sql(statement) in init, statement
    assert "PRIMARY KEY ( run_id , ended_at )" in init
    assert "note_id UUID PRIMARY KEY" in init and "sha256 TEXT PRIMARY KEY" in init
    assert "commands_json TEXT NOT NULL" in init and "last_step BIGINT" in init
