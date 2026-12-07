# Manual session and CLI dispatch

## Required lifecycle

Every manual-control UI **must** drive these CLI commands:

| Control | CLI |
|---------|-----|
| **Start** | `puda machine start <machine_ids> --run-id manual` |
| Machine actions | `puda machine run <machine_id> <command_name> --params '<json-object>' --run-id manual` |
| **End** | `puda machine end <machine_ids> --run-id manual` |

A **Reset** control (`puda machine reset <machine_ids>`) is optional; add it when the operator needs recovery from the UI.

### UI state machine

1. **Idle (default):** Enable **Start**. Disable machine actions and **End**.
2. **Start:** mark the session started only if the command succeeds. Then enable machine actions and **End**.
3. **End:** use the same machine set and run ID as Start. Return to idle only on success.
4. **Reset (optional):** return to idle after a successful reset.

Do not send machine action commands until **Start** has succeeded for the current session.

`puda machine home <machine_ids>` also runs in `manual`: it sends its own start, `home` and end, so on a machine with an open session it joins that session and its end **ends it**. Offer Home only while idle, or return the UI to idle after Home and require a new **Start**. If Home fails with an error naming `RUN_EVENTS`, nothing was sent to the machine.

Start and End are also recorded centrally: every Start first publishes `puda.run.start` (repeats for `manual` are harmless), and each confirmed End publishes `puda.run.end` (`aborted` with `--abort`). If Start fails with an error naming `RUN_EVENTS`, nothing was sent to the machine and the session did not start: show the error and stay idle. End's JSON may include `"published"` and `"publish_error"`; there `published: false` is a warning to show, not a failed command, and must not change session state. `"queued": true` (End only; a Start is never queued) means the event is stored locally and a later puda command publishes it. Session summaries go to `puda run note --run manual --text '<summary>'`.

## CLI backend

Always invoke `puda` from the project root (where `puda.config` / `project.md` live). Capture stdout/stderr and show failures in the UI.

If `puda machine start` or `puda machine end` is missing / unknown, check `puda machine start --help`; if the command is absent, tell the user to update the PUDA CLI (`puda version`, then `puda update`).

`<machine_ids>` may be comma-separated (e.g. `biologic,first`). Start and End must hit the **same** set for a session. Resolve targets from user selection or the project's protocols; discover with `puda machine list` when needed.

### Dispatch individual actions

- `puda machine run` queues exactly one command and does not send START or END; invoke it only after manual Start succeeds.
- Always pass `--run-id manual` so actions belong to the open manual session.
- Actions may overlap: the CLI matches each reply to its command by `command_id` and numbers steps automatically.
- Serialize parameters as a JSON object with `--params`; use `--kwargs '<json-object>'` only when a command requires keyword arguments. Commands with `safety.confirm=true` prompt unless `--yes` is set; obtain operator confirmation in the UI before passing `--yes`.
- Use a subprocess call with an argument list (no shell), `cwd=<PUDA project root>`, captured output, and a per-command timeout. Start and Home require that project: outside one they fail with `run this inside a PUDA project: ...` and send nothing (the project database mirrors every run event); show the error and stay idle.
- Record the invoked CLI command, exit code, stdout, and stderr in the operator-facing command log. Surface failures without changing session state.

### Prohibited dispatch paths

Do not generate temporary protocol JSON/YAML files, invoke `puda protocol run`, or use a custom NATS-publishing helper or parallel NATS client for action controls. Those paths duplicate maintained CLI dispatch, can add unintended lifecycle semantics, and leave stale protocol artifacts.

Prefer a small helper (e.g. `puda_cli.py`) that wraps start / run / end (and reset, if present) so UI controls stay thin.

## Framework notes

Keep session state and the command log in the framework's state store. In Streamlit, for example, use `st.session_state`; if action controls run inside `@st.fragment`, render the command log inside that same fragment, because a fragment rerun does not refresh a page-level log.
