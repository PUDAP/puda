"""Unit tests: no dotenv, live credentials, broker or database (mocked clients)."""
import base64
import datetime as dt
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nats.js.api import (
    AckPolicy,
    ConsumerConfig,
    RetentionPolicy,
    StorageType,
    StreamConfig,
)
from nats.js.errors import NotFoundError
from puda import e2e

with patch("dotenv.load_dotenv", return_value=False):
    main = importlib.import_module("main")

REPO = Path(__file__).resolve().parents[5]
EXAMPLES = REPO / "docs/edge-protocol/v1.0/examples"


def plain_config(**kw):
    return main.Config(servers=["nats://127.0.0.1:14222"], encrypted=False, connect_options={}, **kw)


def make_service(config=None):
    service = main.LoggerService(config or plain_config())
    service.db = SimpleNamespace(write=AsyncMock(), write_once=AsyncMock(return_value=True))
    return service


def js_msg(subject, data, reply="$JS.ACK.RESPONSE_QUEUE.c.1.1.1.1.0"):
    return SimpleNamespace(
        subject=subject, data=data, reply=reply,
        ack=AsyncMock(), nak=AsyncMock(), term=AsyncMock(),
    )


def core_msg(subject, data):
    return js_msg(subject, data, reply="")


def envelope(response=None, **header):
    body = {
        "header": {
            "protocol_version": "1.0",
            "message_type": "response" if response else "command",
            "user_id": "u-1",
            "username": "puda",
            "machine_id": "first",
            "run_id": "r-1",
            "timestamp": "2026-11-23T13:25:24Z",
            **header,
        },
        "command": {"name": "echo", "params": {"message": "hi"}, "step_number": 3, "machine_id": "first"},
    }
    if response is not None:
        body["response"] = response
    return json.dumps(body).encode()


# --- subjects -----------------------------------------------------------------


async def test_subscribes_only_observer_subjects():
    service = make_service()
    service.nc = MagicMock()
    service.nc.subscribe = AsyncMock()
    service.js = MagicMock()
    service.js.subscribe = AsyncMock()
    service.js.subscribe_bind = AsyncMock()
    service.ensure_consumer = AsyncMock(return_value=ConsumerConfig(durable_name="x"))
    await service._subscribe()

    core = [c.args[0] for c in service.nc.subscribe.await_args_list]
    assert core == ["puda.*.cmd.queue", "puda.*.tlm.health", "puda.*.tlm.stream.>"]
    for subject in core:
        assert "immediate" not in subject and "ping" not in subject and "update" not in subject
        assert subject != "puda.*.cmd.*" and subject != "puda.>"
    # JetStream binds explicitly; never an implicit js.subscribe.
    service.js.subscribe.assert_not_awaited()
    bound = {c.kwargs["stream"]: c.kwargs["consumer"] for c in service.js.subscribe_bind.await_args_list}
    assert bound == {
        "RESPONSE_QUEUE": "reductstore_logger_resp_queue",
        "RESPONSE_IMMEDIATE": "reductstore_logger_resp_immediate",
        "ENTITY_EVENTS": "reductstore_logger_entity_events",
        "RUN_EVENTS": "reductstore_logger_run_events",
    }
    callbacks = {c.kwargs["stream"]: c.kwargs["cb"] for c in service.js.subscribe_bind.await_args_list}
    assert callbacks["ENTITY_EVENTS"] == service._on_entity_event
    assert callbacks["RUN_EVENTS"] == service._on_run_event
    assert callbacks["RESPONSE_QUEUE"] == callbacks["RESPONSE_IMMEDIATE"] == service._on_response
    assert all(c.kwargs["manual_ack"] for c in service.js.subscribe_bind.await_args_list)


# --- command / response mapping -------------------------------------------------


async def test_queued_command_mapping_and_protocol_version():
    service = make_service()
    raw = envelope()
    msg = core_msg("puda.first.cmd.queue", raw)
    await service._on_command_request(msg)
    entry, stored, timestamp, labels = service.db.write.await_args.args
    assert entry == "commands" and stored == raw
    assert timestamp == dt.datetime(2026, 11, 23, 13, 25, 24, tzinfo=dt.timezone.utc)
    assert labels["protocol_version"] == "1.0"
    assert labels["topic"] == "queue" and labels["msg_type"] == "command"
    assert labels["status"] == "sent" and labels["cmd_name"] == "echo"
    assert labels["step_number"] == 3 and labels["machine_id"] == "first"
    assert "version" not in labels
    msg.ack.assert_not_awaited()  # core message, never acked


