# PUDA Edge Protocol 1.0

| | |
|---|---|
| Status | Release candidate. Shipped with the reference releases below; normative text changes only with a new protocol version (§2). |
| Protocol version | `1.0`, carried as `header.protocol_version` in every command and response and as `protocol_version` in every pong. E2E frames are format `0x01`. |
| Reference implementations | Python SDK `0.1.0rc1` (`libs/python-sdk`, on PyPI as `puda`; requires nats-py ≥ 2.17). CLI `0.2.0-rc1` (`apps/cli`, GitHub prerelease `v0.2.0-rc1`). Both built from `main` at `53bef76`. Broker `nats-server 2.15.3` (`infra/nats`), provisioned by `infra/nats/jetstream/setup_streams.sh`. |
| Evidence | Payload examples in [`v1.0/examples/`](v1.0/examples/). Schemas in [`v1.0/schemas/`](v1.0/schemas/). E2E vectors in [`v1.0/vectors/`](v1.0/vectors/). Run [`v1.0/check.py`](v1.0/check.py) to validate them. |

This document specifies what a PUDA **edge** must do on the wire to be driven by the PUDA CLI, agents and loggers. An edge is the process that owns one machine. The spec is written so a second implementation, such as a C SDK on an ESP32, can interoperate without reading the Python source.

The key words MUST, MUST NOT, SHOULD, SHOULD NOT and MAY are used as in RFC 2119.

Behaviour is described in two ways:

- **Normative text** is the contract. A conforming edge MUST follow it.
- **Observed** notes record measurements of the Python reference. They are not requirements. Where an implementation deviates from the normative text, the normative text wins. §16 lists the deviations found in SDK 0.0.23 and the 0.1.0 fix for each.

---

## 1. Roles

| Role | Description | Reference |
|---|---|---|
| Edge | Owns one machine (`machine_id`). Consumes commands, publishes responses, state, catalog and telemetry. | `EdgeRunner` + `EdgeNatsClient` |
| Client | Sends commands and waits for responses. Examples: the CLI, agents, `CommandService`. | `apps/cli`, `puda.command_service` |
| Observer | Subscribes without sending. Examples: loggers, `puda machine watch`. Observers MUST NOT subscribe to `puda.<id>.cmd.immediate` (§8.3). | `services/logger` |
| Provisioner | Creates streams and KV buckets. | `infra/nats/jetstream/setup_streams.sh` |
| Broker | NATS with JetStream. | `nats:2.15.3` |

An edge serves exactly one `machine_id`. Several edges MAY share a host and a NATS connection pool, but each machine has its own subjects, consumers and KV keys.

## 2. Versioning

The protocol version is `MAJOR.MINOR`, and it is the only compatibility signal. Package versions (`sdk_version`, the CLI version) are informational: implementations are versioned independently, and a C SDK and the Python SDK that both speak `1.x` are interchangeable.

- Every command and response carries `header.protocol_version`. Clients MUST send `"1.0"` under this spec. An edge MUST refuse a command whose `header.protocol_version` is missing, is not two dot-separated decimal numbers, or has a major other than its own: it is an invalid envelope (§8.4), answered `EXECUTION_ERROR` "Invalid command envelope: header.protocol_version: …" and never executed ([example](v1.0/examples/response-queue-protocol-mismatch.json)). A response echoes the request's value.
- Every pong carries `protocol_version`, the version the edge speaks. Clients judge an edge by its major: the CLI supports `1.x`, reports any other value (or none) as unsupported in `puda machine list`/`info` and `puda healthcheck`, and does not block on it.
- A minor version only adds: new optional fields, verbs or codes. So that any `1.x` edge works with any `1.x` client:
  - Receivers MUST ignore unknown JSON fields.
  - An edge MUST echo unknown envelope fields unchanged in its response (§8.1).
  - Receivers MUST accept a response `code` they do not know and treat the response as an error with that code (§8.6).
- Changing a subject, consumer name, required field, ack rule, reply rule or the E2E frame layout requires a new major version, which is a breaking release of every client and edge implementation. There is no negotiation and no support for older majors.
- Commands carry no per-command version.

## 3. Machine identity

- `machine_id` MUST match `^[A-Za-z0-9_-]+$`. It SHOULD be lowercase and hyphenated, for example `opentron`, `esp32-pump-1`.
- `machine_id` is used verbatim as a subject token, a KV key and part of a durable consumer name. The Python edge and the CLI ping path replace `.` with `-` in subjects. The CLI command path and KV keys do not. An ID containing `.` therefore resolves to different subjects on different paths, which is why `.` is forbidden.
- The machine description advertised in the pong is a single line, typically the first paragraph of the driver class docstring.

## 4. Transport

### 4.1 NATS connection

- An edge MUST speak the NATS client protocol with **headers** (`HPUB`/`HMSG`). Headers carry JetStream status codes (`408`, `404`, `409`), `KV-Operation` markers and `Nats-Subject` on KV reads.
- Server URLs are either all `nats://` or all `tls://`. Mixing them is a configuration error.
- With `tls://`, the edge MUST verify the server certificate against an explicitly configured CA file. The Python edge takes it as `EdgeNatsClient(ca_file=…)` and the E2E key file (§13.1) as `e2e_key_file=…`; the SDK reads no environment variables for either, so deployments pass their own settings (the loggers and CLI use `PUDA_NATS_CA` and `PUDA_E2E_KEY_FILE`). Reference deployments use server-only TLS; client certificates are not required.
- Authentication: reference deployments run without broker authentication; access is controlled at the network layer. Edges SHOULD support token or user/password authentication for deployments that add it. NKEY and JWT support is OPTIONAL in 1.0.
- Reconnect: the edge MUST reconnect forever. The reference waits 2 s between attempts and uses a 10 s connect timeout. After a reconnect the edge MUST restore every subscription and consumer binding (§7) and republish its state (§10).

### 4.2 Message size

The broker allows 64 MB payloads. An edge MUST accept command messages of at least 16 KiB and MAY reject larger ones with `EXECUTION_ERROR`. The test edge's catalog value (§11) is about 13 KB, so an edge MUST also be able to publish its own catalog in one message.

### 4.3 Time

Every timestamp in this protocol is UTC ISO 8601, `YYYY-MM-DDTHH:MM:SS[.f]Z`; receivers MUST accept whole and fractional seconds (up to 9 digits). The reference SDK and CLI emit nanoseconds (`YYYY-MM-DDTHH:MM:SS.nnnnnnnnnZ`), so messages from the same second still differ in time; loggers that key rows on a timestamp need this. Earlier references, and the examples here, use whole seconds.

An edge MUST have a synchronised wall clock (for example SNTP on an ESP32) before it publishes state or responses. Until then it MAY publish only heartbeats.

## 5. Provisioning

Provisioning is the operator's job, not the edge's. `setup_streams.sh` applies the stream configs in `infra/nats/jetstream/streams/*.json` and creates the KV buckets below. It requires `REPLICAS` (1 for a single node, 3 for the three-node cluster) and sets it on every stream and bucket. Re-running it updates existing streams to the files and changes only the replica count of existing buckets.

| Name | Kind | Subjects / key | Retention and settings |
|---|---|---|---|
| `COMMAND_QUEUE` | Stream | `puda.*.cmd.queue` | `workqueue`, file storage, `discard: new`, `max_msgs_per_subject: 10`, `discard_new_per_subject: true` |
| `RESPONSE_QUEUE` | Stream | `puda.*.cmd.response.queue` | `interest`, file storage, `max_age` 24 h |
| `RESPONSE_IMMEDIATE` | Stream | `puda.*.cmd.response.immediate` | `interest`, file storage, `max_age` 24 h |
| `ENTITY_EVENTS` | Stream | `puda.entity.link`, `puda.entity.add` | `interest`, file storage, `max_age` 30 days, `duplicate_window` 2 min (§12.1) |
| `RUN_EVENTS` | Stream | `puda.run.start`, `puda.run.note`, `puda.run.end` | `interest`, file storage, `max_age` 30 days, `duplicate_window` 2 min (§12.2) |
| `MACHINE_STATE` | KV | key `<machine_id>` | history 1 |
| `MACHINE_COMMANDS` | KV | key `<machine_id>` | history 1 |
| `E2E_KEYRING` | KV | key `current` | history 1 |
| `E2E_KEYFILES` | KV | `cli/<id>` | history 1; written by the CLI only |
| `LIVESTREAMS` | KV | — | history 1; not used by edges |

The broker config (`infra/nats/*/nats.conf`) sets `max_payload: 64MB` and JetStream limits of 4 GB memory and 10 GB file storage per server. No stream or consumer is defined for `puda.<id>.cmd.immediate` (§8.3).

`COMMAND_QUEUE` holds at most **10 commands per machine** (`max_msgs_per_subject: 10`), counting a delivered command not yet acked. With `discard_new_per_subject: true` the broker refuses an 11th publish with `503`, error code `10077`, "maximum messages per subject exceeded", stores nothing and deletes nothing. A client MUST treat this as "queue full" and MUST NOT retry it blindly; the CLI reports it as `queue full` naming the machine. Without `discard_new_per_subject` the broker would instead delete the machine's oldest message, possibly the running command, so provisioning MUST set it. Clients that wait for each response before sending the next command (the CLI and `CommandService` do) keep at most two messages per machine in the stream.

Rules:

- An edge MUST work against these pre-provisioned objects without creating or modifying any of them.
- An edge MUST NOT update or delete a stream or bucket (`STREAM.UPDATE`, `STREAM.DELETE`). An update replaces the whole config, so it can overwrite provisioned settings such as replicas or `max_msgs_per_subject`. If an existing object does not match this table, the edge MUST leave it unchanged and SHOULD log the mismatch.
- An edge MAY call `STREAM.INFO` to check that an object exists, and MAY create one that is **missing** (`STREAM.CREATE`) with the settings in the table, logging a warning that the broker is unprovisioned. This keeps development brokers usable without `setup_streams.sh`. A Core edge (§15) SHOULD instead log the problem and retry.
- Writing a KV value needs no API call. Publishing to `$KV.<bucket>.<key>` through JetStream is enough (Appendix A).

