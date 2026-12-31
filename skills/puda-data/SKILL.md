---
name: puda-data
description: Extract, analyze, hash, export, and report on PUDA experimental data. Use for run data, plots, experiment reports, result interpretation, SHA-256 provenance, or device adapter extensions.
---

# PUDA experimental data

Use the bundled Python modules to extract measurements, analyze results, hash provenance, export data, plot results, and generate experiment reports. Built-in device adapters cover First and Biologic; other devices use the generic adapter. Measurement types include CV, OCV, CA, PEIS, and a GEIS fallback.

## Start with the requested operation

Resolve this skill's installed directory and add its `scripts/` directory to Python's import path; do not hard-code a user or agent installation path. Run from the intended project root or set `PUDA_PROJECT_ROOT` **before importing modules**, since paths are discovered at import time. Install `pandas` and `matplotlib` if missing.

Inspect the live schema with `puda db schema` before writing custom queries; use the bundled scripts as the source of truth for function signatures.

| Task | Read when needed | Python entrypoints |
|---|---|---|
| Find runs, load measurements, or resolve paths | [Extraction](references/extraction.md) | `extractor`, `config` |
| Hash, verify, or demonstrate tamper detection | [Hashing](references/hasher.md) | `hasher` |
| Export CSV, JSON, or an experiment | [Exporting](references/exporting.md) | `exporter` |
| Plot measurements or compute summaries | [Plotting](references/plotting.md) | `plotter` |
| Analyze or interpret experiment results | [Analysis workflow](references/analysis.md) | `sqlite3`, `pandas`, `matplotlib` |
| Generate an experiment report | [Reporting workflow and builder](references/report.md) | `report` |
| Add device schemas, adapters, or plotters | [Extension contracts](references/extending.md) | `registry`, `adapters`, `plotter` |

Read only the references and script implementations needed for the selected operation. Keep run IDs, metadata, and SHA-256 provenance with exported/report data so results can be traced back to their source.

For run context, `extractor.get_run_info()` and `extractor.list_all_runs()` include stored `steps`, `notes`, the user and how the run ended (`status`, `ended_at`, `error`); `extractor.get_run_protocol(run_id)` returns the exact commands it executed, via `run.protocol_sha256`. See [Extraction](references/extraction.md). After analysis, append conclusions with `puda run note`, following the run-note rules in **puda-protocol**.

Each command's `command_log.payload` has `response.started_at` and `response.completed_at` from the edge's clock. Use these times to see how long a command took and which commands overlapped. `step_number` is only the order of sending: commands with the same number were sent together, and a command sent by hand gets the next number even if the previous one is still running. `started_at` is null if the command never reached the driver, or if an edge restart left its outcome unknown.

To find data by sample, part or lot, start with `puda entity show <entity_id>`: it returns the entity's active links, their runs (scoped by `machine_id`/`command_id` when set) and one hop of lineage (`derived_from`, `used_in`). Then load each run's commands and measurements as usual. Call `show` again on a lineage entity to go further.
