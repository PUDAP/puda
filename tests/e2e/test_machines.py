"""Discovery and single commands: the CLI against real SDK edges, plaintext and encrypted.

Folds in the former apps/cli/tests/test_python_sdk_contract.py: the protocol
version advisory, partial and absent machines, the confirmation gate and the
command round trip.
"""
from __future__ import annotations

import json
from importlib.metadata import version

from conftest import wait_until

WARNING = "speaks edge protocol"


def test_discovery(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id

    listed = cli("machine", "list", "--timeout", "500ms")
    assert [x["machine_id"] for x in listed.json["machines"]] == [m], listed
    assert listed.json["machines"][0]["tlm_stream_count"] == 1
    assert WARNING not in listed.err

    info = cli("machine", "info", m).json
    assert (info["responded"], info["failed"]) == (1, 0)
    pong = info["results"][0]
    assert pong["sdk_version"] == version("puda")
    assert pong["protocol_version"].startswith("1.")
    assert pong["run_status"] == "idle"
    assert [s["name"] for s in pong["tlm_streams"]] == ["pos"]
    if e2e.stack.encrypted:
        assert pong["e2e_decrypt_kids"] == [pong["e2e_encrypt_kid"]]
    else:
        assert "e2e_encrypt_kid" not in pong

    commands = cli("machine", "commands", m).json
    assert commands["hooks"] == ["abort", "estop", "pause", "reset", "resume", "shutdown"]
    assert "echo(" in commands["commands"] and "cancel(" not in commands["commands"]
    move_to = cli("machine", "commands", m, "--command", "move_to").json["commands"]
    assert "confirm: true" in move_to and "hazards: collision" in move_to

    data = cli("machine", "data", m).json["data"]
    assert [(d["command"], d["format"], d["stream"]) for d in data] == [
        ("get_position", "json", None), ("record", "json", f"puda.{m}.tlm.stream.ch{{channel}}")]

    state = cli.state(m)
    assert (state["state"], state["run_id"], state["homed"]) == ("idle", None, False)

    health = cli("healthcheck").json
    assert health["status"] == "ok", health
    assert {r["name"]: r["status"] for r in health["puda"]["resources"] if r["required"]} == {
        name: "ok" for name in ("COMMAND_QUEUE", "RESPONSE_QUEUE", "RESPONSE_IMMEDIATE", "ENTITY_EVENTS",
                                "RUN_EVENTS", "MACHINE_STATE", "MACHINE_COMMANDS")}
    assert json.dumps(health["compatibility"]).count('"supported"') >= 1, health["compatibility"]

    # A partial answer fails the command but still reports the machine that answered.
    partial = cli("machine", "info", f"{m},e2e-absent", "--timeout", "300ms", ok=False)
    assert (partial.json["responded"], partial.json["failed"]) == (1, 1)
    absent = cli("machine", "info", "e2e-absent", "--timeout", "300ms", ok=False)
    assert absent.json["failed"] == 1 and WARNING not in absent.err

    edge.stop()
    gone = wait_until(lambda: (r := cli("machine", "list", "--timeout", "300ms")).json["count"] == 0 and r,
                      10, "the stopped edge to leave machine list")
    assert gone.json == {"machines": [], "count": 0}


def test_protocol_version_advisory(e2e) -> None:
    """Edges that do not speak Edge Protocol 1.x get a warning; 1.x does not. Execution is not gated."""
    cli = e2e.cli
    advertised = {"none": True, "2.0": True, "garbage": True, "1.7": False}
    edges = {v: e2e.edge(extra_args=("--protocol-version", v)) for v in advertised}
    for value, warns in advertised.items():
        m = edges[value].machine_id
        info = cli("machine", "info", m)
        assert info.json["responded"] == 1
        assert (f"machine {m} {WARNING}" in info.err) == warns, (value, info.err)
    # machine list warns the same way; the warnings go to stderr, the JSON is unchanged.
    listed = cli("machine", "list", "--timeout", "500ms")
    assert {e.machine_id for e in edges.values()} <= {x["machine_id"] for x in listed.json["machines"]}
    for value, warns in advertised.items():
        assert (f"machine {edges[value].machine_id} {WARNING}" in listed.err) == warns, (value, listed.err)
    m = edges["2.0"].machine_id
    cli("machine", "start", m, "--run-id", "advisory")
    run = cli("machine", "run", m, "echo", '{"message":"still runs"}', "--run-id", "advisory")
    assert run.json["results"][0]["data"] == {"message": "still runs"}
    assert WARNING not in run.err


def test_command_publishes_its_data_live(e2e) -> None:
    cli = e2e.cli
    m = e2e.edge().machine_id
    subject = cli("machine", "data", m, "--command", "record").json["data"][0]["stream"].replace("{channel}", "2")
    watch = cli.start("machine", "watch", subject)
    # Watch prints nothing until a sample arrives: record until it does, then measure.
    wait_until(lambda: cli("machine", "run", m, "record", '{"channel":2,"points":1}') and watch.out(), 20,
               "machine watch to be subscribed")
    done = cli("machine", "run", m, "record", '{"channel":2,"points":10}').json
    rows = done["results"][0]["data"]["rows"]
    assert len(rows) == 10

    def samples() -> list[dict]:
        events = [json.loads(line) for line in watch.out().splitlines() if line.endswith("}")]
        return [d | {"at": e["data"]["timestamp"]} for e in events
                if (d := e["data"]["data"])["run_id"] == done["run_id"]]

    wait_until(lambda: sum(len(sample["rows"]) for sample in samples()) == 10, 10, "every live row")
    live = samples()
    assert [row for sample in live for row in sample["rows"]] == rows
    assert {sample["command"] for sample in live} == {"record"}
    ids = {sample["command_id"] for sample in live}
    assert len(ids) == 1 and None not in ids
    # Sent while the command ran, not together at its end, and joined: 10 rows 0.05 s apart, at most every 0.2 s.
    assert 3 <= len({sample["at"] for sample in live}) == len(live) <= 5
    watch.popen.terminate()


def test_single_commands(e2e) -> None:
    cli = e2e.cli
    m = e2e.edge().machine_id
    run_id = "single-commands"
    start = cli("machine", "start", m, "--run-id", run_id).json
    assert (start["failed"], start["published"]) == (0, True)

    # Refusing the confirmation sends nothing; --yes runs it.
    tap = e2e.tap(m)
    refused = cli("machine", "run", m, "move_to", '{"x":1,"y":2,"z":3}', "--run-id", run_id,
                  input="no\n", ok=False)
    assert "Safety confirmation required" in refused.err
    assert not [s for s in tap.subjects if s.endswith(".cmd.queue")]
    assert cli.state(m)["position"] == {"x": 0.0, "y": 0.0, "z": 0.0}
    moved = cli("machine", "run", m, "move_to", '{"x":1,"y":2,"z":3}', "--run-id", run_id, "--yes").json
    assert moved["results"][0]["data"] == {"position": {"x": 1.0, "y": 2.0, "z": 3.0}}

    echoed = cli("machine", "run", m, "echo_mixed", "--params",
                 '{"name":"n","count":2,"enabled":true,"tags":["a"],"meta":{"k":"v"}}', "--run-id", run_id).json
    assert echoed["results"][0]["data"] == {"name": "n", "count": 2, "enabled": True, "tags": ["a"],
                                           "meta": {"k": "v"}}

    failed = cli("machine", "run", m, "fail", '{"message":"intentional failure"}', "--run-id", run_id, ok=False)
    result = failed.json["results"][0]
    assert (failed.json["failed"], result["code"], result["error"]) == (1, "EXECUTION_ERROR", "intentional failure")
    # A failed command ends the run on the edge: the next command is refused and not executed.
    after = cli("machine", "run", m, "echo", '{"message":"after"}', "--run-id", run_id, ok=False)
    assert after.json["results"][0]["code"] == "RUN_ID_MISMATCH", after
    assert "EXEC echo after" not in e2e.edges[0].output()

    ended = cli("machine", "end", m, "--run-id", run_id).json
    assert ended["results"][0]["data"] == {"already_ended": True}
    assert cli("machine", "reset", m).json["failed"] == 0
    state = cli.state(m)
    assert (state["state"], state["run_id"], state["position"]) == ("idle", None, {"x": 0.0, "y": 0.0, "z": 0.0})

    # Immediate commands to an offline machine fail fast.
    offline = cli("machine", "pause", "e2e-absent", ok=False, timeout=20)
    assert offline.json["failed"] == 1 and "offline" in offline.out + offline.err, offline