The reference calls `STREAM.INFO` on the three command and response streams and opens the `MACHINE_STATE` and `MACHINE_COMMANDS` buckets on every connect; it creates only what is missing.

## 6. Subject map

`<id>` is the `machine_id`. Payloads are JSON (UTF-8). When E2E is enabled every payload is sealed, including the literal `ping` (§13).

| Subject | Transport | Direction | Payload | Required (Core) |
|---|---|---|---|---|
| `puda.<id>.cmd.queue` | JetStream `COMMAND_QUEUE` | client → edge | [NATSMessage](v1.0/schemas/nats-message.schema.json) command | MUST |
| `puda.<id>.cmd.immediate` | core request/reply | client → edge, reply edge → client | NATSMessage command → NATSMessage response on the inbox | MUST |
| `puda.<id>.cmd.response.queue` | JetStream `RESPONSE_QUEUE` | edge → clients | NATSMessage response | MUST |
| `puda.<id>.cmd.response.immediate` | JetStream `RESPONSE_IMMEDIATE` | edge → observers | copy of each immediate reply, for history | MUST |
| `puda.<id>.cmd.ping` | core request/reply | client → edge | literal `ping` → [pong](v1.0/schemas/pong.schema.json) | MUST |
| `puda.cmd.ping` | core request/reply, fleet broadcast | client → all edges | literal `ping` → pong | MUST |
| `$KV.MACHINE_STATE.<id>` | JetStream KV put | edge → | [state](v1.0/schemas/machine-state.schema.json) | MUST |
| `$KV.MACHINE_COMMANDS.<id>` | JetStream KV put | edge → | [catalog](v1.0/schemas/machine-commands.schema.json) | MUST |
| `puda.<id>.tlm.heartbeat` | core publish | edge → | `{"timestamp"}` | MUST |
| `puda.<id>.tlm.health` | core publish | edge → | `{"timestamp","data":{cpu,mem,temp}}` | MAY |
| `puda.<id>.tlm.stream.<name>` | core publish | edge → | `{"timestamp","data":{…}}` | MAY |
| `puda.<id>.evt.log` | core publish | edge → | `{"timestamp","log_level","msg",…}` | SHOULD |
| `puda.<id>.evt.alert` | core publish | edge → | `{"timestamp","type","severity",…}` | MAY |
| `puda.<id>.evt.media` | core publish | edge → | `{"timestamp","media_url","media_type",…}` | MAY |
| `puda.<id>.update` | core publish | client → edge | NATSMessage command `update` | SHOULD |
| `puda.<id>.update.response` | core publish | edge → client | NATSMessage response | SHOULD, with `update` |
| `puda.entity.link` | JetStream `ENTITY_EVENTS` | client or edge → observers | [entity link](v1.0/schemas/entity-link.schema.json) (§12.1) | MAY |
| `puda.entity.add` | JetStream `ENTITY_EVENTS` | client → observers | [entity](v1.0/schemas/entity.schema.json) (§12.1) | — |
| `puda.run.start` | JetStream `RUN_EVENTS` | client → observers | [run start](v1.0/schemas/run-start.schema.json) (§12.2) | — |
| `puda.run.note` | JetStream `RUN_EVENTS` | client → observers | [run note](v1.0/schemas/run-note.schema.json) (§12.2) | — |
| `puda.run.end` | JetStream `RUN_EVENTS` | client → observers | [run end](v1.0/schemas/run-end.schema.json) (§12.2) | — |
| `$KV.E2E_KEYRING.current` | KV read/watch | → edge | [keyring record](v1.0/schemas/keyring-record.schema.json), sealed | MUST when E2E is on |

## 7. Startup and reconnect sequence

On every successful connect, and after every reconnect, an edge MUST:

1. If E2E is configured, read `E2E_KEYRING/current` and adopt it (§13.5) **before** consuming commands. On process start, also read its own `MACHINE_STATE/<id>` before consuming commands or putting state: the `run_id` and `running` marker the previous process left there decide §9.2 rows 0b, 0c and 5. If the value cannot be read or opened, or its `running` does not have the form of §10, row 0c does not apply.
2. Subscribe to `puda.<id>.cmd.ping` and `puda.cmd.ping`.
3. Subscribe to `puda.<id>.cmd.immediate` (§8.3) and bind the queue consumer (§8.2).
4. Subscribe to `puda.<id>.update` if it supports updates.
5. Put the catalog to `MACHINE_COMMANDS/<id>`.
6. Put state `idle` with the active `run_id` (normally `null` after a restart) to `MACHINE_STATE/<id>`, or `estopped` if the estop latch is set (§9.6).
7. Start heartbeats (§12).

An edge MUST hold exactly one connection per machine. After a disconnect it MUST either reconnect that connection or close it before opening another, so it never answers a ping or an immediate command twice. The active run survives a broker restart, because it lives in edge memory (§9.1).

## 8. Commands

### 8.1 Envelope

Commands and responses share one envelope ([schema](v1.0/schemas/nats-message.schema.json), [example](v1.0/examples/command-queue.json)):

```json
{
  "header": {
    "protocol_version": "1.0",
    "message_type": "command",
    "user_id": "00000000-0000-4000-8000-000000000001",
    "username": "puda",
    "machine_id": "proto-test",
    "run_id": "22222222-2222-4333-8444-555555555555",
    "timestamp": "2026-11-23T13:25:24Z",
    "command_id": "6f1c2a4e-9b7d-4c3e-8a21-5d0f7e9b3c11"
  },
  "command": {
    "name": "echo",
    "params": {"message": "hi"},
    "step_number": 1,
    "machine_id": "proto-test"
  }
}
```

- `header.protocol_version` is required (§2).
- `header.command_id` is required on queued commands: a UUID set by the client, new for each command and kept across publish retries. The edge MUST refuse a queued command without it as a malformed envelope (§8.4, §9.2 row 1), and echoes it like any header field ([command](v1.0/examples/command-queue.json), [response](v1.0/examples/response-queue-success.json)). The reference clients also send it as the JetStream `Nats-Msg-Id`, so a retried publish is not queued twice. Immediate commands do not need it: the reply inbox matches the reply to its request.
- `command.step_number` is the order in which a client sends the commands of a run. Commands with the same number were sent together; a command sent later has a higher number, even if an earlier one is still running. The edge only echoes it: it does not order or hold commands by it.
- `command.kwargs` is optional; the CLI omits it. Before dispatch the edge MUST merge `kwargs` over `params`, with `kwargs` winning on conflict.
- `header.run_id` may be a UUID string, `null`, or the empty string. The CLI sends `""` for `pause`, `resume` and `reset` (observed in every capture of those commands).
- `command.params` of an immediate verb carries its options. The only one defined is `end`'s `abort` (§9.3).
- The edge MUST treat `header`, `command` and `response` as opaque beyond the fields defined here, and MUST echo them back unchanged (§8.4).

### 8.2 Queue consumer

| Item | Value |
|---|---|
| Stream | `COMMAND_QUEUE` |
| Durable name | `cmd_queue_<id>` |
| Kind | Pull |
| Config | `{"durable_name":"cmd_queue_<id>","filter_subject":"puda.<id>.cmd.queue","ack_policy":"explicit","deliver_policy":"all"}`. Server defaults apply: `ack_wait` 30 s, `max_deliver` −1. |

- If the durable exists with a different `filter_subject`, `ack_policy` or `deliver_policy`, the edge MUST delete and recreate it. Otherwise it MUST reuse it, so a backlog survives restarts.
- The edge MUST start queued commands in delivery order, and run them **one at a time** unless both are concurrent (§8.7). It MUST NOT request the next message until the current one is acked, terminated or, if it is concurrent, started; and MUST NOT request one while paused (§9.4). The reference uses `{"batch":1,"expires":999900000}` in a loop. An embedded edge MAY use a longer `expires`, for example 30 s.
- While a queued command runs, or is held (§8.7), longer than `ack_wait`, the edge MUST send `+WPI` (in progress) for it at an interval shorter than `ack_wait`. The reference sends it every 25 s.
- Acknowledgements go to the delivered message's reply subject `$JS.ACK.COMMAND_QUEUE.cmd_queue_<id>.…`. An empty body and `+ACK` are equivalent. The reference sends an empty body for ack, `+TERM` for terminate, and `-NAK` (confirmed, §9.4) only for a message delivered at the instant of pausing.

### 8.3 Immediate requests

Immediate commands (`start`, `end`, `pause`, `resume`, `reset`, `estop`) are **core NATS request/reply**. There is no stream, consumer or ack.

