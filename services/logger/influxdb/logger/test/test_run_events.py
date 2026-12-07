"""Run events (spec §12.2) from RUN_EVENTS mapped to line protocol."""
import copy
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock


from subscriber import timestamp_ns, to_line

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
STARTED_NS = timestamp_ns(START["started_at"])


def without_received_at(line):
    return re.sub(r",received_at=\d+i", "", line)


def lines(subject, data):
    return to_line(subject, json.dumps(data).encode()).split("\n")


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


def message(subject, payload):
    return SimpleNamespace(subject=subject, data=payload, ack=AsyncMock(), nak=AsyncMock(),
                           term=AsyncMock())


def test_start_emits_run_and_verified_protocol_points():
    run, protocol = lines("puda.run.start", START)
    assert re.search(r",received_at=\d{19}i,", run)
    assert without_received_at(run) == (
        f"run,run_id={RUN_ID} "
        f'project_id="p-1",project_name="Sintering",protocol_description="Home all axes",'
        f'protocol_id="proto-1",protocol_sha256="{SHA}",steps="1-3",user_id="u-1",'
        f'username="zhao" {STARTED_NS}'
    )
    escaped = COMMANDS.replace('"', '\\"')
    assert protocol == f'protocol,sha256={SHA} commands_json="{escaped}" {STARTED_NS}'


def test_manual_start_has_no_protocol():
    (run,) = lines("puda.run.start", MANUAL)
    assert run.startswith("run,run_id=manual ")
    assert "protocol" not in run and "steps=" not in run and "project_description" not in run


def test_note_and_end_points():
    assert lines("puda.run.note", NOTE) == [
        f"run_note,note_id={NOTE['note_id']},run_id={RUN_ID} "
        f'text="Sample looks cracked",user_id="u-1",username="zhao" '
        f"{timestamp_ns(NOTE['noted_at'])}"
    ]
    assert lines("puda.run.end", END) == [
        f'run_end,run_id={RUN_ID} error="EXECUTION_ERROR on step 2",last_step=2i,'
        f'status="failed",user_id="u-1",username="zhao" {timestamp_ns(END["ended_at"])}'
    ]
    (line,) = lines("puda.run.end", {**END, "status": "completed", "error": None, "last_step": None})
    assert "error=" not in line and "last_step" not in line and 'status="completed"' in line


def test_redelivery_has_the_same_point_identity():
    # Same measurement, tags and time overwrite in InfluxDB: stored once. Only
    # a start's received_at (subscriber receive time) differs.
    for subject, data in (("puda.run.start", START), ("puda.run.note", NOTE), ("puda.run.end", END)):
        first, again = lines(subject, data), lines(subject, dict(reversed(data.items())))
        assert [without_received_at(x) for x in first] == [without_received_at(x) for x in again]


def test_first_received_manual_start_has_smallest_received_at(monkeypatch):
    # Readers take the point with the smallest received_at, so the start
    # received first wins even though its started_at is later.
    clock = iter([1_796_000_000_000_000_001, 1_796_000_000_000_000_002])
    monkeypatch.setattr("subscriber.time.time_ns", lambda: next(clock))
    later = {**MANUAL, "started_at": "2026-12-04T06:00:00Z", "username": "first-received"}
    earlier = {**MANUAL, "started_at": "2026-12-04T04:00:00Z", "username": "second-received"}
    (first,) = lines("puda.run.start", later)
    (second,) = lines("puda.run.start", earlier)
    assert "received_at=1796000000000000001i" in first and 'username="first-received"' in first
    assert "received_at=1796000000000000002i" in second
    assert first.endswith(f" {timestamp_ns(later['started_at'])}")
    assert second.endswith(f" {timestamp_ns(earlier['started_at'])}")  # earlier start, still loses


def test_two_manual_ends_are_distinct_points():
    first = lines("puda.run.end", {**END, "run_id": "manual"})[0]
    second = lines("puda.run.end", {**END, "run_id": "manual", "ended_at": "2026-12-04T05:10:00.000000001Z"})[0]
    assert first.split(" ")[0] == second.split(" ")[0] == "run_end,run_id=manual"
    assert first.split(" ")[-1] != second.split(" ")[-1]
