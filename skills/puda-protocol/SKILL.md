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
7. Run `puda protocol run` from the project root; it refuses to run outside a PUDA project. Honor confirmation gates (see **Running in the background**), then write a note (see below).

## Running in the background

`puda protocol run` drives the run until it ends, so start long protocols as a background process that keeps its stdin and output.

- Read the `Run ID: <uuid>` line near the top of the output; use it for notes, entity links and `puda run watch` (see **puda**).
- At `Type yes to continue step <N>:`, show the operator the displayed commands and safety context and write `yes` only after they approve. Pass `--yes` only if the user approved every confirmation step in advance.
- Stop it with SIGTERM or SIGINT, never `kill -9`: only a catchable signal lets the CLI abort and end the run on the machines.
- An error naming `RUN_EVENTS` means nothing was recorded or sent; check `puda healthcheck`, then rerun.

## Run context and notes

- Before continuing work, read `project.md` for goals, decisions, and legacy history; retrieve relevant runs' `steps`, `notes`, and command evidence through **puda-data**. Historical equipment observations never replace fresh live-state checks.
- After every run, including failed or partial ones, save a summary from the project root with `puda run note --run <run_id> --text "..."`: intent, outcome, deviations, related runs, and links to reports and plots. Keep observations apart from interpretation. Each call appends, so if the output says `queued: true`, don't repeat it.
- Note timestamps are recording times, not execution times. `run.steps` stores the requested `--steps` selector, not proof of completion. For new unrestricted runs, `steps=NULL` means no selection was requested; legacy rows migrated with NULL have unknown selection. Use command logs to establish what ran.
- Keep project-level context and legacy history in `project.md`, updating durable context when it meaningfully changes. Do not automatically import, delete, or rewrite old history.

## Entities

- After `puda protocol run`, link the things the run acted on (samples, parts, lots, work orders) to the returned run ID: `puda entity link --run <run_id> --json '[{"entity_id":"puda:S-0412","role":"input"},{"entity_id":"puda:S-0413","role":"output"}]'`. Roles: `input` (used or consumed), `output` (produced), `subject` (processed or measured, not consumed), `context` (work order, fixture, batch record). Add `--machine` or `--command` only when the entity was handled by one machine or command.
- Entity IDs are `prefix:value`. Use the site's system prefix (`lims:`, `mes:`) for IDs owned elsewhere; for sites with no such system, register entities with `puda entity add --json '{"kind":"sample","label":"...","attributes":{...}}'` (the result returns a `puda:` ID). Generate `puda:<uuidv7>` IDs yourself before a call you may retry, since an omitted ID is new on every call.
- Links are append-only: fix a wrong one with `puda entity unlink --link <link_id>`, then link again. Every entity command prints one JSON result; check `ok` and per-item `status`. `published: false` means only the local write succeeded; with `queued: true` a later puda command sends it, so don't repeat the command.

## Invariants

- Commands sharing a `step_number` run in parallel; never repeat a `machine_id` in that group.
- `wait` is handled by the CLI, never dispatched to hardware. Omit its `machine_id` for a protocol-wide pause; set it for a machine-specific pause.
- Safety metadata must match the live catalog, including all fields; refresh it after edits.
- At a `confirm: true` gate, show the operator the complete displayed commands and safety context, then wait for explicit approval before submitting `yes`. Parallel commands share one gate. Prompt only when the catalog sets `confirm: true`; reject or terminate if approval is denied.
