"""ONE copy of the wire payloads every logger must store or reject.

Valid payloads come from docs/edge-protocol/v1.0/examples; invalid ones are
single mutations of them. Each invalid JetStream case must be terminated (not
NAKed, never stored) by every logger.
"""

from __future__ import annotations

import copy
import hashlib
import json

from harness import REPO

EXAMPLES = REPO / "docs/edge-protocol/v1.0/examples"
MACHINE = "proto-test"


def example(name: str) -> dict:
    return json.loads((EXAMPLES / f"{name}.json").read_text())


def dumps(payload) -> bytes:
    return payload if isinstance(payload, bytes) else json.dumps(payload).encode()


COMMAND = example("command-queue")
RESPONSE = example("response-queue-success")
IMMEDIATE = example("response-immediate-start-repeat")
MISMATCH_RESPONSE = example("response-queue-protocol-mismatch")  # protocol_version "2.0" (§8.4)
HEALTH = example("tlm-health")
STREAM_POS = example("tlm-stream-pos")
LINK = example("entity-link")
ENTITY = example("entity")
START = example("run-start-protocol")
MANUAL = example("run-start-manual")
NOTE = example("run-note")
END = example("run-end-completed")

SUBJECT = {
    "command": f"puda.{MACHINE}.cmd.queue",
    "response": f"puda.{MACHINE}.cmd.response.queue",
    "immediate": f"puda.{MACHINE}.cmd.response.immediate",
    "health": f"puda.{MACHINE}.tlm.health",
    "stream": f"puda.{MACHINE}.tlm.stream.pos",
    "link": "puda.entity.link",
    "entity": "puda.entity.add",
    "start": "puda.run.start",
    "note": "puda.run.note",
    "end": "puda.run.end",
}


def ns(text: str) -> int:
    """Exact nanoseconds of a `...Z` timestamp (test oracle, independent of the loggers)."""
    from datetime import datetime, timezone

    head, _, frac = text.rstrip("Z").partition(".")
    seconds = int(datetime.fromisoformat(head).replace(tzinfo=timezone.utc).timestamp())
    return seconds * 1_000_000_000 + int(frac.ljust(9, "0"))


def with_(payload: dict, path: str, value) -> dict:
    """Copy of payload with a dotted key set (value DELETE removes it)."""
    result = copy.deepcopy(payload)
    *parents, key = path.split(".")
    target = result
    for part in parents:
        target = target[part]
    if value is DELETE:
        del target[key]
    else:
        target[key] = value
    return result


DELETE = object()


def response(**header) -> dict:
    """A valid queue response with header overrides (e.g. command_id)."""
    payload = copy.deepcopy(RESPONSE)
    payload["header"].update(header)
    return payload


def protocol_start(run_id: str, commands_json: str, **fields) -> dict:
    start = copy.deepcopy(START)
    start.update(run_id=run_id, **fields)
    start["protocol"].update(
        commands_json=commands_json,
        sha256=hashlib.sha256(commands_json.encode("utf-8")).hexdigest(),
    )
    return start


