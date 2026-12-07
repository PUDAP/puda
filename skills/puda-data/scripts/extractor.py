"""
puda-data Data Extractor

Extract experimental data from PUDA database.
Supports CV, OCV, CA, PEIS, GEIS and other measurement types.

Uses SchemaRegistry for column definitions and AdapterRegistry for
device-specific data extraction.
"""

import hashlib
import sqlite3
import json
import pandas as pd
from typing import List, Tuple, Optional, Dict, Any

from config import get_db_path
from registry import SchemaRegistry

# Lazy imports for adapters to avoid circular imports
_adapters_initialized = False


def _init_adapters():
    """Initialize device adapters."""
    global _adapters_initialized
    if not _adapters_initialized:
        from adapters import AdapterRegistry, register_all
        register_all()
        _adapters_initialized = True


def _get_connection():
    """Get database connection."""
    return sqlite3.connect(get_db_path())


def _extract_raw_payload(run_id: str, command_name: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Extract raw payload and device ID from a run.

    Returns:
        Tuple of (payload dict, device_id string)
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()

        # Get command log with machine_id
        cursor.execute(
            "SELECT payload, machine_id FROM command_log WHERE run_id=? AND command_name=?",
            (run_id, command_name)
        )
        row = cursor.fetchone()

        if not row:
            return None, ""

        payload = json.loads(row[0])
        device_id = row[1] or "unknown"  # Unknown machine uses the generic adapter

        return payload, device_id
    finally:
        conn.close()


def extract_measurement_data(
    run_id: str,
    command_name: str,
    device: Optional[str] = None,
) -> pd.DataFrame:
    """
    Extract measurement data for a given run and command type.

    Args:
        run_id: The run identifier
        command_name: Command type (CV, OCV, CA, PEIS, etc.)
        device: Device identifier override (auto-detected from run if None)

    Returns:
        DataFrame with measurement data and proper column names
    """
    _init_adapters()

    from adapters import AdapterRegistry

    # Get raw payload and detect device
    payload, detected_device = _extract_raw_payload(run_id, command_name)

    if payload is None:
        return pd.DataFrame()

    # Use detected device if not explicitly specified
    if device is None:
        device = detected_device

    # Get adapter for this device
    adapter = AdapterRegistry.get_or_default(device)

    # Extract data using adapter
    df = adapter.extract_data(payload, command_name)

    return df


def get_runs_by_type(command_name: str, limit: int = 10) -> List[Tuple[str, int, str]]:
    """
    List runs containing a specific command type.

    Args:
        command_name: Command type to search for
        limit: Maximum number of results

    Returns:
        List of (run_id, step_number, created_at) tuples
    """
    conn = _get_connection()
    try:
        query = """
            SELECT run_id, step_number, created_at
            FROM command_log
            WHERE command_name=?
            ORDER BY created_at DESC
            LIMIT ?
        """
        cursor = conn.cursor()
        cursor.execute(query, (command_name, limit))
        return cursor.fetchall()
    finally:
        conn.close()


def get_latest_measurements(command_name: str, limit: int = 5) -> List[Tuple[str, pd.DataFrame]]:
    """
    Get most recent measurement data.

    Args:
        command_name: Command type (CV, OCV, etc.)
        limit: Number of recent measurements to retrieve

    Returns:
        List of (run_id, DataFrame) tuples
    """
    runs = get_runs_by_type(command_name, limit)
    results = []

    for run_id, step, created in runs:
        df = extract_measurement_data(run_id, command_name)
        if not df.empty:
            results.append((run_id, df))

    return results


# Optional run columns, in output order. Older project databases lack some or
# all of them; they read as None and are never migrated here.
RUN_METADATA_COLUMNS = (
    "steps", "notes",
    "protocol_sha256", "protocol_description", "username", "user_id",
    "status", "ended_at", "error",
)


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _run_metadata_columns(conn: sqlite3.Connection) -> str:
    """Select optional run fields without migrating older project databases."""
    columns = _columns(conn, "run")
    return ", ".join(
        f"r.{name}" if name in columns else f"NULL AS {name}"
        for name in RUN_METADATA_COLUMNS
    )


def get_run_info(run_id: str) -> Dict[str, Any]:
    """
    Get experiment metadata for a run.

    Args:
        run_id: The run identifier

    Returns:
        Dictionary with run information: run_id, protocol_id (label from the
        protocol file), created_at, the raw steps/notes text, protocol_sha256,
        protocol_description, username, user_id, status (running, completed,
        failed, aborted), ended_at, error and the logged commands.
        Missing runs return {}; columns an older database lacks return None,
        and status is None for runs recorded before the CLI tracked it.
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()

        # Get run info
        cursor.execute(
            f"SELECT r.run_id, r.protocol_id, r.created_at, {_run_metadata_columns(conn)} "
            "FROM run r WHERE r.run_id=?",
            (run_id,)
        )
        run_row = cursor.fetchone()

        if not run_row:
            return {}

        # Get all commands in this run
        cursor.execute(
            "SELECT step_number, command_name, machine_id FROM command_log WHERE run_id=? ORDER BY step_number",
            (run_id,)
        )
        commands = cursor.fetchall()

        info = {"run_id": run_row[0], "protocol_id": run_row[1], "created_at": run_row[2]}
        info.update(zip(RUN_METADATA_COLUMNS, run_row[3:]))
        info["commands"] = [{"step": c[0], "name": c[1], "device": c[2] or "unknown"} for c in commands]
        return info
    finally:
        conn.close()


def get_run_protocol(run_id: str) -> Dict[str, Any]:
    """
    Get the protocol a run executed.

    The commands come from the protocol table through run.protocol_sha256
    (one row per distinct command list, keyed by the SHA-256 of the commands
    text). protocol_id, description, username and user_id are the run's: the
    label and description of the file at run time and who ran it.

    Databases not yet opened by a CLI with run events still key protocol by
    protocol_id; then the commands are the first stored under the run's
    protocol_id (possibly not what ran, if the file was edited) and sha256 is
    computed from them.

    Args:
        run_id: The run identifier

    Returns:
        {protocol_id, description, sha256, commands, created_at, username,
        user_id}, or {} for a missing run or a run without a protocol
        (manual runs).
    """
    conn = _get_connection()
    try:
        protocol_columns = _columns(conn, "protocol")
        run_columns = _columns(conn, "run")
        if "sha256" in protocol_columns and "protocol_sha256" in run_columns:
            row = conn.execute(
                "SELECT r.protocol_id, r.protocol_description, p.sha256, p.commands, p.created_at, "
                "r.username, r.user_id FROM run r JOIN protocol p ON p.sha256 = r.protocol_sha256 "
                "WHERE r.run_id=?",
                (run_id,),
            ).fetchone()
        elif "protocol_id" in protocol_columns:
            row = conn.execute(
                "SELECT p.protocol_id, p.description, NULL, p.commands, p.created_at, p.username, p.user_id "
                "FROM run r JOIN protocol p ON p.protocol_id = r.protocol_id WHERE r.run_id=?",
                (run_id,),
            ).fetchone()
        else:
            row = None
        if not row:
            return {}
        sha256 = row[2]
        if sha256 is None and row[3] is not None:
            sha256 = hashlib.sha256(row[3].encode("utf-8")).hexdigest()
        return {
            "protocol_id": row[0],
            "description": row[1],
            "sha256": sha256,
            "commands": json.loads(row[3]) if row[3] else [],
            "created_at": row[4],
            "username": row[5],
            "user_id": row[6],
        }
    finally:
        conn.close()


def get_protocol(protocol_id: str) -> Dict[str, Any]:
    """
    Get the most recently run protocol with this protocol_id (file label).

    One protocol_id can label different command lists over time (the file was
    edited); prefer get_run_protocol(run_id) for the commands a given run
    executed. Returns {} when no run used the label.
    """
    conn = _get_connection()
    try:
        row = conn.execute(
            "SELECT run_id FROM run WHERE protocol_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (protocol_id,),
        ).fetchone()
    finally:
        conn.close()
    return get_run_protocol(row[0]) if row else {}


def list_all_runs(limit: int = 20) -> List[Dict[str, Any]]:
    """
    List all runs with summary info.

    Args:
        limit: Maximum number of results

    Returns:
        List of run summaries with the same metadata keys as get_run_info()
        (commands are names only). Missing legacy columns return None; no
        database migration is performed.
    """
    conn = _get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT r.run_id, r.protocol_id, r.created_at,
                   GROUP_CONCAT(cl.command_name) as commands, {_run_metadata_columns(conn)}
            FROM run r
            LEFT JOIN command_log cl ON r.run_id = cl.run_id
            GROUP BY r.run_id
            ORDER BY r.created_at DESC
            LIMIT ?
        """, (limit,))

        rows = cursor.fetchall()
        return [
            {
                "run_id": row[0],
                "protocol_id": row[1],
                "created_at": row[2],
                "commands": row[3].split(",") if row[3] else [],
                **dict(zip(RUN_METADATA_COLUMNS, row[4:])),
            }
            for row in rows
        ]
    finally:
        conn.close()
