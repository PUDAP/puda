# Edge protocol integration tests

Each test class starts a private `nats-server` on free loopback ports,
provisions it from `infra/nats/jetstream/streams/*.json` (as
`setup_streams.sh` does), runs `edge_driver.py` as a real edge subprocess and
drives it with raw protocol envelopes. They cover the behaviour specified in
`docs/edge-protocol/`, grouped by area:

| File | Covers |
|---|---|
| `test_it_run.py` | run lifecycle, ping, fail-stop, removed verbs, offline edges, `command_id` matching |
| `test_it_stop.py` | estop, `end` / `end --abort`, lifecycle hooks, a driver without hooks |
| `test_it_pause.py` | pause hold, resume order, estop and reset while paused |
| `test_it_delivery.py` | results across broker outages and crashes, queue cap, NAK order |
| `test_it_connection.py` | broker restarts: one connection, one pull loop, pause kept |
| `test_it_provisioning.py` | missing streams created, existing ones never modified |
| `test_it_malformed.py` | malformed envelopes, unknown-field echo, `update` requests |

```bash
cd libs/python-sdk
PUDA_NATS_SERVER=/path/to/nats-server uv run pytest tests/integration
```

Without `PUDA_NATS_SERVER` the binary is looked up on `PATH`; if none is found
the tests are skipped. Nothing outside the temporary broker directory is
touched, and no CLI profile or key is read.

- `nats_harness.py`: `Broker`, `Edge`, `Wire` (raw client that records every
  response) and `EdgeTestCase` (one broker per class, a fresh machine and edge
  per test).
- `edge_driver.py`: the edge process, a thin launcher for the drivers in
  [`tests/edge/driver.py`](../../../../tests/edge/driver.py) (the test-edge
  simulator). `full` runs `Driver`, which implements every lifecycle hook
  (`pause`, `resume`, `reset`, `estop`, `abort`, `shutdown`) and the
  controllable `hold` (stopped by estop/abort), `stuck` (ignores them) and
  `fail` commands; `minimal` runs `MinimalDriver`, which has no hooks. Its slow
  command is `hold`, because `wait` is a CLI built-in in protocols. Driver
  calls are logged as `EXEC <command>`. `--key-file` and `--ca` run it against
  an encrypted `tls://` broker (`Broker(tls=True)`, `Edge`/`Wire(key_file=...)`).

The repository e2e suite ([`tests/e2e`](../../../../tests/e2e)) reuses this
harness with the built CLI.