- The client publishes the command to `puda.<id>.cmd.immediate` with a reply subject (an inbox). It MUST publish with headers enabled, so that the broker answers a `503` no-responders status when no edge is subscribed.
- The edge subscribes to `puda.<id>.cmd.immediate` (core, no queue group) and MUST answer every request that has a reply subject **exactly once**, on that reply subject, including malformed ones (§8.4).
- Nothing is stored. A command sent while the edge is offline is never delivered: the client gets no responders at once, and the command cannot act later. This is why immediate commands are not JetStream: a stored `start`, `reset` or `estop` replayed minutes later is a hazard (D-5).
- **Only the edge subscribes to this subject.** Any other subscriber (a logger, a tap, a stream) creates interest, so the broker no longer answers no responders for an offline machine and clients wait for their timeout instead. A JetStream stream bound to the subject also answers every request with a PubAck. Observers record immediate commands from `RESPONSE_IMMEDIATE` (§8.4), which carries the full header and command.
- Immediate commands MUST be processed **concurrently** with a running queued command. `pause`, `end` with `abort`, and `estop` exist to act while a queued command is running.
- `estop` MUST NOT wait behind another immediate command, such as a slow driver `pause` or `reset` hook. Other verbs SHOULD be applied in arrival order. The reference handles each request in its own task: `estop` runs at once, the rest take turns through a fair lock.
- Client side: a no-responders status means the machine is offline and nothing happened. A timeout without a reply means the outcome is unknown; the command may have run. Every immediate verb is safe to retry (§9.3), so a client MAY resend after a timeout.
- Clients SHOULD NOT buffer publishes while reconnecting (the CLI sets `ReconnectBufSize(-1)`), so a command fails at once instead of being sent late.

### 8.4 Responses

For every command it acts on, the edge MUST produce exactly one response:

- **Queued command:** published through JetStream to `puda.<id>.cmd.response.queue`, and stored (PubAck) **before** the command message is acked or terminated. If the broker is unreachable the edge MUST keep retrying, sending `+WPI` meanwhile, so a result is never lost. It SHOULD set `Nats-Msg-Id: <machine_id>:<stream sequence>` so that re-sending the same result is a duplicate JetStream drops.
- **Immediate command:** sent as the reply on the request's reply subject (sealed with that inbox as AAD, §13.3), then published as a copy to `puda.<id>.cmd.response.immediate` for observers. The reply comes first so that recording never delays it. Clients wait for the reply, not for the copy.

The response is the received message with these changes:

- `header.message_type` set to `"response"`.
- `header.timestamp` set to the response time.
- `response` added:

```json
"response": {
  "status": "success",
  "started_at": "2026-11-23T13:25:25Z",
  "completed_at": "2026-11-23T13:25:26Z",
  "code": null,
  "message": null,
  "data": {"message": "hi"}
}
```

Rules:

- `header.run_id`, `header.machine_id`, `command.step_number` and, for a queued command, `header.command_id` MUST be byte-identical to the request. Clients MUST match the response to a queued command by `header.command_id`; run, step and machine together are not unique.
- `started_at` and `completed_at` are both from the edge's clock. The response to a queued command MUST contain `started_at`: the time the edge started the command, taken just before it puts the `busy` state and calls the driver. It is the same value as in `running` (§10). It can be much later than the command was sent, because the command may have waited (§8.2, §8.7, §9.4). It is `null` if the driver was not called, and in the outcome-unknown answer of §9.2 row 0b, where the edge cannot tell. For other responses it is `null` or absent. Whether two commands overlapped is read from these times, not from `step_number`.
- On error, `status` is `"error"`, and `code` (§8.6) and `message` are set.
- `data` is a JSON object or `null`. A handler result that is not an object MUST be wrapped as `{"result": <value>}`. A handler returning `false` is a **success** with `{"result": false}` ([example](v1.0/examples/response-queue-bool-false.json)).
- Python adds `"kwargs": {}` to the echoed `command` when it was absent. Edges MAY do the same.
- Storing the result before the ack means an edge that dies in between leaves the message unacked, so JetStream redelivers it. A redelivery MUST NOT run the command again (§9.2 rows 0a and 0b).
- **Graceful shutdown** is the only case where the edge may give up storing a result: it answers a command still running `COMMAND_CANCELLED` (§9.2 row 10b) and stops retrying after a bounded time (the reference waits 5 s). If the result was not stored, the message is still unacked, so after restart it is redelivered and answered under row 0b instead.

**Malformed commands.** A payload that opens (§13.4) but is not a valid envelope:

- MUST NOT act, and MUST NOT be redelivered: a queued message is terminated. An immediate request is not stored, so there is nothing to ack.
- MUST NOT change the run or the machine state.
- MUST be answered `EXECUTION_ERROR` "Invalid command envelope: <field>: <problem>" when it is **correlatable**: a JSON object with a `header` object whose `machine_id` is a string and `run_id` a string or `null`, and a `command` object whose `step_number` is an integer. The response echoes the received object as in the rules above ([example](v1.0/examples/response-queue-malformed.json)).
- Otherwise a queued message is dropped and logged; no client can match a response to it. An immediate request is still answered on its reply subject, because the reply needs no correlation: the body is `{"response": {…EXECUTION_ERROR…}}` without `header` or `command`. It is not recorded on `RESPONSE_IMMEDIATE`.
- A missing or unsupported `header.protocol_version` (§2) is an invalid envelope like any other.

### 8.5 Driver command dispatch

- Only commands listed in the catalog (§11) are dispatchable. Names starting with `_` MUST be rejected.
- An unknown name gets `UNKNOWN_COMMAND` with the message `Unknown or restricted command: <name>`.
- Handler failure MUST produce `status: error`, `code: EXECUTION_ERROR`, and a `message` that describes the failure (targets, hardware response). Never report failure with a "successful" `false`.
- Lifecycle hook names (§11.2) sent through the queue MUST be rejected with `EXECUTION_ERROR`, matched case-insensitively, in place of dispatch (§9.2 row 7, after the run checks). The reference messages are `<verb> is an immediate command; use puda machine <verb> <machine_id>` for `pause`, `resume`, `reset` and `estop`, `abort is a lifecycle hook; use puda machine end <machine_id> --run-id <run_id> --abort`, and `shutdown is a lifecycle hook and is not remotely callable`. Sent as an immediate command, `abort` and `shutdown` are unknown verbs (`UNKNOWN_COMMAND`).
- A second queued command cannot reach the driver while one runs, unless §8.7 allows it. If an implementation lets it get that far anyway, it MUST reply `EXECUTION_LOCKED`.

### 8.6 Response codes

| Code | Meaning |
|---|---|
| `UNKNOWN_COMMAND` | Name not in the catalog, or an unknown immediate verb. |
| `EXECUTION_ERROR` | Handler raised; envelope problem (missing `run_id` on queue, missing command); estop via queue. |
| `EXECUTION_LOCKED` | Another queued command holds the execution lock, or `end` without `abort` while a command of the run is running (§9.3). |
| `COMMAND_CANCELLED` | The running queued command was stopped by `estop` or `end` with `abort`, or the edge shut down while it ran. |
| `RUN_ID_MISMATCH` | No active run, a different active run, `end` for an inactive run, or `start` while another run is active. |
| `MISSING_RUN_ID` | `start` or `end` without a `run_id`. |
| `MACHINE_ESTOPPED` | Queued command, `start` or `resume` while the estop latch is set. |

A later `1.x` minor may add codes (upper case, digits and `_`). A receiver MUST accept a code it does not know, and treat it as `status: "error"` with that code; it MUST NOT reject the envelope.

### 8.7 Concurrent commands

A catalog entry with `concurrent: true` (§11.1) marks a command that may run at the same time as other concurrent commands of the same machine, for example measurements on two channels of one instrument. Supporting this is optional: an edge that does not simply publishes no such entry.

- A queued command MAY start while others run only if it and **all** running commands are concurrent and have the same `run_id`. Any other command needs the machine to itself.
- A command that may not start yet is **held**: not answered, kept alive with `+WPI`, and not overtaken. The edge does not request the next message until the held one has started or been answered.
- When a held command can start, the edge MUST evaluate §9.2 rows 2–8 again, because a pause, `estop`, `end` or failure may have happened meanwhile. If the machine is paused while a command is held, the command is returned as in row 3.
- Each command has its own response and is acked or terminated on its own. Responses can arrive in another order than the commands were sent; clients match them by `header.command_id` (§8.4).
- Commands that conflict, such as two on the same channel, are the driver's to refuse. The edge does not know which parameters conflict, so the refusal is an ordinary `EXECUTION_ERROR` (§9.2 row 9) and ends the run.
- Clients MAY send several commands of one protocol step to the same machine if all of them are concurrent. An edge that does not support this runs them one after another.

## 9. Run model and command semantics

### 9.1 Runs

- An edge holds at most one active `run_id`. It lives in memory only; after an edge restart there is no active run.
- Queued commands MUST carry the active `run_id`. `start` sets it, and `end`, `reset` and `estop` clear it.
- **An error from running a queued command ends the active run**: rows 0b and 7–10 of §9.2. A later queued command of that run is answered with why the run ended (row 5). The edge clears the run and terminates the message, and clients must send a new `start` to continue. Rejections before anything runs (rows 1–6) leave the run unchanged. Other commands of the run that are already running (§8.7) are **not** stopped: they finish and are answered normally, with their data. Nothing new starts, and a failure among them does not affect a run started since. To stop them, use `end` with `abort` (§9.8) or `estop`.

### 9.2 Queued command decision table

The edge MUST evaluate these checks in the order of the table: 0a, 1, 0c, 0b, 2, 3, … A malformed message (row 1) never ran, so it is rejected before rows 0c and 0b. Row 0b comes before the estop latch (row 2), so a command that may already have run is reported as outcome unknown rather than as refused. The edge MUST remember the results of at least its last queued command by stream sequence; the reference keeps 64. Rows 0a and 0b make every queued command run at most once even though results are stored before the ack (§8.4): a redelivery that already has a result is answered again, and one without is never run: it is skipped when the previous process's `running` marker (§10) shows it never started (row 0c), and reported as outcome unknown when it may have started (row 0b). After a restart, every command queued before it is skipped, never run: rows 0c and 5. Clients match responses by `header.command_id` (§8.4).

