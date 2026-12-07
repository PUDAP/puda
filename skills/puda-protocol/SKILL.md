---
name: puda-protocol
description: Create, edit, validate, and run PUDA protocol JSON, including multi-machine steps, delays, and live command safety metadata. Use when planning or executing PUDA protocols.
---

# PUDA protocols

Create or update protocol JSON under the project's `protocols/` directory. Reuse existing protocols when appropriate; create a new file when requested or needed.

## Execution policy

- **Default:** create or reuse an appropriate protocol, validate it, then execute it with `puda protocol run`.
- **Manual-control exception:** use `puda machine start`, `puda machine run`, and `puda machine end` (see **puda-manual-ui**) only when the operator specifically requests interactive manual control.
- Never use direct commands as a shortcut for routine execution or as a fallback after protocol failure; recover as described in [safety and execution](references/safety-and-execution.md#troubleshooting). Manual control must still honor advertised safety requirements and operator approval; failure does not authorize bypassing safety gates.
- Read-only discovery, state inspection, and telemetry watching require neither a protocol nor a manual run lifecycle.

## Workflow

1. Work from an initialized project (see **puda**).
2. Read [protocol format](references/format.md) for fields, IDs, timestamps, parallel steps, and CLI-only `wait` commands. Use the project UUID from `project.md`; generate a new protocol UUID and real UTC timestamp for a new protocol.
3. Discover machines with `puda machine list`; consult machine references and previous protocols. Fetch `puda machine commands <machine_id>` for every machine command used. Ask the user if the correct machine or command remains unclear. Do not look up `wait` on a machine.
4. Copy every advertised safety object unchanged. Follow its `requires` and `forbidden_when` conditions. Read [safety and execution](references/safety-and-execution.md) when handling safety metadata or running a protocol.
5. Write `protocols/<protocol_id>.json`. Unexecuted authoring is outside run-note scope; no `project.md` update is required for every file edit. Preserve existing project context and legacy history.
6. Run `puda protocol validate -f <file_name>`; success must be exactly `passed`. Fix errors and repeat validation.
7. Run `puda protocol run` from the project root: outside a PUDA project it fails at once with `run this inside a PUDA project: ...` and sends nothing, because the project database mirrors every run event. When executing the protocol, honor confirmation gates (see **Running in the background**). After execution, write a note (see below).

## Running in the background

`puda protocol run` stays in the foreground until the run ends; it is the run's orchestrator (step barriers, `wait`, stop-on-failure, the final `end`). To keep working during a long protocol, start it as a background process with your own tooling (a background terminal or process manager that keeps its stdin and output):

- Read the `Run ID: <uuid>` line from the first lines of its output; use that ID for notes, entity links and `puda run watch`.
- At a confirmation gate (`Type yes to continue step <N>:`), show the operator the displayed commands and safety context and wait for their answer before writing `yes` to the process. Pass `--yes` only after the user has approved every confirmation step of the run in advance.
- To stop it, send SIGTERM or SIGINT (Ctrl+C): the CLI aborts and ends the run on every started machine and publishes `puda.run.end` (status `aborted`). Never use `kill -9`: it skips the abort, the `end` and `run.end`, leaving the run active on the machines until `puda machine end --abort` or `reset`.
- The exit code is 0 only when every selected step succeeded. If it fails with "run.start could not be published to the RUN_EVENTS stream", no run was recorded and no machine command was sent: check `puda healthcheck` and the stream, then rerun.
- Another agent or host can follow the run read-only with `puda run watch --id <run_id> --timeout <s>` (see **puda**).

## Run context and notes

- Before continuing work, read `project.md` for goals, decisions, and legacy history; retrieve relevant runs' `steps`, `notes`, and command evidence through **puda-data**. Historical equipment observations never replace fresh live-state checks.
- From the intended project root, append an authored summary with `puda run note --run <run_id> --text '<summary>'`, using the actual run ID from execution output or stored records. After execution, including partial or failed runs, record intent, observed outcome, deviations, recovery/related run IDs, uncertainties, and real project-relative Markdown links to reports, plots, and logs. Distinguish observation from interpretation.
- `puda run note` accepts any run in the project database (protocol runs, or manual runs such as `manual`, which `machine home` also uses); it does not create one. The CLI timestamps and atomically appends the supplied text to `run.notes`, then publishes it as `puda.run.note` for central loggers; it does not write a narrative. Check the returned JSON (`notes` is the read-back; `published: false` with `publish_error` means the note is saved locally but not sent centrally yet; with `queued: true` the CLI stored it in the project outbox and the next puda command that publishes events sends it, so do not repeat the note). Without an active NATS profile the command fails before saving anything: set up a profile (see **puda** setup, `puda profile add`) and rerun it. If saving fails, report it; do not claim success or silently duplicate the summary in `project.md`. Repeating the command appends again, so inspect notes before retrying an uncertain submission.
- The run row also records how the run ended: `status` (`completed`, `failed`, `aborted`; NULL for runs before this was tracked), `ended_at` and `error`.
- Note timestamps are recording times, not execution times. `run.steps` stores the requested `--steps` selector, not proof of completion. For new unrestricted runs, `steps=NULL` means no selection was requested; legacy rows migrated with NULL have unknown selection. Use command logs to establish what ran.
- Keep project-level context and legacy history in `project.md`, updating durable context when it meaningfully changes. Do not automatically import, delete, or rewrite old history.

## Entities

- After `puda protocol run`, link the things the run acted on (samples, parts, lots, work orders) to the returned run ID: `puda entity link --run <run_id> --json '[{"entity_id":"puda:S-0412","role":"input"},{"entity_id":"puda:S-0413","role":"output"}]'`. Roles: `input` (used or consumed), `output` (produced), `subject` (processed or measured, not consumed), `context` (work order, fixture, batch record). Add `--machine` or `--command` only when the entity was handled by one machine or command.
- Entity IDs are `prefix:value`. Use the site's system prefix (`lims:`, `mes:`) for IDs owned elsewhere; for sites with no such system, register entities with `puda entity add --json '{"kind":"sample","label":"...","attributes":{...}}'` (the result returns a `puda:` ID). Generate `puda:<uuidv7>` IDs yourself before a call you may retry, since an omitted ID is new on every call.
- Links are append-only: fix a wrong one with `puda entity unlink --link <link_id>`, then link again. Every entity command prints one JSON result; check `ok` and per-item `status`. `published: false` means the local write succeeded but central loggers did not get it yet; `queued: true` means a later puda command that publishes events sends it, so do not repeat the command. `run.end`, `run.note` and entity events are queued this way; machine commands and `run.start` never are. `NATS_NOT_CONFIGURED` means no NATS profile is active and nothing was written: add one with `puda profile add`, then rerun.

## Invariants

- Commands sharing a `step_number` run in parallel; never repeat a `machine_id` in that group.
- `wait` is handled by the CLI, never dispatched to hardware. Omit its `machine_id` for a protocol-wide pause; set it for a machine-specific pause.
- Safety metadata must match the live catalog, including all fields; refresh it after edits.
- At a `confirm: true` gate, show the operator the complete displayed commands and safety context, then wait for explicit approval before submitting `yes`. Parallel commands share one gate. Prompt only when the catalog sets `confirm: true`; reject or terminate if approval is denied.