async def test_immediate_response_mapping_and_ack():
    service = make_service()
    raw = envelope(response={"status": "error", "completed_at": "2026-11-23T13:25:26Z",
                             "code": "EXECUTION_ERROR", "message": "bad, input", "data": None})
    msg = js_msg("puda.first.cmd.response.immediate", raw)
    await service._on_response(msg)
    _, _, _, labels = service.db.write.await_args.args
    assert labels["topic"] == "response.immediate" and labels["msg_type"] == "response"
    assert labels["status"] == "error" and labels["response_code"] == "EXECUTION_ERROR"
    assert labels["response"] == "bad; input" and labels["protocol_version"] == "1.0"
    msg.ack.assert_awaited_once()


async def test_response_data_label_when_no_message():
    _, labels = main.command_labels(
        "puda.first.cmd.response.queue",
        json.loads(envelope(response={"status": "success", "code": None, "message": None, "data": {"a": 1}})),
        "response",
    )
    assert labels["response"] == '{"a":1}'


CMD_ID = "8f9c2a4e-1b3d-4c5e-9f60-7a8b9c0d1e2f"


async def test_command_id_label_joins_command_and_response():
    service = make_service()
    await service._on_command_request(core_msg("puda.first.cmd.queue", envelope(command_id=CMD_ID)))
    command_labels = service.db.write.await_args.args[3]
    msg = js_msg("puda.first.cmd.response.queue", envelope(response={"status": "success"}, command_id=CMD_ID))
    await service._on_response(msg)
    response_labels = service.db.write.await_args.args[3]
    assert command_labels["command_id"] == response_labels["command_id"] == CMD_ID
    msg.ack.assert_awaited_once()


@pytest.mark.parametrize("header", [{}, {"command_id": None}, {"command_id": ""}, {"command_id": 7},
                                    {"command_id": "has space"}, {"command_id": "é"}, {"command_id": "x" * 129}])
async def test_missing_command_id_still_stored_without_label(header):
    service = make_service()
    msg = js_msg("puda.first.cmd.response.queue", envelope(response={"status": "success"}, **header))
    await service._on_response(msg)
    labels = service.db.write.await_args.args[3]
    assert labels.get("command_id") in (None, "")  # ReductClient drops None/"" labels
    msg.ack.assert_awaited_once()


async def test_reduct_client_omits_empty_labels():
    from reduct_client import ReductClient
    client = ReductClient("http://unused", "t", "b")
    client._bucket = SimpleNamespace(write=AsyncMock())
    await client.write("commands", b"{}", dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
                       {"command_id": None, "run_id": "", "machine_id": "first"})
    assert client._bucket.write.await_args.kwargs["labels"] == {"machine_id": "first"}


@pytest.mark.parametrize("raw", [
    b"not json",
    json.dumps({"data": {"header": {}, "command": {}}}).encode(),  # legacy wrapper
    json.dumps({"header": {"machine_id": "first"}}).encode(),
    json.dumps(["x"]).encode(),
])
async def test_invalid_envelope_is_dropped_and_terminated(raw):
    service = make_service()
    msg = js_msg("puda.first.cmd.response.queue", raw)
    await service._on_response(msg)
    service.db.write.assert_not_awaited()
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_store_failure_naks_for_redelivery():
    service = make_service()
    service.db.write.side_effect = RuntimeError("reductstore down")
    msg = js_msg("puda.first.cmd.response.queue", envelope(response={"status": "success"}))
    await service._on_response(msg)
    msg.nak.assert_awaited_once()


async def test_finish_never_replies_to_core_messages():
    service = make_service()
    msg = SimpleNamespace(reply="_INBOX.cli.1", ack=AsyncMock(), nak=AsyncMock(), term=AsyncMock())
    for action in ("ack", "nak", "term"):
        await service._finish(msg, action)
    msg.ack.assert_not_awaited(); msg.nak.assert_not_awaited(); msg.term.assert_not_awaited()


