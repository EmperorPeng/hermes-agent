"""Portable explicit deletions and CLI retention records for an encrypted profile backup."""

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
from persistence.sqlite.conversation._store import pruned_cli


_FORMAT = "hermes-session-retirements-v1"
_PRUNED_FORMAT = "hermes-session-retirements-v2"
_MEMORY_FORMAT = "hermes-session-retirements-v3"
_MEMBER = "retirements.json"
_MAX_BYTES = 64 * 1024 * 1024


class DeletionLedger(NamedTuple):
    store_id: str
    records: dict[str, str]
    pruned: frozenset[str] = frozenset()
    file_memory: dict[str, list[str]] | None = None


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
    from tools.memory_retention import export_fingerprints

    # One read-only snapshot binds the deletion records to the database that supplied them.
    try:
        with closing(connect_tracked(read_only_db_uri(database), uri=True, tracking_path=database)) as conn:
            conn.execute("BEGIN")
            store_id = _store_id(conn)
            records = {sid: _record(json.loads(raw)) for sid, raw in read_retirements(conn).items()}
            pruned = pruned_cli.read_proofs(conn)
    except sqlite3.Error as exc:
        raise OSError(f"Cannot read the session store for deletion recovery: {exc}") from exc
    payload = {"format": _FORMAT, "store": store_id, "records": records}
    if pruned:
        payload.update(format=_PRUNED_FORMAT, pruned_cli=sorted(pruned))
    file_memory = export_fingerprints(database.parent)
    if file_memory:
        payload.update(format=_MEMORY_FORMAT, pruned_cli=sorted(pruned), file_memory=file_memory)
    data = json.dumps(payload,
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
    from tools.memory_retention import valid_fingerprints

    try:
        with decrypted_archive(path, identity) as plaintext, ZipFile(plaintext) as archive:
            if archive_selection(archive) != ("deletion-ledger",):
                raise ValueError("Expected a standalone encrypted deletion-ledger archive")
            if archive.getinfo(_MEMBER).file_size > _MAX_BYTES:
                raise ValueError("Deletion ledger exceeds the 64 MiB portable recovery limit")
            data = json.loads(archive.read(_MEMBER), object_pairs_hook=_unique_pairs)
    except (BadZipFile, RecursionError) as exc:
        raise ValueError("Cannot read the deletion ledger") from exc
    if (not isinstance(data, dict) or data.get("format") not in (_FORMAT, _PRUNED_FORMAT, _MEMORY_FORMAT) or not isinstance(data.get("store"), str)
            or not isinstance(data.get("records"), dict)):
        raise ValueError("Invalid deletion ledger header")
    pruned = []
    if data["format"] in (_PRUNED_FORMAT, _MEMORY_FORMAT):
        pruned = data.get("pruned_cli")
        if not isinstance(pruned, list) or any(not pruned_cli.valid_proof(proof) for proof in pruned):
            raise ValueError("Invalid CLI retention recovery records")
    elif "pruned_cli" in data:
        raise ValueError("CLI retention recovery records require the v2 ledger")
    if any(not sid for sid in data["records"]):
        raise ValueError("Empty session ID in deletion ledger")
    records = {}
    for sid, value in data["records"].items():
        if not isinstance(value, dict) or value.keys() - {"own", "retired_at"}:
            raise ValueError("Unrecognized deletion record fields")
        records[sid] = json.dumps(_record(value))
    file_memory = data.get("file_memory")
    if data["format"] == _MEMORY_FORMAT:
        if (not isinstance(file_memory, dict) or not file_memory or file_memory.keys() - {"memory", "user"}
                or any(not valid_fingerprints(values) for values in file_memory.values())):
            raise ValueError("Invalid file-memory deletion records")
    elif "file_memory" in data:
        raise ValueError("File-memory deletion records require the v3 ledger")
    return DeletionLedger(data["store"], records, frozenset(pruned), file_memory)


def reconcile_staged_store(staged: Path, ledger: DeletionLedger, home: Path) -> None:
    """Apply records only to the unpublished import image. A mismatch cannot affect the destination."""
    try:
        with closing(sqlite3.connect(staged)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            if _store_id(conn) != ledger.store_id:
                raise ValueError("Deletion ledger and backup belong to different session stores")
            apply_retirements(conn, ledger.records, home, pruned=ledger.pruned)
            conn.commit()
    except (sqlite3.Error, ValueError) as exc:
        raise OSError(f"Cannot apply deletion ledger: {exc}") from exc
