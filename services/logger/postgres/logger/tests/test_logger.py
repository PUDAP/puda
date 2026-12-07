"""Unit tests for the postgres logger (no live NATS or PostgreSQL)."""

import base64
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nats.js.api import AckPolicy, RetentionPolicy
from nats.js.errors import NotFoundError
from puda import e2e
from puda.models import NATSMessage

import main
from db_client import SCHEMA_MIGRATIONS, DatabaseClient, parse_entity, parse_entity_link
from main import LoggerService, NatsConfig

INIT_SQL = Path(__file__).resolve().parents[2] / "server" / "init.sql"
EXAMPLES = Path(__file__).resolve().parents[5] / "docs" / "edge-protocol" / "v1.0" / "examples"
SUBJECT = "puda.m1.cmd.response.queue"


def response(protocol_version="1.0", **header):
    body = {
        "header": {
            "message_type": "response",
            "user_id": "u1",
            "username": "puda",
            "machine_id": "m1",
            "run_id": "r1",
            "timestamp": "2026-11-23T13:25:26Z",
            **header,
        },
        "command": {"name": "echo", "params": {"message": "hi"}, "step_number": 3, "machine_id": "m1"},
        "response": {"status": "success", "completed_at": "2026-11-23T13:25:26Z", "data": {"message": "hi"}},
    }
    if protocol_version is not None:
        body["header"]["protocol_version"] = protocol_version
    return json.dumps(body).encode()


def fake_msg(data, subject=SUBJECT):
    return SimpleNamespace(subject=subject, data=data, ack=AsyncMock(), nak=AsyncMock(), term=AsyncMock())


def key_file(tmp_path, name="e2e.key"):
    path = tmp_path / name
    path.write_text("encrypt=" + base64.b64encode(os.urandom(32)).decode() + "\n")
    path.chmod(0o600)
    return path


def service(key=None, ca=None, servers=("nats://localhost:4222",)):
    return LoggerService(NatsConfig(list(servers), ca, key), db_client=MagicMock())


# ---------------- E2E / NATS config ----------------