# --- telemetry -------------------------------------------------------------------


async def test_health_uses_wrapper():
    service = make_service()
    raw = json.dumps({"timestamp": "2026-07-07T09:41:42Z", "data": {"cpu": 6, "mem": 40, "temp": None}}).encode()
    await service._on_telemetry(core_msg("puda.first.tlm.health", raw))
    entry, stored, timestamp, labels = service.db.write.await_args.args
    assert entry == "telemetry" and stored == raw
    assert timestamp.isoformat() == "2026-07-07T09:41:42+00:00"
    assert labels == {"machine_id": "first", "subject": "puda.first.tlm.health", "cpu": 6, "mem": 40}


async def test_telemetry_stream_entry_per_machine_and_stream():
    service = make_service()
    raw = json.dumps({"timestamp": "2026-07-07T09:41:42.123456789Z", "data": {"x": 1.5}}).encode()
    await service._on_telemetry_stream(core_msg("puda.esp32-pump-1.tlm.stream.pos", raw))
    entry, stored, timestamp, labels = service.db.write.await_args.args
    assert entry == "stream__esp32-pump-1__pos" and stored == raw
    assert timestamp.microsecond == 123456
    assert labels == {"machine_id": "esp32-pump-1", "stream": "pos", "subject": "puda.esp32-pump-1.tlm.stream.pos"}


@pytest.mark.parametrize("subject,payload", [
    ("puda.first.tlm.health", {"cpu": 5, "mem": 1, "timestamp": "2026-07-07T09:41:42Z"}),  # legacy flat
    ("puda.first.tlm.health", {"timestamp": "2026-07-07T09:41:42Z", "data": 5}),
    ("puda.first.tlm.health", {"data": {"cpu": 1}}),
    ("puda.first.tlm.stream.pos", {"x": 1}),
    ("puda.first.tlm.stream.a.b", {"timestamp": "2026-07-07T09:41:42Z", "data": {}}),
])
async def test_telemetry_without_wrapper_is_dropped(subject, payload):
    service = make_service()
    handler = service._on_telemetry if subject.endswith("health") else service._on_telemetry_stream
    await handler(core_msg(subject, json.dumps(payload).encode()))
    service.db.write.assert_not_awaited()


# --- stream checks ------------------------------------------------------------------


def stream_info(retention=None, max_age=None, storage=StorageType.FILE, subjects=None):
    def info(name):
        spec = main.STREAM_CONFIGS[name]
        return SimpleNamespace(config=StreamConfig(
            name=name, subjects=subjects or spec.subjects, retention=retention or spec.retention,
            storage=storage, max_age=float(spec.max_age if max_age is None else max_age),
        ))
    return info


def js_mock(info):
    js = MagicMock()
    js.stream_info = AsyncMock(side_effect=info)
    js.add_stream = AsyncMock()
    js.update_stream = AsyncMock()
    js.delete_stream = AsyncMock()
    return js


async def test_existing_streams_are_never_modified(caplog):
    service = make_service()
    service.js = js_mock(stream_info(max_age=0.0, storage=StorageType.MEMORY))
    service.ensure_consumer = AsyncMock()
    await service.ensure_streams()
    service.js.add_stream.assert_not_awaited()
    service.js.update_stream.assert_not_awaited()
    service.js.delete_stream.assert_not_awaited()
    assert "leaving it unchanged" in caplog.text
    assert service.ensure_consumer.await_count == 4


async def test_matching_streams_log_no_mismatch(caplog):
    service = make_service()
    service.js = js_mock(stream_info())
    service.ensure_consumer = AsyncMock()
    await service.ensure_streams()
    service.js.add_stream.assert_not_awaited()
    assert "leaving it unchanged" not in caplog.text
    service.ensure_consumer.assert_any_await("ENTITY_EVENTS", "puda.entity.*")
    service.ensure_consumer.assert_any_await("RUN_EVENTS", "puda.run.*")


