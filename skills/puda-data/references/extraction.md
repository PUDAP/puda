# Data extraction and project paths

## Path discovery (config.py)

Automatically finds project root via:
1. `PUDA_PROJECT_ROOT` env var
2. `puda.db` in parent directories
3. `puda.config` in parent directories
4. `project.md` in parent directories
5. `protocols/` in parent directories
6. `cwd()` fallback

```python
from config import get_project_root, get_db_path, get_report_dir

print(get_project_root())  # /path/to/workspace
print(get_db_path())       # /path/to/workspace/puda.db
```

## Extractor

```python
from extractor import (
    extract_measurement_data,  # Get DataFrame for a run
    get_runs_by_type,          # List runs by command type
    get_latest_measurements,   # Get recent measurement DataFrames
    get_run_info,              # Get run metadata
    get_run_protocol,          # Get the protocol a run executed
    get_protocol,              # Get the latest protocol with a protocol_id label
    list_all_runs,             # List all runs
)

# Examples
df = extract_measurement_data(run_id, "CV", device="biologic")
runs = get_runs_by_type("CV", limit=10)
measurements = get_latest_measurements("PEIS", limit=5)
info = get_run_info(run_id)
protocol = get_run_protocol(run_id)  # commands, sha256, protocol_id, description, username
all_runs = list_all_runs(limit=20)
if info:
    print(info["steps"])   # Requested selector text, not completed steps
    print(info["notes"])   # Timestamped, explicitly authored run notes
    print(info["status"])  # completed / failed / aborted / running; None if not tracked
```

Commands are stored once per distinct list, keyed by `protocol.sha256`, and each run points at them with `run.protocol_sha256`. Use `get_run_protocol(run_id)` for what a run executed: a `protocol_id` label can name different commands over time, and `get_protocol(protocol_id)` returns only the latest. On databases not yet migrated by a newer CLI, both return the first commands stored under the label, which may not be what ran.

`get_run_info()` and each `list_all_runs()` item include `steps`, `notes`, `status`, `ended_at`, `error` and the protocol and user columns as stored. `None` means SQL `NULL` or a column absent from an older database (read without migration). `steps=NULL` in the current schema means the full protocol was requested; an absent column means the historical selection is unknown. Neither proves execution completed. Read relevant `project.md` history before analysis, and never treat historical equipment state as current.

Inspect tables and columns with `puda db schema`.

## Environment Variables

| Variable | Purpose | Example |
|----------|---------|---------|
| `PUDA_PROJECT_ROOT` | Override project root discovery | `/home/user/puda-project` |
