# Python edge driver

## Scaffold

1. Copy the Python edge template into `edges/<machine_id>/` of the deployment monorepo as plain files, without a nested `.git`. Take it from the release tag of the deployment's PUDA CLI, so its pinned SDK matches:
   ```text
   Folder: https://github.com/PUDAP/puda/tree/v<version>/templates/edge/python
   Raw file: https://raw.githubusercontent.com/PUDAP/puda/v<version>/templates/edge/python/<file>
   Files (11): .dockerignore, .env.example, .gitignore, Dockerfile, README.md, compose.yml, driver.py, main.py, pyproject.toml, start_edge.bat, uv.lock
   ```
   `<version>` is the PUDA CLI release the deployment runs (`puda --version`, e.g. `0.2.0-rc6`; the tag is `v<version>`). A development build prints `dev` or `dev-<sha>`: use `main` instead of `v<version>`. Fetch each raw file and write it under the same relative path; check that all listed files exist afterwards, including hidden ones. The CLI is not needed on the edge PC: take the version from the deployment (agent host `puda --version`).
   Resolve every `TODO`.
2. Set a unique lowercase hyphenated `MACHINE_ID` in `.env` with `NATS_SERVERS`.
3. Implement `driver.py`, then wire config and the driver into `main.py`.
4. Keep helpers private (`_name`). Only `@command` methods are advertised.

Verify with `puda machine commands <machine_id>` after the edge is connected.

Several instruments on one PC can share one uv workspace in `edges/`; each subdirectory gets its own `MACHINE_ID`, `driver.py`, and `main.py`. See the docs and [PUDAP/ViPSA](https://github.com/PUDAP/ViPSA).

## Driver

`driver.py` is a thin wrapper around the hardware API. Method names, docstrings, parameters, and return annotations are the command interface agents see. Put a one-sentence summary on the **Driver class docstring**; `EdgeRunner` advertises the first paragraph on `puda machine list` and `puda machine info` so agents do not need `puda machine commands` just to learn what the machine is. The docstring describes the machine type; when several edges share one driver, set `MACHINE_DESCRIPTION` in each edge's `.env` (which unit, where, what is attached). The template's `main.py` appends it to the docstring summary (`"<summary> <MACHINE_DESCRIPTION>"`) and passes the result as `EdgeNatsClient(description=...)`; never repeat the machine type there.

- Decorate every remotely callable method with `@command`. Undecorated public methods are not advertised or callable over NATS. A driver with no `@command` methods fails at startup.
- **Lifecycle hooks are not commands.** `pause`, `resume`, `reset`, `estop`, `abort` and `shutdown` are methods the edge calls for you; mark each with `@hook` (`from puda import hook`, SDK 0.2.0rc2+). The edge refuses to start with `LifecycleHookError`, naming the method, if `@hook` is on any other name, a hook is marked `@command`, or the driver defines one without `@hook`. Same-named methods inherited from a vendor class are logged and ignored. Hooks are listed in the catalog's `hooks` field (`puda machine commands`), cannot be queued, and cannot be protocol steps.
- Keep commands atomic: one hardware action per method.
- Commands run one at a time. Mark a command `@command(concurrent=True)` only if it can really run beside others, for example a measurement on one channel of several. Then each runs in its own thread: share the hardware connection safely, raise when two commands conflict (the same channel), and make `estop` and `abort` stop all of them. A command that raises ends the run; the others finish.
- Parameters must be primitives (`str`, `int`, `float`, `bool`) or simple lists/dicts of primitives.
- Document args, returns, and raised errors in every public docstring; they provide context for agents.
- Raise on failure with the command, targets, and hardware response. Returning `False` is still a successful PUDA response (`{"result": false}`).
- All hooks are optional. `shutdown` runs before the edge stops. `puda machine pause`/`resume`/`reset` apply the edge-side effect (hold the queue, release it, clear the run and the estop latch) and then call the hook if present; without it they still succeed. `home` is an ordinary `@command`, run with `puda machine run <machine_id> home`.
- `abort` (SDK 0.1.0+) is optional and is called by `puda machine end <machine_id> --run-id <run_id> --abort` and by an interrupted `puda protocol run`. Like `estop` it runs on its own thread while the queued command is executing; make the running command return promptly (a soft stop, e.g. stop the current move or step). The edge ends the run at once and answers the command `COMMAND_CANCELLED` when it returns; the next queued command never starts before then, so a command that ignores `abort` keeps the machine busy until it finishes. `estop` works the same way: make your commands return when `estop` or `abort` is called.
- `estop` (SDK 0.0.23+) is the emergency stop for `puda machine estop`. It runs on its own thread while a queued command may still be executing, so it must not wait for the driver's other locks: send the controller's stop/halt directly so in-flight hardware calls return. Keep it fast, idempotent, and free of motion. The edge latches state `estopped` and rejects queued commands until a successful `reset`. Machines with physical motion, heat, pressure, or dosing should define `estop`; without it, estop only halts the queue and answers `ok` with `"hardware_stop": false`.

```python
from puda import command, hook, safety

class Driver:
    """Software-only PUDA test machine. Commands are simulated in memory; no hardware is required."""

    @hook
    def shutdown(self) -> bool:
        """Hook: release hardware resources before the edge stops."""
        ...

    @command
    def home(self) -> bool:
        """Home the machine. If defined, triggered by `puda machine run <machine_id> home`."""
        ...

    @hook
    def reset(self) -> bool:
        """Hook: software reset. `puda machine reset` clears the run first, then calls this."""
        ...

    @hook
    def estop(self) -> bool:
        """Hook: emergency stop. Runs on its own thread for `puda machine estop`; halts the controller immediately."""
        self._hardware.halt()  # controller stop; must not wait for locks held by a running command
        return True

    @command
    def move_to(self, x_mm: float, y_mm: float, z_mm: float) -> bool:
        """
        Move the machine head to an absolute position.

        Args:
            x_mm: Target X position in millimeters.
            y_mm: Target Y position in millimeters.
            z_mm: Target Z position in millimeters.

        Raises:
            RuntimeError: If the hardware rejects the move.
        """
        result = self._hardware.move_to(x_mm=x_mm, y_mm=y_mm, z_mm=z_mm)
        if not result.ok:
            raise RuntimeError(
                "Failed to move machine head "
                f"to x={x_mm}, y={y_mm}, z={z_mm}: {result.error}"
            )
        return True
```

## Configure

Keep `MACHINE_ID` and `NATS_SERVERS` in `.env`. Add typed hardware fields to `Config` in `main.py` so missing values fail at startup. Pass those fields into `Driver(...)`.

Telemetry must be JSON-serializable. Pass plain dictionaries; the SDK may wrap health and named-stream payloads (including position) as `{timestamp, data: {...}}`, so consumers must accept both wrapped and flat shapes. Publish heartbeat plus whatever position, health, and state the machine actually has. Field names should match the hardware (joints, plunger, focus), not a cartesian template.
