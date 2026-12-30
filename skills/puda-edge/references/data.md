# Command data metadata

## `@data`

Attach `@data` to a `@command` method that produces data (a measurement, image, file or reading) so agents know what it means and what it is for. Agents read it with `puda machine data <machine_id>`. It does not change dispatch. `@data` without `@command` is ignored.

All fields are keyword-only. Do not add others.

| Field | Required | Role |
|---|---|---|
| `summary` | yes | What the data is and means; include units where they matter |
| `format` | no | Free-text form, e.g. `csv`, `png`, `xy`, `mpr`, `json` |
| `uses` | no | What the data can be used for |
| `stream` | no | Telemetry stream with this data while the command runs, e.g. `ch{channel}`; `{channel}` stands for that parameter's value |

```python
@command
@data(
    summary="Cyclic voltammogram: current (mA) vs working electrode potential (V vs ref) per cycle.",
    format="csv",
    uses=["Redox potentials", "Reversibility", "ECSA estimation"],
)
def run_cv(self, start_v: float, vertex_v: float, scan_rate_mv_s: float, cycles: int) -> dict:
    ...
```

Keep the return shape and parameters in the docstring; `@data` says what the data means, not how to call the command. Omit it on commands that only act (`home`, `move_to`) or return acknowledgements.

## Live data while a command runs

For a command that takes long, publish its data as it arrives:

```python
from puda import command, data, publish_stream

@command
@data(
    summary="Voltage (V) and current (mA) vs time (s) of one channel.",
    format="json",
    stream="ch{channel}",
)
def record(self, channel: int, duration: float) -> dict:
    """Record one channel."""
    rows = []
    for batch in self._read_batches(channel, duration):
        rows += batch
        publish_stream(f"ch{channel}", {"rows": batch})
    return {"rows": rows}
```

- `publish_stream(name, data)` publishes to `puda.<machine_id>.tlm.stream.<name>`. The edge adds `run_id`, `command_id` and `command` to each sample, so clients can match it to the command.
- Name the stream in `@data(stream=...)`. `{channel}` stands for the value of the command's `channel` parameter. `puda machine data` then shows the subject to watch.
- Samples can be lost. Still return the complete result.
- Publish new rows under `rows` as soon as they arrive. The edge joins them and sends at most one message per second on each stream; set `@data(stream_interval=...)` for another interval in seconds. Data without a `rows` list is not joined but sent at once, so publish it at most a few times per second: loggers store every sample.
- Call it in the thread that runs the command. In a thread the driver starts itself it does nothing, unless you start that thread with `contextvars.copy_context().run`. Outside an edge, for example in a unit test, it also does nothing.
