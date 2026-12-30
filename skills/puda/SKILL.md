---
name: puda
description: Set up PUDA CLI/projects/profiles and inspect machines, health, telemetry, cameras, and clocks.
---

# PUDA

Use this skill to prepare a PUDA project, select its connection profile, and inspect machines and telemetry. Protocol authoring and execution belong in **puda-protocol**; run-data retrieval and analysis belong in **puda-data**. The CLI and Python SDK are versioned independently.

Before operating machines, follow the execution policy in **puda-protocol** (protocol execution by default; manual control only when the operator requests it).

## Before operating

1. Check `puda --version` and relevant command `--help`; use the installed interface rather than assuming support.
2. Confirm the intended lab and active connection profile. Obtain broker settings and credentials from the user or deployment configuration; never assume them. User identity belongs to `puda config`, broker settings to `puda profile`, and project settings to `puda project config`.
3. For execution, locate the intended initialized project and work from its root. Initialize only when a project is genuinely missing; do not reinitialize an existing project to upgrade it. Read-only profile/machine inspection needs no project. `protocol run`, `machine start` and `machine run` without `--run-id` refuse to run outside a project, whose database records every run; `machine end` works anywhere, so a machine can always be freed. Do not repeat login or setup when the environment already works.
4. Read `project.md` for goals, durable decisions, and legacy history. Retrieve relevant prior run notes, requested steps, and command evidence through **puda-data** before continuing an experiment. Historical equipment observations are not current state.
5. Discover the required machines, inspect fresh state, and fetch advertised commands. Resolve missing machines, stale state, or ambiguous targets before operation. Use protocol execution unless the task specifically needs manual control.

## Inspect machines

Use `puda machine --help` and `puda healthcheck --help` for commands and flags.

- Start with `puda healthcheck` when connectivity is in doubt. `compatibility` is advisory: an `unsupported` machine reports a `protocol_version` this CLI does not support (missing means its PUDA SDK predates Edge Protocol 1.0); follow the issue's `next_step`. To diagnose a failing report, use **puda-deployment** skill.
- Run only the inspections the task needs, typically `machine info <id>` and `machine commands <id>` before authoring or running a protocol. Use `machine data <id>` to learn what data each command produces, what it means and what it can be used for.
- Listed machines and stored state can be stale: check timestamps and responsiveness before assuming a machine is ready.
- Always give `machine watch` a bounded `--timeout`, and quote wildcard subjects.
- Follow a run started elsewhere with `puda run watch --id <run_id> --timeout <seconds>`: it prints the machines' current state, then the run's live commands, responses and events. Always pass `--timeout` and read its last line (`"type": "exit"`): exit 0 means the run completed; `reason: timeout` means it may still be going.

## Run a single command

```bash
puda machine run <machine_id> <command> '<params_json>'
```

For example, to home a machine:

```bash
puda machine run <machine_id> home
```

Run it from the project root, one machine per call. Without `--run-id`, this one call starts a run, runs the command and ends the run; do not call `machine start` or `machine end` around it, and do not write a protocol for it. `results[0].status` is `ok` when the command finished, `results[0].data` holds its return value, and `run_id` identifies the run.

- Take the command name and parameters from `puda machine commands <machine_id>`; a command not listed there is not available on that machine.
- Before a command that takes long, check `puda machine data <machine_id> --command <name>`. If `stream` is not null, the command publishes its data there while it runs: replace `{parameter}` in it with the value you will pass, start `puda machine watch <subject>` in the background, then run the command. Each line has the sample under `data.data`; pick those of your run by its `run_id`. Samples can be lost, so use the command's result as the complete data.
- Safety checks depend on the machine and command: read the command's `safety` entry in the same output. If it has one, follow its `requires` and `forbidden_when`; with `confirm: true` the command prompts, so get the operator's approval, then pass `--yes`. If it has none, just run it.
- `RUN_ID_MISMATCH` means another run is active on the machine and the command did not run. Do not end that run; ask its operator, or wait.
- For an experiment, or several commands that belong together, use a protocol instead.

## Emergency stop

When the operator asks to stop a machine urgently, or you observe a hazard during operation, run `puda machine estop <machine_ids>` immediately: no plan, no confirmation, no other command first. Then report each machine's result: `ok` means the driver estop ran, unless `data` has `"hardware_stop": false`: that machine has no hardware stop. That, or any error (`ESTOP_NOT_SUPPORTED`, unknown immediate command, timeout), means the hardware may still be running, so tell the operator to use the physical stop. The machine stays `estopped` and rejects commands until `puda machine reset`; reset only when the operator confirms it is safe.

## Ending a run

`puda machine end <machine_ids> --run-id <run_id>` ends a run. While a queued command of that run is still executing it is refused with `EXECUTION_LOCKED`; the result's `data.running` has an entry for each running command, with its name, parameters and elapsed time, and `data.queued` counts the commands behind it. Either wait and end again, or, when the operator wants the work stopped, rerun with `--abort`: the run ends at once, `data.driver_abort` says whether the driver's `abort` was started, and the command is answered `COMMAND_CANCELLED` when its hardware call returns. Until then `puda machine state` shows `busy` with no run, and the machine runs nothing else. `--abort` is a soft stop, not a safety action; use `estop` for hazards. Ending a run that already ended succeeds with `data.already_ended: true`, so repeating it is safe. Interrupting `puda protocol run` (Ctrl+C, SIGTERM) sends `end --abort` to every machine in the run.

## Task-specific references

Read only the reference needed for the task:

- **Installation, upgrades, login, project initialization, or skills:** [setup](references/setup.md).
- **Connection profiles, identity, and telemetry:** [profiles and telemetry](references/profiles-and-telemetry.md).
- **Clock synchronization:** [Chrony / NTP](references/chrony.md), with the [Linux](scripts/sync-clock.sh) or [Windows](scripts/sync-clock.ps1) helper. Obtain the site NTP IP first; configure Chrony on the host, not inside an edge container.
- **Camera streaming:** [livestream setup](references/livestream.md). Obtain camera, feed name, description, MediaMTX host, and target machine IDs before publishing video.

For additional documentation, consult https://docs.puda.co/llms.txt.

## Completion checks

- Verify the actual result or fresh observed state; command acceptance alone is not proof of completion.
- Report incomplete cleanup, stale observations, and unknown outcomes explicitly. Never repeat a physical operation just to obtain a cleaner log or repair a missing note.
- Write run summaries with `puda run note` as described in **puda-protocol**; keep project-level context and legacy history in `project.md` without deleting or automatically importing it.
