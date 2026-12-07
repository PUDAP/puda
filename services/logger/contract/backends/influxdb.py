"""InfluxDB: no server. The subscriber's stdout (Influx line protocol, which it
ACKs on handoff to Telegraf) is parsed and read back the way InfluxDB stores it:
one point per (measurement, tags, time), the last write wins."""

from __future__ import annotations

from backends import Backend


def _split(text: str, sep: str) -> list[str]:
    """Split on sep outside quotes, keeping backslash escapes."""
    parts, current, quoted, i = [], "", False, 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            current += text[i:i + 2]
            i += 2
            continue
        if ch == '"':
            quoted = not quoted
        if ch == sep and not quoted:
            parts.append(current)
            current = ""
        else:
            current += ch
        i += 1
    parts.append(current)
    return parts


def _unescape(text: str) -> str:
    out, i = "", 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out += {"n": "\n", "r": "\r"}.get(text[i + 1], text[i + 1])
            i += 2
        else:
            out += text[i]
            i += 1
    return out


def _field(value: str):
    if value.startswith('"'):
        return _unescape(value[1:-1])
    if value.endswith("i"):
        return int(value[:-1])
    if value in ("true", "false"):
        return value == "true"
    return float(value)


def parse_line(line: str):
    """(measurement, tags, fields, time) of one line-protocol line."""
    series, fields, timestamp = _split(line, " ")
    measurement, *tags = _split(series, ",")
    tag_map = dict(_unescape(t).split("=", 1) for t in tags)
    field_map = {}
    for item in _split(fields, ","):
        key, value = item.split("=", 1)
        field_map[_unescape(key)] = _field(value)
    return _unescape(measurement), tag_map, field_map, int(timestamp)


class InfluxDB(Backend):
    name = "influxdb"
    entry = "subscriber.py"
    capture_stdout = True
    durables = {
        "RESPONSE_QUEUE": "puda_logger_cmd_responses_queue",
        "RESPONSE_IMMEDIATE": "puda_logger_cmd_responses_immediate",
        "ENTITY_EVENTS": "puda_logger_entity_events",
        "RUN_EVENTS": "puda_logger_run_events",
    }
    no_outage_reason = (
        "acks on stdout handoff to Telegraf; Telegraf's buffering is covered by "
        "influxdb/logger/test/test_telegraf_output.py and the Docker test"
    )

    def env(self):
        return {}

    def points(self, measurement: str):
        """Stored points: one per series and time, the last line wins."""
        stored = {}
        for line in list(self.logger.lines):
            m, tags, fields, time = parse_line(line)
            if m == measurement:
                stored[(tuple(sorted(tags.items())), time)] = (tags, fields, time)
        return list(stored.values())

    async def read(self, kind):
        p = self.points
        if kind == "commands":
            return [dict(topic=t["topic"], msg_type=t["msg_type"], machine_id=t["machine_id"],
                         protocol_version=t.get("protocol_version"), command_id=t.get("command_id"),
                         event_ns=ns) for t, _, ns in p("commands")]
        if kind == "telemetry":
            return ([dict(machine_id=t["machine_id"], stream="health", event_ns=ns) for t, _, ns in p("telemetry")]
                    + [dict(machine_id=t["machine_id"], stream=t["stream"], event_ns=ns)
                       for t, _, ns in p("telemetry_stream")])
        if kind == "entity_links":
            return [dict(link_id=t["link_id"], event_ns=ns) for t, _, ns in p("entity_link")]
        if kind == "entities":
            return [dict(entity_id=t["entity_id"], version=f["version"], event_ns=ns) for t, f, ns in p("entity")]
        if kind == "runs":
            # Reader convention (README): the start with the smallest received_at wins.
            runs = {}
            for t, f, ns in sorted(p("run"), key=lambda point: point[1]["received_at"], reverse=True):
                runs[t["run_id"]] = dict(username=f["username"], event_ns=ns)
            return runs
        if kind == "protocols":
            # One point per run start that carried it; the content is identical.
            return sorted({t["sha256"] for t, _, _ in p("protocol")})
        if kind == "run_notes":
            return [dict(note_id=t["note_id"], event_ns=ns) for t, _, ns in p("run_note")]
        if kind == "run_ends":
            return [dict(run_id=t["run_id"], event_ns=ns, status=f["status"]) for t, f, ns in p("run_end")]
        raise KeyError(kind)
