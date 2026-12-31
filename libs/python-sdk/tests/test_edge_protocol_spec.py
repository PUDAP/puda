"""Conformance tests against the shared Edge Protocol 1.0 artifacts.

The Go CLI runs the same checks (apps/cli/internal/nats/edge-protocol-spec_test.go)
against docs/edge-protocol/v1.0, so a change that makes either side drift from the
spec fails a test.
"""

import asyncio
import base64
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jsonschema
import pytest
from pydantic import ValidationError

from puda import PROTOCOL_VERSION, e2e
from puda.command import build_command_catalog, command, data, hook, safety
from puda.command_processor import CommandProcessor, _error, _ok
from puda.command_service import CommandService
from puda.edge_nats_client import EdgeNatsClient
from puda.host_addresses import HostAddresses
from puda.host_health import read_host_health
from puda.models import (
    CommandRequest,
    CommandResponseCode,
    MessageHeader,
    MessageType,
    NATSMessage,
    _get_current_timestamp,
)

SPEC = Path(__file__).resolve().parents[3] / "docs" / "edge-protocol" / "v1.0"
VECTORS = json.loads((SPEC / "vectors" / "e2e-vectors.json").read_text())


def schema(name: str) -> dict:
    return json.loads((SPEC / "schemas" / f"{name}.schema.json").read_text())


def validate(name: str, payload, definition: str | None = None) -> None:
    """Validate against a spec schema, or against one of its ``$defs``."""
    spec = schema(name)
    if definition is not None:
        spec = {"$defs": spec["$defs"], "$ref": f"#/$defs/{definition}"}
    jsonschema.Draft202012Validator(spec).validate(payload)


def examples(*patterns: str) -> list[Path]:
    paths = [path for pattern in patterns for path in sorted((SPEC / "examples").glob(pattern))]
    assert paths, f"no spec examples match {patterns}"
    return paths


def require_preserved(label: str, original: dict, decoded: dict, fields) -> None:
    """A spec field the SDK drops or changes on decode is data the peer sent and lost."""
    for field in fields:
        want = original.get(field)
        if want is None or want == {}:
            continue
        assert decoded.get(field) == want, f"{label}: field {field!r} changed after SDK decode"


@pytest.mark.parametrize("vector", VECTORS["positive"], ids=lambda v: v["name"])
def test_spec_vector_seals_byte_identical_and_opens(vector):
    ring = e2e.Ring(encrypt=base64.b64decode(vector["key_b64"]))
    frame = bytes.fromhex(vector["frame_hex"])
    plaintext = vector["plaintext_utf8"].encode()
    assert e2e._seal(ring, vector["aad"], plaintext, nonce=bytes.fromhex(vector["nonce_hex"])) == frame
    assert e2e._open_payload(ring, vector["aad"], frame) == plaintext


@pytest.mark.parametrize("vector", VECTORS["negative"], ids=lambda v: v["name"])
def test_spec_negative_vector_outcome(vector):
    keys = [base64.b64decode(k) for k in vector["keys_b64"]]
    ring = e2e.Ring(encrypt=keys[0], previous=keys[1] if len(keys) > 1 else None) if keys else None
    data = bytes.fromhex(vector["frame_hex"])
    try:
        plain = e2e._open_payload(ring, vector["aad"], data)
    except e2e.E2EError:
        outcome = "reject"
    else:
        outcome = "accept_as_plaintext" if ring is None and plain == data else "accept"
    assert outcome == vector["expect"]


@pytest.mark.parametrize(
    "path", examples("command-*.json", "response-*.json", "update-*.json"), ids=lambda p: p.name
)
def test_spec_envelope_example_round_trips(path):
    original = json.loads(path.read_text())
    if original["header"]["protocol_version"].split(".")[0] != "1":
        # The edge's refusal echoes the foreign version; the SDK must not accept it.
        with pytest.raises(ValidationError, match="unsupported protocol version"):
            NATSMessage.model_validate(original)
        return
    decoded = json.loads(NATSMessage.model_validate(original).model_dump_json())
    validate("nats-message", decoded)
    envelope = schema("nats-message")["properties"]
    for section in ("header", "command", "response"):
        if original.get(section):
            require_preserved(
                f"{path.name} {section}", original[section], decoded[section], envelope[section]["properties"]
            )