@pytest.fixture
def env(monkeypatch):
    for var in ("NATS_SERVERS", "PUDA_NATS_CA", "PUDA_E2E_KEY_FILE"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_plaintext_when_both_unset(env):
    env.setenv("NATS_SERVERS", "nats://a:4222, nats://b:4222")
    cfg = NatsConfig.from_env()
    assert cfg.servers == ["nats://a:4222", "nats://b:4222"]
    assert not cfg.encrypted and cfg.ca_file is None


def test_e2e_when_both_set(env, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy")
    key = key_file(tmp_path)
    env.setenv("NATS_SERVERS", "tls://a:4222")
    env.setenv("PUDA_NATS_CA", str(ca))
    env.setenv("PUDA_E2E_KEY_FILE", str(key))
    cfg = NatsConfig.from_env()
    assert cfg.encrypted and cfg.ca_file == str(ca) and cfg.e2e_key_file == str(key)


@pytest.mark.parametrize("var", ["PUDA_NATS_CA", "PUDA_E2E_KEY_FILE"])
def test_only_one_variable_is_startup_error(env, tmp_path, var):
    env.setenv("NATS_SERVERS", "tls://a:4222")
    env.setenv(var, str(key_file(tmp_path)))
    with pytest.raises(ValueError, match="both"):
        NatsConfig.from_env()


def test_plaintext_rejects_tls_urls(env):
    env.setenv("NATS_SERVERS", "nats://a:4222,tls://b:4222")
    with pytest.raises(ValueError, match="nats://"):
        NatsConfig.from_env()


def test_e2e_rejects_nats_urls(env, tmp_path):
    env.setenv("NATS_SERVERS", "nats://a:4222")
    env.setenv("PUDA_NATS_CA", str(key_file(tmp_path, "ca.pem")))
    env.setenv("PUDA_E2E_KEY_FILE", str(key_file(tmp_path)))
    with pytest.raises(ValueError, match="tls://"):
        NatsConfig.from_env()


def test_e2e_rejects_missing_or_invalid_files(env, tmp_path):
    env.setenv("NATS_SERVERS", "tls://a:4222")
    env.setenv("PUDA_NATS_CA", str(tmp_path / "missing.pem"))
    env.setenv("PUDA_E2E_KEY_FILE", str(key_file(tmp_path)))
    with pytest.raises(ValueError, match="existing files"):
        NatsConfig.from_env()
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy")
    bad = tmp_path / "bad.key"
    bad.write_text("nonsense\n")
    env.setenv("PUDA_NATS_CA", str(ca))
    env.setenv("PUDA_E2E_KEY_FILE", str(bad))
    with pytest.raises(ValueError, match="valid encrypt key"):
        NatsConfig.from_env()


def test_missing_servers(env):
    with pytest.raises(ValueError, match="NATS_SERVERS"):
        NatsConfig.from_env()


# ---------------- Message handling ----------------

async def test_valid_response_is_stored_and_acked():
    svc = service()
    msg = fake_msg(response())
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    svc.db_client.insert_command_log.assert_called_once()
    kwargs = svc.db_client.insert_command_log.call_args.kwargs
    assert kwargs["command_type"] == "queue"
    assert kwargs["message"].header.protocol_version == "1.0"
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()


async def test_immediate_stream_maps_to_immediate():
    svc = service()
    msg = fake_msg(response(), "puda.m1.cmd.response.immediate")
    await svc.handle_message(msg, "RESPONSE_IMMEDIATE", main.RESPONSE_IMMEDIATE_PATTERN)
    assert svc.db_client.insert_command_log.call_args.kwargs["command_type"] == "immediate"
    msg.ack.assert_awaited_once()


@pytest.mark.parametrize("version", [None, "0.9", "2.0", "1"])
async def test_missing_or_unsupported_protocol_version_is_terminated(version):
    svc = service()
    msg = fake_msg(response(protocol_version=version))
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    svc.db_client.insert_command_log.assert_not_called()
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_minor_version_accepted():
    svc = service()
    msg = fake_msg(response(protocol_version="1.3"))
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    msg.ack.assert_awaited_once()


async def test_garbage_is_terminated():
    svc = service()
    msg = fake_msg(b"not json")
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    msg.term.assert_awaited_once()


async def test_database_failure_naks_for_redelivery():
    svc = service()
    svc.db_client.insert_command_log.side_effect = RuntimeError("db down")
    msg = fake_msg(response())
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_e2e_sealed_payload_is_opened(tmp_path):
    key = key_file(tmp_path)
    svc = service(key=str(key), ca=None)
    sealed = e2e.Context(str(key)).seal(SUBJECT, response())
    msg = fake_msg(sealed)
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    assert svc.db_client.insert_command_log.call_args.kwargs["message"].command.name == "echo"
    msg.ack.assert_awaited_once()


async def test_e2e_refuses_plaintext_when_keyed(tmp_path):
    svc = service(key=str(key_file(tmp_path)))
    svc.js = MagicMock()
    svc.js.key_value = AsyncMock(side_effect=NotFoundError)
    msg = fake_msg(response())
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    svc.db_client.insert_command_log.assert_not_called()
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_plaintext_refuses_sealed_payload(tmp_path):
    svc = service()
    sealed = e2e.Context(str(key_file(tmp_path))).seal(SUBJECT, response())
    msg = fake_msg(sealed)
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    svc.db_client.insert_command_log.assert_not_called()
    msg.nak.assert_awaited_once()


# ---------------- Database mapping ----------------

def test_insert_command_log_maps_protocol_version_and_fields():
    client = DatabaseClient(host="localhost", database="puda", user="u", password="p")
    cursor = MagicMock()
    conn = MagicMock(closed=False)
    conn.cursor.return_value.__enter__.return_value = cursor
    client._conn = conn
    message = NATSMessage.model_validate_json(response())
    client.insert_command_log(message=message, command_type="queue")
    sql, params = cursor.execute.call_args.args
    assert "protocol_version" in sql
    assert params["protocol_version"] == "1.0"
    assert params["command_name"] == "echo"
    assert params["step_number"] == 3
    assert params["run_id"] == "r1" and params["machine_id"] == "m1"
    assert params["created_at"] == "2026-11-23T13:25:26Z"
    assert params["command_type"] == "queue"
    assert json.loads(params["payload"])["header"]["protocol_version"] == "1.0"
    assert not any(k in params for k in ("version", "command_version", "header_version"))
    conn.commit.assert_called_once()


COMMAND_ID = "6f1c2a4e-9b7d-4c3e-8a21-5d0f7e9b3c11"


def mock_client():
    client = DatabaseClient(host="localhost", database="puda", user="u", password="***")
    cursor = MagicMock()
    conn = MagicMock(closed=False)
    conn.cursor.return_value.__enter__.return_value = cursor
    client._conn = conn
    return client, conn, cursor


@pytest.mark.parametrize("header, expected", [({"command_id": COMMAND_ID}, COMMAND_ID), ({}, None)])
def test_insert_command_log_stores_optional_command_id(header, expected):
    client, conn, cursor = mock_client()
    client.insert_command_log(message=NATSMessage.model_validate_json(response(**header)), command_type="queue")
    sql, params = cursor.execute.call_args.args
    assert "command_id" in sql and "%(command_id)s" in sql
    assert params["command_id"] == expected
    conn.commit.assert_called_once()


async def test_response_without_command_id_is_still_stored_and_acked():
    svc = service()
    msg = fake_msg(response())
    await svc.handle_message(msg, "RESPONSE_QUEUE", main.RESPONSE_QUEUE_PATTERN)
    svc.db_client.insert_command_log.assert_called_once()
    msg.ack.assert_awaited_once()


def test_init_sql_has_nullable_command_id_and_index():
    sql = INIT_SQL.read_text()
    assert "command_id TEXT," in sql
    assert "CREATE INDEX IF NOT EXISTS idx_command_log_command_id ON command_log(command_id)" in sql


def test_schema_migrations_are_additive_and_idempotent():
    assert "ALTER TABLE command_log ADD COLUMN IF NOT EXISTS command_id TEXT" in SCHEMA_MIGRATIONS
    assert "CREATE INDEX IF NOT EXISTS idx_command_log_command_id ON command_log(command_id)" in SCHEMA_MIGRATIONS
    for statement in SCHEMA_MIGRATIONS:
        assert "IF NOT EXISTS" in statement
        assert not any(word in statement.upper() for word in ("DROP", "DELETE", "TRUNCATE", "UPDATE "))
    client, conn, cursor = mock_client()
    client.ensure_schema()
    client.ensure_schema()  # re-running is safe
    assert [c.args[0] for c in cursor.execute.call_args_list] == list(SCHEMA_MIGRATIONS) * 2
    assert conn.commit.call_count == 2


async def test_connect_db_applies_migrations_before_inserts():
    svc = service()
    await svc.connect_db()
    svc.db_client.connect.assert_called_once()
    svc.db_client.ensure_schema.assert_called_once()


def test_init_sql_has_protocol_version_and_no_legacy_version_columns():
    sql = INIT_SQL.read_text().split("CREATE TABLE IF NOT EXISTS command_log")[1].split(");")[0]
    assert "protocol_version TEXT NOT NULL" in sql
    for line in sql.splitlines():
        token = line.strip().split(" ")[0]
        assert token in ("", "protocol_version") or "version" not in token


# ---------------- Streams and subscriptions ----------------

def stream_info(subject, retention=RetentionPolicy.INTEREST):
    return SimpleNamespace(config=SimpleNamespace(subjects=[subject], retention=retention))


def mock_js(streams):
    js = MagicMock()
    async def info(name):
        if name not in streams:
            raise NotFoundError
        return streams[name]
    js.stream_info = AsyncMock(side_effect=info)
    js.add_stream = AsyncMock()
    js.update_stream = AsyncMock()
    js.delete_stream = AsyncMock()
    js.delete_consumer = AsyncMock()
    return js


def assert_streams_untouched(js):
    js.add_stream.assert_not_called()
    js.update_stream.assert_not_called()
    js.delete_stream.assert_not_called()
    js.delete_consumer.assert_not_called()


def all_streams(retention=RetentionPolicy.INTEREST, entity_retention=RetentionPolicy.INTEREST):
    streams = {s: stream_info(sub, retention) for s, (sub, _, _) in main.SUBSCRIPTIONS.items()}
    streams["ENTITY_EVENTS"] = SimpleNamespace(config=SimpleNamespace(
        subjects=["puda.entity.link", "puda.entity.add"], retention=entity_retention))
    streams["RUN_EVENTS"] = SimpleNamespace(config=SimpleNamespace(
        subjects=["puda.run.start", "puda.run.note", "puda.run.end"], retention=entity_retention))
    return streams


async def test_check_streams_ok_uses_stream_info_only():
    svc = service()
    svc.js = mock_js(all_streams())
    await svc.check_streams()
    assert svc.js.stream_info.await_count == 4
    assert_streams_untouched(svc.js)


async def test_check_streams_missing_stream_is_error_not_created():
    svc = service()
    svc.js = mock_js({"RESPONSE_QUEUE": stream_info(main.RESPONSE_QUEUE_PATTERN)})
    with pytest.raises(RuntimeError, match="RESPONSE_IMMEDIATE"):
        await svc.check_streams()
    assert_streams_untouched(svc.js)


async def test_check_streams_wrong_subject_is_error():
    svc = service()
    svc.js = mock_js({
        "RESPONSE_QUEUE": stream_info("puda.*.cmd.queue"),
        "RESPONSE_IMMEDIATE": stream_info(main.RESPONSE_IMMEDIATE_PATTERN),
    })
    with pytest.raises(RuntimeError, match="subject"):
        await svc.check_streams()


async def test_check_streams_retention_mismatch_is_logged_and_left(caplog):
    svc = service()
    svc.js = mock_js(all_streams(RetentionPolicy.LIMITS, RetentionPolicy.LIMITS))
    await svc.check_streams()
    assert "RESPONSE_QUEUE retention is" in caplog.text and "expected interest" in caplog.text
    assert "ENTITY_EVENTS retention is" in caplog.text and "expected interest" in caplog.text
    assert "RUN_EVENTS retention is" in caplog.text
    assert_streams_untouched(svc.js)


async def test_check_streams_missing_entity_stream_is_error_not_created():
    svc = service()
    streams = all_streams()
    del streams["ENTITY_EVENTS"]
    svc.js = mock_js(streams)
    with pytest.raises(RuntimeError, match="ENTITY_EVENTS"):
        await svc.check_streams()
    assert_streams_untouched(svc.js)


async def test_check_streams_entity_stream_missing_subject_is_error():
    svc = service()
    streams = all_streams()
    streams["ENTITY_EVENTS"].config.subjects = ["puda.entity.link"]
    svc.js = mock_js(streams)
    with pytest.raises(RuntimeError, match="puda.entity.add"):
        await svc.check_streams()


async def test_subscribe_creates_durable_with_manual_ack():
    svc = service()
    svc.js = mock_js({})
    svc.js.consumer_info = AsyncMock(side_effect=NotFoundError)
    svc.js.subscribe = AsyncMock(return_value=MagicMock())
    for stream in main.SUBSCRIPTIONS:
        await svc.subscribe_stream(stream)
    calls = svc.js.subscribe.await_args_list
    assert [c.args[0] for c in calls] == [main.RESPONSE_QUEUE_PATTERN, main.RESPONSE_IMMEDIATE_PATTERN]
    for call, (stream, (subject, durable, _)) in zip(calls, main.SUBSCRIPTIONS.items()):
        assert call.kwargs["stream"] == stream
        assert call.kwargs["durable"] == durable
        assert call.kwargs["manual_ack"] is True
        cfg = call.kwargs["config"]
        assert cfg.durable_name == durable and cfg.filter_subject == subject
        assert cfg.ack_policy == AckPolicy.EXPLICIT
    assert len(svc._subscriptions) == 2
    assert_streams_untouched(svc.js)


async def test_subscribe_reuses_existing_durable():
    svc = service()
    svc.js = mock_js({})
    svc.js.consumer_info = AsyncMock(return_value=SimpleNamespace(config=SimpleNamespace(
        filter_subject=main.RESPONSE_QUEUE_PATTERN, ack_policy=AckPolicy.EXPLICIT, deliver_subject="_INBOX.x")))
    svc.js.subscribe = AsyncMock(return_value=MagicMock())
    await svc.subscribe_stream("RESPONSE_QUEUE")
    assert svc.js.subscribe.await_args.kwargs["config"] is None
    assert_streams_untouched(svc.js)


async def test_subscribe_incompatible_durable_is_error_not_deleted():
    svc = service()
    svc.js = mock_js({})
    svc.js.consumer_info = AsyncMock(return_value=SimpleNamespace(config=SimpleNamespace(
        filter_subject="puda.x.cmd.response.queue", ack_policy=AckPolicy.EXPLICIT, deliver_subject="_INBOX.x")))
    svc.js.subscribe = AsyncMock()
    with pytest.raises(RuntimeError, match="Incompatible"):
        await svc.subscribe_stream("RESPONSE_QUEUE")
    svc.js.subscribe.assert_not_called()
    assert_streams_untouched(svc.js)


def test_never_subscribes_to_immediate_ping_or_update_subjects():
    subjects = [sub for sub, _, _ in main.SUBSCRIPTIONS.values()] + [main.COMMAND_QUEUE_PATTERN]
    assert subjects == ["puda.*.cmd.response.queue", "puda.*.cmd.response.immediate", "puda.*.cmd.queue"]
    for subject in subjects:
        assert not subject.endswith(".cmd.immediate")
        assert "ping" not in subject and "update" not in subject


async def test_keyring_rotation_record_is_adopted(tmp_path):
    key = key_file(tmp_path)
    svc = service(key=str(key))
    old = e2e.Context(str(key)).current().encrypt
    new = os.urandom(32)
    record = json.dumps({
        "new_key": base64.b64encode(new).decode(),
        "old_key": base64.b64encode(old).decode(),
        "encrypt_kid": e2e.kid_for(new).hex(),
    }).encode()
    sealed = e2e.Context(str(key)).seal(e2e.kv_aad(e2e.KEYRING_BUCKET, e2e.KEYRING_KEY), record)
    kv = MagicMock()
    kv.get = AsyncMock(return_value=SimpleNamespace(value=sealed))
    svc.js = MagicMock()
    svc.js.key_value = AsyncMock(return_value=kv)
    await svc.sync_keyring()
    assert svc.encryption.current().encrypt == new
    kv.get.assert_awaited_once_with("current")


# ---------------- Queued commands ----------------

def command(**header):
    body = json.loads(response(**header))
    body["header"]["message_type"] = "command"
    del body["response"]
    return json.dumps(body).encode()


async def test_queued_command_is_stored_as_command():
    svc = service()
    await svc.handle_command(fake_msg(command(command_id=COMMAND_ID), "puda.m1.cmd.queue"))
    kwargs = svc.db_client.insert_command_log.call_args.kwargs
    assert kwargs["command_type"] == "queue"
    assert kwargs["message"].header.message_type.value == "command"


async def test_unreadable_or_unstorable_command_is_skipped_not_raised():
    svc = service()
    await svc.handle_command(fake_msg(b"garbage", "puda.m1.cmd.queue"))
    svc.db_client.insert_command_log.assert_not_called()
    svc.db_client.insert_command_log.side_effect = RuntimeError("db down")
    await svc.handle_command(fake_msg(command(), "puda.m1.cmd.queue"))  # logged, not raised


async def test_commands_are_tapped_on_core_nats_in_a_queue_group():
    svc = service()
    svc.nc = MagicMock()
    svc.nc.subscribe = AsyncMock(return_value=MagicMock())
    await svc.subscribe_commands()
    call = svc.nc.subscribe.await_args
    assert call.args[0] == "puda.*.cmd.queue"
    assert call.kwargs["queue"] == main.COMMAND_QUEUE_GROUP
    assert len(svc._subscriptions) == 1


def test_insert_creates_the_run_and_records_message_type():
    client, conn, cursor = mock_client()
    client.insert_command_log(message=NATSMessage.model_validate_json(command(command_id=COMMAND_ID)), command_type="queue")
    (run_sql, run_params), (log_sql, params) = [c.args for c in cursor.execute.call_args_list]
    assert run_sql.startswith("INSERT INTO run") and "ON CONFLICT (run_id) DO NOTHING" in run_sql
    assert run_params == {"run_id": "r1"}
    assert params["message_type"] == "command" and params["command_id"] == COMMAND_ID


def test_empty_run_id_is_stored_null_without_a_run_row():
    client, conn, cursor = mock_client()
    client.insert_command_log(message=NATSMessage.model_validate_json(response(run_id="")), command_type="immediate")
    (log_sql, params), = [c.args for c in cursor.execute.call_args_list]
    assert params["run_id"] is None


@pytest.mark.parametrize("bad", [7, True, "", "has space", "é", "x" * 129])
def test_malformed_command_id_is_stored_as_null(bad):
    client, conn, cursor = mock_client()
    client.insert_command_log(message=NATSMessage.model_validate_json(command(command_id=bad)), command_type="queue")
    params = cursor.execute.call_args_list[-1].args[1]
    assert params["command_id"] is None and params["command_name"]


# ---------------- Entity events (§12.1) ----------------

LINK_ID = "0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e10"


def example(name):
    return json.loads((EXAMPLES / name).read_text())


def link(**fields):
    return json.dumps({**example("entity-link.json"), **fields}).encode()


def entity(**fields):
    return json.dumps({**example("entity.json"), **fields}).encode()


@pytest.mark.parametrize("name", ["entity-link.json", "entity-link-edge.json", "entity-link-retract.json"])
def test_spec_link_examples_are_valid(name):
    assert parse_entity_link((EXAMPLES / name).read_bytes()) == example(name)


def test_spec_entity_example_is_valid():
    assert parse_entity((EXAMPLES / "entity.json").read_bytes()) == example("entity.json")


@pytest.mark.parametrize("fields", [
    {"link_id": "0193A8F2-7C4E-7B3A-9D1E-5F2A8C6B4E10"},
    {"link_id": "not-a-uuid"},
    {"linked_at": "2026-12-03 10:00:01Z"},
    {"linked_at": "2026-12-03T10:00:01.1234567890Z"},
    {"linked_at": "2026-12-03T10:00:01+08:00"},
    {"linked_at": "2026-13-03T10:00:01Z"},
    {"entity_id": "PUDA:S-1"},
    {"entity_id": "puda:"},
    {"entity_id": "nocolon"},
    {"entity_id": "puda:has space"},
    {"entity_id": "puda:S-1\n"},
    {"entity_id": "p" * 33 + ":x"},
    {"entity_id": "puda:" + "x" * 129},
    {"role": "consumed"},
    {"role": None},
    {"run_id": ""},
    {"run_id": None},
    {"run_id": "r" * 129},
    {"machine_id": "bad id"},
    {"command_id": ""},
    {"source": "api"},
    {"username": 7},
    {"retracts": "nope"},
])
def test_invalid_link_is_rejected(fields):
    with pytest.raises(ValueError):
        parse_entity_link(link(**fields))


@pytest.mark.parametrize("key", ["link_id", "linked_at", "entity_id", "role", "run_id", "machine_id",
                                 "command_id", "source", "username", "retracts"])
def test_link_missing_required_key_is_rejected(key):
    body = example("entity-link.json")
    del body[key]
    with pytest.raises(ValueError, match=key):
        parse_entity_link(json.dumps(body).encode())


@pytest.mark.parametrize("fields", [
    {"linked_at": "2026-12-03T10:00:01Z"},
    {"entity_id": "lims:a:b/c#1", "machine_id": "scanner-line2", "command_id": LINK_ID},
    {"source": "external", "username": None},
])
def test_valid_link_variants(fields):
    assert parse_entity_link(link(**fields))["link_id"] == LINK_ID


@pytest.mark.parametrize("fields", [
    {"entity_id": "lims:S-1"},
    {"version": 0},
    {"version": True},
    {"version": 1.0},
    {"version": 2**31},
    {"kind": ""},
    {"kind": "k" * 65},
    {"label": "l" * 257},
    {"attributes": None},
    {"attributes": []},
    {"created_at": "yesterday"},
])
def test_invalid_entity_is_rejected(fields):
    with pytest.raises(ValueError):
        parse_entity(entity(**fields))


@pytest.mark.parametrize("payload", [b"not json", b"[]", b"\xff", b"null"])
def test_garbage_entity_payloads_are_rejected(payload):
    with pytest.raises(ValueError):
        parse_entity_link(payload)
    with pytest.raises(ValueError):
        parse_entity(payload)


def test_insert_entity_link_creates_run_and_dedups_on_link_id():
    client, conn, cursor = mock_client()
    body = parse_entity_link(link())
    client.insert_entity_link(body)
    (run_sql, run_params), (sql, params) = [c.args for c in cursor.execute.call_args_list]
    assert run_sql.startswith("INSERT INTO run") and "ON CONFLICT (run_id) DO NOTHING" in run_sql
    assert run_params == {"run_id": body["run_id"]}
    assert "INSERT INTO entity_link" in sql and "ON CONFLICT (link_id) DO NOTHING" in sql
    assert params == body
    for column in params:
        assert f"%({column})s" in sql
    conn.commit.assert_called_once()


def test_insert_entity_dedups_on_entity_id_and_version():
    client, conn, cursor = mock_client()
    body = parse_entity(entity())
    client.insert_entity(body)
    (sql, params), = [c.args for c in cursor.execute.call_args_list]
    assert "INSERT INTO entity " in sql and "ON CONFLICT (entity_id, version) DO NOTHING" in sql
    assert "%(attributes)s::jsonb" in sql
    assert json.loads(params["attributes"]) == body["attributes"]
    assert {k: v for k, v in params.items() if k != "attributes"} == \
        {k: v for k, v in body.items() if k != "attributes"}
    conn.commit.assert_called_once()


def test_entity_insert_failure_rolls_back_and_raises():
    client, conn, cursor = mock_client()
    cursor.execute.side_effect = RuntimeError("db down")
    with pytest.raises(RuntimeError):
        client.insert_entity_link(parse_entity_link(link()))
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


async def test_entity_link_is_stored_and_acked():
    svc = service()
    msg = fake_msg(link(), "puda.entity.link")
    await svc.handle_entity_event(msg)
    svc.db_client.insert_entity_link.assert_called_once_with(example("entity-link.json"))
    svc.db_client.insert_entity.assert_not_called()
    msg.ack.assert_awaited_once()


async def test_entity_add_is_stored_and_acked():
    svc = service()
    msg = fake_msg(entity(), "puda.entity.add")
    await svc.handle_entity_event(msg)
    svc.db_client.insert_entity.assert_called_once_with(example("entity.json"))
    svc.db_client.insert_entity_link.assert_not_called()
    msg.ack.assert_awaited_once()


@pytest.mark.parametrize("subject, data", [
    ("puda.entity.link", b"not json"),
    ("puda.entity.link", link(role="consumed")),
    ("puda.entity.link", entity()),
    ("puda.entity.add", link()),
    ("puda.entity.add", entity(entity_id="mes:SN-1")),
    ("puda.entity.other", link()),
])
async def test_invalid_entity_event_is_terminated(subject, data):
    svc = service()
    msg = fake_msg(data, subject)
    await svc.handle_entity_event(msg)
    svc.db_client.insert_entity_link.assert_not_called()
    svc.db_client.insert_entity.assert_not_called()
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()
    msg.nak.assert_not_awaited()


async def test_entity_database_failure_naks_for_redelivery():
    svc = service()
    svc.db_client.insert_entity_link.side_effect = RuntimeError("db down")
    msg = fake_msg(link(), "puda.entity.link")
    await svc.handle_entity_event(msg)
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()
    msg.term.assert_not_awaited()


async def test_entity_e2e_sealed_with_subject_as_aad(tmp_path):
    key = key_file(tmp_path)
    svc = service(key=str(key))
    sealed = e2e.Context(str(key)).seal("puda.entity.link", link())
    msg = fake_msg(sealed, "puda.entity.link")
    await svc.handle_entity_event(msg)
    svc.db_client.insert_entity_link.assert_called_once()
    msg.ack.assert_awaited_once()


async def test_entity_plaintext_refused_when_keyed(tmp_path):
    svc = service(key=str(key_file(tmp_path)))
    svc.js = MagicMock()
    svc.js.key_value = AsyncMock(side_effect=NotFoundError)
    msg = fake_msg(link(), "puda.entity.link")
    await svc.handle_entity_event(msg)
    svc.db_client.insert_entity_link.assert_not_called()
    msg.nak.assert_awaited_once()


async def test_subscribe_entity_events_creates_durable_with_manual_ack():
    svc = service()
    svc.js = mock_js({})
    svc.js.consumer_info = AsyncMock(side_effect=NotFoundError)
    svc.js.subscribe = AsyncMock(return_value=MagicMock())
    await svc.subscribe_stream("ENTITY_EVENTS")
    call = svc.js.subscribe.await_args
    assert call.args[0] == "puda.entity.*"
    assert call.kwargs["stream"] == "ENTITY_EVENTS" and call.kwargs["durable"] == "logger_entity_events"
    assert call.kwargs["manual_ack"] is True
    cfg = call.kwargs["config"]
    assert cfg.durable_name == "logger_entity_events" and cfg.filter_subject == "puda.entity.*"
    assert cfg.ack_policy == AckPolicy.EXPLICIT
    svc.handle_entity_event = AsyncMock()
    msg = fake_msg(link(), "puda.entity.link")
    await call.kwargs["cb"](msg)
    svc.handle_entity_event.assert_awaited_once_with(msg)
    assert_streams_untouched(svc.js)


def normalize_sql(sql):
    lines = [line.split("--")[0] for line in sql.splitlines()]
    return " ".join(" ".join(lines).replace("(", " ( ").replace(")", " ) ").replace(",", " , ").split())


def test_entity_migrations_match_init_sql():
    init = normalize_sql(INIT_SQL.read_text())
    entity_statements = [s for s in SCHEMA_MIGRATIONS if " entity" in s]
    assert len(entity_statements) == 4
    for statement in entity_statements:
        assert normalize_sql(statement) in init, statement
    assert "retracts UUID ," in init and "REFERENCES run ( run_id )" in init
    assert "linked_at TIMESTAMP NOT NULL" in init and "created_at TIMESTAMP NOT NULL" in init


def test_legacy_sample_and_measurement_methods_are_gone():
    assert not hasattr(DatabaseClient, "insert_sample")
    assert not hasattr(DatabaseClient, "insert_measurement")
