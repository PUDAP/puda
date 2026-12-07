import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from subscriber import STREAMS, Config, Subscriber, timestamp_ns, to_line


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (
        "NATS_SERVERS",
        "PUDA_NATS_CA",
        "PUDA_E2E_KEY_FILE",
        "JS_MAX_ACK_PENDING",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def command():
    return {
        "header": {
            "protocol_version": "1.0",
            "machine_id": "first",
            "timestamp": "2026-07-07T09:41:42Z",
            "username": "user",
            "run_id": "run-1",
            "user_id": "user-1",
        },
        "command": {"name": "home", "step_number": 1},
        "response": {
            "status": "success",
            "code": 200,
            "message": 'done "ok"',
            "completed_at": "2026-07-07T09:41:43Z",
        },
    }


def test_plaintext_config(monkeypatch):
    monkeypatch.setenv("NATS_SERVERS", " nats://one:4222, ,nats://two:4222 ")
    monkeypatch.setenv("PUDA_NATS_CA", " ")
    monkeypatch.setenv("PUDA_E2E_KEY_FILE", "")
    config = Config.from_env()
    assert not config.encrypted
    assert config.servers == ["nats://one:4222", "nats://two:4222"]
    assert config.connect_options == {}
    assert not config.context.enabled()


@pytest.mark.parametrize("variable", ["PUDA_NATS_CA", "PUDA_E2E_KEY_FILE"])
def test_partial_config_rejected(monkeypatch, variable):
    monkeypatch.setenv("NATS_SERVERS", "nats://one:4222")
    monkeypatch.setenv(variable, "/missing")
    with pytest.raises(ValueError, match="Set both"):
        Config.from_env()


@pytest.mark.parametrize(
    "servers", ["", "tls://one:4222", "nats://one:4222,tls://two:4222"]
)
def test_plaintext_invalid_servers(monkeypatch, servers):
    monkeypatch.setenv("NATS_SERVERS", servers)
    with pytest.raises(ValueError):
        Config.from_env()


@pytest.mark.parametrize(
    "key_text", ["", "encrypt=not-a-key", "encrypt=TOP_SECRET_BAD_KEY"]
)
def test_bad_key_rejected_without_leak(monkeypatch, tmp_path, key_text):
    ca, key = tmp_path / "ca.pem", tmp_path / "e2e.key"
    ca.write_text("placeholder")
    key.write_text(key_text)
    monkeypatch.setenv("NATS_SERVERS", "tls://localhost:4222")
    monkeypatch.setenv("PUDA_NATS_CA", str(ca))
    monkeypatch.setenv("PUDA_E2E_KEY_FILE", str(key))
    with pytest.raises(ValueError, match="valid encrypt key") as error:
        Config.from_env()
    assert "TOP_SECRET" not in str(error.value)


def test_e2ee_config_requires_files_and_tls(monkeypatch, tmp_path):
    monkeypatch.setenv("NATS_SERVERS", "tls://localhost:4222")
    monkeypatch.setenv("PUDA_NATS_CA", str(tmp_path / "missing"))
    monkeypatch.setenv("PUDA_E2E_KEY_FILE", str(tmp_path / "missing-key"))
    with pytest.raises(ValueError, match="existing files"):
        Config.from_env()
    monkeypatch.setenv("NATS_SERVERS", "nats://localhost:4222")
    with pytest.raises(ValueError, match="tls://"):
        Config.from_env()


def test_e2ee_valid_key_bad_ca(monkeypatch, tmp_path):
    ca, key = tmp_path / "ca.pem", tmp_path / "e2e.key"
    ca.write_text("invalid certificate")
    key.write_text("encrypt=" + base64.b64encode(b"a" * 32).decode())
    monkeypatch.setenv("NATS_SERVERS", "tls://localhost:4222")
    monkeypatch.setenv("PUDA_NATS_CA", str(ca))
    monkeypatch.setenv("PUDA_E2E_KEY_FILE", str(key))
    with pytest.raises(ValueError, match="TLS CA"):
        Config.from_env()


def test_command_schema(command):
    line = to_line("puda.first.cmd.queue", json.dumps(command).encode())
    assert line == (
        "commands,cmd_name=home,machine_id=first,msg_type=command,"
        "protocol_version=1.0,run_id=run-1,status=sent,subject=puda.first.cmd.queue,"
        "topic=queue,username=user "
        'step_number=1i,user_id="user-1" 1783417302000000000'
    )


def test_response_schema(command):
    line = to_line("puda.first.cmd.response.immediate", json.dumps(command).encode())
    assert "msg_type=response" in line
    assert "topic=response.immediate" in line
    assert 'response_code="200"' in line
    assert 'response_message="done \\"ok\\""' in line
    assert "status=success" in line


def tlm(data, timestamp="2026-07-07T09:41:42.123456789Z"):
    return json.dumps({"timestamp": timestamp, "data": data}).encode()


def test_health_scalars_and_nanosecond_time():
    line = to_line("puda.first.tlm.health", tlm({"cpu": 6.0}))
    assert line.startswith(
        "telemetry,machine_id=first,subject=puda.first.tlm.health cpu=6.0 "
    )
    assert "data=" not in line
    assert line.endswith("1783417302123456789")
    assert timestamp_ns("2026-07-07T17:41:42.123456789+08:00") == 1783417302123456789


def test_escaping_and_null_fields(command):
    command["command"]["name"] = "move = x,y"
    command["header"]["username"] = "ACME\\user"
    command["response"]["message"] = "line1\nline2\\end"
    command["response"]["code"] = None
    line = to_line("puda.first.cmd.response.queue", json.dumps(command).encode())
    assert "cmd_name=move\\ \\=\\ x\\,y" in line
    assert "\n" not in line
    assert "response_code=" not in line
    assert "username=ACME\\\\user " in line


def test_command_context_tag_escaping(command):
    command["header"]["run_id"] = "run = 1,2"
    command["header"]["username"] = "test user"
    line = to_line("puda.first.cmd.queue", json.dumps(command).encode())
    assert "run_id=run\\ \\=\\ 1\\,2" in line
    assert "username=test\\ user " in line


def test_health_scalars_status_and_fallback():
    line = to_line(
        "puda.first.tlm.health",
        tlm({"cpu": 2, "mem": 4, "temp": None, "connected": True, "status": "ok"}),
    )
    assert "cpu=2.0,mem=4.0" in line
    assert "connected=" not in line
    assert "status=ok" in line
    assert "temp=" not in line
    assert "data=" in to_line("puda.first.tlm.health", tlm({"custom": 42}))


def stream_data(line):
    fields = line.split(" ", 1)[1].rsplit(" ", 1)[0]
    assert fields.startswith("data=")
    return json.loads(json.loads(fields.removeprefix("data=")))


def test_driver_stream_json():
    payload = {
        "x": 1,
        "y": 2.5,
        "ready": True,
        "unit": "mm",
        "missing": None,
        "axes": [1, 2],
        "meta": {"mode": "xyz"},
        "mass g,raw=": 3,
        "label": 'quoted "text"\nnext\\line µ',
    }
    line = to_line("puda.first.tlm.stream.pos", tlm(payload))
    assert line.startswith("telemetry_stream,machine_id=first,stream=pos,")
    assert stream_data(line) == payload
    assert "\n" not in line
    assert line.endswith("1783417302123456789")


def test_response_data_fallback(command):
    command["response"]["message"] = ""
    command["response"]["data"] = {"result": 42}
    line = to_line("puda.first.cmd.response.queue", json.dumps(command).encode())
    assert 'response_message="{\\"result\\":42}"' in line
    assert "response_data=" not in line


def message(payload):
    return SimpleNamespace(
        subject="puda.first.cmd.response.queue",
        data=payload,
        ack=AsyncMock(),
        nak=AsyncMock(),
        term=AsyncMock(),
    )


async def test_ack_only_after_stdout(command):
    subscriber = Subscriber(Config([], False, {}))
    msg = message(json.dumps(command).encode())

    def emit(line):
        msg.ack.assert_not_awaited()

    subscriber.emit = emit
    await subscriber.process(msg, True)
    msg.ack.assert_awaited_once()
    subscriber.emit = Mock(side_effect=BrokenPipeError)
    msg.ack.reset_mock()
    with pytest.raises(BrokenPipeError):
        await subscriber.process(msg, True)
    msg.ack.assert_not_awaited()


INFRA_STREAMS = Path(__file__).resolve().parents[5] / "infra/nats/jetstream/streams"


def test_stream_spec_matches_provisioning():
    for name, config in STREAMS.items():
        spec = json.loads((INFRA_STREAMS / f"{name}.json").read_text())
        expected = config.as_dict()
        for key in ("subjects", "retention", "storage", "max_age", "duplicate_window"):
            if key in spec:
                value = expected[key]
                assert getattr(value, "value", value) == spec[key], (name, key)


EXAMPLES = Path(__file__).resolve().parents[5] / "docs/edge-protocol/v1.0/examples"


def example(name):
    return json.loads((EXAMPLES / f"{name}.json").read_text())


def entity_line(subject, data):
    return to_line(subject, json.dumps(data).encode())


def test_entity_link_line():
    assert entity_line("puda.entity.link", example("entity-link")) == (
        "entity_link,entity_id=puda:S-0412,"
        "link_id=0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e10,role=input,"
        "run_id=7d0c9a7e-3c2b-4b8e-9a51-2f7e6d1c0b44,source=cli "
        'retracts="",username="zhao" 1796292001123456789'
    )


def test_entity_link_edge_and_retraction():
    edge = entity_line("puda.entity.link", example("entity-link-edge"))
    assert ",machine_id=scanner-line2," in edge
    assert " retracts=\"\" " in edge and "username=" not in edge
    data = example("entity-link-retract")
    data["command_id"] = "7f3e2a10-4b5c-4d6e-8f90-a1b2c3d4e5f6"
    line = entity_line("puda.entity.link", data)
    assert 'command_id="7f3e2a10-4b5c-4d6e-8f90-a1b2c3d4e5f6"' in line
    assert 'retracts="0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e10"' in line


def test_entity_link_is_deterministic_and_link_id_keeps_rows_distinct():
    data = example("entity-link")
    first = entity_line("puda.entity.link", data)
    assert entity_line("puda.entity.link", dict(reversed(data.items()))) == first
    data["link_id"] = "0193a8f2-7c4e-7b3a-9d1e-5f2a8c6b4e11"
    other = entity_line("puda.entity.link", data)
    # Same time and context, different link: a different series key.
    assert other.split(" ")[0] != first.split(" ")[0]
    assert other.split(" ")[-1] == first.split(" ")[-1]


def test_entity_line():
    assert entity_line("puda.entity.add", example("entity")) == (
        "entity,entity_id=puda:ENG-88231,kind=engine "
        'attributes="{\\"model\\":\\"EA888\\",\\"displacement_l\\":2.0}",'
        'label="2.0L I4, line 2",username="zhao",version=1i 1796288400000000000'
    )
    data = example("entity") | {"label": None, "username": None, "attributes": {}}
    line = entity_line("puda.entity.add", data)
    assert line.endswith(' attributes="{}",version=1i 1796288400000000000')
