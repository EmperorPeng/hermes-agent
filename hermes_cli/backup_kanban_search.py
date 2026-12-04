"""Keep rebuildable search filters and their local opt-in out of board transfers."""

from contextlib import closing
import sqlite3

from sqlite_support import read_only_db_uri


_TABLES = {"document_search_filters", "document_search_scopes", "work_research_briefs"}


def has_search_tables(path):
    with closing(sqlite3.connect(read_only_db_uri(path), uri=True)) as conn:
        found = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                             "('task_attachments','tasks','document_search_scopes','document_search_filters','work_research_briefs')")
        names = {row[0] for row in found}
        return {"tasks", "task_attachments"} <= names and bool(names & _TABLES)


def strip_staged_search(path):
    """Only call on a private snapshot. Preserve source documents, tasks and approvals."""
    if not has_search_tables(path):
        return
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA secure_delete=ON")

        def permit(action, name, column, database, trigger):
            if action in (sqlite3.SQLITE_DELETE, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_INSERT) and name not in _TABLES:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(permit)
        with conn:
            for table in ("document_search_filters", "document_search_scopes", "work_research_briefs"):
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    conn.execute(f"DELETE FROM {table}")
                    if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                        raise sqlite3.DatabaseError("Could not clear local search preparation from the staged board")
        conn.set_authorizer(None)
        conn.execute("VACUUM")
