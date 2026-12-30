# Python edge template

Template for a machine edge service in Python. It ships with each PUDA release and pins the Python SDK of that release (`puda==0.2.0rc5`, PUDA Edge Protocol 1.0). Use this to scaffold a new machine integration.

Copy it into `edges/<machine_id>/` of your deployment monorepo as plain files, from the PUDA release your deployment runs (`<version>` from `puda --version`; use `main` for a development build):

```text
https://github.com/PUDAP/puda/tree/v<version>/templates/edge/python
https://raw.githubusercontent.com/PUDAP/puda/v<version>/templates/edge/python/<file>
```

Copy every file listed under [Files](#files). On Linux or macOS, one command does it:

```bash
V=$(puda --version | head -1)   # installed CLI version, e.g. 0.2.0-rc6
mkdir -p edges/<machine_id>
curl -fsSL "https://github.com/PUDAP/puda/archive/refs/tags/v$V.tar.gz" \
  | tar -xz --strip-components=4 -C edges/<machine_id> "puda-$V/templates/edge/python"
```

## Files

A copy of this template has these 11 files; check them all after copying, including the hidden ones:

- `.dockerignore`
- `.env.example`
- `.gitignore`
- `Dockerfile`
- `README.md`
- `compose.yml`
- `driver.py`
- `main.py`
- `pyproject.toml`
- `start_edge.bat`
- `uv.lock`

## Repo Structure

```
edges/<machine_id>/
├── pyproject.toml          # Python project dependencies
├── uv.lock                 # Locked dependency versions (uv)
├── main.py                 # Main edge service — NATS + driver instance
├── driver.py               # Machine driver: @command methods and @tlm_stream telemetry
├── Dockerfile              # Container build
├── compose.yml             # Docker Compose
├── start_edge.bat          # Windows launcher script
├── .env.example            # Environment variable template
├── .dockerignore           # Docker build context exclusions
└── .gitignore              # Git ignore rules
```

## AI Agent Instructions

Follow these steps in order to adapt this template for a new machine.

### 1. Choose a unique Machine ID in your env

Pick a short, lowercase, hyphen-separated identifier for the machine and edit the `.env` file. This becomes `MACHINE_ID` everywhere.

### 2. Complete all TODOs

Search the repo for every `TODO` marker and resolve each one — typically renaming placeholder strings, filling in package metadata, and updating import paths to match the chosen `MACHINE_ID`.

### 3. Implement the Driver

Add the machine driver source in `driver.py`. The driver must expose a class that `puda.EdgeRunner` can wrap.

- `pyproject.toml` pins the PUDA Python SDK released with this template (`puda==0.2.0rc5`). Add other hardware dependencies as needed.
- Put a one-sentence summary in the **class docstring**. `puda machine list` and `puda machine info` show that first paragraph as `description`, followed by `MACHINE_DESCRIPTION` from `.env` if set.
- Decorate every remotely callable method with `@command`. Undecorated methods are not advertised or callable. A driver with no `@command` methods fails at startup.
- Parameters should be JSON primitives (`str`, `int`, `float`, `bool`, `dict`, `list`) rather than custom class instances.
- Keep helpers private (`_name`). Raise on hardware failure. Returning `False` is still a successful PUDA response (`{"result": false}`).
- Attach `@safety` to commands that can cause harm. It is published in the catalog; it does not block edge dispatch, so enforce hard preconditions in the method body by raising. See `move_to` in `driver.py` (`confirm=True` so the agent prompts the operator before the move). Omit `@safety` on read-only commands.
- Add `@data(summary=..., format=..., uses=[...])` under `@command` on commands that return measurement data, such as a mass, a voltammogram or a spectrum: what the data means (with units), its form, and what it can be used for. Agents read it with `puda machine data <MACHINE_ID>`. The example `get_mass` shows it; remove it if the machine has no balance.
  - A command that takes long can publish its data while it runs: call `publish_stream("<name>", {...})` from `puda` and name the stream in `@data(stream="<name>")`.
- Mark methods that return live readings with `@tlm_stream(interval=...)`, e.g. position, weight, or temperature. `EdgeRunner` calls each one every `interval` seconds in a separate worker thread and publishes the returned dict to `puda.<MACHINE_ID>.tlm.stream.<name>`. Streams can run at the same time as commands. Return `None` to skip a sample. Remove the example `get_position` stream if the machine has no position.
- Return machine-level state (homed flag, loaded labware, current mode) from the `@machine_state` method. Its dict is merged into every MACHINE_STATE update read by `puda machine state`. At most one method may be marked.
  - It is called on each state change (startup, command start and end, errors, shutdown), not on a timer, so values that change outside commands belong in a `@tlm_stream`.
  - It runs on the edge's event loop. Return values the driver already has in memory; a slow device read here stalls commands and telemetry.
  - Don't return `state`, `run_id`, or `timestamp`; PUDA sets those.

### 4. Add Driver-Specific Environment Variables

In `.env`, add any new config fields below `MACHINE_ID` (e.g. `${MACHINE_ID}_PORT`, `${MACHINE_ID}_HOST`). Keep `NATS_SERVERS` and `MACHINE_ID` as-is.

### 5. Wire the Driver into main.py

In `main.py`:

1. Add any driver-specific environment variables to `Config` (e.g. device port, IP address).
2. Instantiate the driver using those config fields.

`EdgeRunner` publishes the heartbeat, host health (CPU, memory, temperature), every `@tlm_stream`, and the `@machine_state` fields on its own, so `main.py` only needs config and wiring.

### 6. Update the Dockerfile

In `Dockerfile`, add any system-level dependencies your driver needs (e.g. `libusb-dev` for USB devices).

Replace this file with a machine-specific README describing what the machine does, how to connect to it, and any hardware prerequisites.

---

## Environment Setup

From repo root:

```bash
cp .env.example .env
```

Edit `.env` and fill in:

- `MACHINE_ID` — machine identifier
- `NATS_SERVERS` — comma-separated NATS server URLs
- `MACHINE_DESCRIPTION` — optional context for this unit (which one, where, what is attached), added after the driver class docstring summary in `puda machine list` and `info`. Use it to tell apart edges that share one driver
- `PUDA_NATS_CA` and `PUDA_E2E_KEY_FILE` — optional CA and shared key file paths when NATS E2EE is set up
- Any additional driver-specific variables

## Run With Docker (Recommended)

All commands below run from repo root.

For NATS E2EE, set both `PUDA_NATS_CA` and `PUDA_E2E_KEY_FILE` in
`.env` to existing absolute paths on the local machine, and use a `tls://`
NATS server URL. Compose mounts those files and supplies their container paths
to the SDK. The CA is read-only; the key is writable to persist key rotations.
Keep these files outside the Docker build context. Leave both variables empty
or commented out for plaintext `nats://` connections (unused `/dev/null`
mounts are used in that case). TLS-only connections use the CA without a key;
payload encryption can also be configured independently. The SDK validates
configured files before connecting.

The template passes paths directly into `EdgeNatsClient`, using the pinned SDK
from PyPI. Run `uv sync --locked` to install the locked dependencies.

Build and start:

```bash
docker compose -f compose.yml up -d --build
```

View logs:

```bash
docker compose -f compose.yml logs -f
```

Stop:

```bash
docker compose -f compose.yml down
```

## Run Baremetal (uv)

```bash
uv sync
uv run python main.py
```

## Verify

With the edge running, check that it advertises its description and telemetry streams, then watch one:

```bash
puda machine info <MACHINE_ID>
puda machine watch 'puda.<MACHINE_ID>.tlm.stream.>'
```

## Build and Push Image (GHCR)

Login:

```bash
echo $GITHUB_TOKEN | docker login ghcr.io -u USERNAME --password-stdin
```

Build and push:

```bash
docker compose -f compose.yml build
docker compose -f compose.yml push
```

## Notes

- Docker build context is the repository root.
- Dockerfile path is `Dockerfile`.
- `MACHINE_ID` in `.env` is used for NATS subject routing and Docker image/container naming.
