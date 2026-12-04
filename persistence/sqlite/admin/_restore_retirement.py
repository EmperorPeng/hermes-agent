"""Carry a profile's permanent deletion records across a whole-store restore."""

import json
from contextlib import closing
from typing import NamedTuple

from hermes_cli.sqlite_safe_read import connect_tracked
from persistence.sqlite._state.holders import read_only_db_uri
from persistence.sqlite.conversation._store import pruned_cli
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX, retire_sessions


def read_retirements(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_meta'").fetchone():
        return {}
    records = {}
    for key, value in conn.execute("SELECT key, value FROM state_meta WHERE key GLOB ?", (RETIRED_PREFIX + "*",)):
        try:
            record = json.loads(value)
        except (TypeError, ValueError, RecursionError) as exc:
            raise OSError("Cannot interpret the destination session deletion ledger") from exc
        if not isinstance(record, dict) or not key[len(RETIRED_PREFIX):]:
            raise OSError("Invalid session deletion record")
        if any(flag in record and type(record[flag]) is not bool for flag in ("expires", "own")):
            raise OSError("Invalid flags in session deletion record")
        if not record.get("expires"):
            records[key[len(RETIRED_PREFIX):]] = value
    return records


class RestoreRecords(NamedTuple):
    permanent: dict
    pruned_cli: frozenset

    def __bool__(self):
        return bool(self.permanent or self.pruned_cli)


def read_restore_records(conn):
    return RestoreRecords(read_retirements(conn), pruned_cli.read_proofs(conn))


def destination_retirements(path):
    if not path.exists():
        return RestoreRecords({}, frozenset())
    with closing(connect_tracked(read_only_db_uri(path), uri=True, timeout=1, tracking_path=path)) as conn:
        conn.execute("BEGIN")
        return read_restore_records(conn)


def apply_retirements(conn, records, home, *, pruned=frozenset()):
    """Modify only the private snapshot. Retire exact recorded IDs, including their message index entries."""
    from hermes_constants import get_hermes_dir
    from persistence.core.errors import AuthorityRefusal
    from persistence.sqlite.conversation._store.core import _delete_unreferenced_system_prompts
    from persistence.sqlite.conversation._store.sql_common import _id_chunks, _placeholders

    if not records and not pruned:
        return
    media_root = str((get_hermes_dir("cache/documents", "document_cache", home=home) / "native-inputs").resolve())
    snapshot_records = read_retirements(conn)
    owned = []
    for sid, raw in records.items():
        if json.loads(raw).get("own") is True:
            owned.append(sid)
        elif conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
            raise OSError("A legacy deletion record has ambiguous ownership in this backup; restore stopped")

    expired = pruned_cli.matching_sessions(conn, pruned) - set(owned)
    removed = [*owned, *sorted(expired)]
    if removed:
        for index in ("messages_fts", "messages_fts_trigram"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (index,)).fetchone():
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='messages' "
                                    "AND name=?", (index + "_delete",)).fetchone():
                    raise OSError("Cannot update the snapshot search index during session retirement")
    for chunk in _id_chunks(removed):
        placeholders = _placeholders(chunk)
        # Reuse the normal removal of receipts and routes. An unsettled execution in the
        # snapshot cannot be silently discarded or restarted under the old session ID.
        try:
            retire_sessions(conn, chunk, expiring=expired.intersection(chunk), media_root=media_root)
        except AuthorityRefusal as exc:
            raise OSError("Cannot retire a session with unsettled work in the backup") from exc
        conn.execute(f"UPDATE sessions SET parent_session_id=NULL WHERE parent_session_id IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM messages WHERE session_id IN ({placeholders})", chunk)
        conn.execute(f"DELETE FROM sessions WHERE id IN ({placeholders})", chunk)
    if removed:
        _delete_unreferenced_system_prompts(conn)
    pruned_cli.remember(conn, pruned)
    # A legacy unscoped fence also covers shared routes. Keep that wider fence when either
    # database has it, rather than narrowing it to the local profile during a restore.
    merged = {}
    for sid, raw in records.items():
        previous = snapshot_records.get(sid)
        merged[RETIRED_PREFIX + sid] = previous if previous and not json.loads(previous).get("own") else raw
    conn.executemany("INSERT INTO state_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     merged.items())