| # | Condition | Ack | Response | Run | State |
|---|---|---|---|---|---|
| 0a | Redelivered, and this edge has the result of that stream sequence | as before | the same result again (same `Nats-Msg-Id`) | — | — |
| 1 | Payload unreadable or not a valid envelope | `+TERM` | `EXECUTION_ERROR` if correlatable (§8.4), else none | — | — |
| 0c | Redelivered (delivery count > 1: the `<delivered>` token of the reply subject `$JS.ACK.<stream>.<consumer>.<delivered>.…`) with no result on record, not NAKed by this edge on pause, the previous state was read (§7) and no entry of its `running` has this command's `command_id` | `+TERM` | `COMMAND_CANCELLED` "Skipped: delivered before the edge restarted, or in a lost delivery, and never started; it was not run" | — | — |
| 0b | As 0c, but an entry of `running` has this command's `command_id`, or the previous state could not be read | `+TERM` | `EXECUTION_ERROR` "Redelivered without a result: the edge restarted while handling this command. Outcome unknown; it was not run again" | cleared | — |
| 2 | Estop latch set | `+TERM` | `MACHINE_ESTOPPED` "Machine emergency stopped; send reset before queuing commands" | — | — |
| 3 | Paused | `-NAK`, confirmed (§9.4) | none; redelivered after resume | — | — |
| 4 | `run_id` is `null` | `+ACK` | `EXECUTION_ERROR` "Command requires run_id" | — | — |
| 5 | `run_id` is not the active run | `+ACK` | the first that applies: `COMMAND_CANCELLED` "Skipped: run <run_id> was active when the edge restarted; this command was not run. Send start to begin a new run" (the previous state's `run_id`, or the `run_id` of an entry in its `running`, §7); `RUN_ID_MISMATCH` "Run <run_id> ended: <reason>. This command was not run; send start to begin a new run" (a run this edge ended; reasons below); `RUN_ID_MISMATCH` "No active run: run <run_id> was never started on this edge, or the edge restarted since. This command was not run; send start first" (no run is active) | — | — |
| 6 | Another run is active, and neither of row 5's first two messages applies | `+ACK` | `RUN_ID_MISMATCH` "Run ID mismatch: run <active> is active, got <run_id>. This command was not run" | — | — |
| 7 | Command is a lifecycle hook (§11.2) | `+TERM` | `EXECUTION_ERROR` naming the CLI action (§8.5) | cleared | `busy` → `error` |
| 8 | Name not dispatchable | `+TERM` | `UNKNOWN_COMMAND` | cleared | `busy` → `error` |
| 9 | Handler raises | `+TERM` | `EXECUTION_ERROR` | cleared | `busy` → `error` |
| 10 | Stopped by `estop` or `end` with `abort`, answered when the driver call returns | `+TERM` | `COMMAND_CANCELLED` "Stopped by estop" / "Stopped by end --abort" (`data` is the handler's result) | cleared | `estopped`, or `idle` + `null` after abort |
| 10b | Edge shut down gracefully while the command ran | `+ACK` | `COMMAND_CANCELLED` "Command cancelled", best effort (§8.4) | cleared | `offline` |
| 11 | Success | `+ACK` | `success`, `data` | kept | `busy` → `idle` |

Row 5 reasons, from the reference: `completed`, `aborted by end --abort`, `cleared by reset`, `cleared by estop`, `step <n> (<name>) failed with <code>`, `step <n> (<name>) was redelivered with its outcome unknown`, `the edge shut down during step <n> (<name>)`. The texts are informative; clients branch on the code.

Row 3 only applies to a message delivered at the instant the edge paused; otherwise a paused edge does not pull (§9.4). When the message is redelivered, rows 2 and 3 apply again, so after an estop it is terminated with `MACHINE_ESTOPPED`.

### 9.3 Immediate commands

Immediate verbs are matched case-insensitively. Any other name is answered `UNKNOWN_COMMAND` "Unknown immediate command: <name>"; driver commands are only reachable through the queue.

Every verb is safe to repeat, so a client that timed out (§8.3) can resend it: `start` of the run that is already active answers `success` with `data: {"already_started": true}` ([example](v1.0/examples/response-immediate-start-repeat.json)); `end` of a run that already ended answers `already_ended` (§9.8); `pause`, `resume`, `reset` and `estop` are idempotent.

| Verb | Precondition | Effect | Response | State |
|---|---|---|---|---|
| `start` | `run_id` set; no estop latch; no other active run | Run becomes active | `success` (`already_started` if it was) / `MISSING_RUN_ID` / `MACHINE_ESTOPPED` / `RUN_ID_MISMATCH` "cannot start, <active> is currently running" | `idle` + `run_id` |
| `end` | `run_id` = active run, and no command of the run running unless `params.abort` | Run cleared; see §9.8 | `success` / `EXECUTION_LOCKED` / `MISSING_RUN_ID` / `RUN_ID_MISMATCH` "Run <id> not active" | `idle`, `run_id: null` |
| `pause` | — | Pause latch set; driver `pause` hook called if implemented (§11.2) | Driver result, or `success` if absent | `paused` + active run (`estopped` while latched) |
| `resume` | No estop latch | Pause latch cleared; driver `resume` called if present | Driver result, or `success` if absent / `MACHINE_ESTOPPED` | `idle` + active run, or `busy` if a command is running |
| `reset` | — | Run cleared; driver `reset` called if present. On success the estop latch is cleared. | Driver result, or `success` if absent | `idle` on success; on failure `error`, or `estopped` if the latch is still set |
| `estop` | — | §9.6 | — | `estopped` |

Notes:

- "Driver result, or `success` if absent" is the normative rule. A machine without a `pause` method still pauses.
- There is no `cancel` verb. It is answered `UNKNOWN_COMMAND` "Unknown immediate command: cancel" like any other unknown name ([example](v1.0/examples/response-immediate-cancel-unknown.json)). A driver method named `cancel` is dispatched only through the queue.
- `pause` and `resume` do not change the run. The `run_id` they put in state is the **active** run (or `null`), never `header.run_id`.

### 9.4 Pause

Pause **holds the queue**; resume continues it in order.

- Queued commands that are already running continue and are answered normally.
- While paused the edge MUST NOT pull from `COMMAND_QUEUE`. Commands published meanwhile stay in the stream, unanswered.
- A message already delivered when the pause took effect MUST be returned with `-NAK` and not answered. The edge MUST wait for the server to confirm the NAK before its next pull (send `-NAK` as a request to the message's reply subject; the server replies with an empty message), so the message is back at the head of the redelivery queue and runs first on resume. A fire-and-forget NAK can reach the server after the next pull, which then delivers a newer command first.
- `resume` restarts pulling. Held and backlogged commands then go through §9.2 in delivery order; commands of a run that ended meanwhile get `RUN_ID_MISMATCH`.
- `estop` while paused releases the hold: the backlog, including a NAKed message, is pulled and terminated with `MACHINE_ESTOPPED` (§9.6). A later `reset` leaves the pause latch set.
- Pause does not affect immediate commands.
- Clients wait for queued responses without a timeout, so a paused command answered later is not an error for them.

### 9.5 Busy status

`run_status` in the pong is `busy` while any queued command executes and `idle` otherwise. It is not persisted.

### 9.6 Emergency stop

On `estop` the edge MUST, in this order:

1. Set the **estop latch** before anything else, so no queued command can start. The edge MUST check the latch, and whether the command was marked stopped (step 3, §9.8), immediately before it hands a queued command to the driver, with nothing that can yield in between (no I/O, no `await`). A check made earlier, for example before putting `busy`, misses an estop that arrives in the meantime. A command stopped this way never reaches the driver; it is answered as in step 3, with `data: null`.
2. Issue the hardware stop without waiting behind a running queued command or any other immediate command (§8.3). The reference uses a dedicated thread pool that nothing else uses.
3. Mark **every** running queued command stopped. Each is answered `COMMAND_CANCELLED` and its message terminated **when its driver call returns**; the edge MUST NOT start another queued command before all have returned, so a stopped hardware call is never overlapped. The stop in step 2 is what makes them return, so it MUST stop everything the machine does, not one channel.
4. Clear the run, put state `estopped`, and publish `evt.log` at level `CRITICAL`.
5. Respond:
   - `success` with the driver's data, if the stop succeeded.
   - `EXECUTION_ERROR` "Driver estop failed: …", if it raised.
   - `success` with `data: {"hardware_stop": false}`, if the machine has no hardware stop ([example](v1.0/examples/response-immediate-estop-no-hardware-stop.json)). The latch is still set. Clients MUST tell the operator that no hardware stop was sent.

While latched:

- Queued commands → `+TERM`, `MACHINE_ESTOPPED`.
- `start` and `resume` → `MACHINE_ESTOPPED`.
- `pause` and `end` are processed normally.
- Every state publish reports `estopped`, except `offline` at shutdown.

Only a successful `reset` clears the latch.

On hardware with a physical e-stop input, the edge SHOULD also enter this latched state locally and publish `estopped`.

### 9.7 Backlog

`COMMAND_QUEUE` is a work-queue stream, so queued commands published while an edge is offline wait for it. After a restart there is no active run, so they are evaluated normally and get `RUN_ID_MISMATCH` (§9.2).

Immediate commands have no backlog: they are request/reply (§8.3), so one sent while the edge is offline fails at once with no responders and never reaches it. An edge therefore never sees a stale `start`, `estop` or `reset`, and needs no age check or binding order.

### 9.8 Ending and aborting a run

`end` is designed for clients, such as agents, that may act on a stale view of the machine: by default it never stops work, it explains a refusal, and repeating it is safe.

1. **Already ended.** If `run_id` is not active but was active recently on this edge (completed, cleared by an error, `reset` or `estop`), respond `success` with `data: {"already_ended": true}` and change nothing ([example](v1.0/examples/response-immediate-end-repeat.json)). The edge MUST remember at least the last ended run and SHOULD remember more; the reference keeps the last 64 since it started. Otherwise respond `RUN_ID_MISMATCH`. Exception: with `params.abort: true`, if commands of the ended run are still running (§9.1), stop them as in step 3 and respond with its `data` plus `already_ended: true`.
2. **Refusal.** If a queued command of the run is running and `params.abort` is not `true`, respond `EXECUTION_LOCKED` with `data.running` = `[{"name", "params", "step_number", "command_id", "elapsed_s"}, …]`, one entry per running command, and `data.queued` = the number of queued commands not yet answered behind it (`null` if unknown). The run stays active ([example](v1.0/examples/response-immediate-end-locked.json)).
3. **Abort.** With `params.abort: true` the edge MUST, without waiting for the running commands:
   1. Count `queued` before stopping anything.
   2. Mark every running command of the run stopped, and start the driver's `abort` hook if implemented (§11.2) on its own thread, without awaiting it. A hook that raises is logged and published as `evt.log` at level `ERROR`.
   3. Clear the run, put `busy` + `null` while a stopped command is still executing (`idle` + `null` otherwise), publish `evt.log` at level `WARNING`, and respond `success` with `data` = `{"aborted": [{name, params, step_number, command_id, elapsed_s}, …], "driver_abort": bool, "queued": int | null}` ([example](v1.0/examples/response-immediate-end-abort.json)). `aborted` has one entry per stopped command, and is empty if none was running. `driver_abort` means the hook was started.
   4. When a stopped command's driver call returns, answer it `COMMAND_CANCELLED` (§9.2 row 10, [example](v1.0/examples/response-queue-aborted.json)) and terminate its message. After the last one, put `idle` + `null`. The next queued command MUST NOT start before then. A command that ignores `abort` therefore keeps the machine `busy` until it finishes; `estop` (§9.6) is the stronger stop.
4. **Plain end.** Otherwise clear the run, put `idle` + `null` and respond `success`. `data` is `null`, or the abort object of step 3 when `abort` was set and nothing was running.

Commands queued behind the run are not removed. They are evaluated when pulled and get `RUN_ID_MISMATCH`.

`abort` is a soft stop for ending a run early. It is not a safety function and does not latch; hazards use `estop` (§9.6). A client interrupted while it waits for queued responses (the CLI on SIGINT or SIGTERM) SHOULD send `end` with `abort` to every machine it started, because nothing else will observe the commands still running.

## 10. Machine state (`MACHINE_STATE`)

The value is published to KV `MACHINE_STATE`, key `<id>` ([schema](v1.0/schemas/machine-state.schema.json), [example](v1.0/examples/machine-state.json)):

```json
{"timestamp": "2026-11-23T13:25:24Z", "state": "busy", "run_id": "22222222-…", "homed": false}
```

- `state` is one of `idle`, `busy`, `paused`, `error`, `estopped`, `offline`.
- Machine-specific fields MAY be merged at the top level, as `homed` is above. They MUST NOT reuse `timestamp`, `state`, `run_id` or `running`.
- `running` is an array with one entry per queued command that has started, in the order they started, whether one or several (§8.7, [example](v1.0/examples/machine-state-concurrent.json)):

  ```json
  "running": [
    {"name": "record", "params": {"channel": 1}, "step_number": 1, "run_id": "22222222-…", "command_id": "6f1c2a4e-…", "started_at": "2026-12-30T07:58:10.5…Z"},
    {"name": "record", "params": {"channel": 2}, "step_number": 1, "run_id": "22222222-…", "command_id": "b3d9e7f0-…", "started_at": "2026-12-30T08:00:00.1…Z"}
  ]
  ```

  `params` are the command's parameters as received, which tell two commands of the same name apart. `command_id` matches an entry to its live data (§12) and its response. `started_at` is when the edge started the command (§8.4). An entry is put with every state from just before the driver call until the result is stored. `running` is absent when nothing has started. An entry stays in the `offline` state when a graceful shutdown could not store that command's result. `offline` carries the active `run_id`. Both exist for the next process of the same edge (§7, §9.2 rows 0b, 0c, 5); clients MUST NOT require them.
- The edge MUST put state at each of these points:
  - startup: `idle`;
  - queued command start: `busy` + run;
  - queued command finish: `idle` + run, or `error` + run, once the result is stored, so `running` no longer lists the command. While others still run (§8.7) it is `busy` + active run (`null` after a failure ended it); after the last one it is `error` if any of them failed;
  - `start`: `idle` + run;
  - `end`: `idle` + `null`;
  - `pause`: `paused` + active run;
  - `resume`: `idle` + active run, or `busy` + run while a command is running;
  - `reset`: `idle` or `error`;
  - `estop`: `estopped`;
  - graceful shutdown: `offline` + active run.
- The value is overwritten (history 1). Clients read it with `DIRECT.GET`.
- After an E2E key switch the edge MUST re-put its last state, sealed with the new key.
- `offline` is only published on graceful shutdown. A crashed edge leaves its last state behind, so clients MUST treat ping as the liveness signal, not state.

## 11. Command catalog (`MACHINE_COMMANDS`)

### 11.1 Value

The catalog is put once per connect to KV `MACHINE_COMMANDS`, key `<id>` ([schema](v1.0/schemas/machine-commands.schema.json), [example](v1.0/examples/machine-commands.json)):

```json
{
  "commands": "move_to(self, x: 'float', y: 'float', z: 'float') -> 'dict'\n    Move to an absolute simulated position.\n…",
  "catalog": [
    {
      "name": "move_to",
      "signature": "(self, x: 'float', y: 'float', z: 'float') -> 'dict'",
      "doc": "Move to an absolute simulated position.\n\nArgs:\n    x: Target X\n…",
      "safety": {
        "summary": "Collision risk from unhomed motion or an occupied workspace.",
        "hazards": ["collision"],
        "requires": "Machine must just have been homed.",
        "forbidden_when": "Do not move if the workspace is occupied or human movement is detected.",
        "confirm": true
      }
    }
  ],
  "hooks": ["estop", "reset"]
}
```

- `commands` is human-readable text. Agents read it through `puda machine commands`.
- Each `catalog` entry MUST contain `name`, `signature`, `doc` and `safety`. `doc` and `safety` MAY be `null` but MUST be present; the CLI rejects entries missing them.
- A non-null `safety` MUST contain all five fields. `summary` is a non-empty string, `hazards` is an array, and `confirm` is a boolean.
- `confirm: true` makes the CLI ask the operator before sending the command. It is advisory metadata and does not change edge dispatch.
- An entry MAY contain `data`, describing what the command produces (`@data`). A non-null `data` MUST contain `summary` (non-empty string), `format` (free-text string such as `csv`, `png`, `xy`, or `null`) and `uses` (array of strings). Clients treat a missing `data` as `null`; agents read it through `puda machine data`. It MAY contain `stream`, the name of the telemetry stream that carries this data while the command runs (§12), or `null`. `{parameter}` in it stands for the value of that parameter of the command: with `ch{channel}`, a command sent with `"channel": 1` publishes on `tlm.stream.ch1`.
- An entry MAY contain `concurrent`, a boolean: `true` lets the command run at the same time as other concurrent commands (§8.7). Missing means `false`.
- `hooks` MUST list the lifecycle hooks the edge implements (§11.2), sorted, and MAY be empty. Clients treat a missing `hooks` field as unknown; SDK 0.0.23 and older do not send it.
- Lifecycle hooks MUST NOT appear in `catalog` or `commands`. `home` is an ordinary command.

### 11.2 Lifecycle hooks

A hook is machine behaviour that the edge runs as part of a protocol action, not a command a client calls directly. The set is fixed:

| Hook | Called by | Without it |
|---|---|---|
| `pause` | `pause`, after the queue is held (§9.4) | `success` |
| `resume` | `resume`, after the queue is released | `success` |
| `reset` | `reset`, after the run is cleared | `success`; the estop latch is still cleared |
| `estop` | `estop`, on its own thread (§9.6) | `success` with `hardware_stop: false`; the latch is still set |
| `abort` | `end` with `abort`, on its own thread, not awaited (§9.8) | `driver_abort: false`; the command runs until it returns |
| `shutdown` | Graceful edge shutdown, before `offline` is put | nothing |

Hooks are advertised only through `hooks`, are never dispatchable as driver commands (§8.5), and are not valid protocol steps; neither are `start` and `end`, which the protocol runner sends itself. In the Python SDK hooks are methods marked `@hook`; one that is misnamed, unmarked or marked `@command` is a startup error (`LifecycleHookError`).

### 11.3 Signature grammar

`puda protocol validate` parses `signature` to type-check protocol steps, so a non-Python edge MUST emit a Python-style signature:

```text
"(" [ "self" "," ] param { "," param } ")" [ "->" annotation ]
param      = name [ ":" annotation ] [ "=" default ]
annotation = str | string | int | integer | float | number | bool | boolean | bytes
           | dict | Dict | object | list | List | array | Any | any | None | null
           | Optional[annotation] | Union[annotation, …] | annotation "|" annotation
           | dict[str, annotation] | list[annotation]
```

- Annotations may be quoted, for example `'float'`.
- A parameter with a default is optional.
- `**name` accepts extra keyword arguments.
- Positional-only parameters (`/`) are rejected, because dispatch is keyword-only.
- `bytes` travels as a JSON string.

An entry MAY add `"parameters": {"<name>": {"required": bool, "schema": {"kind": "int|float|str|bool|bytes|null|any|dict|list|union", "nullable": bool, "items": …, "values": …, "members": […]}}}`. These schemas take precedence over the signature's annotations. Python does not emit them, but the CLI accepts them, which makes them the natural choice for code-generated catalogs.

## 12. Telemetry and events

All of these use core NATS, fire-and-forget, and are sealed when E2E is enabled. The `timestamp` is added by the edge at publish time.

| Subject | Payload | Rate |
|---|---|---|
| `tlm.heartbeat` | `{"timestamp": "…"}` | MUST be every 5 s, ±1 s. `puda machine update` waits for a heartbeat to confirm a restart. |
| `tlm.health` | `{"timestamp","data":{"cpu":%,"mem":%,"temp":°C or null}}` | MAY; the reference publishes every 5 s. |
| `tlm.stream.<name>` | `{"timestamp","data":{…}}` | Per stream. `<name>` matches `^[A-Za-z0-9_-]+$`. Streams SHOULD be advertised in the pong `tlm_streams`. |
| `evt.log` | `{"timestamp","log_level","msg",…}` | On command completion (`INFO "Command <name> completed"`), estop (`CRITICAL`), update result. |
| `evt.alert` | `{"timestamp","type","severity",…}` | For example `update_restart`. |
| `evt.media` | `{"timestamp","media_url","media_type",…}` | After uploading media. |

Telemetry samples MUST use the `{timestamp, data}` wrapper.

A command MAY publish its data on a stream while it runs. Each sample's `data` then MUST contain `run_id`, `command_id` and `command`, the command's name, so that clients can match it to the command. The stream SHOULD be named in the command's `data.stream` (§11.1), and need not be in the pong before its first sample. Samples can be lost, so the command's response MUST still carry the complete result.

> **Observed.** In the capture, heartbeat and health both had a median interval of 5.04 s, and `pos` (declared at 3 s) had 3.00 s.

### 12.1 Entity events

Entity events record which external things (samples, parts, lots, work orders) a run acted on. They are additive: no edge is required to publish them, and command, response and telemetry handling is unchanged. Edges never receive them.

- **IDs.** An entity ID is `prefix:value` (`^[a-z][a-z0-9_-]{0,31}:[!-~]{1,128}$`), split on the first colon and compared exactly. `puda:` is the built-in registry namespace; any other prefix (`lims:`, `mes:`, `erp:`) names an external system that PUDA never resolves. A link MUST NOT depend on a registry entry existing.
- **`puda.entity.link`** carries one [link](v1.0/schemas/entity-link.schema.json): `link_id` (UUID), `linked_at`, `entity_id`, `role`, `run_id`, optional `machine_id` and `command_id` that narrow the scope, `source` (`cli`, `edge`, `external`), `username` (PUDA login; null unless `source` is `cli`) and `retracts`. Roles are `input` (used or consumed), `output` (produced), `subject` (processed or measured, not consumed) and `context` (work order, batch record, fixture). Examples: [CLI](v1.0/examples/entity-link.json), [scanner edge](v1.0/examples/entity-link-edge.json), [retraction](v1.0/examples/entity-link-retract.json).
- **Append-only.** Links are never updated or deleted. A link with `retracts` set cancels the link it names and copies its `entity_id`, `role`, `run_id`, `machine_id` and `command_id`. A link is active when its `retracts` is null and no link retracts it. Retractions are not themselves retracted; link again instead.
- **`puda.entity.add`** carries one [registry version](v1.0/schemas/entity.schema.json): `entity_id` (`puda:` only), `version` (from 1), `kind`, `label`, free-form `attributes`, `username`, `created_at`. The highest version is current. [Example](v1.0/examples/entity.json).
- **Publishing.** Publishers MUST publish through JetStream (`ENTITY_EVENTS`) with `Nats-Msg-Id` set to `link_id` for a link and `<entity_id>@<version>` for a registry version, and SHOULD retry until acknowledged. Payloads are sealed when E2E is enabled (§13), with the subject as AAD.
- **Retention.** `ENTITY_EVENTS` uses interest retention like the response streams: a message is kept until every durable consumer has acked it, and is not kept at all when no consumer exists. A logger therefore records only events published after its durable consumer was first created. `max_age` bounds what an abandoned consumer can hold.
- **Receiving.** Observers MUST de-duplicate on `link_id`, and on `(entity_id, version)` for registry versions, because redelivery and publish retries repeat messages. Observers SHOULD reject (terminate) payloads that fail the schema rather than store them.
- **Time.** `linked_at` is when the link was recorded, not when the run executed; scope comes from `run_id`, `machine_id` and `command_id`. A scanner edge sets it to the scan time.
- **PROV-O mapping** (export only). `output` is `prov:wasGeneratedBy`; `input`, `subject` and `context` are `prov:used` with a qualified usage whose `prov:hadRole` is `puda:input`, `puda:subject` or `puda:context`.

### 12.2 Run events

Run events give observers (loggers, `puda run watch`) the context of a run that commands alone do not carry: who started it, the project, the exact protocol commands and `--steps` selection, the notes written about it and how it ended. They are additive: edges never publish or receive them, and command, response and telemetry handling is unchanged. The CLI publishes them for `puda protocol run`, for manual runs (`puda machine start`, `home` and `end`) and for `puda run note`.

- **IDs.** `run_id` is the `header.run_id` of the run's commands: a UUID for a protocol run, or any non-empty string the user chose, such as `manual`. `note_id` is a lowercase UUIDv7. A manual run ID can be reused: the same `run_id` can have several sessions, each with its own `run.end`.
- **Time.** `started_at`, `noted_at` and `ended_at` are UTC with exactly nine fractional digits (`2026-12-04T05:00:00.123456789Z`), like `header.timestamp` (§4.3). Each is the publisher's clock when the event happened.
- **Identity.** `username` and `user_id` are the PUDA login of the CLI user that published the event, as in command headers. They are never taken from user input. `user_id` is generated per host, so it does not identify a person across hosts.
- **`puda.run.start`** carries one [run start](v1.0/schemas/run-start.schema.json): `run_id`, `started_at`, `username`, `user_id`, `steps` (the `--steps` selector text, or null for the whole protocol), `project` (`project_id`, `name`, `description`) and `protocol`. `project` is the PUDA project the run was started in; `project_id` and `name` are never empty, because the CLI starts runs only inside a project (its SQLite database mirrors every run event the CLI sends) and does not publish run events for anything it does outside one. `protocol` is null for a manual run; otherwise it is `protocol_id` and `description` (the label and description in the protocol file at run time), `commands_json` and `sha256`. `commands_json` is the protocol's full command list (not only the selected steps) as a JSON **string**, and `sha256` is the lowercase hex SHA-256 of that string's UTF-8 bytes. Sending the text rather than a JSON array lets any implementation verify the hash without re-encoding JSON, which Go and Python format differently. Identical command lists have the same `sha256`, whatever their `protocol_id` or description. The CLI publishes it before it records the run in its project database and before the first command of the run; a run whose start cannot be published is neither recorded nor sent to any machine. Every start of a manual run (`puda machine start`, `home`) publishes it, so a reused run ID such as `manual` repeats it: the broker drops repeats within the duplicate window and observers keep the first start per `run_id` (see **Receiving**). Examples: [protocol run](v1.0/examples/run-start-protocol.json), [manual run](v1.0/examples/run-start-manual.json).
- **`puda.run.note`** carries one [note](v1.0/schemas/run-note.schema.json): `note_id`, `run_id`, `noted_at`, `username`, `user_id` and `text` (non-empty Markdown, typically a result summary with links). Notes are append-only. [Example](v1.0/examples/run-note.json).
- **`puda.run.end`** carries one [end](v1.0/schemas/run-end.schema.json): `run_id`, `ended_at`, `username`, `user_id`, `status`, `error` and `last_step`. `status` is `completed` (every selected step succeeded), `failed` (a step or the cleanup failed; `error` says why) or `aborted` (stopped by the user: SIGINT/SIGTERM to `puda protocol run`, or `puda machine end --abort`). `error` is null when there is nothing to report. `last_step` is the highest step number whose commands were dispatched (a `wait` step counts when it started), or null if none was. A protocol run publishes exactly one end, after it has ended the run on its machines; a manual run publishes one per `puda machine end` that an edge confirmed (not for `data.already_ended`). A publisher killed outright (`kill -9`, host loss) publishes no end. Examples: [completed](v1.0/examples/run-end-completed.json), [failed](v1.0/examples/run-end-failed.json), [aborted](v1.0/examples/run-end-aborted.json).
- **Publishing.** Publishers MUST publish through JetStream (`RUN_EVENTS`) with `Nats-Msg-Id` set to `run_id` for a start, `note_id` for a note and `<run_id>:end:<ended_at>` for an end, so repeated ends of a reused run ID are not dropped as duplicates. They SHOULD retry until acknowledged. Payloads are sealed when E2E is enabled (§13), with the subject as AAD.
- **Retention.** `RUN_EVENTS` uses interest retention like `ENTITY_EVENTS` (§12.1): an event is kept until every durable consumer has acked it and is not kept at all when no consumer exists. Observers that only need live events (`puda run watch`) use core NATS subscriptions, which do not affect retention.
- **Receiving.** Observers MUST de-duplicate starts on `run_id`, notes on `note_id` and ends on `(run_id, ended_at)`, because redelivery and publish retries repeat messages. They MUST verify that `sha256` is the SHA-256 of the UTF-8 bytes of `commands_json` and SHOULD reject (terminate) a start that fails, like a payload that fails the schema. They SHOULD store `commands_json` once per `sha256`. They MUST accept events in any order: a note or an end can arrive before its start, or without one (a start that was published before the observer's consumer existed, or a run ID first used by `puda machine run`).
- **Subjects.** The stream lists the three exact subjects, never `puda.run.>`, so it does not overlap the subjects of a machine whose ID is `run` (`puda.run.cmd.queue`, …).

## 13. Payload encryption (E2E)

Encryption is configured per deployment. When the edge has a lab key, **every** payload it sends or accepts on `puda.*` subjects and on the PUDA KV buckets MUST be sealed, and unsealed payloads MUST be rejected. Without a key, sealed payloads MUST be rejected.

### 13.1 Key file

The key file is plain text, mode 600:

```text
encrypt=<base64 32-byte AES-256 key>
previous=<base64 32-byte key>   # optional, at most one
```

- The key id is `kid = SHA-256(key)[0:4]`, written as 8 lowercase hex characters.
- An edge MUST persist an adopted ring (§13.5) so it survives restarts. On an ESP32 that means NVS or equivalent.
- If the edge cannot persist the ring, it MUST report `e2e_persist: false` in its pong.

### 13.2 Frame

```text
offset  size  field
0       1     magic 0xE2
1       1     version 0x01
2       4     kid of the sealing key
6       12    nonce (random, unique per key)
18      n+16  AES-256-GCM(ciphertext || 16-byte tag)
```

A payload is a frame if and only if it is at least 34 bytes long and begins `E2 01`.

### 13.3 Additional authenticated data (AAD)

| Payload | AAD |
|---|---|
| Message published on subject S | S, as UTF-8 |
| JetStream delivery of a message | the original publish subject, which is the delivered message's subject |
| Reply to a request (pong, immediate command reply) | the request's **reply** subject, i.e. the inbox |
| Ping request | `puda.<id>.cmd.ping` or `puda.cmd.ping` |
| KV value of bucket B, key K | `kv:B:K`, for example `kv:MACHINE_STATE:esp32-demo` |
| KV value read via `DIRECT.GET` or watch | `kv:B:K`, using the `Nats-Subject: $KV.B.K` header |

### 13.4 Receive rules

| Edge has key | Payload is a frame | Result |
|---|---|---|
| no | no | accept as plaintext |
| no | yes | reject ("peer has encryption enabled") |
| yes | no | reject ("plaintext payload rejected") |
| yes | yes, kid ∈ ring | open with that key; GCM failure → reject |
| yes | yes, kid ∉ ring | reject ("unknown key id") |

The ring holds the `encrypt` key plus at most one other key.

JetStream API requests, acks, PubAcks, KV headers and subjects are **not** encrypted. Subjects, machine IDs, consumer names and message timing remain visible to the broker.

### 13.5 Key rotation

The CLI drives rotation (`puda encryption rotate`). Edges follow the record in KV `E2E_KEYRING`, key `current`. The record's plaintext is `{"new_key","old_key","encrypt_kid"}`, and it is always sealed with the **old** key (AAD `kv:E2E_KEYRING:current`).

| Phase | Record | Edge ring after adopting | Pong `e2e_decrypt_kids` |
|---|---|---|---|
| 0, steady | absent | `{encrypt: K1}` | `[K1]` |
| 1, staged | `encrypt_kid = kid(K1)` | `{encrypt: K1, previous: K2}` | `[K1, K2]` |
| 2, switched | `encrypt_kid = kid(K2)` | `{encrypt: K2, previous: K1}` | `[K2, K1]` |
| 3, retired | key deleted (`KV-Operation: DEL`) | `{encrypt: K2}` | `[K2]` |

The edge MUST:

1. Read the record at connect, and observe later changes within 30 s, either through a KV watch (an ordered consumer, as the reference uses) or by polling `DIRECT.GET`.
2. On a record, open it with its ring, check that `encrypt_kid` equals the kid of `new_key` or `old_key`, and adopt it as shown in the table.
3. On delete or purge, drop `previous`.
4. Persist the ring.
5. Re-put state (§10) after any change.

The CLI judges an edge "ready" from the kids it reports in its pong. This whole sequence was exercised live: [`rotation-pong-progression.json`](v1.0/examples/rotation-pong-progression.json), [`keyring-records.json`](v1.0/examples/keyring-records.json). `E2E_KEYFILES` is written by the CLI only; edges MUST NOT write it.

### 13.6 Vectors

[`v1.0/vectors/e2e-vectors.json`](v1.0/vectors/e2e-vectors.json) has 7 positive cases (command, KV value, ping, pong-on-inbox, both rotation records, new-key command) and 6 negative cases. They use fixed test keys and nonces. An implementation MUST reproduce every positive frame byte-for-byte when given the same key and nonce, and MUST reach the stated outcome for every negative case.

## 14. Remote update

- The request is a NATSMessage with `command.name = "update"` on core subject `puda.<id>.update` ([example](v1.0/examples/update-request.json)). For example `params: {"source_type": "git"|"docker", "ref": …, "checkout": …}`. `header.run_id` is a fresh UUID used only to correlate the reply.
- The edge MUST publish exactly one response on `puda.<id>.update.response`, with the same envelope rules as §8.4, **before** it restarts. Success means the new code is staged; there is no second "restarted" message.
- A malformed request, including one with another major's `header.protocol_version`, is not acted on. It is answered `EXECUTION_ERROR` "Invalid command envelope: …" when it is correlatable (§8.4), and otherwise dropped and logged.
- After restarting, the edge MUST resume heartbeats. The CLI waits for one.
- Python performs `git fetch` / `reset --hard` / `uv sync` or `docker pull`, then re-executes itself. Other implementations MAY interpret `source_type` differently, for example `"ota"` with `ref` as a firmware URL. They MUST answer unknown source types with `UNKNOWN_COMMAND`.
- An edge that does not support updates SHOULD still answer with `UNKNOWN_COMMAND`, so the CLI fails fast instead of timing out.

## 15. Conformance profiles

| Requirement | Core (embedded) | Full |
|---|---|---|
| §3 identity, §4 transport with headers, reconnect | MUST | MUST |
| §4.1 TLS with explicit CA | MUST when the broker is `tls://` | MUST |
| §5 work without provisioning rights | MUST | MUST |
| §6/§8 ping and broadcast ping | MUST | MUST |
| §8.2 queue consumer, serial, `+WPI` | MUST | MUST |
| §8.3 immediate request/reply, concurrent | MUST | MUST |
| §8.7 concurrent queued commands | MAY | SHOULD |
| §8.4–8.6 responses and codes | MUST | MUST |
| §2 `protocol_version` in pong, `header.protocol_version` check | MUST | MUST |
| §9 run model, pause, estop latch | MUST | MUST |
| §10 state KV | MUST | MUST |
| §11 catalog KV | MUST, static and generated at build time | MUST, from code |
| §12 heartbeat | MUST | MUST |
| §12 health, streams, events | MAY | SHOULD |
| §13 E2E incl. rotation | MUST if the deployment uses E2E | MUST |
| §14 update | SHOULD (OTA or `UNKNOWN_COMMAND`) | MUST |
| Pong `local_ip`, `tailscale_ip`, `magicdns`, `uptime_seconds`, `description` | MAY | SHOULD |

## 16. Known deviations in the Python reference (SDK 0.0.23)

Each was reproduced against the live stack with SDK 0.0.23. The last column names the release that conforms (0.1.0 is the first release speaking this spec); integration tests for each fix live in `libs/python-sdk/tests/integration/`.

| ID | Behaviour | Impact | Fixed |
|---|---|---|---|
| D-1 | A queued command received while paused is not acked. It is redelivered after `ack_wait` (30 s) and evaluated again. | A command the client was told failed can execute later. | 0.1.0: pause holds the queue (§9.4) |
| D-2 | `cancel` does not interrupt the running queued command. State says `idle`/`null` while it runs. | The operator believes the work stopped. Queued work stays blocked. | 0.1.0: `cancel` removed; `end` with `abort` (§9.8) |
| D-3 | `pause` writes `run_id` from the header (`""` from the CLI). `resume` writes `null` while a run is still active. | State KV misreports the run. | 0.1.0: active run in state (§9.3) |
| D-4 | After a broker restart the edge holds two connections and answers ping twice. | Duplicate pongs, duplicate subscriptions. | 0.1.0: one connection (§7) |
| D-5 | Stale immediate commands replay on startup; the queue binds before immediate; a hidden active run blocks `start`. | Stale `start`/`estop`/`reset` act minutes or days later. | 0.1.0: immediate commands are core request/reply, so nothing is stored to replay (§8.3, §9.7) |
| D-6 | Malformed queue or immediate messages produce no response. | Client waits for its full timeout. | 0.1.0: correlatable ones answered, state unchanged (§8.4) |
| D-7 | Edge issues `STREAM.CREATE` for KV buckets and would `STREAM.UPDATE` command streams whose config differs. | May override provisioned settings. | 0.1.0: create only if missing, never update (§5) |
| D-8 | `pause`, `resume` and `cancel` return `UNKNOWN_COMMAND` when the driver lacks the method, after applying the effect. | The CLI reports failure for an action that happened. | 0.1.0: missing hooks succeed (§9.3) |

## 17. Discrepancies with the public docs

The Communication page (`apps/docs/docs/overview/communication.mdx`) does not match this spec in several places:

- **Heartbeat rate.** The page says every second; edges publish every 5 s.
- **`tlm.status`.** The page lists `puda.<id>.tlm.status`, which does not exist. State lives in KV `MACHINE_STATE`.
- **Response stream retention.** The page says "Limits"; provisioning uses `interest` with a 24 h max age.
- **Events transport.** The page says events use JetStream; they are core NATS.
- **Queue delivery guarantee.** "Exactly-once" for commands is not accurate. Delivery is at-least-once with redelivery after `ack_wait`, so exactly-once execution relies on the edge acking or terminating every message it acts on (§8.2, D-1).

## 18. Open issues for 1.1

1. Define broker authentication (NKEY/JWT) for edges outside a trusted network.
2. Consider an MQTT binding. The broker already exposes MQTT, and ESP-IDF has a native MQTT client. Work-queue consumption and ack semantics would need to be specified first.
3. Consider `sdk_name` in the pong, so reports can tell implementations apart; compatibility does not need it (§2).

## 19. Errata

These fix contradictions in the 1.0 text, and places where the reference disagreed with it. The protocol version stays `1.0`. "Fixed" names the first Python SDK release that conforms.

| ID | Change | Fixed |
|---|---|---|
| E-1 | §9.3: an unknown immediate name is answered `UNKNOWN_COMMAND`. The text said it was dispatched to the driver; its own `cancel` note and the reference already answered `UNKNOWN_COMMAND`. | text only |
| E-2 | §9.1: only errors from running a command (§9.2 rows 0b and 7–10) end the run. The text said any error did, which contradicted rows 4–6. | text only |
| E-3 | §9.2: the order is 0a, 1, 0b, 2. The reference checked the estop latch before row 0b, so a command that may already have run was answered `MACHINE_ESTOPPED` instead of outcome unknown. | 0.1.0rc2 |
| E-4 | §9.3, §9.6: while the estop latch is set, `pause` and a failed `reset` put `estopped`. The reference put `paused` and `error`. | 0.1.0rc2 |
| E-5 | §8.1: the reference dropped unknown `header`, `command` and top-level fields instead of echoing them. | 0.1.0rc2 |
| E-6 | §2, §8.6: receivers accept unknown response codes. The reference Python client rejected the whole response, so its wait timed out, and the schema allowed only the 1.0 codes. | 0.1.0rc2 |
| E-7 | §14: a malformed update request is answered when correlatable. The reference dropped it, so the CLI waited for its timeout. | 0.1.0rc2 |
| E-8 | §9.6 step 1: the latch is checked immediately before the driver call. The reference checked it before putting `busy`, so an estop or `end --abort` handled during that put did not stop the command from starting. | 0.1.0rc2 |
| E-9 | §9.2 rows 5 and 6: the message says why the command's run is not active (it ended and why, it was never started, or another run is active) and that the command was not run. The reference answered "Send START command to start a run before sending commands" even when the run had just ended because a command failed. Codes are unchanged. | 0.1.0rc3 |
| E-10 | §7, §9.2 rows 0c and 5, §10: after a restart, commands queued before it are skipped with `COMMAND_CANCELLED`; only a command that may have started is outcome unknown. The reference reported every redelivered command as outcome unknown, including ones NAKed on pause that never ran. Adds the optional state field `running` and the `run_id` of `offline`, which clients MUST NOT require. | 0.1.0rc3 |
| E-11 | §8.1, §8.4: queued commands carry a client-set `header.command_id` that the edge echoes, and clients match responses by it. The text had clients take the first response per `(run_id, step_number, machine_id)`, which is not unique. Required since E-15. | 0.1.0rc3 |
| E-12 | §8.6, §9.6, §11.2: every lifecycle hook is optional, so `estop` without a hardware stop answers `success` with `data: {"hardware_stop": false}`, not the error `ESTOP_NOT_SUPPORTED`. The latch is unchanged. | 0.2.0rc3 |
| E-13 | §11.1, §12: a command can publish its data live. Adds the optional catalog field `data.stream` and the sample fields that name the command. Edges and clients without it are unaffected. | 0.2.0rc4 |
| E-14 | §8.7: commands marked `concurrent` in the catalog can run at the same time in one run. Without one, queued commands still run one at a time. Adds the optional catalog field `concurrent`. **Breaking:** `running` (state §10, `end` refusal) and `aborted` (§9.8) are arrays with one entry per command instead of a single command. Each entry has the command's `params` and `command_id`; `stream_seq` is gone. | Unreleased |
| E-15 | §8.1, §8.4: **Breaking:** `header.command_id` is required on queued commands. The edge refuses one without it, and clients no longer match responses by run, step and name. | Unreleased |
| E-16 | §8.6: **Breaking:** the reserved codes `MACHINE_PAUSED`, `ESTOP_NOT_SUPPORTED`, `JSON_DECODE_ERROR`, `PAUSE_ERROR`, `RESUME_ERROR`, `CANCEL_ERROR` and `NO_EXECUTION` are removed. No current edge sends them. | Unreleased |
| E-17 | §9.2 row 7, §10: the state after a queued command is put once its result is stored. The reference put it before, so a finished command stayed in `running` until the next state change. A queued lifecycle hook now also puts `error`, like every other failed command. | Unreleased |
| E-18 | §8.4: the response to a queued command contains `started_at`, the time the edge started the command. §10: so does each `running` entry. §8.1: defines `step_number` as the order of sending. | Unreleased |

---

## Appendix A. JetStream wire operations for clients without a JetStream library

Every request below is a core-NATS request with a fresh reply inbox. Responses are JSON. An `"error"` object means failure. Immediate commands (§8.3) need none of this: subscribe to `puda.<id>.cmd.immediate` and publish the answer to each message's reply subject.

| Operation | Publish to | Body |
|---|---|---|
| Stream exists? | `$JS.API.STREAM.INFO.<stream>` | empty |
| Queue consumer info | `$JS.API.CONSUMER.INFO.COMMAND_QUEUE.cmd_queue_<id>` | empty; error `10014` means not found |
| Create queue consumer | `$JS.API.CONSUMER.CREATE.COMMAND_QUEUE.cmd_queue_<id>.puda.<id>.cmd.queue` | `{"stream_name":"COMMAND_QUEUE","config":{"name":"cmd_queue_<id>","durable_name":"cmd_queue_<id>","deliver_policy":"all","ack_policy":"explicit","filter_subject":"puda.<id>.cmd.queue"}}` |
| Delete consumer | `$JS.API.CONSUMER.DELETE.<stream>.<durable>` | empty |
| Pull next message | `$JS.API.CONSUMER.MSG.NEXT.COMMAND_QUEUE.cmd_queue_<id>` | `{"batch":1,"expires":<ns>}`. Reply is either a message or an empty status (`408` timeout, `404`/`409`). |
| Ack / terminate / in-progress | the delivered message's reply `$JS.ACK.<stream>.<consumer>.<delivered>.<sseq>.<cseq>.<ts>.<pending>` | empty or `+ACK` / `+TERM` / `+WPI` / `-NAK`. Sent as a request, the server confirms with an empty reply. |
| JetStream publish | the subject itself, with a reply inbox | payload. The reply is a PubAck `{"stream":"…","seq":n}` or an error. |
| KV put | `$KV.<bucket>.<key>`, as a JetStream publish | value |
| KV get | `$JS.API.DIRECT.GET.KV_<bucket>.$KV.<bucket>.<key>` | empty. The reply carries headers `Nats-Subject`, `Nats-Sequence`; status `404` means missing. |
| KV watch, one key | `$JS.API.CONSUMER.CREATE.KV_<bucket>` | ordered consumer, as sent by the reference: `{"stream_name":"KV_<bucket>","config":{"deliver_policy":"last_per_subject","ack_policy":"none","max_deliver":1,"filter_subject":"$KV.<bucket>.<key>","replay_policy":"instant","flow_control":true,"idle_heartbeat":5000000000,"headers_only":false,"deliver_subject":"<inbox>","mem_storage":true,"num_replicas":1}}`. Deletes arrive with header `KV-Operation: DEL`. Embedded edges may poll `DIRECT.GET` instead (§13.5). |

A JetStream-delivered message arrives on the subscription's inbox with its MSG subject set to the **original** subject (`puda.<id>.cmd.queue`). Use that subject as the E2E AAD.

## Appendix B. Embedded implementation notes (non-normative)

- **Memory.** A TLS session plus JSON parse buffers plus a 16 KiB command buffer fits comfortably on an ESP32-S3 with PSRAM. Allocate the catalog value in flash.
- **Tasks.** Run the NATS reader, queue executor and immediate handler as separate tasks. The immediate handler answers on the request's reply subject; it never touches JetStream except to record the copy on `RESPONSE_IMMEDIATE`. The estop path MUST NOT wait on the queue executor's mutex. Keep the motion loop on its own core, and keep hardware interlocks independent of the network.
- **Catalog.** Generate `commands`, `catalog`, `hooks` and the C dispatch table from one command spec (YAML/JSON) at build time. Emit `parameters` schemas (§11.3) so `puda protocol validate` does not depend on parsing Python-looking signatures.
- **Time.** Gate startup on SNTP sync (§4.3).
- **Keys.** Keep the ring in NVS (encrypted NVS if available). Use the hardware AES-GCM through mbedTLS.
- **Updates.** Map `update` with `source_type: "ota"` to ESP-IDF OTA. Publish the response, then reboot. Heartbeats resume after boot.
- **Conformance.** Run `check.py` against your crypto implementation using the vectors, and validate the payloads your edge builds against the schemas, as the reference test suites do (see the [README](README.md)).

## Appendix C. How the evidence was produced

- **Stack.** An isolated `nats-server 2.15.3` (plaintext and `tls://` instances), provisioned with `setup_streams.sh`.
- **Edges.** The repository's `test-edge` driver (then `test-edge/`, now `tests/edge/`) on Python SDK 0.0.23: plaintext `proto-test`; E2E `proto-e2e` with a live CLI rotation, switch and retire; and a minimal driver `proto-min`.
- **Clients.** CLI `0.1.6-rc2`, plus raw nats-py publishes for cases the CLI cannot produce: estop, cancel, malformed input, offline backlog.
- **Capture.** A `>` subscriber recorded every message. All 1,689 PUDA payloads in the captures (252 command/response envelopes, 69 state values, 7 catalogs, 33 pongs, 1,300 telemetry samples, 12 events and 16 keyring records) validate against the schemas in `v1.0/schemas/`. All 581 sealed frames in the E2E capture open under the AAD rules in §13.3, across both keys, with no plaintext seen on `puda.*`. The Go CLI opened the Python edge's frames, and the reverse, throughout, including across the rotation.
- **Redaction.** IP addresses, host names and user IDs in the examples are replaced with documentation values. Lab keys from the capture are not included; the vectors use fixed test keys.