async def test_missing_stream_created_with_spec_settings(caplog):
    service = make_service()
    def missing(name):
        raise NotFoundError()
    service.js = js_mock(missing)
    service.ensure_consumer = AsyncMock()
    await service.ensure_streams()
    configs = {c.kwargs["config"].name: c.kwargs["config"] for c in service.js.add_stream.await_args_list}
    assert set(configs) == {"RESPONSE_QUEUE", "RESPONSE_IMMEDIATE", "ENTITY_EVENTS", "RUN_EVENTS"}
    for name in ("RESPONSE_QUEUE", "RESPONSE_IMMEDIATE"):
        cfg = configs[name]
        assert cfg.subjects == [main.STREAMS[name]]
        assert cfg.retention == RetentionPolicy.INTEREST and cfg.storage == StorageType.FILE
        assert cfg.max_age == 86400
    # Same settings as infra/nats/jetstream/streams/ENTITY_EVENTS.json.
    for name in ("ENTITY_EVENTS", "RUN_EVENTS"):
        spec = json.loads((REPO / f"infra/nats/jetstream/streams/{name}.json").read_text())
        cfg = configs[name].as_dict()
        for key in ("name", "subjects", "retention", "max_age", "storage", "duplicate_window"):
            assert cfg[key] == spec[key], (name, key)
    assert "unprovisioned" in caplog.text
    service.js.update_stream.assert_not_awaited()


async def test_workqueue_stream_is_refused():
    service = make_service()
    service.js = js_mock(stream_info(retention=RetentionPolicy.WORK_QUEUE))
    service.ensure_consumer = AsyncMock()
    with pytest.raises(ValueError, match="workqueue"):
        await service.ensure_streams()
    service.js.update_stream.assert_not_awaited()


async def test_durable_consumer_created_when_missing():
    service = make_service()
    service.js = MagicMock()
    service.js.consumer_info = AsyncMock(side_effect=NotFoundError())
    service.js.add_consumer = AsyncMock(side_effect=lambda stream, config: SimpleNamespace(config=config))
    config = await service.ensure_consumer("RESPONSE_QUEUE", "puda.*.cmd.response.queue")
    assert config.durable_name == config.deliver_group == "reductstore_logger_resp_queue"
    assert config.filter_subject == "puda.*.cmd.response.queue"
    assert config.ack_policy == AckPolicy.EXPLICIT and config.deliver_subject


async def test_incompatible_consumer_is_an_error():
    service = make_service()
    service.js = MagicMock()
    service.js.consumer_info = AsyncMock(return_value=SimpleNamespace(config=ConsumerConfig(
        durable_name="reductstore_logger_resp_queue", filter_subject="puda.>", ack_policy=AckPolicy.EXPLICIT)))
    service.js.add_consumer = AsyncMock()
    with pytest.raises(ValueError, match="Incompatible"):
        await service.ensure_consumer("RESPONSE_QUEUE", "puda.*.cmd.response.queue")
    service.js.add_consumer.assert_not_awaited()


async def test_entity_consumer_created_when_missing():
    service = make_service()
    service.js = MagicMock()
    service.js.consumer_info = AsyncMock(side_effect=NotFoundError())
    service.js.add_consumer = AsyncMock(side_effect=lambda stream, config: SimpleNamespace(config=config))
    config = await service.ensure_consumer("ENTITY_EVENTS", "puda.entity.*")
    assert config.durable_name == config.deliver_group == "reductstore_logger_entity_events"
    assert config.deliver_subject == "reductstore_logger.deliver.entity_events"
    assert config.filter_subject == "puda.entity.*" and config.ack_policy == AckPolicy.EXPLICIT


# --- entity events (§12.1) ------------------------------------------------------------


def example(name):
    return json.loads((EXAMPLES / name).read_text())


def entity_msg(subject, payload):
    return js_msg(subject, json.dumps(payload).encode(), reply="$JS.ACK.ENTITY_EVENTS.c.1.1.1.1.0")


