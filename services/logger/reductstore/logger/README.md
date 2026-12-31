# reductstore-logger

Streams PUDA NATS machine traffic to [ReductStore](https://www.reduct.store/).

Requires **PUDA Edge Protocol 1.0** (`docs/edge-protocol/edge-protocol-v1.0.md`):
puda SDK `0.1.0rc1`+ on edges and CLI `0.2.0-rc1`+. The logger is versioned with the CLI and has no
compatibility with 0.1.x setups (CLI 0.1.x, SDK 0.0.x).

## Upgrading to 0.2.x

- Upgrade edges (SDK 0.1.0rc1) and the CLI (0.2.0-rc1) first; older envelopes
  and telemetry are now dropped as invalid.
- The `nats-stream-init` compose service is gone. Provision streams with
  `infra/nats/jetstream/setup_streams.sh`; the logger never creates, updates or
  deletes them, and refuses to start while one is missing.
- Immediate commands are recorded from `RESPONSE_IMMEDIATE` only; the logger no
  longer subscribes to `puda.*.cmd.*`. The `version` handling is replaced by the
  `protocol_version` label.
- Durable consumer names are unchanged, so existing cursors are kept.
- Raw-body dashboards: telemetry bodies are always `{timestamp, data: {...}}`.

Each NATS message is stored as a timestamped JSON record with InfluxDB-style labels for filtering. The raw payload is kept intact (ReductStore is blob storage), unlike the Telegraf logger which extracts scalar fields.

## Entries

| Entry | NATS subjects | Description |
|---|---|---|
| `commands` | `puda.*.cmd.queue` (queued requests), `puda.*.cmd.response.*` (responses) | Command/response log |
| `telemetry` | `puda.*.tlm.health` | Machine health metrics |
| `stream__<machine_id>__<name>` | `puda.<machine_id>.tlm.stream.<name>` | Named telemetry streams, one entry per machine and stream |
| `entity_links` | `puda.entity.link` | Entity links (§12.1), one record per `link_id` |
| `entities` | `puda.entity.add` | Entity registry versions (§12.1), one record per `(entity_id, version)` |
| `runs` | `puda.run.start` | Run starts (§12.2), one record per `run_id` (the first start wins) |
| `protocols` | `puda.run.start` | Exact protocol command lists (`commands_json`), one record per `sha256` |
| `run_notes` | `puda.run.note` | Run notes (§12.2), one record per `note_id` |
| `run_ends` | `puda.run.end` | Run ends (§12.2), one record per `(run_id, event_ns)` |

### Timestamps

ReductStore record timestamps are microseconds. Every record also carries an
`event_ns` label: the exact event time in nanoseconds since the Unix epoch
(`header.timestamp`, the telemetry wrapper `timestamp`, or the event's
`linked_at`/`created_at`/`started_at`/`noted_at`/`ended_at`). The record
timestamp is `event_ns // 1000`, moved on by 1 µs when another record holds that
microsecond, so use `event_ns` for the exact time and for ordering events less
than a microsecond apart. `when` compares numeric-looking labels as numbers
(floating point), so do not filter on `event_ns` with `$eq`; read it from
`record.labels`. Records written before this label existed have no `event_ns`.

### `commands` labels

| Label | Source |
|---|---|
| `machine_id` | `header.machine_id` (fallback: parsed from NATS subject) |
| `topic` | parsed from NATS subject (`queue`, `response.immediate`, `response.queue`) |
| `cmd_name` | `command.name` |
| `msg_type` | static (`command` or `response`) |
| `status` | `sent` for requests; `response.status` for responses |
| `protocol_version` | `header.protocol_version` (e.g. `1.0`) |
| `username` | `header.username` |
| `run_id` | `header.run_id` |
| `command_id` | `header.command_id` (optional, §8.1/§8.4 erratum E-11): client-set UUID on queued commands, echoed by the edge in the response. Join a command to its response with `command_id == <uuid>`. No label when the header lacks it (older clients/edges, immediate commands); such messages are still stored. A malformed value (not a string, empty, or not 1-128 printable ASCII characters without spaces) is ignored with a warning and the message is still stored, without the label. |
| `subject` | NATS subject |
| `user_id` | `header.user_id` |
| `step_number` | `command.step_number` |
| `event_ns` | `header.timestamp` in nanoseconds (every entry has it) |
| `response_code` | `response.code` (responses only) |
| `started_at` | `response.started_at`, when the edge started the command (responses to queued commands that ran) |
| `completed_at` | `response.completed_at` (responses only) |
| `response` | `response.message`, or `response.data` when message is empty, or `response.code` (responses only; truncated at 4000 chars). Commas are stored as `;` so Grafana's batch label parser does not split the value. |

The original NATS JSON is stored unchanged as the record body. Grafana's
ReductStore plugin flattens JSON content into one column per leaf, so the
dashboard reads the `response` label — the same value as the Influx
`response_message` / `response_code` coalesce on the machine command logs.

### `telemetry` labels

| Label | Source |
|---|---|
| `machine_id` | parsed from NATS subject |
| `subject` | NATS subject |
| `cpu` | `data.cpu` (when present) |
| `mem` | `data.mem` (when present) |
| `temp` | `data.temp` (when present) |
| `status` | `data.status` (when present) |

Telemetry stream entries carry `machine_id`, `stream` and `subject` labels.

### `entity_links` and `entities`

The body is the event JSON unchanged. `entity_links` records are timestamped
at `linked_at` and labelled `link_id`, `entity_id`, `role`, `run_id`, `source`,
`machine_id`, `command_id` and `retracts` (the last three only when set).
`entities` records are timestamped at `created_at` and labelled `entity_id`,
`version` and `kind` (commas stored as `;`). Links are append-only: a link is
active when `retracts` is null and no other record's `retracts` names its
`link_id`.

Events failing the §12.1 schema (required keys, entity ID pattern, `puda:` for
registry events, role/source enums, UUIDs, `Z` timestamps) are terminated, not
stored. Redeliveries and publish retries are de-duplicated on `link_id` and on
`(entity_id, version)`: a write that hits an existing record at the same
timestamp (ReductStore `409`) reads that record's labels; same key means
already stored and the message is acked, otherwise another event holds that
microsecond and the write moves on by 1 µs. Unlike `commands`, entity records
never move past the last write, so a record timestamp is the event time unless
two events share a microsecond.

All links of one entity, with reduct-py:

```python
from reduct import Client

async with Client("http://localhost:8383", api_token="reduct") as client:
    bucket = await client.get_bucket("puda")
    async for record in bucket.query(
        "entity_links", when={"&entity_id": {"$eq": "puda:S-0412"}}
    ):
        print(record.labels["link_id"], record.labels["role"], await record.read_all())
```

### `runs`, `protocols`, `run_notes` and `run_ends`

Run events (§12.2) arrive from `RUN_EVENTS`. A payload must have exactly the
contract's keys (no extra keys, at every level) with valid types: `Z`
timestamps, a non-empty `run_id`, a lowercase UUIDv7 `note_id`, non-empty note
`text`, `status` one of `completed`/`failed`/`aborted`, an integer or null
`last_step`, and a `protocol` object or null (manual runs). For a protocol the
logger recomputes SHA-256 over the UTF-8 bytes of `commands_json`; a mismatch,
like any invalid payload, is terminated and nothing is stored.

| Entry | Record time | Body | Labels | One record per |
|---|---|---|---|---|
| `runs` | `started_at` | the start event JSON | `run_id`, `project_id`, `protocol_id`, `protocol_sha256` (protocol labels absent for manual runs) | `run_id` |
| `protocols` | `started_at` of the first run that carried it | `commands_json`, the exact bytes that were hashed | `sha256`, `run_id` (that first run) | `sha256` |
| `run_notes` | `noted_at` | the note event JSON | `run_id`, `note_id` | `note_id` |
| `run_ends` | `ended_at` | the end event JSON | `run_id`, `ended_at` (exact string), `status`, `last_step`, `event_ns` | `(run_id, event_ns)` |

`project_id` and `protocol_id` labels store commas as `;`. `runs` and
`protocols` are written only if no record in the entry has the same `run_id` /
`sha256` label yet (a label query, then a write, under the entry lock), so a
redelivered start, a protocol used by many runs and the `manual` run ID reused by
every manual session are stored once; the first start received wins. (Two
replicas of this logger racing on the same new run could each write it once.)
`run_notes` and `run_ends` use the same 409 read-back de-duplication as entity
events, keyed on `(run_id, event_ns)`, so two ends in the same microsecond (even
1 ns apart) stay distinct and every manual session's end is kept. Events are accepted in any order: a note
or end may be stored before its start.

ReductStore has no joins: read the entries and combine them in the client.
Everything about run X, and all runs of these exact commands, with reduct-py:

```python
import json

from reduct import Client, ReductError


async def records(bucket, entry, when):
    """Decoded JSON bodies in time order; [] if the entry does not exist yet."""
    try:
        return [json.loads(await r.read_all()) async for r in bucket.query(entry, when=when)]
    except ReductError as exc:
        if exc.status_code == 404:
            return []
        raise


async def run_context(bucket, run_id):
    """Start, exact protocol commands, notes, ends and command log of one run."""
    by_run = {"&run_id": {"$eq": run_id}}
    starts = await records(bucket, "runs", by_run)
    start = starts[0] if starts else None
    commands = None
    if start and start["protocol"]:
        by_sha = {"&sha256": {"$eq": start["protocol"]["sha256"]}}
        commands = (await records(bucket, "protocols", by_sha))[0]
    notes = await records(bucket, "run_notes", by_run)
    ends = await records(bucket, "run_ends", by_run)
    log = await records(bucket, "commands", by_run)
    return start, commands, notes, ends, log


async def runs_of(bucket, sha256):
    """Starts of every run that executed exactly these commands (protocol sha256)."""
    return await records(bucket, "runs", {"&protocol_sha256": {"$eq": sha256}})


async def main():
    async with Client("http://localhost:8383", api_token="reduct") as client:
        bucket = await client.get_bucket("puda")
        print(await run_context(bucket, "run-1"))
        print(await runs_of(bucket, "<64 lowercase hex characters>"))
```

Commands and responses must be protocol 1.0 envelopes (`header` and `command`
objects, and `header.protocol_version` as `MAJOR.MINOR`; responses also
`response`). Telemetry must use the `{timestamp, data:
{...}}` wrapper (§12). Anything else is logged and dropped (JetStream
deliveries are terminated). The opened JSON body is stored unchanged.

Record timestamps come from `header.timestamp` (commands, required) or the outer `timestamp` (telemetry), see [Timestamps](#timestamps). ReductStore requires unique timestamps per entry; collisions increment by 1 µs.

Labels whose value is missing, `null` or `""` are not written.

Commands and responses share the `commands` entry. Client timestamps may have
whole-second precision, so several commands sent in one second collide and are
stored 1 µs apart. A record whose timestamp is at or before the last one this
process wrote is also moved to `last + 1 µs`, and a 409 from ReductStore (e.g.
another logger replica) bumps it again. Records are never overwritten or
dropped, but the record timestamp may differ from `header.timestamp`, so it is
not a join key; join a command and its response on the `command_id` label.

## NATS subscription model

Queued command **requests** (`puda.*.cmd.queue`) use a plain core NATS subscription. `COMMAND_QUEUE` uses WorkQueue retention, so only the machine's consumer may bind to it; a core subscription observes publishes without competing for deliveries.

The logger never subscribes to `puda.*.cmd.immediate` (§8.3: any subscriber creates interest, so the broker stops answering "no responders" for offline machines), `cmd.ping` or `update`. Immediate commands are recorded from their responses on `RESPONSE_IMMEDIATE`, which carry the full header and command.

Command **responses** (`puda.*.cmd.response.*`) use durable push consumers on the provisioned `RESPONSE_QUEUE` / `RESPONSE_IMMEDIATE` streams (interest retention, so messages are kept while the logger is down). At startup the logger checks each stream with `STREAM.INFO`: a missing stream stops startup with an error naming the stream and how to provision it (run `setup_streams.sh` against the broker, for example by restarting the NATS deployment that runs it); a `workqueue` stream is a startup error; any other mismatch is logged and left unchanged. The durables are created explicitly if missing and bound with `subscribe_bind`, so no stream or consumer is created implicitly.

Entity events (`puda.entity.link`, `puda.entity.add`) use the durable push consumer `reductstore_logger_entity_events` (filter `puda.entity.*`, explicit ack, deliver all) on the provisioned `ENTITY_EVENTS` stream. The stream is checked the same way (`infra/nats/jetstream/streams/ENTITY_EVENTS.json`: interest retention, file storage, 30 days `max_age`, 2 min `duplicate_window`); a missing one stops startup. Payloads are opened with the subject as AAD when E2E is on. Valid events are acked after the write (or when already stored), invalid ones terminated, and failed writes nak'd for redelivery.

Run events (`puda.run.start`, `puda.run.note`, `puda.run.end`) use the durable push consumer `reductstore_logger_run_events` (filter `puda.run.*`) on the provisioned `RUN_EVENTS` stream, checked the same way (`infra/nats/jetstream/streams/RUN_EVENTS.json`: interest retention, file storage, 30 days `max_age`, 2 min `duplicate_window`) and handled exactly like entity events.

Durable names are `reductstore_logger_resp_queue`, `reductstore_logger_resp_immediate`, `reductstore_logger_entity_events` and `reductstore_logger_run_events` so this logger does not share consumers with the InfluxDB or PostgreSQL loggers.

Telemetry (`puda.*.tlm.health`, `puda.*.tlm.stream.>`) uses core NATS subscriptions.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `NATS_SERVERS` | — | Comma-separated NATS server URLs; all `nats://` (plaintext) or all `tls://` (E2EE) |
| `PUDA_NATS_CA` | unset | TLS CA file; requires `PUDA_E2E_KEY_FILE` too |
| `PUDA_E2E_KEY_FILE` | unset | PUDA E2E key file (§13.1); requires `PUDA_NATS_CA` too. Must be writable (key rotation) |
| `REDUCTSTORE_URL` | `http://localhost:8383` | ReductStore HTTP URL |
| `REDUCTSTORE_TOKEN` | `reduct` | API token (`RS_API_TOKEN` on the server) |
| `REDUCTSTORE_BUCKET` | `puda` | Target bucket (created on startup if missing) |

### E2EE

If both `PUDA_NATS_CA` and `PUDA_E2E_KEY_FILE` are unset, the logger runs in
plaintext and rejects sealed payloads: a sealed payload is logged and dropped
(terminated, never retried). If both are set, it connects over TLS,
opens every payload with `puda.e2e.Context`, follows key rotation from KV
`E2E_KEYRING/current` (polled every 2 s, persisted to the key file) and rejects
plaintext (§13.4): a plaintext payload is logged and dropped (terminated, never
retried). Setting only one is a startup error. In compose, set them to host
paths in `.env`; they are mounted into the container.

## Running

### Docker Compose

```bash
cp .env.example .env   # edit with your values
docker compose up -d --build
```

The logger uses `network_mode: host` and connects to ReductStore via `REDUCTSTORE_URL` in `.env`. Start the ReductStore server separately from `../server`.

### Local (without Docker)

```bash
export NATS_SERVERS=nats://localhost:4222
export REDUCTSTORE_URL=http://localhost:8383
export REDUCTSTORE_TOKEN=reduct
export REDUCTSTORE_BUCKET=puda
uv sync
uv run python main.py
```

### Tests

```bash
uv run pytest -q
```

Unit tests cover the ReductStore client details (empty labels, the `event_ns`
label, error propagation), never replying to core messages, and configuration.
Storage, validation, de-duplication, delivery, E2EE and stream behaviour is
tested against a real `nats-server` and ReductStore binary by
[the contract suite](../../contract/README.md).
