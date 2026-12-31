"""Runs end to end: protocol runs, manual sessions, stops, the outbox and edge restarts.

Each test reads what a logger would store from the run log (``run_log``), the
machine state through ``puda machine state``, the project database through
``puda db exec`` and the driver calls from the edge log (``EXEC <command>``).
"""
from __future__ import annotations

import hashlib
import json
import signal
from contextlib import contextmanager

from conftest import plain_only, wait_log, wait_until


def _echo(machine_id: str, step: int, message: str) -> dict:
    return {"step_number": step, "name": "echo", "machine_id": machine_id, "params": {"message": message}}


def _step(machine_id: str, step: int, name: str, **params) -> dict:
    return {"step_number": step, "name": name, "machine_id": machine_id, "params": params}


def _run_row(cli, run_id: str) -> dict:
    rows = cli.db(f"SELECT run_id, protocol_id, protocol_sha256, steps, status, error, notes "
                  f"FROM run WHERE run_id = '{run_id}'")
    assert len(rows) == 1, rows
    return rows[0]


def _started(e2e, protocol_id: str):
    return e2e.run_log.wait("run.start", where=lambda e: (e.data["protocol"] or {}).get("protocol_id") == protocol_id)


def _left_run(cli, machine_id: str, run_id: str) -> dict:
    state = cli.state(machine_id)
    assert state["run_id"] != run_id, state
    return state


@contextmanager
def _without_stream(stack, name: str):
    stack.delete_stream(name)
    try:
        yield
    finally:
        stack.restore_stream(name)


def test_protocol_run_completes(e2e) -> None:
    cli = e2e.cli
    m1, m2 = e2e.edge(), e2e.edge()
    commands = [
        _echo(m1.machine_id, 1, "one"),
        _echo(m1.machine_id, 2, "two-a"), _echo(m2.machine_id, 2, "two-b"),
        {"step_number": 3, "name": "wait", "params": {"seconds": 0.2}},
        _echo(m2.machine_id, 4, "four"),
    ]
    path, protocol_id = e2e.protocol(commands)

    result = cli("protocol", "run", "--file", str(path), "--yes")

    start = _started(e2e, protocol_id)
    run_id = start.data["run_id"]
    assert f"Run ID: {run_id}" in result.out + result.err
    assert start.msg_id == run_id and start.data["steps"] is None
    assert start.data["project"]["name"] == "e2e"
    protocol = start.data["protocol"]
    assert protocol["sha256"] == hashlib.sha256(protocol["commands_json"].encode()).hexdigest()
    assert [c["name"] for c in json.loads(protocol["commands_json"])] == ["echo", "echo", "echo", "wait", "echo"]

    end = e2e.run_log.wait("run.end", run_id)
    assert (end.data["status"], end.data["error"], end.data["last_step"]) == ("completed", None, 4)
    assert e2e.run_log.received.index(start) < e2e.run_log.received.index(end)

    log1, log2 = m1.output(), m2.output()
    assert log1.index("EXEC echo one") < log1.index("EXEC echo two-a")
    assert log2.index("EXEC echo two-b") < log2.index("EXEC echo four")
    for edge in (m1, m2):
        assert cli.state(edge.machine_id)["run_id"] is None

    row = _run_row(cli, run_id)
    assert (row["protocol_id"], row["status"], row["protocol_sha256"]) == (protocol_id, "completed", protocol["sha256"])