@pytest.mark.parametrize("name", ["entity-link.json", "entity-link-edge.json", "entity-link-retract.json"])
async def test_link_examples_stored_and_acked(name):
    service = make_service()
    payload = example(name)
    msg = entity_msg("puda.entity.link", payload)
    await service._on_entity_event(msg)
    entry, stored, timestamp, labels, key = service.db.write_once.await_args.args
    assert entry == "entity_links" and json.loads(stored) == payload and key == ("link_id",)
    assert timestamp == main.parse_iso_timestamp(payload["linked_at"])
    assert labels == {k: payload[k] for k in ("link_id", "entity_id", "role", "run_id", "source",
                                               "machine_id", "command_id", "retracts")}
    msg.ack.assert_awaited_once()


async def test_link_timestamp_uses_microseconds():
    from reduct_client import to_microseconds
    timestamp, _ = main.link_labels(example("entity-link.json"))  # .123456789Z
    assert to_microseconds(timestamp) == 1796292001123456


async def test_entity_example_stored_and_acked():
    service = make_service()
    payload = example("entity.json")
    msg = entity_msg("puda.entity.add", payload)
    await service._on_entity_event(msg)
    entry, stored, timestamp, labels, key = service.db.write_once.await_args.args
    assert entry == "entities" and json.loads(stored) == payload and key == ("entity_id", "version")
    assert timestamp == dt.datetime(2026, 12, 3, 9, tzinfo=dt.timezone.utc)
    assert labels == {"entity_id": "puda:ENG-88231", "version": 1, "kind": "engine"}
    msg.ack.assert_awaited_once()


async def test_duplicate_entity_event_is_acked():
    service = make_service()
    service.db.write_once.return_value = False  # already stored
    msg = entity_msg("puda.entity.link", example("entity-link.json"))
    await service._on_entity_event(msg)
    msg.ack.assert_awaited_once()
    msg.term.assert_not_awaited(); msg.nak.assert_not_awaited()


async def test_entity_store_failure_naks():
    service = make_service()
    service.db.write_once.side_effect = RuntimeError("reductstore down")
    msg = entity_msg("puda.entity.add", example("entity.json"))
    await service._on_entity_event(msg)
    msg.nak.assert_awaited_once()
    msg.ack.assert_not_awaited()


def link(**changes):
    payload = example("entity-link.json")
    payload.update(changes)
    return payload


def entity(**changes):
    payload = example("entity.json")
    payload.update(changes)
    return payload


def without(payload, key):
    payload.pop(key)
    return payload


@pytest.mark.parametrize("subject,payload", [
    ("puda.entity.link", ["x"]),
    ("puda.entity.link", without(link(), "retracts")),
    ("puda.entity.link", without(link(), "username")),
    ("puda.entity.link", link(link_id="0193A8F2-7C4E-7B3A-9D1E-5F2A8C6B4E10")),
    ("puda.entity.link", link(linked_at="2026-12-03T10:00:01+00:00")),
    ("puda.entity.link", link(linked_at="2026-12-03T10:00:01.1234567890Z")),
    ("puda.entity.link", link(linked_at="2026-13-03T10:00:01Z")),
    ("puda.entity.link", link(entity_id="S-0412")),
    ("puda.entity.link", link(entity_id="Puda:S-0412")),
    ("puda.entity.link", link(entity_id="puda:has space")),
    ("puda.entity.link", link(entity_id="puda:" + "x" * 129)),
    ("puda.entity.link", link(role="consumed")),
    ("puda.entity.link", link(source="grafana")),
    ("puda.entity.link", link(run_id="")),
    ("puda.entity.link", link(run_id=None)),
    ("puda.entity.link", link(machine_id="bad.id")),
    ("puda.entity.link", link(command_id="has space")),
    ("puda.entity.link", link(username=7)),
    ("puda.entity.link", link(retracts="not-a-uuid")),
    ("puda.entity.add", entity(entity_id="lims:S-1")),
    ("puda.entity.add", entity(version=0)),
    ("puda.entity.add", entity(version=True)),
    ("puda.entity.add", entity(version="1")),
    ("puda.entity.add", entity(kind="")),
    ("puda.entity.add", entity(label="x" * 257)),
    ("puda.entity.add", entity(attributes=None)),
    ("puda.entity.add", entity(created_at="yesterday")),
    ("puda.entity.add", without(entity(), "label")),
    ("puda.entity.other", link()),
])
async def test_invalid_entity_event_is_terminated(subject, payload):
    service = make_service()
    msg = entity_msg(subject, payload)
    await service._on_entity_event(msg)
    service.db.write_once.assert_not_awaited()
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()


