---
name: puda-manual-ui
description: Build PUDA manual-control operator UIs in any framework that drive Start, Run, and End through the PUDA CLI, with optional jogging controls and livestreams. Use only when an operator requests interactive manual control, not as a fallback after protocol failure.
---

# PUDA manual UI

Build operator UIs backed by subprocess calls to the PUDA CLI. Any UI framework is acceptable; use the user's or project's choice. Streamlit is one option, not a requirement. Use this only when an operator requests interactive manual control; after a protocol failure, recover with **puda-protocol** instead.

## Workflow and references

1. Read [session lifecycle and CLI dispatch](references/session-and-dispatch.md) before implementing or changing controls. It defines the Start/Run/End lifecycle, CLI arguments, and errors.
2. For camera video, layout, or deployed URLs, read [layout and livestream](references/layout-and-livestream.md).
3. Before reporting completion, follow [the verification checks](references/verification.md).

## Invariants

- The UI must drive `puda machine start`, `puda machine run`, and `puda machine end`. Machine actions and End require a successful Start.
- Launch the UI from a PUDA project directory and run CLI calls with that project root as `cwd`: `machine start` and `machine home` fail outside a project (`run this inside a PUDA project: ...`, nothing sent), and `machine end` there publishes no `run.end`. Use the same machine set and hard-coded `--run-id manual` for Start, End, and actions. Change session state only after successful lifecycle calls.
- Dispatch every action with `puda machine run <machine_id> <command_name> --params '<json-object>' --run-id manual`, with captured output and a per-command timeout.
- Do not dispatch actions through temporary protocols, `puda protocol run`, a custom publisher, or a parallel NATS client.
- Show command, exit code, stdout, and stderr in an operator-visible log.
- Take livestream URLs from `puda machine info <machine_id>` (`livestreams`); do not hard-code them.
