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

Home is a machine action like any other: `puda machine run <machine_id> home --run-id manual`, once per machine, enabled only during a session. Without `--run-id`, `puda machine run` starts and ends a run of its own and is refused while a session is open.

Start and End publish run events. A Start error naming `RUN_EVENTS` means nothing was sent: show it and stay idle. On End, `published: false` is a warning to show, not a failure, and does not change session state. Save session summaries with `puda run note --run manual --text '<summary>'`.

## CLI backend

Always invoke `puda` from the project root (where `puda.config` / `project.md` live). Capture stdout/stderr and show failures in the UI.

If `puda machine start` or `puda machine end` is missing / unknown, check `puda machine start --help`; if the command is absent, tell the user to update the PUDA CLI (`puda version`, then `puda update`).

`<machine_ids>` may be comma-separated (e.g. `biologic,first`). Start and End must hit the **same** set for a session. Resolve targets from user selection or the project's protocols; discover with `puda machine list` when needed.

### Dispatch individual actions

- `puda machine run --run-id manual` queues exactly one command and does not send START or END; invoke it only after manual Start succeeds.
- Always pass `--run-id manual` so actions belong to the open manual session.
- Actions may overlap: the CLI matches each reply to its command by `command_id` and numbers steps automatically.
- Serialize parameters as a JSON object with `--params`; use `--kwargs '<json-object>'` only when a command requires keyword arguments. Commands with `safety.confirm=true` prompt unless `--yes` is set; obtain operator confirmation in the UI before passing `--yes`.
- Use a subprocess call with an argument list (no shell), `cwd=<PUDA project root>`, captured output, and a per-command timeout.
- Record the invoked CLI command, exit code, stdout, and stderr in the operator-facing command log. Surface failures without changing session state.

### Prohibited dispatch paths

Do not generate temporary protocol JSON/YAML files, invoke `puda protocol run`, or use a custom NATS-publishing helper or parallel NATS client for action controls. Those paths duplicate maintained CLI dispatch, can add unintended lifecycle semantics, and leave stale protocol artifacts.

Prefer a small helper (e.g. `puda_cli.py`) that wraps start / run / end (and reset, if present) so UI controls stay thin.

## Framework notes

Keep session state and the command log in the framework's state store. In Streamlit, for example, use `st.session_state`; if action controls run inside `@st.fragment`, render the command log inside that same fragment, because a fragment rerun does not refresh a page-level log.
