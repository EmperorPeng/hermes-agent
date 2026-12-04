"""Portable permanent session deletions for an operator-selected, encrypted profile backup."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NamedTuple
from uuid import UUID
from zipfile import BadZipFile, ZipFile

from hermes_cli.backup_age import decrypted_archive
from hermes_cli.backup_selection import archive_selection
from hermes_cli.sqlite_safe_read import connect_tracked
from persistence.sqlite._state.holders import read_only_db_uri
from persistence.sqlite.admin._restore_retirement import apply_retirements, read_retirements


_FORMAT = "hermes-session-retirements-v1"
_MEMBER = "retirements.json"
_MAX_BYTES = 64 * 1024 * 1024


class DeletionLedger(NamedTuple):
    store_id: str
    records: dict[str, str]


def _store_id(conn):
    row = conn.execute("SELECT value FROM state_meta WHERE key='store_instance_id'").fetchone()
    if not row or not isinstance(row[0], str) or str(UUID(row[0])) != row[0]:
        raise ValueError("Session database has no valid store instance ID for portable recovery.")
    return row[0]


def _record(value):
    if not isinstance(value, dict):
        raise ValueError("Invalid deletion record")
    timestamp = value.get("retired_at")
    if type(timestamp) not in (int, float) or not 0 <= timestamp <= 253402300799:
        raise ValueError("Invalid deletion timestamp")
    if "own" in value and type(value["own"]) is not bool:
        raise ValueError("Invalid deletion ownership")
    return {"retired_at": timestamp, **({"own": True} if value.get("own") else {})}


def export_ledger(database: Path) -> bytes:
    # One read-only snapshot binds the deletion records to the database that supplied them.
    try:
        with closing(connect_tracked(read_only_db_uri(database), uri=True, tracking_path=database)) as conn:
            conn.execute("BEGIN")
            store_id = _store_id(conn)
            records = {sid: _record(json.loads(raw)) for sid, raw in read_retirements(conn).items()}
    except sqlite3.Error as exc:
        raise OSError(f"Cannot read the session store for deletion recovery: {exc}") from exc
    data = json.dumps({"format": _FORMAT, "store": store_id, "records": records},
                      ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(data) > _MAX_BYTES:
        raise ValueError("Deletion ledger exceeds the 64 MiB portable recovery limit")
    return data


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field in deletion ledger")
    return result


def load_ledger(path: Path, identity: Path) -> DeletionLedger:
    try:
        with decrypted_archive(path, identity) as plaintext, ZipFile(plaintext) as archive:
            if archive_selection(archive) != ("deletion-ledger",):
                raise ValueError("Expected a standalone encrypted deletion-ledger archive")
            if archive.getinfo(_MEMBER).file_size > _MAX_BYTES:
                raise ValueError("Deletion ledger exceeds the 64 MiB portable recovery limit")
            data = json.loads(archive.read(_MEMBER), object_pairs_hook=_unique_pairs)
    except (BadZipFile, RecursionError) as exc:
        raise ValueError("Cannot read the deletion ledger") from exc
    if (not isinstance(data, dict) or data.get("format") != _FORMAT or not isinstance(data.get("store"), str)
            or not isinstance(data.get("records"), dict)):
        raise ValueError("Invalid deletion ledger header")
    if any(not sid for sid in data["records"]):
        raise ValueError("Empty session ID in deletion ledger")
    records = {}
    for sid, value in data["records"].items():
        if not isinstance(value, dict) or value.keys() - {"own", "retired_at"}:
            raise ValueError("Unrecognized deletion record fields")
        records[sid] = json.dumps(_record(value))
    return DeletionLedger(data["store"], records)


def reconcile_staged_store(staged: Path, ledger: DeletionLedger, home: Path) -> None:
    """Apply records only to the unpublished import image. A mismatch cannot affect the destination."""
    store_id, records = ledger
    try:
        with closing(sqlite3.connect(staged)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            if _store_id(conn) != store_id:
                raise ValueError("Deletion ledger and backup belong to different session stores")
            apply_retirements(conn, records, home)
            conn.commit()
    except (sqlite3.Error, ValueError) as exc:
        raise OSError(f"Cannot apply deletion ledger: {exc}") from exc
