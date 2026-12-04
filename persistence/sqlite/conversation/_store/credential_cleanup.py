"""Retroactive credential filtering for stored transcript payloads."""

import json
import sqlite3

from agent.redaction.transcript import transcript_value, unique_json_object
from persistence.sqlite.conversation._store.core import _CONTENT_JSON_PREFIX
from persistence.sqlite.conversation._store.messages import _encode_content


_FIELDS = (
    "content", "api_content", "tool_name", "tool_calls", "display_metadata",
    "reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items", "codex_message_items",
)
_UNREADABLE = object()
_JSON_FIELDS = {"tool_calls", "display_metadata", "reasoning_details", "codex_reasoning_items", "codex_message_items"}


def _filtered(field, value):
    envelope = field == "content" and isinstance(value, str) and value.startswith(_CONTENT_JSON_PREFIX)
    if envelope or (field in _JSON_FIELDS and isinstance(value, str)):
        try:
            decoded = json.loads(value[len(_CONTENT_JSON_PREFIX):] if envelope else value,
                                 object_pairs_hook=unique_json_object)
        except (ValueError, RecursionError):
            # A malformed or ambiguous envelope has no reliable field boundaries.
            return _UNREADABLE
        safe = transcript_value(decoded)
        if safe == decoded:
            return value
        return _encode_content(safe) if envelope else json.dumps(safe, ensure_ascii=True)
    if isinstance(value, bytes):
        try:
            decoded = value.decode("utf-8")
        except UnicodeDecodeError:
            return _UNREADABLE
        safe = _filtered(field, decoded)
        return safe.encode("utf-8") if isinstance(safe, str) else safe
    return transcript_value(value)


def scrub_transcript_credentials(holder, *, apply: bool, session_id: str | None) -> tuple[int, int, int]:
    """Count scanned rows, affected rows and unreadable fields. Apply commits rows and FTS triggers together."""
    def scan(conn):
        if apply:
            for index in ("messages_fts", "messages_fts_trigram"):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (index,)).fetchone():
                    trigger = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='messages' AND name=?",
                        (index + "_update",)).fetchone()
                    if not trigger:
                        raise sqlite3.OperationalError(f"Missing {index} update trigger. Repair the search index first.")

        scanned = affected = unreadable = 0
        # Bound memory for large archives. Page by immutable row ID so updates cannot move a row
        # into (or out of) a later page. Include archived, rewound and imported rows.
        last_id = None
        while True:
            predicates, params = [], []
            if session_id is not None:
                predicates.append("session_id = ?")
                params.append(session_id)
            if last_id is not None:
                predicates.append("id > ?")
                params.append(last_id)
            where = " WHERE " + " AND ".join(predicates) if predicates else ""
            rows = conn.execute(f"SELECT id, {', '.join(_FIELDS)} FROM messages{where} ORDER BY id LIMIT 32",
                                params).fetchall()
            if not rows:
                return scanned, affected, unreadable
            for row in rows:
                changes = {}
                for field in _FIELDS:
                    value = row[field]
                    if value is not None:
                        safe = _filtered(field, value)
                        if safe is _UNREADABLE:
                            unreadable += 1
                        elif safe != value:
                            changes[field] = safe
                if changes and apply:
                    assignments = ", ".join(f"{field} = ?" for field in changes)
                    conn.execute(f"UPDATE messages SET {assignments} WHERE id = ?", (*changes.values(), row["id"]))
                scanned += 1
                affected += bool(changes)
            last_id = rows[-1]["id"]

    if apply:
        return holder._execute_write(scan)
    with holder._read_ctx() as conn:
        # A consistent preview even if the gateway keeps appending while we read.
        if conn.in_transaction:
            return scan(conn)
        conn.execute("BEGIN")
        try:
            return scan(conn)
        finally:
            conn.rollback()