@plain_only
def test_failing_step_ends_the_run_failed(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id
    path, protocol_id = e2e.protocol([_echo(m, 1, "a"), _step(m, 2, "fail", message="step two broke"),
                                      _echo(m, 3, "never")])

    result = cli("protocol", "run", "--file", str(path), "--yes", ok=False)
    assert "step two broke" in result.err

    run_id = _started(e2e, protocol_id).data["run_id"]
    end = e2e.run_log.wait("run.end", run_id)
    assert (end.data["status"], end.data["last_step"]) == ("failed", 2)
    assert "step two broke" in end.data["error"]
    assert "EXEC echo a" in edge.output() and "EXEC echo never" not in edge.output()
    # The edge ended the run itself: its pong is idle and the run's commands are refused.
    assert cli("machine", "info", m).json["results"][0]["run_status"] == "idle"
    late = cli("machine", "run", m, "echo", '{"message":"late"}', "--run-id", run_id, ok=False).json
    assert late["results"][0]["code"] == "RUN_ID_MISMATCH", late
    assert cli.state(m)["last_error"] == "step two broke"
    row = _run_row(cli, run_id)
    assert row["status"] == "failed" and "step two broke" in row["error"]


@plain_only
def test_sigterm_mid_step_aborts_the_run(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id
    path, protocol_id = e2e.protocol([_step(m, 1, "hold", seconds=60), _echo(m, 2, "never")])

    proc = cli.start("protocol", "run", "--file", str(path), "--yes")
    run_id = _started(e2e, protocol_id).data["run_id"]
    wait_log(edge, "EXEC hold")
    proc.signal(signal.SIGTERM)
    result = proc.wait(30)

    assert result.code != 0, result
    end = e2e.run_log.wait("run.end", run_id)
    assert (end.data["status"], end.data["last_step"]) == ("aborted", 1)
    wait_log(edge, "DONE hold stopped=True")
    assert "EXEC abort" in edge.output() and "EXEC echo never" not in edge.output()
    state = _left_run(cli, m, run_id)
    assert state["state"] == "idle"
    assert _run_row(cli, run_id)["status"] == "aborted"


@plain_only
def test_steps_selector_resumes_from_step_two(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id
    path, protocol_id = e2e.protocol([_echo(m, 1, "s1"), _echo(m, 2, "s2"), _echo(m, 3, "s3")])

    cli("protocol", "run", "--file", str(path), "--steps", "2-", "--yes")

    start = _started(e2e, protocol_id)
    assert start.data["steps"] == "2-"
    # The run.start carries the whole protocol; only the selected steps run.
    assert len(json.loads(start.data["protocol"]["commands_json"])) == 3
    end = e2e.run_log.wait("run.end", start.data["run_id"])
    assert (end.data["status"], end.data["last_step"]) == ("completed", 3)
    log = edge.output()
    assert "EXEC echo s1" not in log and log.index("EXEC echo s2") < log.index("EXEC echo s3")
    assert _run_row(cli, start.data["run_id"])["steps"] == "2-"


def test_manual_session_with_note(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id

    start = cli("machine", "start", m, "--run-id", "manual").json
    assert start["published"] is True
    run_start = e2e.run_log.wait("run.start", "manual")
    assert run_start.data["protocol"] is None and run_start.data["steps"] is None
    assert cli.state(m)["run_id"] == "manual"

    echoed = cli("machine", "run", m, "echo", '{"message":"by hand"}', "--run-id", "manual").json
    assert echoed["results"][0]["data"] == {"message": "by hand"}

    note = cli("run", "note", "--run", "manual", "--text", "Calibrated before homing").json
    assert note["published"] is True
    run_note = e2e.run_log.wait("run.note", "manual")
    assert run_note.data["text"] == "Calibrated before homing" and run_note.msg_id == note["note_id"]

    # A command without --run-id is a run of its own: refused while the session is open, which stays open.
    refused = cli("machine", "run", m, "home", ok=False).json
    assert refused["results"][0]["code"] == "RUN_ID_MISMATCH", refused
    assert e2e.run_log.wait("run.end", refused["run_id"]).data["status"] == "failed"
    assert (cli.state(m)["run_id"], cli.state(m)["homed"]) == ("manual", False)

    cli("machine", "run", m, "home", "--run-id", "manual")
    cli("machine", "end", m, "--run-id", "manual")
    end = e2e.run_log.wait("run.end", "manual")
    assert end.data["status"] == "completed"
    state = cli.state(m)
    assert (state["run_id"], state["homed"]) == (None, True)

    e2e.run_log.settle()
    assert len(e2e.run_log.events("manual", "run.start")) == 1
    row = _run_row(cli, "manual")
    assert row["status"] == "completed" and "Calibrated before homing" in row["notes"]


def test_command_without_run_id_is_a_run_of_its_own(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id
    tap = e2e.tap(m)

    # Declined confirmation, or no such machine: no run and no command.
    declined = cli("machine", "run", m, "move_to", '{"x":1,"y":2,"z":3}', input="no\n", ok=False)
    assert "Safety confirmation required" in declined.err
    assert "offline" in cli("machine", "run", "no-such-machine", "home", ok=False).err
    assert [s for s in tap.subjects if not s.endswith(".cmd.ping")] == [], tap.subjects
    assert cli.db("SELECT run_id FROM run") == []

    ran = cli("machine", "run", m, "home")
    assert ran.err == "", ran  # one JSON result, no progress log
    home = ran.json
    assert (home["results"][0]["status"], home["published"]) == ("ok", True), home
    start = e2e.run_log.wait("run.start", home["run_id"])
    assert start.data["protocol"] is None
    end = e2e.run_log.wait("run.end", home["run_id"])
    assert (end.data["status"], end.data["last_step"]) == ("completed", 1)
    state = cli.state(m)
    assert (state["run_id"], state["homed"]) == (None, True)
    assert _run_row(cli, home["run_id"])["status"] == "completed"

    failed = cli("machine", "run", m, "fail", '{"message":"boom"}', ok=False).json
    assert (failed["results"][0]["code"], failed["results"][0]["error"]) == ("EXECUTION_ERROR", "boom")
    assert e2e.run_log.wait("run.end", failed["run_id"]).data["status"] == "failed"


@plain_only
def test_estop_during_a_step_latches_until_reset(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id
    path, protocol_id = e2e.protocol([_step(m, 1, "hold", seconds=60), _echo(m, 2, "never")])

    proc = cli.start("protocol", "run", "--file", str(path), "--yes")
    run_id = _started(e2e, protocol_id).data["run_id"]
    wait_log(edge, "EXEC hold")

    estop = cli("machine", "estop", m, input="", timeout=15).json  # stdin closed: it must not prompt
    assert estop["results"][0]["status"] == "ok", estop
    result = proc.wait(30)
    assert result.code != 0 and "Stopped by estop" in result.err, result
    end = e2e.run_log.wait("run.end", run_id)
    assert end.data["status"] == "failed" and end.data["last_step"] == 1
    wait_log(edge, "DONE hold stopped=True")
    assert "EXEC echo never" not in edge.output()

    assert cli.state(m)["state"] == "estopped"
    refused = cli("machine", "start", m, "--run-id", "after-estop", ok=False).json
    assert refused["results"][0]["code"] == "MACHINE_ESTOPPED", refused
    assert cli.state(m)["state"] == "estopped"

    assert cli("machine", "reset", m).json["failed"] == 0
    assert cli.state(m)["state"] == "idle"
    cli("machine", "start", m, "--run-id", "after-reset")
    cli("machine", "end", m, "--run-id", "after-reset")


@plain_only
def test_pause_holds_the_queue_and_resume_runs_it_in_order(e2e) -> None:
    """Pause holds queued commands; the queue takes 10 per machine and refuses the 11th."""
    cli, stack = e2e.cli, e2e.stack
    edge = e2e.edge()
    m, run_id = edge.machine_id, "paused-run"
    cli("machine", "start", m, "--run-id", run_id)
    assert cli("machine", "pause", m).json["failed"] == 0

    procs = []
    for i in range(1, 11):
        procs.append(cli.start("machine", "run", m, "echo", json.dumps({"message": f"m{i}"}), "--run-id", run_id))
        wait_until(lambda n=i: stack.queued(m) == n, 15, f"{i} commands queued")
    assert "EXEC echo" not in edge.output()

    full = cli("machine", "run", m, "echo", '{"message":"m11"}', "--run-id", run_id, ok=False, timeout=30)
    assert "maximum number of commands waiting" in full.out + full.err, full
    assert stack.queued(m) == 10

    assert cli("machine", "resume", m).json["failed"] == 0
    for proc in procs:
        result = proc.wait(30)
        assert result.code == 0, result
    log = edge.output()
    positions = [log.index(f"EXEC echo m{i}\n") for i in range(1, 11)]
    assert positions == sorted(positions)
    assert "EXEC echo m11" not in log
    cli("machine", "end", m, "--run-id", run_id)


def test_run_watch_from_another_home_joins_mid_run(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m = edge.machine_id
    watcher_cli = e2e.other_cli("watcher")
    path, protocol_id = e2e.protocol([_echo(m, 1, "w1"), _echo(m, 2, "w2")])

    # Paused, the run starts but its first step waits until the watcher has joined.
    cli("machine", "pause", m)
    proc = cli.start("protocol", "run", "--file", str(path), "--yes")
    run_id = _started(e2e, protocol_id).data["run_id"]
    wait_until(lambda: cli.state(m)["run_id"] == run_id, 15, "the machine to join the run")
    watch = watcher_cli.start("run", "watch", "--id", run_id, "--timeout", "60")
    wait_until(lambda: '"type":"snapshot"' in watch.out().replace(" ", ""), 15,
               "the watcher snapshot")
    assert "EXEC echo" not in edge.output()
    cli("machine", "resume", m)

    assert proc.wait(30).code == 0
    watched = watch.wait(30)
    assert watched.code == 0, watched
    records = [json.loads(line) for line in watched.out.splitlines() if line.strip()]
    kinds = [r["type"] for r in records]
    assert kinds[0] == "snapshot" and kinds[-1] == "exit"
    assert {"command", "response", "run.end"} <= set(kinds)
    assert records[-1]["exit_code"] == 0 and records[-1]["run_end"]["status"] == "completed"


@plain_only
def test_unpublished_run_end_is_sent_exactly_once_by_the_next_command(e2e) -> None:
    cli, stack = e2e.cli, e2e.stack
    m = e2e.edge().machine_id
    run_id = "outbox-run"
    cli("machine", "start", m, "--run-id", run_id)
    e2e.run_log.wait("run.start", run_id)

    with _without_stream(stack, "RUN_EVENTS"):
        ended = cli("machine", "end", m, "--run-id", run_id).json
    assert (ended["published"], ended["queued"]) == (False, True), ended
    assert "RUN_EVENTS" in ended["publish_error"] or ended["publish_error"]
    assert len(cli.db("SELECT * FROM outbox")) == 1
    e2e.run_log.reattach()

    # The next command that publishes run events sends the queued run.end first.
    note = cli("run", "note", "--run", run_id, "--text", "after the outage").json
    assert note["published"] is True
    end = e2e.run_log.wait("run.end", run_id)
    note_event = e2e.run_log.wait("run.note", run_id)
    assert e2e.run_log.received.index(end) < e2e.run_log.received.index(note_event)
    assert end.data["status"] == "completed"
    assert cli.db("SELECT * FROM outbox") == []

    cli("run", "note", "--run", run_id, "--text", "one more")
    e2e.run_log.wait("run.note", run_id, where=lambda e: e.data["text"] == "one more")
    e2e.run_log.settle()
    assert len(e2e.run_log.events(run_id, "run.end")) == 1


@plain_only
def test_edge_restart_mid_command_reports_outcome_unknown(e2e) -> None:
    cli = e2e.cli
    edge = e2e.edge()
    m, run_id = edge.machine_id, "restart-run"
    cli("machine", "start", m, "--run-id", run_id)
    proc = cli.start("machine", "run", m, "hold", '{"seconds":60}', "--run-id", run_id)
    wait_log(edge, "EXEC hold")

    edge.kill()  # SIGKILL: no cleanup, like a crash or power loss
    edge.start()
    e2e.wait_online(edge)
    # JetStream redelivers the command after its ack wait (30 s); the edge reports it, never reruns it.
    result = proc.wait(75)
    assert result.code != 0, result
    response = result.json["results"][0]
    assert response["code"] == "EXECUTION_ERROR" and "Outcome unknown" in response["error"], response
    assert edge.output().count("EXEC hold") == 1

    state = cli.state(m)
    assert state["run_id"] is None, state
    cli("machine", "start", m, "--run-id", "after-restart")
    again = cli("machine", "run", m, "echo", '{"message":"after restart"}', "--run-id", "after-restart").json
    assert again["results"][0]["data"] == {"message": "after restart"}
    cli("machine", "end", m, "--run-id", "after-restart")


@plain_only
def test_missing_run_events_refuses_runs_and_sends_nothing(e2e) -> None:
    """protocol run, machine start and a single machine run publish run.start first: without it nothing reaches the edge."""
    cli, stack = e2e.cli, e2e.stack
    edge = e2e.edge()
    m = edge.machine_id
    tap = e2e.tap(m)
    path, _ = e2e.protocol([_echo(m, 1, "never")])

    with _without_stream(stack, "RUN_EVENTS"):
        run = cli("protocol", "run", "--file", str(path), "--yes", ok=False)
        start = cli("machine", "start", m, "--run-id", "never-started", ok=False)
        home = cli("machine", "run", m, "home", ok=False)
    for result, sent in ((run, "no machine command was sent"), (start, "no start command was sent"),
                         (home, "no machine command was sent")):
        assert sent in result.out + result.err and "RUN_EVENTS" in result.out + result.err, result
    # machine run pings the machine first; no command (start, queue, end) reaches it.
    assert [s for s in tap.subjects if not s.endswith(".cmd.ping")] == [], tap.subjects
    assert "EXEC" not in edge.output()
    assert cli.state(m)["run_id"] is None
    # Nothing recorded, and run.start is never queued for later.
    assert cli.db("SELECT run_id FROM run") == []
    assert cli.db("SELECT sha256 FROM protocol") == []
    assert cli.db("SELECT * FROM outbox") == []


@plain_only
def test_machine_end_publishes_run_end_only_in_a_project(e2e) -> None:
    cli = e2e.cli
    m = e2e.edge().machine_id

    cli("machine", "start", m, "--run-id", "in-project")
    missing = cli("machine", "end", m, ok=False)
    assert "--run-id is required" in missing.err and f"{m}: in-project" in missing.err, missing
    ended = cli("machine", "end", m, "--run-id", "in-project").json
    assert ended["published"] is True and ended["results"][0]["status"] == "ok", ended
    end = e2e.run_log.wait("run.end", "in-project")
    assert end.data["status"] == "completed"
    assert _run_row(cli, "in-project")["status"] == "completed"

    # Re-starting the ended run ID marks its row running again.
    assert cli("machine", "start", m, "--run-id", "in-project").json["published"] is True
    rows = cli.db("SELECT status, ended_at FROM run WHERE run_id = 'in-project'")
    assert rows == [{"status": "running", "ended_at": None}], rows
    cli("machine", "end", m, "--run-id", "in-project")

    # Outside a project the end still reaches the edge, but no run.end is published.
    cli("machine", "start", m, "--run-id", "outside")
    e2e.run_log.wait("run.start", "outside")
    outsider = e2e.other_cli("outsider")
    ended = outsider("machine", "end", m, "--run-id", "outside").json
    assert ended["results"][0]["status"] == "ok" and "published" not in ended, ended
    assert cli.state(m)["run_id"] is None
    e2e.run_log.settle()
    assert e2e.run_log.events("outside", "run.end") == []


def test_one_step_runs_concurrent_commands_of_one_machine_together(e2e) -> None:
    cli = e2e.cli
    m = e2e.edge().machine_id
    path, protocol_id = e2e.protocol([_step(m, 1, "record", channel=1, points=20, interval=0.1),
                                      _step(m, 1, "record", channel=2, points=20, interval=0.1), _echo(m, 2, "after")])
    cli("protocol", "run", "--file", str(path), "--yes")
    calls = [line.split(" INFO ")[1] for line in e2e.edges[0].output().splitlines() if "driver INFO EXEC" in line
             or "driver INFO DONE" in line]
    assert sorted(calls[:2]) == ["EXEC record ch1", "EXEC record ch2"], calls
    assert sorted(calls[2:4]) == ["DONE record ch1", "DONE record ch2"], calls
    assert calls[4:] == ["EXEC echo after"], calls
    assert _started(e2e, protocol_id)

    path, _ = e2e.protocol([_step(m, 1, "record", channel=1, points=1), _echo(m, 1, "together")])
    refused = cli("protocol", "run", "--file", str(path), "--yes", ok=False)
    assert "not concurrent" in refused.err


def test_commands_sent_by_hand_get_their_own_step_while_one_runs(e2e) -> None:
    cli = e2e.cli
    m = e2e.edge().machine_id
    cli("machine", "start", m, "--run-id", "overlap")
    first = cli.start("machine", "run", m, "record", '{"channel":1,"points":60,"interval":0.1}', "--run-id", "overlap")
    wait_log(e2e.edges[0], "EXEC record ch1")
    cli("machine", "run", m, "record", '{"channel":2,"points":5,"interval":0.1}', "--run-id", "overlap")
    assert "started 20" in cli("machine", "state", m, "--human").out
    first.wait()
    cli("machine", "end", m, "--run-id", "overlap")
    one, two = (json.loads(row["payload"]) for row in cli.db(
        "SELECT payload FROM command_log WHERE command_type = 'queue' ORDER BY step_number"))
    assert [(p["command"]["step_number"], p["command"]["params"]["channel"]) for p in (one, two)] == [(1, 1), (2, 2)]
    assert one["response"]["started_at"] < two["response"]["started_at"] < two["response"]["completed_at"]
    assert two["response"]["completed_at"] < one["response"]["completed_at"]