async def test_link_without_optional_scope_omits_labels():
    from reduct_client import string_labels
    _, labels = main.link_labels(link(machine_id=None, command_id=None, retracts=None))
    assert set(string_labels(labels)) == {"link_id", "entity_id", "role", "run_id", "source"}


async def test_entity_event_e2e_uses_subject_as_aad(keyed_env):
    service = make_service(main.Config.from_env())
    service.sync_keyring = AsyncMock()
    plain = json.dumps(example("entity-link.json")).encode()
    sealed = e2e.Context(str(keyed_env)).seal("puda.entity.link", plain)
    msg = js_msg("puda.entity.link", sealed)
    await service._on_entity_event(msg)
    assert service.db.write_once.await_args.args[1] == plain
    msg.ack.assert_awaited_once()

    service.db.write_once.reset_mock()
    msg = js_msg("puda.entity.add", sealed)  # wrong subject -> wrong AAD, sealed frame -> nak
    await service._on_entity_event(msg)
    service.db.write_once.assert_not_awaited()
    msg.nak.assert_awaited_once()


# --- ReductClient.write_once ------------------------------------------------------------


def reduct_error(status):
    from reduct import ReductError
    return ReductError(status, "conflict")


def bucket_with(existing):
    """Fake bucket: `existing` maps timestamp -> labels; writes add to it."""
    from contextlib import asynccontextmanager

    async def write(entry, data, timestamp, labels, content_type):
        if timestamp in existing:
            raise reduct_error(409)
        existing[timestamp] = labels

    @asynccontextmanager
    async def read(entry, timestamp, head):
        assert head
        yield SimpleNamespace(labels=existing[timestamp])

    return SimpleNamespace(write=AsyncMock(side_effect=write), read=read)


TS = dt.datetime(2026, 12, 3, 10, 0, 1, 123456, tzinfo=dt.timezone.utc)
TS_US = 1796292001123456


async def test_write_once_stores_at_event_timestamp():
    from reduct_client import ReductClient
    client = ReductClient("http://unused", "t", "b")
    existing = {}
    client._bucket = bucket_with(existing)
    client._last_ts["entity_links"] = TS_US + 50  # no monotonic bump
    assert await client.write_once("entity_links", b"{}", TS, {"link_id": "a", "retracts": None}, ("link_id",))
    assert existing == {TS_US: {"link_id": "a"}}


async def test_write_once_redelivery_is_duplicate():
    from reduct_client import ReductClient
    client = ReductClient("http://unused", "t", "b")
    existing = {TS_US: {"link_id": "a"}}
    client._bucket = bucket_with(existing)
    assert not await client.write_once("entity_links", b"{}", TS, {"link_id": "a"}, ("link_id",))
    assert client._bucket.write.await_count == 1 and existing == {TS_US: {"link_id": "a"}}


async def test_write_once_same_microsecond_other_event_bumps():
    from reduct_client import ReductClient
    client = ReductClient("http://unused", "t", "b")
    existing = {TS_US: {"link_id": "a"}}
    client._bucket = bucket_with(existing)
    assert await client.write_once("entity_links", b"{}", TS, {"link_id": "b"}, ("link_id",))
    assert existing[TS_US + 1] == {"link_id": "b"}
    # Redelivery of b walks past a and finds itself.
    assert not await client.write_once("entity_links", b"{}", TS, {"link_id": "b"}, ("link_id",))
    assert len(existing) == 2


async def test_write_once_compares_all_key_labels():
    from reduct_client import ReductClient
    client = ReductClient("http://unused", "t", "b")
    existing = {TS_US: {"entity_id": "puda:A", "version": "1"}}
    client._bucket = bucket_with(existing)
    key = ("entity_id", "version")
    assert await client.write_once("entities", b"{}", TS, {"entity_id": "puda:A", "version": 2}, key)
    assert not await client.write_once("entities", b"{}", TS, {"entity_id": "puda:A", "version": 1}, key)
    assert existing[TS_US + 1] == {"entity_id": "puda:A", "version": "2"}


