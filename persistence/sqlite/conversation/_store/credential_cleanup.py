"""Retroactive credential filtering for stored transcript payloads."""

import json
import sqlite3

from agent.redaction.transcript import transcript_value, unique_json_object
from persistence.sqlite.conversation._store.core import MAX_TITLE_LENGTH, _CONTENT_JSON_PREFIX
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


def _scan_rows(conn, query, *, session_column, cursor_column, session_id):
    """Read a bounded page by immutable row ID. All SQL identifiers come from the two scans below."""
    last_row = None
    while True:
        conditions, params = [], []
        if session_id is not None:
            conditions.append(f"{session_column} = ?")
            params.append(session_id)
        if last_row is not None:
            conditions.append(f"{cursor_column} > ?")
            params.append(last_row)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        rows = conn.execute(query + where + f" ORDER BY {cursor_column} LIMIT 32", params).fetchall()
        if not rows:
            return
        yield from rows
        last_row = rows[-1]["cursor"]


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
        query = f"SELECT id AS cursor, {', '.join(_FIELDS)} FROM messages"
        for row in _scan_rows(conn, query, session_column="session_id", cursor_column="id", session_id=session_id):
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
                conn.execute(f"UPDATE messages SET {assignments} WHERE id = ?", (*changes.values(), row["cursor"]))
            scanned += 1
            affected += bool(changes)
        return scanned, affected, unreadable

    return _cleanup_transaction(holder, scan, apply)


def _cleanup_transaction(holder, scan, apply):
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


def _available_title(conn, session_id, title):
    """Choose a unique title without transferring a name from a different session."""
    candidate = title[:MAX_TITLE_LENGTH]
    serial = 2
    while conn.execute("SELECT 1 FROM sessions WHERE title = ? AND id != ?", (candidate, session_id)).fetchone():
        suffix = f" ({serial})"
        candidate = title[:MAX_TITLE_LENGTH - len(suffix)] + suffix
        serial += 1
    return candidate


def _filter_model_config(value):
    """Preserve internal routing and continuity markers; flag sensitive ones for manual review."""
    try:
        config = json.loads(value, object_pairs_hook=unique_json_object)
    except (TypeError, ValueError, RecursionError):
        return value, 1
    if not isinstance(config, dict):
        return value, 1
    # Redact the whole dictionary so credential-bearing field names mask opaque values, too.
    internal = {key: item for key, item in config.items() if key.startswith("_")}
    settings = {key: item for key, item in config.items() if not key.startswith("_")}
    safe = transcript_value(settings)
    review = int(transcript_value(internal) != internal)
    if safe == settings:
        return value, review
    if safe.keys() & internal.keys():
        return value, 1
    return json.dumps({**safe, **internal}, ensure_ascii=True), review


def scrub_session_metadata(holder, *, apply: bool, session_id: str | None) -> tuple[int, int, int]:
    """Filter descriptive fields and retarget changed prompts without modifying shared blobs."""
    def scan(conn):
        scanned = affected = review = 0
        query = (
            "SELECT s.rowid AS cursor, s.id, s.title, s.system_prompt, s.system_prompt_hash, "
            "p.prompt AS shared_prompt, s.model_config, s.last_activity_description, s.handoff_error, "
            "s.compression_failure_error FROM sessions s LEFT JOIN system_prompts p ON p.hash = s.system_prompt_hash"
        )
        for row in _scan_rows(conn, query, session_column="s.id", cursor_column="s.rowid", session_id=session_id):
            changes = {}
            for field in ("title", "system_prompt", "last_activity_description", "handoff_error",
                          "compression_failure_error", "shared_prompt"):
                value = row[field]
                if value is None:
                    continue
                if not isinstance(value, str):
                    review += 1
                    continue
                safe = transcript_value(value)
                if safe != value:
                    changes[field] = safe
            if row["system_prompt_hash"] is not None and row["shared_prompt"] is None:
                review += 1
            if row["model_config"] is not None:
                config, flagged = _filter_model_config(row["model_config"])
                review += flagged
                if config != row["model_config"]:
                    changes["model_config"] = config
            scanned += 1
            if not changes:
                continue
            affected += 1
            if not apply:
                continue
            if "title" in changes:
                changes["title"] = _available_title(conn, row["id"], changes["title"])
            if "shared_prompt" in changes:
                changes["system_prompt_hash"] = holder._intern_session_text(conn, changes.pop("shared_prompt"))
            assignments = ", ".join(f"{field} = ?" for field in changes)
            conn.execute(f"UPDATE sessions SET {assignments}, runtime_revision = runtime_revision + 1 WHERE id = ?",
                         (*changes.values(), row["id"]))
            if "system_prompt_hash" in changes:
                old = row["system_prompt_hash"]
                conn.execute("DELETE FROM system_prompts WHERE hash = ? "
                             "AND NOT EXISTS (SELECT 1 FROM sessions WHERE system_prompt_hash = ?) "
                             "AND NOT EXISTS (SELECT 1 FROM sessions WHERE tool_names = ?)", (old, old, old))
        return scanned, affected, review

    return _cleanup_transaction(holder, scan, apply)