# (name, subject key, payload) -> every logger terminates it and stores nothing.
INVALID_DURABLE = [
    ("response: not JSON", "response", b"{not json"),
    ("response: JSON array", "response", b"[]"),
    ("response: no header", "response", with_(RESPONSE, "header", DELETE)),
    ("response: header not an object", "response", with_(RESPONSE, "header", "x")),
    ("response: no command", "response", with_(RESPONSE, "command", DELETE)),
    ("response: no protocol_version", "response", with_(RESPONSE, "header.protocol_version", DELETE)),
    ("response: protocol_version null", "response", with_(RESPONSE, "header.protocol_version", None)),
    ("response: protocol_version 1", "response", with_(RESPONSE, "header.protocol_version", "1")),
    ("response: protocol_version number", "response", with_(RESPONSE, "header.protocol_version", 1.0)),
    ("immediate: no protocol_version", "immediate", with_(IMMEDIATE, "header.protocol_version", DELETE)),
    ("response: no response object", "response", with_(RESPONSE, "response", DELETE)),
    ("response: step_number string", "response", with_(RESPONSE, "command.step_number", "1")),
    ("response: step_number bool", "response", with_(RESPONSE, "command.step_number", True)),
    ("response: bad timestamp", "response", with_(RESPONSE, "header.timestamp", "yesterday")),
    ("link: not JSON", "link", b"\xff"),
    *[(f"link: no {key}", "link", with_(LINK, key, DELETE)) for key in LINK],
    ("link: role", "link", with_(LINK, "role", "eaten")),
    ("link: source", "link", with_(LINK, "source", "robot")),
    ("link: link_id uppercase", "link", with_(LINK, "link_id", LINK["link_id"].upper())),
    ("link: linked_at offset", "link", with_(LINK, "linked_at", "2026-12-03T10:00:01+00:00")),
    ("link: linked_at no zone", "link", with_(LINK, "linked_at", "2026-12-03T10:00:01")),
    ("link: entity_id pattern", "link", with_(LINK, "entity_id", "S-0412")),
    ("link: run_id empty", "link", with_(LINK, "run_id", "")),
    ("link: machine_id dot", "link", with_(LINK, "machine_id", "a.b")),
    ("link: command_id space", "link", with_(LINK, "command_id", "a b")),
    ("link: retracts", "link", with_(LINK, "retracts", "nope")),
    ("link: username number", "link", with_(LINK, "username", 7)),
    *[(f"entity: no {key}", "entity", with_(ENTITY, key, DELETE)) for key in ENTITY],
    ("entity: not puda:", "entity", with_(ENTITY, "entity_id", "lims:ENG-1")),
    ("entity: version 0", "entity", with_(ENTITY, "version", 0)),
    ("entity: version bool", "entity", with_(ENTITY, "version", True)),
    ("entity: version string", "entity", with_(ENTITY, "version", "1")),
    ("entity: kind empty", "entity", with_(ENTITY, "kind", "")),
    ("entity: attributes list", "entity", with_(ENTITY, "attributes", [])),
    ("entity: label too long", "entity", with_(ENTITY, "label", "x" * 257)),
    ("entity: created_at", "entity", with_(ENTITY, "created_at", "2026-12-03")),
    *[(f"start: no {key}", "start", with_(START, key, DELETE)) for key in START],
    ("start: extra key", "start", with_(START, "extra", 1)),
    ("start: run_id empty", "start", with_(START, "run_id", "")),
    ("start: started_at", "start", with_(START, "started_at", "2026-12-04 05:00:00Z")),
    ("start: project extra key", "start", with_(START, "project.extra", 1)),
    ("start: project no name", "start", with_(START, "project.name", DELETE)),
    ("start: protocol extra key", "start", with_(START, "protocol.extra", 1)),
    ("start: sha256 uppercase", "start", with_(START, "protocol.sha256", START["protocol"]["sha256"].upper())),
    ("start: hash mismatch", "start", with_(START, "protocol.commands_json", "[]")),
    *[(f"note: no {key}", "note", with_(NOTE, key, DELETE)) for key in NOTE],
    ("note: note_id not v7", "note", with_(NOTE, "note_id", "0193a8f2-7c4e-4b3a-9d1e-5f2a8c6b4e11")),
    ("note: text empty", "note", with_(NOTE, "text", "")),
    ("note: extra key", "note", with_(NOTE, "extra", 1)),
    *[(f"end: no {key}", "end", with_(END, key, DELETE)) for key in END],
    ("end: status", "end", with_(END, "status", "done")),
    ("end: last_step string", "end", with_(END, "last_step", "3")),
    ("end: last_step bool", "end", with_(END, "last_step", True)),
    ("end: ended_at", "end", with_(END, "ended_at", "2026-12-04T05:10:00.9876543210Z")),
]

# Core subjects have no redelivery: these must simply not be stored.
INVALID_CORE = [
    ("command: no protocol_version", "command", with_(COMMAND, "header.protocol_version", DELETE)),
    ("health: no wrapper", "health", HEALTH["data"] | {"timestamp": HEALTH["timestamp"]}),
    ("health: data not object", "health", with_(HEALTH, "data", 5)),
    ("health: no timestamp", "health", with_(HEALTH, "timestamp", DELETE)),
    ("stream: no wrapper", "stream", {"x": 1.0}),
]

# (name, subject key, payload) sealed by a publisher while the logger has no key
# (§13.4): every logger drops it (terminated if durable, never retried) and stores nothing.
SEALED_WITHOUT_KEY = [
    ("command", "command", with_(COMMAND, "header.command_id", "sealed-command")),
    ("response", "response", response(command_id="sealed-response")),
    ("link", "link", LINK),
    ("note", "note", NOTE),
    ("health", "health", HEALTH),
]