@pytest.mark.parametrize(
    "path", examples("run-start-*.json", "run-note*.json", "run-end-*.json"), ids=lambda p: p.name
)
def test_spec_run_event_example(path):
    # §12.2: the SDK does not publish run events, but loggers written in Python
    # read them, so the examples must validate and carry a verifiable sha256.
    payload = json.loads(path.read_text())
    validate("-".join(path.name.split("-")[:2]).removesuffix(".json"), payload)
    protocol = payload.get("protocol")
    if protocol is not None:
        assert hashlib.sha256(protocol["commands_json"].encode("utf-8")).hexdigest() == protocol["sha256"]


def test_unknown_response_code_from_a_newer_minor_is_accepted():
    # §2: a minor may add response codes; a 1.0 client reads them as errors.
    original = json.loads((SPEC / "examples" / "response-queue-unknown-command.json").read_text())
    original["response"]["code"] = "SOME_NEW_CODE"
    message = NATSMessage.model_validate(original)
    assert message.response is not None and message.response.code == "SOME_NEW_CODE"
    validate("nats-message", json.loads(message.model_dump_json()))


def test_sdk_command_payload_matches_spec():
    service = object.__new__(CommandService)
    for run_id in ("22222222-2222-4333-8444-555555555555", ""):
        request = CommandRequest(name="echo", params={"message": "hi"}, step_number=1, machine_id="proto-test")
        message = service._build_command_payload(request, "proto-test", run_id, "user", "puda")
        validate("nats-message", json.loads(message.model_dump_json()))


@pytest.mark.parametrize(
    "response",
    [_ok(), _error(CommandResponseCode.EXECUTION_LOCKED, "busy", {"running": "echo"})],
    ids=["success", "error"],
)
def test_sdk_response_to_spec_command_matches_spec(response):
    processor = SimpleNamespace(_client=SimpleNamespace(encryption=e2e.Context()))
    msg = SimpleNamespace(subject="puda.proto-test.cmd.queue", data=(SPEC / "examples" / "command-queue.json").read_bytes())
    text = CommandProcessor._response_text(processor, msg, response)  # type: ignore[arg-type]
    assert text is not None
    validate("nats-message", json.loads(text))


def test_sdk_pong_matches_spec(tmp_path):
    key_file = tmp_path / "e2e.key"
    key_file.write_text("encrypt=" + base64.b64encode(bytes([0x11]) * 32).decode() + "\n")
    with patch("puda.edge_nats_client.discover_host_addresses", return_value=HostAddresses()):
        for kwargs in ({}, {"e2e_key_file": str(key_file)}):
            client = EdgeNatsClient(["nats://localhost:4222"], "proto-test", "Spec test edge", **kwargs)
            client.set_runtime_status_handler(lambda: "idle")
            validate("pong", asyncio.run(client._pong_payload()))


class _Driver:
    @command
    def move_to(self, x_mm: float, y_mm: float = 0.0) -> dict:
        """Move the head."""
        return {}

    @command
    @safety(summary="Collision risk if the deck is occupied.")
    def home(self) -> None:
        """Home all axes."""

    @command
    @safety(summary="Heats the plate.", hazards=["thermal"], requires="Clamp closed.",
            forbidden_when="Lid open.", confirm=True)
    @data(summary="Plate temperature log.", format="csv", uses=["Thermal profile"])
    def heat(self, celsius: float) -> dict:
        """Heat the plate."""
        return {}

    @command
    @data(summary="Top-down image of the deck.", stream="deck{slot}")
    def capture(self, slot: int) -> dict:
        """Capture an image."""
        return {}

    @hook
    def pause(self) -> None:
        pass


def test_sdk_catalog_matches_spec():
    text, catalog = build_command_catalog(_Driver())
    validate("machine-commands", {"commands": text, "catalog": catalog, "hooks": ["pause"]})
    by_name = {entry["name"]: entry for entry in catalog}
    assert by_name["home"]["safety"] == {
        "summary": "Collision risk if the deck is occupied.", "hazards": [], "requires": None,
        "forbidden_when": None, "confirm": False,
    }
    assert by_name["heat"]["safety"] == {
        "summary": "Heats the plate.", "hazards": ["thermal"], "requires": "Clamp closed.",
        "forbidden_when": "Lid open.", "confirm": True,
    }
    assert by_name["heat"]["data"] == {
        "summary": "Plate temperature log.", "format": "csv", "uses": ["Thermal profile"], "stream": None,
    }
    assert by_name["capture"]["data"] == {
        "summary": "Top-down image of the deck.", "format": None, "uses": [], "stream": "deck{slot}",
    }
    assert by_name["move_to"]["safety"] is None and by_name["move_to"]["data"] is None


