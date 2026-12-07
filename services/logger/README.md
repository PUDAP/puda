# PUDA logger templates

Services that log PUDA machine traffic from NATS into a database. Each folder
is a self-contained template: a database server stack and a NATS logger.

- `influxdb/`: InfluxDB server and NATS → InfluxDB logger
- `clickhouse/`: ClickHouse server and NATS → ClickHouse logger ([setup](clickhouse/README.md))
- `postgres/`: PostgreSQL server and NATS → PostgreSQL logger
- `reductstore/`: ReductStore server and NATS → ReductStore logger

The loggers are versioned with the CLI (their `pyproject.toml` version is the CLI release they ship with) and are built locally from each template (`docker compose build`); no images are published. All four speak PUDA Edge Protocol 1.0 ([spec](../../docs/edge-protocol/edge-protocol-v1.0.md)): Python SDK `0.1.0rc1`+, CLI `0.2.0-rc1`+, no compatibility with 0.1.x setups (CLI 0.1.x, SDK 0.0.x). See [Upgrading to v0.2.x](https://docs.puda.co/docs/0.2.0/upgrading-to-0.2.x). As observers they:

- never subscribe to `puda.*.cmd.immediate`, `cmd.ping` or `update`, and record immediate commands from `RESPONSE_IMMEDIATE`;
- never create, update or delete the provisioned streams (`infra/nats/jetstream/setup_streams.sh`); if one is missing they refuse to start and name it;
- store queued commands, responses, telemetry, entity events and run events, with exact nanosecond event times;
- require `header.protocol_version` on commands and responses and the `{timestamp, data}` telemetry wrapper; invalid messages are logged and dropped (terminated);
- support TLS + payload encryption with `PUDA_NATS_CA` and `PUDA_E2E_KEY_FILE`, following key rotation; a plaintext payload while keyed, or a sealed payload without a key, is logged and dropped (terminated, never retried; §13.4).

## Tests

The shared behaviour of all four loggers is tested in one place,
[`contract/`](contract/README.md), against a real `nats-server` and the real
databases (InfluxDB: the subscriber's line-protocol output):

```bash
cd services/logger/contract
PUDA_NATS_SERVER=/path/to/nats-server CLICKHOUSE_BINARY=/path/to/clickhouse \
REDUCTSTORE_BINARY=/path/to/reductstore uv run pytest -q -rs
```

Each template keeps only unit tests for what is specific to it (`uv run pytest -q`
in its `logger/` directory).

These are templates for users, not part of the repository's uv workspace. Each
logger pins the published `puda` package from PyPI, so a folder copied into a
deployment repository builds exactly as it does here. To copy one, for example
InfluxDB, from the root of your deployment repository:

```bash
mkdir -p services/influxdb
curl -fsSL https://github.com/PUDAP/puda/archive/refs/heads/main.tar.gz \
  | tar -xz --strip-components=4 -C services/influxdb puda-main/services/logger/influxdb
```

See [Logging service](https://docs.puda.co/docs/0.2.0/observability/logging-service) for the full setup.
