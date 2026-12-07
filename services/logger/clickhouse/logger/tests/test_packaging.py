"""Guard the single-source, locked uv container build."""

from pathlib import Path
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def test_server_pins_verified_latest_stable_image():
    compose = (ROOT.parent / "server/compose.yml").read_text()
    assert "clickhouse/clickhouse-server:26.10.2.103@sha256:b2bfa4d8399ee9973868cc5c1754cb506a6f4b86fbddc41010cc090beb55c85e" in compose


def test_protocol_1_0_schema_is_fresh_split_tables_only():
    initdb = ROOT.parent / "server/initdb"
    assert sorted(p.name for p in initdb.glob("*.sql")) == [
        "002-split-events.sql", "003-entities.sql", "004-runs.sql"]
    runs = (initdb / "004-runs.sql").read_text()
    for table in ("puda.runs", "puda.protocols", "puda.run_notes", "puda.run_ends"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in runs
    assert runs.count("ENGINE = ReplacingMergeTree") == 4
    assert "ORDER BY run_id;" in runs and "ORDER BY sha256;" in runs
    assert "ORDER BY (run_id, noted_at, note_id)" in runs
    assert "ORDER BY (run_id, ended_at)" in runs
    assert "started_at DateTime64(9, 'UTC')" in runs and "last_step Nullable(Int64)" in runs
    assert "received_at DateTime64(9, 'UTC')" in runs
    assert "toUnixTimestamp64Nano(received_at)" in runs  # first received start wins
    assert "DROP" not in runs.upper()
    entities = (initdb / "003-entities.sql").read_text()
    assert "puda.entity_links" in entities and "puda.entities" in entities
    assert entities.count("ENGINE = ReplacingMergeTree") == 2
    assert "ORDER BY (entity_id, linked_at, link_id)" in entities
    assert "ORDER BY (entity_id, version)" in entities
    assert "DROP" not in entities.upper()
    text = (initdb / "002-split-events.sql").read_text()
    assert "puda.command_logs" in text and "puda.telemetry" in text
    assert "data String" in text and "protocol_version LowCardinality(String)" in text
    assert "command_id String DEFAULT ''" in text
    # Existing volumes rerun the same file: only IF NOT EXISTS statements.
    assert "ADD COLUMN IF NOT EXISTS command_id String DEFAULT ''" in text
    statements = [s.strip() for s in "\n".join(
        line for line in text.splitlines() if not line.startswith("--")).split(";") if s.strip()]
    assert all("IF NOT EXISTS" in s for s in statements)
    assert "cmd_version" not in text and "puda.events" not in text
    assert "DROP" not in text.upper()
    assert not (ROOT / "backfill.py").exists()


def test_pins_and_docs_target_edge_protocol_1_0():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert {"puda==0.1.0rc3", "nats-py==2.17.0"} <= set(project["dependencies"])
    for doc in (ROOT / "README.md", ROOT.parent / "README.md"):
        assert "Edge Protocol 1.0" in doc.read_text()
    for path in ROOT.glob("*.py"):
        text = path.read_text()
        assert "cmd_version" not in text and "header.version" not in text, path
    for path in [*ROOT.glob("*.md"), *ROOT.parent.glob("*/*.md")]:
        assert "backfill.py" not in path.read_text(), path


def test_container_uses_locked_uv_project():
    assert (ROOT / "uv.lock").is_file(), "Generate the uv lockfile"
    assert not (ROOT / "requirements.txt").exists(), "Use pyproject.toml only"
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "uv sync --locked --no-dev --no-install-project" in dockerfile
    assert "COPY pyproject.toml uv.lock" in dockerfile
    assert "pip install" not in dockerfile
    assert 'USER 10001:10001' in dockerfile
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    names = {package["name"] for package in lock["package"]}
    assert {"puda", "nats-py"} <= names
    versions = {package["name"]: package.get("version") for package in lock["package"]}
    assert versions["puda"] == "0.1.0rc3" and versions["nats-py"] == "2.17.0"