def test_sdk_telemetry_matches_spec():
    client = EdgeNatsClient(["nats://127.0.0.1:14222"], "test-1")
    client.nc = AsyncMock()
    values = {"timestamp": "sensor timestamp", "data": {"x": [1, None]}, "status": None}
    original = json.loads(json.dumps(values))

    async def publish():
        await client.publish_health(read_host_health())
        assert await client.publish_tlm_stream("position", values)
        assert await client.publish_heartbeat()

    asyncio.run(publish())
    sent = {call.kwargs["subject"]: json.loads(client.encryption.open_payload(
        call.kwargs["subject"], call.kwargs["payload"])) for call in client.nc.publish.await_args_list}
    health = sent["puda.test-1.tlm.health"]
    validate("telemetry", health, "health")
    assert set(health["data"]) == {"cpu", "mem", "temp"}
    stream = sent["puda.test-1.tlm.stream.position"]
    validate("telemetry", stream, "sample")
    assert stream["data"] == original  # wrapped once, caller's own keys kept inside
    validate("telemetry", sent["puda.test-1.tlm.heartbeat"], "heartbeat")
    assert values == original  # the caller's dict is not mutated


def test_sdk_state_put_matches_spec():
    client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
    puts = []

    class KV:
        async def put(self, key, value):
            puts.append(json.loads(value))

    async def publish():
        client.kv_state = KV()
        client.commands._running = [{"run_id": "r", "step_number": 3, "name": "home", "params": {"axis": "x"}, "command_id": "id-5",
                                    "started_at": "2026-12-31T00:00:00.000000000Z", "started": 0.0, "stopped_by": None}]
        await client.publish_state({"state": "busy", "run_id": "r"})
        client.commands._running = []
        await client.publish_state({"state": "idle", "run_id": None})

    asyncio.run(publish())
    for put in puts:
        validate("machine-state", put)
    assert puts[0]["running"] == [
        {"name": "home", "params": {"axis": "x"}, "step_number": 3, "run_id": "r", "command_id": "id-5",
         "started_at": "2026-12-31T00:00:00.000000000Z"}]
    assert "running" not in puts[1]


def test_spec_shaped_keyring_record_is_adopted(tmp_path):
    old, new = bytes([1]) * 32, bytes([3]) * 32
    key_file = tmp_path / "e2e.key"
    key_file.write_text("encrypt=" + base64.b64encode(old).decode() + "\n")
    record = {"new_key": base64.b64encode(new).decode(), "old_key": base64.b64encode(old).decode(),
              "encrypt_kid": e2e.kid_hex(e2e.kid_for(new))}
    validate("keyring-record", record)
    client = EdgeNatsClient(["nats://localhost:4222"], "proto-test", e2e_key_file=str(key_file))
    assert client.encryption.adopt_record(json.dumps(record).encode())
    assert client.encryption.current().encrypt == new


@pytest.mark.parametrize(
    "version, accepted",
    [(v, True) for v in ("1.0", "1.7", "1.12", PROTOCOL_VERSION)]
    + [(v, False) for v in (None, "2.0", "0.9", "1", "1.0.0", "v1.0", "1.x", "x", "")],
)
def test_protocol_version_accept_reject(version, accepted):
    # §2: same major is accepted; anything else (or the pre-1.0 "version" field) is not.
    fields = {"message_type": MessageType.COMMAND, "user_id": "u", "username": "n", "machine_id": "m"}
    fields.update({"version": "1.0"} if version is None else {"protocol_version": version})
    if accepted:
        assert MessageHeader(**fields).protocol_version == version
    else:
        with pytest.raises(ValidationError):
            MessageHeader(**fields)


def test_timestamps_carry_nanoseconds():
    # §4.3: messages from one second still differ.
    first, second = _get_current_timestamp(), _get_current_timestamp()
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z", first)
    assert first != second