async def test_write_once_other_errors_propagate():
    from reduct_client import ReductClient
    client = ReductClient("http://unused", "t", "b")
    client._bucket = SimpleNamespace(write=AsyncMock(side_effect=reduct_error(500)))
    with pytest.raises(Exception):
        await client.write_once("entities", b"{}", TS, {"entity_id": "puda:A"}, ("entity_id",))


async def test_close_with_real_client_does_not_raise():
    from reduct import Client
    from reduct_client import ReductClient
    client = ReductClient("http://unused", "t", "b")
    client._client = Client("http://unused", api_token="t")
    await client.close()
    assert client._client is None


# --- E2E config -----------------------------------------------------------------------


def write_ca(path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


@pytest.fixture
def keyed_env(tmp_path, monkeypatch):
    ca, key = tmp_path / "ca.pem", tmp_path / "e2e.key"
    write_ca(ca)
    key.write_text("encrypt=" + base64.b64encode(os.urandom(32)).decode() + "\n")
    key.chmod(0o600)
    monkeypatch.setenv("NATS_SERVERS", "tls://127.0.0.1:14222,tls://127.0.0.1:14223")
    monkeypatch.setenv("PUDA_NATS_CA", str(ca))
    monkeypatch.setenv("PUDA_E2E_KEY_FILE", str(key))
    return key


def test_plaintext_config_when_both_unset(monkeypatch):
    monkeypatch.setenv("NATS_SERVERS", "nats://a:4222, nats://b:4222")
    monkeypatch.delenv("PUDA_NATS_CA", raising=False)
    monkeypatch.delenv("PUDA_E2E_KEY_FILE", raising=False)
    config = main.Config.from_env()
    assert config.servers == ["nats://a:4222", "nats://b:4222"]
    assert not config.encrypted and not config.context.enabled() and config.connect_options == {}


def test_e2e_config(keyed_env):
    config = main.Config.from_env()
    assert config.encrypted and config.context.enabled()
    assert "tls" in config.connect_options


@pytest.mark.parametrize("env", [
    {"NATS_SERVERS": "nats://a:4222", "PUDA_NATS_CA": "/tmp/ca.pem"},
    {"NATS_SERVERS": "nats://a:4222", "PUDA_E2E_KEY_FILE": "/tmp/e2e.key"},
    {"NATS_SERVERS": "tls://a:4222"},
    {"NATS_SERVERS": ""},
])
def test_config_errors(monkeypatch, env):
    for name in ("NATS_SERVERS", "PUDA_NATS_CA", "PUDA_E2E_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        main.Config.from_env()


def test_keyed_config_rejects_nats_scheme(keyed_env, monkeypatch):
    monkeypatch.setenv("NATS_SERVERS", "tls://a:4222,nats://b:4222")
    with pytest.raises(ValueError, match="tls://"):
        main.Config.from_env()


async def test_e2e_opens_sealed_and_refuses_plaintext(keyed_env):
    config = main.Config.from_env()
    service = make_service(config)
    service.sync_keyring = AsyncMock()
    subject = "puda.first.cmd.response.queue"
    plain = envelope(response={"status": "success"})
    sealed = e2e.Context(str(keyed_env)).seal(subject, plain)

    msg = js_msg(subject, sealed)
    await service._on_response(msg)
    entry, stored, _, labels = service.db.write.await_args.args
    assert stored == plain and labels["protocol_version"] == "1.0"
    msg.ack.assert_awaited_once()

    service.db.write.reset_mock()
    msg = js_msg(subject, plain)
    await service._on_response(msg)
    service.db.write.assert_not_awaited()
    msg.term.assert_awaited_once()


async def test_plaintext_mode_rejects_sealed_frames(keyed_env):
    service = make_service()
    subject = "puda.first.tlm.health"
    raw = json.dumps({"timestamp": "2026-07-07T09:41:42Z", "data": {"cpu": 1}}).encode()
    await service._on_telemetry(core_msg(subject, e2e.Context(str(keyed_env)).seal(subject, raw)))
    service.db.write.assert_not_awaited()
