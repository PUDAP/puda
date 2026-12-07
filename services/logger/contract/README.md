# Logger contract suite

One set of behaviour tests for all four logger templates (ClickHouse, PostgreSQL,
InfluxDB, ReductStore). Each test is parametrized over the backends: it starts a
real `nats-server`, provisions the streams from `infra/nats/jetstream/streams`
(as `setup_streams.sh` does), starts the logger through its real entrypoint
(`uv run` in the template's own project) and reads the stored data back from the
real database.

## Run

```sh
cd services/logger/contract
PUDA_NATS_SERVER=/path/to/nats-server \
CLICKHOUSE_BINARY=/path/to/clickhouse \
REDUCTSTORE_BINARY=/path/to/reductstore \
uv run pytest -q -rs
```

Each variable falls back to the binary on `PATH`. A backend whose binary is
missing is skipped with the reason (all tests skip without `nats-server`); set
`PUDA_CONTRACT_REQUIRED=1` to fail instead. No Docker or root is needed. It
takes about a minute.

| Engine | How | Get it |
|---|---|---|
| NATS | `nats-server` with JetStream (TLS for the E2EE test) | [release](https://github.com/nats-io/nats-server/releases) binary |
| PostgreSQL | real server via [pgserver](https://pypi.org/project/pgserver/) (installed by `uv`, unix socket) | nothing to install; CPython 3.12 is used for its wheels |
| ClickHouse | `clickhouse server` on a loopback HTTP port | `clickhouse-common-static-<version>-amd64.tgz` from the [release](https://github.com/ClickHouse/ClickHouse/releases) matching `clickhouse/server/compose.yml`; check it against the `.sha512` next to it |
| ReductStore | `reductstore` binary | `reductstore.x86_64-unknown-linux-gnu.tar.gz` from the [release](https://github.com/reductstore/reductstore/releases) |
| InfluxDB | no server: the subscriber's stdout (line protocol, which it acks on handoff to Telegraf) is parsed and read back as InfluxDB would store it (one point per series and time) | nothing |

## What it checks

| File | Contract |
|---|---|
| `test_ingest.py` | every subject is stored with exact nanosecond times (RFC 3339 offsets honoured), `command_id`, any `protocol_version` major; every case in `corpus.INVALID_DURABLE` is terminated (not NAKed, not stored) and `INVALID_CORE` is dropped |
| `test_runs_entities.py` | redelivery with a new `Nats-Msg-Id` is stored once; note/end before start; protocol once per sha256; the first received start wins; two ends of `manual` 1 ns apart are both kept |
| `test_delivery.py` | ack only after persist: while the store fails the message stays unacked and is stored after recovery (not InfluxDB, see the skip reason) |
| `test_e2ee.py` | sealed payloads (subject as AAD) are stored; wrong AAD is retried and never stored; plaintext while keyed is terminated (§13.4), and so is every `corpus.SEALED_WITHOUT_KEY` case while the logger has no key (logged, never NAKed, not stored); a KV keyring rotation is adopted and persisted |
| `test_streams.py` | a missing stream stops the logger with an error naming it and `setup_streams.sh`, and nothing is created; existing streams are never updated; a WorkQueue stream or an incompatible durable stops the logger and is left as is; the machine's `COMMAND_QUEUE` consumer still gets every command |
| `test_schema.py` | Postgres startup migrations turn the microsecond schema before nanosecond columns (`fixtures/postgres-init-microseconds.sql`) into exactly `init.sql`'s, keeping rows; ClickHouse init scripts are idempotent and add `command_id` to an older table; the Postgres and ClickHouse README query examples run |

`corpus.py` holds the one copy of valid and invalid payloads, built from
`docs/edge-protocol/v1.0/examples`. `backends/` has one adapter per template
(start the database, the logger's environment, read-back in a common shape).

Not covered here: InfluxDB's real write path (Telegraf to InfluxDB; see
`influxdb/logger/test`), each template's Docker image and Compose file, and the
real CLI and edge SDK as publishers.
