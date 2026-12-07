"""Storage-only normalization; the SDK/NATS wire format stays unchanged."""
import json
from pathlib import Path

import pytest

from storage import to_row, ClickHouse, Config
from test_http import http_server
from test_logger import COMMAND_ID, command
from urllib.parse import parse_qs, urlsplit


def test_check_requires_all_tables(http_server):
    server, records = http_server
    server.body = b"0\n"
    client = ClickHouse(Config([], f"http://127.0.0.1:{server.server_port}", "test", "fake"))
    client.check()
    queries = [parse_qs(urlsplit(path).query)["query"][0] for path, _, _ in records]
    assert len(queries) == 9
    assert "`command_logs`" in queries[0] and "`command_logs`" in queries[1]
    assert "`telemetry`" in queries[2]
    assert "`entity_links`" in queries[3] and "`entities`" in queries[4]
    assert ["`runs`" in queries[5], "`protocols`" in queries[6],
            "`run_notes`" in queries[7], "`run_ends`" in queries[8]] == [True] * 4
    # A pre-1.0 command table without protocol_version fails the check, as does
    # one missing the additive command_id migration.
    assert "count(protocol_version)" in queries[0]
    assert "count(command_id)" in queries[1]


def test_mixed_batch_routes_to_separate_tables(http_server):
    server, records = http_server
    client = ClickHouse(Config([], f"http://127.0.0.1:{server.server_port}", "test", "fake"))
    client.write([
        to_row("puda.robot.cmd.queue", json.dumps(command()).encode()),
        to_row("puda.robot.tlm.health", b'{"timestamp": "2026-07-07T09:41:42Z", "data": {"status": "ready"}}'),
        to_row("puda.robot.cmd.response.immediate", json.dumps(command()).encode()),
    ])
    assert len(records) == 2
    tables = {}
    for path, _, body in records:
        sql = parse_qs(urlsplit(path).query)["query"][0]
        tables[sql] = [json.loads(line) for line in body.splitlines()]
    commands = tables["INSERT INTO `puda`.`command_logs` FORMAT JSONEachRow"]
    telemetry = tables["INSERT INTO `puda`.`telemetry` FORMAT JSONEachRow"]
    assert [row["msg_type"] for row in commands] == ["command", "response"]
    assert [(row["user_id"], row["username"]) for row in commands] == [("user-1", "tester")] * 2
    assert [row["protocol_version"] for row in commands] == ["1.0", "1.0"]
    assert [row["command_id"] for row in commands] == [COMMAND_ID] * 2
    assert not any("cmd_version" in row for row in commands)
    assert not any("stream" in row or "data" in row for row in commands)
    assert len(telemetry) == 1 and json.loads(telemetry[0]["data"]) == {"status": "ready"}


@pytest.mark.parametrize("suffix,kind,stream", [
    ("health", "telemetry", "health"),
    ("stream.position.axes", "telemetry_stream", "position.axes"),
])
def test_telemetry_wrapper_unwraps_data_once(suffix, kind, stream):
    actual = {"timestamp": "measurement time", "data": {"x": [None, 3]}, "status": None,
              "nested": {"values": [1, None, True]}}
    raw = json.dumps({"timestamp": "2026-07-07T11:41:42.123456789+02:00", "data": actual},
                     indent=2).encode()
    row = to_row("puda.robot.tlm." + suffix, raw)
    assert row["stream"] == stream
    assert row["msg_type"] == kind
    assert row["machine_id"] == "robot"
    assert row["event_ns"] == 1783417302123456789
    assert json.loads(row["data"]) == actual
    assert row["raw_json"] == raw.decode()
    assert not {"cpu", "mem", "temp", "run_id", "cmd_name", "status"} & row.keys()


def test_unknown_wrapper_siblings_are_ignored_but_kept_in_raw_json():
    raw = b'{"timestamp":"2026-07-07T09:41:42Z","data":{"x":1},"future":true}'
    row = to_row("puda.robot.tlm.health", raw)
    assert json.loads(row["data"]) == {"x": 1} and row["raw_json"] == raw.decode()


@pytest.mark.parametrize("payload", [
    {"cpu": 1, "status": "ok"},
    {"timestamp": "2026-07-07T09:41:42Z", "cpu": 1},
    {"data": {"x": 1}},
    {"timestamp": None, "data": {"x": 1}},
    {"timestamp": "2026-07-07T09:41:42Z", "data": None},
])
def test_telemetry_without_wrapper_is_invalid(payload):
    with pytest.raises(ValueError):
        to_row("puda.robot.tlm.health", json.dumps(payload).encode())


