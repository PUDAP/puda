# PUDA NATS → ClickHouse logger

An opt-in **direct native NATS-engine + SQL E2EE ingestion path** is implemented
and tested locally; see [NATIVE.md](NATIVE.md) for control-plane commands,
acceptance coverage and deployment gates. The Python logger below remains the
unchanged rollback path; native ingestion is not enabled by this Compose file.

Requires **PUDA Edge Protocol 1.0** (puda SDK 0.1.0rc1+, CLI 0.2.0-rc1+); see
[Upgrading to 0.2.x](../README.md#upgrading-to-02x) for breaking changes.
Python 3.11+ and `puda==0.1.0rc3`, matching the existing InfluxDB logger's E2EE
wire implementation. No Telegraf or ClickHouse client SDK is required. The
standard-library HTTP transport sends `JSONEachRow` batches synchronously with
`async_insert=0` and `wait_end_of_query=1`; it checks both HTTP status and an empty
INSERT response body before acknowledging any response messages.

## Python file roles

All top-level Python files are used; they are not competing workers:

| File | Purpose / when used |
|---|---|
| `subscriber.py` | **Default Docker entrypoint and rollback data path**: Python subscriptions, E2EE/keyring handling, batching and response ACKs. |
| `storage.py` | Shared configuration, HTTP client, response-stream checks and Python wire normalization; used by the subscriber and native control CLI. |
| `native_control.py` | **Opt-in native control CLI**: private-key bootstrap, installation and one-shot encrypted KV key sync. Never subscribes to data messages. |
| `native_ingest.py` | Native control helpers: private key files, historical-key synchronization and separate pull-consumer provisioning. Retains existing SQL imports as compatibility exports. |
| `native_sql.py` | Pure native DDL and directly reusable SELECT builders, including SQL E2EE/normalization and endpoint/path validation. No filesystem or network I/O. |

Docker still copies only `subscriber.py` and `storage.py` and starts the Python
subscriber. Native ingestion requires explicit operator installation; it is not
a default-path replacement. Keep the Python deployment for rollback, and avoid
running both into the same destination unless duplicate rows are intentional.
See [NATIVE.md](NATIVE.md) for local-only acceptance and unresolved production
gates, and [MIGRATION.md](../server/MIGRATION.md) for the 1.0 schema.

## Configure and run

Start [the server](../server/README.md) first. In this directory:

```sh
cp -n .env.example .env
chmod 600 .env
# Edit NATS_SERVERS and CLICKHOUSE_PASSWORD (or separate writer credentials).
# Plaintext: nats://host:port and leave both PUDA_* security files empty.
docker compose config --quiet
docker compose build
docker compose run --rm logger --check-config
docker compose up -d
docker compose logs --tail 50 logger
```

Compose uses **Linux host networking**, with no published ports. Dependencies
are declared in `pyproject.toml` and pinned in `uv.lock`; the Docker build uses
`uv sync --locked --no-dev --no-install-project`, with no requirements file.
Python does not read dotenv files implicitly. For direct execution run
`uv sync --locked`, export environment variables explicitly, then run
`uv run --locked subscriber.py --check-config` to validate without connecting.
`--healthcheck` checks database
credentials and table readability only; it does **not** certify a running NATS
subscriber or recent ingestion. No misleading container healthcheck is provided.
`docker compose stop` allows 75 seconds for SIGTERM/draining the current batches.

`CLICKHOUSE_URL` must be an HTTP(S) origin without inline credentials or a query.
Database/table names are validated SQL identifiers. User and password are required,
not defaulted, and must be printable ASCII for HTTP header authentication. Use HTTPS with a publicly trusted or container-installed CA when
crossing an untrusted network; certificate verification is never disabled.
Redirects and environment HTTP proxies are deliberately disabled to avoid
forwarding credentials. Authentication uses headers, not URL query parameters.
Do not share full Compose config/inspect output; it includes environment secrets.

## Subjects and consumer ownership

| Subjects | Delivery |
|---|---|
| `puda.*.cmd.queue` | Core NATS tap, queue `clickhouse_logger_cmd_requests` |
| `puda.*.tlm.health` | Core NATS, queue `clickhouse_logger_telemetry` |
| `puda.*.tlm.stream.>` | Core NATS, queue `clickhouse_logger_telemetry_stream` |
| `puda.*.cmd.response.queue` | `RESPONSE_QUEUE`, durable/group `clickhouse_logger_responses_queue` |
| `puda.*.cmd.response.immediate` | `RESPONSE_IMMEDIATE`, durable/group `clickhouse_logger_responses_immediate` |
| `puda.entity.link`, `puda.entity.add` | `ENTITY_EVENTS` (filter `puda.entity.>`), durable/group `clickhouse_logger_entity_events` |
| `puda.run.start`, `puda.run.note`, `puda.run.end` | `RUN_EVENTS` (filter `puda.run.>`), durable/group `clickhouse_logger_run_events` |

Immediate commands (`cmd.immediate`) are core request/reply answered by the
edge, and are never subscribed to (nor `cmd.ping` or `update`): any other
subscriber on that subject stops the broker from answering "no responders" for
an offline machine. They are logged from
the edge's copy on `RESPONSE_IMMEDIATE`, which carries the full header and
command. No command WorkQueue consumer is attached or acknowledged. Queue groups and
response delivery subjects (`puda.logger.clickhouse.deliver.*`) are independent
of InfluxDB/ReductStore, so other backends still receive their own copies.
Replicas of this backend share its groups/durables to balance work.
`RESPONSE_QUEUE`/`RESPONSE_IMMEDIATE`, `ENTITY_EVENTS` and `RUN_EVENTS` belong to the provisioner
(`infra/nats/jetstream/setup_streams.sh`); the logger never updates or deletes a
stream. A missing stream is created with the spec settings (responses: interest
retention, file storage, 24-hour max age; `ENTITY_EVENTS` and `RUN_EVENTS`: interest
retention, file storage, 30-day max age, 2-minute duplicate window) and a warning that the broker
is unprovisioned.
An existing stream must carry the expected subject and must not be WorkQueue
(fails closed: logging must not compete with machine consumers); any other
difference is logged as a mismatch and left unchanged. Interest retention preserves messages only while matching consumer
interest exists; it does not promise replay from before this logger's consumer
was created.
A NATS operator can pre-provision the streams/consumers if the logger lacks
management permissions. Consumers use explicit ACK, 120s ACK wait, unlimited
redeliveries, and the configured maximum unacknowledged window. Existing
incompatible ClickHouse consumers fail closed rather than resetting their cursor.

## Delivery guarantees and failure policy

- Batch flush: `BATCH_SIZE` rows (default 1000) or `BATCH_INTERVAL` seconds
  (default 1). The queue is bounded by `JS_MAX_ACK_PENDING` (default 4096);
  per-subscription pending bytes are bounded to 64 MiB. Tune for message sizes.
- Successful database write precedes response ACK. Failed/uncertain HTTP writes
  NAK durable responses with a 5-second delay. A timeout may have committed:
  **at-least-once**, not exactly-once. Existing stream age/limits can evict messages
  during long outages; monitor broker retention and acknowledgment backlog.
- Core requests/telemetry are live, best-effort taps: downtime, pending-limit
  overflow, process failure or a failed insert can lose them. There is no local
  persistent spool and no promise to replay machine command WorkQueues.
- Invalid JSON, non-object messages, malformed required command fields/timestamps,
  telemetry without the `{timestamp, data}` wrapper, non-finite numbers and
  non-UTF-8 payloads are logged and discarded; durable responses get
  TERM (not a success ACK), preventing poison-message retry storms. No raw
  payloads, subjects, exception bodies or credentials are logged. Invalid payloads
  are **not** retained in a dead-letter store. Monitor error counts/logs.
- Decryption errors attempt an immediate keyring refresh and retry once; durable
  failures get NAK, never TERM, since the keyring may recover.
- Long processing/backlogs can exceed ACK wait and redeliver. Duplicate rows are
  possible; `event_id` is SHA-256 of subject + NUL + decrypted payload. It is a
  content fingerprint, **not** a unique publisher event ID. Identical legitimate
  messages have the same fingerprint; do not blindly deduplicate telemetry on it.

## Entity events

`puda.entity.link` and `puda.entity.add` (Edge Protocol 1.0 §12.1) use the same
E2EE path (subject AAD) and the same write-then-ACK, NAK-on-write-failure rule
as responses. Each payload is validated against the contract: every required
key, entity ID pattern (`puda:` only for registry events), role and source
enums, lowercase UUIDs, UTC timestamps, `version` 1..2^32-1 and object
`attributes`. Invalid payloads are TERMinated, not stored. Links go to
`entity_links` (nulls stored as `''`), registry versions to `entities`
(`attributes` as compact JSON text). Both tables are `ReplacingMergeTree`
keyed on the event identity, so redeliveries and publish retries collapse only
at merge time: query with `FINAL` or `argMax`. See the
[query examples](../server/README.md#query-examples).

## Run events

`puda.run.start`, `puda.run.note` and `puda.run.end` (Edge Protocol 1.0 §12.2)
arrive from `RUN_EVENTS` and use the same E2EE path (subject AAD) and
write-then-ACK, NAK-on-write-failure rule. Each payload must have exactly the
contract's keys with valid types: UTC timestamps, a non-empty `run_id`, a
lowercase UUIDv7 `note_id`, non-empty note `text`, `status` one of
`completed`/`failed`/`aborted`, `last_step` an int64 or null, and for a start a
`project` object and a `protocol` object or null (manual runs). For a protocol
the logger recomputes SHA-256 over the UTF-8 bytes of `commands_json`; a
mismatch, like any invalid payload, is TERMinated and nothing is stored.

| Event | Table | De-duplicated on |
|---|---|---|
| `puda.run.start` | `runs` (+ `protocols` when it has a protocol) | `run_id` (first received start wins, by logger-set `received_at`); `protocols` on `sha256` |
| `puda.run.note` | `run_notes` | `(run_id, noted_at, note_id)` |
| `puda.run.end` | `run_ends` | `(run_id, ended_at)` |

Events are accepted in any order (a note or end may precede its start). The
`manual` run ID is reused by every manual session: one `runs` row (the first
start received, even if a later-received start has an earlier `started_at`),
all notes, and one `run_ends` row per end. Tables are `ReplacingMergeTree`:
query with `FINAL`. See the [query examples](../server/README.md#query-examples)
for "everything about run X" and "all runs of these exact commands".

## Schema and timestamps

`puda.command_logs` keeps commands and responses together, exposing
machine/run/user/command/step/status/topic metadata, including `user_id`,
`username`, `protocol_version` (`header.protocol_version`; empty only for an
edge's echo of a malformed command) and `command_id` (`header.command_id`,
Edge Protocol 1.0 erratum E-11). `command_id` is optional: absent or `null`
stores `''` and the message is still logged. A malformed value (not a string, empty, or not 1-128 printable ASCII characters without spaces) is ignored with a warning and the message is still stored, with `''`
(native ingestion applies the same rule). Clients set it on queued commands and edges echo
it, so `command_id` joins a command row to its response row exactly. `puda.telemetry` exposes machine/time/msg_type/topic
and `stream` (`health` for health; the complete suffix for named streams).
Telemetry `data` is **JSON text in a String**, not ClickHouse native JSON, and has
no fixed CPU/memory/temperature columns. Nested objects, arrays, nulls, status,
and arbitrary measurements survive without schema changes.

Both tables retain the **unchanged decrypted UTF-8 JSON text** in `raw_json`.
Params, nested response data, unknown fields and response completion time remain
queryable with JSON extraction functions. Encryption framing is not retained;
protect the stored plaintext like other lab data. `tlm.health` and
`tlm.stream.<name>` always use the `{timestamp, data: {...}}` wrapper (Edge
Protocol 1.0 §12): `data` stores the inner object, unwrapped **once**. A message
without a string `timestamp` and object `data` is invalid and dropped.

Commands use `header.timestamp`; telemetry uses the wrapper timestamp. RFC3339 fractions/offsets use integer arithmetic;
`event_ns` retains nine digits with UTC `DateTime64(9)` materialized `event_time`.
Supported timestamps are nonnegative Int64 nanoseconds (1970 through April
2262). Both append-only MergeTree tables are partitioned monthly, with **no TTL**;
provision retention/backups explicitly. `received_ns` records receipt time.

`CLICKHOUSE_COMMAND_TABLE`, `CLICKHOUSE_TELEMETRY_TABLE`,
`CLICKHOUSE_ENTITY_LINK_TABLE`, `CLICKHOUSE_ENTITY_TABLE`, `CLICKHOUSE_RUN_TABLE`,
`CLICKHOUSE_PROTOCOL_TABLE`, `CLICKHOUSE_RUN_NOTE_TABLE` and
`CLICKHOUSE_RUN_END_TABLE` default to `command_logs`, `telemetry`,
`entity_links`, `entities`, `runs`, `protocols`, `run_notes` and `run_ends`.
They must differ. The retired `CLICKHOUSE_TABLE`
is rejected, even if empty. The 1.0 schema needs a fresh database; see
[MIGRATION.md](../server/MIGRATION.md). `--healthcheck` fails against a pre-1.0
`command_logs` table (no `protocol_version` column) and against a table missing
the additive `command_id` column; run `server/initdb/002-split-events.sql` once (see
[MIGRATION.md](../server/MIGRATION.md)) before starting this logger version. It
also fails until the entity tables (`server/initdb/003-entities.sql`) and run
tables (`server/initdb/004-runs.sql`) exist.

A mixed batch makes one independent synchronous INSERT per table (commands,
telemetry, entity links, entities, protocols, runs, run notes, run ends, in that
order; protocols before the runs that reference them). There is no cross-table
transaction. If a later insert fails, the durable messages of the batch are NAKed
even if earlier tables already persisted; redelivery can duplicate those rows.
An empty batch issues no INSERT. Fingerprints are not uniqueness constraints.

## TLS + E2EE and rotation

Set all NATS URLs to `tls://host:port` and set both `PUDA_NATS_CA` and
`PUDA_E2E_KEY_FILE`. Configure `PUDA_E2E_KEY_DIR` to a **dedicated writable directory**
containing `e2e.key`; `PUDA_E2E_KEY_FILE` must refer to that file on the host.
The directory is mounted at `/run/puda-key`, the CA is read-only, and container
paths are injected by Compose. Set LOGGER_UID/GID to the key directory owner's
UID/GID, use directory mode 700 and key mode 600. Do not mount a user's home or a
whole credentials directory. The SDK may create `e2e.key.id`, hence a directory
mount rather than a read-only key mount. Each replica needs its own writable key
copy/directory. Missing, invalid, unwritable or half-configured security material
fails startup rather than falling back to plaintext.

The SDK validates AES-GCM subject AAD. The logger reads encrypted
`E2E_KEYRING/current`, adopts and persists rotations, polls every 2 seconds, keeps
the previous key during the rotation window and drops it when the KV key is
removed. A missing KV bucket leaves the existing keyring untouched. NATS
permissions must allow these KV reads, response, `ENTITY_EVENTS` and `RUN_EVENTS` `STREAM.INFO` and consumer
management (stream creation only on an unprovisioned broker).

## Tests (no production connections)

```sh
uv sync --locked
uv run --locked pytest -q
# Opt-in: needs access to a local Docker daemon. Starts isolated temporary
# containers with random loopback ports; removes only its own containers/network.
RUN_DOCKER_INTEGRATION=1 uv run --locked pytest tests/test_integration.py -q
# Native fallback: use checksum-verified official ClickHouse/NATS executables.
# All service ports are random loopback ports; data is disposable. No .env read.
RUN_NATIVE_INTEGRATION=1 \
  CLICKHOUSE_TEST_BINARY=/absolute/path/to/clickhouse \
  NATS_TEST_BINARY=/absolute/path/to/nats-server \
  uv run --locked pytest tests/test_integration.py -q
```

Unit tests use real loopback HTTP transport, real SDK AES-GCM/rotation and
controlled NATS boundaries. Integration exercises real ClickHouse/NATS, all five
subject shapes, command WorkQueue isolation, backend consumer independence,
nanosecond/raw-text preservation, the telemetry wrapper, the 1.0 DDL and query
examples, and response retry across a database failure. Both Limits and
Interest response retention are tested without changing the broker policy. The
native mode runs the same assertions, not a simulation; it does not verify the
Docker image/build/entrypoint. Use only downloaded, checksum-verified test
binaries, not a live service path/config. `pytest` temporary data defaults to
`TMPDIR`; native child processes are terminated by fixture cleanup.

References: [HTTP](https://clickhouse.com/docs/interfaces/http),
[JSONEachRow](https://clickhouse.com/docs/interfaces/formats/JSONEachRow),
[batch inserts](https://clickhouse.com/docs/optimize/bulk-inserts),
[DateTime64](https://clickhouse.com/docs/sql-reference/data-types/datetime64).
