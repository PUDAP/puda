# Command data metadata

## `@data`

Attach `@data` to a `@command` method that produces data (a measurement, image, file or reading) so agents know what it means and what it is for. Agents read it with `puda machine data <machine_id>`. It does not change dispatch. `@data` without `@command` is ignored.

All three fields are keyword-only. Do not add others.

| Field | Required | Role |
|---|---|---|
| `summary` | yes | What the data is and means; include units where they matter |
| `format` | no | Free-text form, e.g. `csv`, `png`, `xy`, `mpr`, `json` |
| `uses` | no | What the data can be used for |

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