EXAMPLES = Path(__file__).resolve().parents[5] / "docs/edge-protocol/v1.0/examples"


def example(name):
    return json.loads((EXAMPLES / name).read_text())


@pytest.mark.parametrize("name", ["entity-link.json", "entity-link-edge.json", "entity-link-retract.json"])
def test_entity_link_examples_map_to_entity_links_row(name):
    data = example(name)
    row = to_row("puda.entity.link", json.dumps(data).encode())
    assert row.pop("msg_type") == "entity_link"
    assert row == {
        **{k: "" if v is None else v for k, v in data.items()},
        "linked_at": data["linked_at"].replace("T", " ").rstrip("Z"),
    }


def test_entity_registry_example_maps_to_entities_row():
    data = example("entity.json")
    row = to_row("puda.entity.add", json.dumps(data).encode())
    assert row == {
        "msg_type": "entity", "entity_id": "puda:ENG-88231", "version": 1, "kind": "engine",
        "label": "2.0L I4, line 2", "attributes": '{"model":"EA888","displacement_l":2.0}',
        "username": "zhao", "created_at": "2026-12-03 09:00:00.000000000",
    }
    data.update(label=None, username=None, created_at="2026-12-03T09:00:00Z")
    row = to_row("puda.entity.add", json.dumps(data).encode())
    assert (row["label"], row["username"], row["created_at"]) == ("", "", "2026-12-03 09:00:00.000000000")


@pytest.mark.parametrize("field,value", [
    ("link_id", "0193A8F2-7C4E-7B3A-9D1E-5F2A8C6B4E10"),
    ("link_id", None),
    ("linked_at", "2026-12-03T10:00:01+00:00"),
    ("linked_at", "2026-02-30T10:00:01Z"),
    ("linked_at", "2026-12-03T10:00:01.1234567890Z"),
    ("entity_id", "S-0412"),
    ("entity_id", "Puda:S-0412"),
    ("entity_id", "puda:has space"),
    ("entity_id", "puda:S-0412\n"),
    ("role", "consumed"),
    ("role", None),
    ("run_id", ""),
    ("run_id", None),
    ("machine_id", "bad.machine"),
    ("command_id", ""),
    ("source", "manual"),
    ("username", 1),
    ("retracts", "not-a-uuid"),
])
def test_invalid_entity_link_is_rejected(field, value):
    data = example("entity-link.json")
    data[field] = value
    with pytest.raises(ValueError):
        to_row("puda.entity.link", json.dumps(data).encode())


@pytest.mark.parametrize("field", ["link_id", "machine_id", "retracts"])
def test_entity_link_requires_every_key(field):
    data = example("entity-link.json")
    del data[field]
    with pytest.raises(KeyError):
        to_row("puda.entity.link", json.dumps(data).encode())


@pytest.mark.parametrize("field,value", [
    ("entity_id", "lims:S-0412"),
    ("version", 0),
    ("version", True),
    ("version", 1.0),
    ("version", 2**32),
    ("kind", ""),
    ("kind", "k" * 65),
    ("label", "l" * 257),
    ("attributes", []),
    ("attributes", None),
    ("username", 1),
    ("created_at", "2026-12-03 09:00:00Z"),
])
def test_invalid_entity_registry_event_is_rejected(field, value):
    data = example("entity.json")
    data[field] = value
    with pytest.raises(ValueError):
        to_row("puda.entity.add", json.dumps(data).encode())


def test_entity_rows_route_to_entity_tables_without_msg_type(http_server):
    server, records = http_server
    client = ClickHouse(Config([], f"http://127.0.0.1:{server.server_port}", "test", "fake"))
    client.write([
        to_row("puda.entity.link", json.dumps(example("entity-link.json")).encode()),
        to_row("puda.entity.add", json.dumps(example("entity.json")).encode()),
    ])
    tables = {}
    for path, _, body in records:
        sql = parse_qs(urlsplit(path).query)["query"][0]
        tables[sql] = [json.loads(line) for line in body.splitlines()]
    links = tables["INSERT INTO `puda`.`entity_links` FORMAT JSONEachRow"]
    entities = tables["INSERT INTO `puda`.`entities` FORMAT JSONEachRow"]
    assert [row["link_id"] for row in links] == [example("entity-link.json")["link_id"]]
    assert [row["version"] for row in entities] == [1]
    assert not any("msg_type" in row for row in links + entities)
