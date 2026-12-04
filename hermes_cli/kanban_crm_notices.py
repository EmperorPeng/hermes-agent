"""Host-local claims for CRM confirmation pings, independent of portable board cursors."""

from contextlib import closing
import hashlib
import json
import re
import sqlite3

from hermes_cli.home_data_layout import ADELE_RUNTIME_DIR
from hermes_constants import get_default_hermes_root


def _path():
    root = get_default_hermes_root().resolve()
    path = root / ADELE_RUNTIME_DIR / "crm-notices.db"
    if path.resolve() != path:
        raise ValueError("CRM notification receipts require a host-local ledger")
    return path


def claim(operation, destination):
    if not isinstance(operation, str) or not re.fullmatch(r"[0-9a-f]{32}", operation):
        raise ValueError("CRM notification requires its original operation ID")
    target = hashlib.sha256(json.dumps(destination, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
    path = _path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS notices (operation TEXT NOT NULL, target TEXT NOT NULL, "
                   "state TEXT NOT NULL, PRIMARY KEY(operation,target))")
        inserted = db.execute("INSERT OR IGNORE INTO notices VALUES (?,?,'unconfirmed')", (operation, target))
        if inserted.rowcount:
            return target, "new"
        state, = db.execute("SELECT state FROM notices WHERE operation=? AND target=?", (operation, target)).fetchone()
        return target, state


def accepted(operation, target):
    with closing(sqlite3.connect(_path().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        result = db.execute("UPDATE notices SET state='accepted' WHERE operation=? AND target=? "
                            "AND state='unconfirmed'", (operation, target))
        if result.rowcount != 1:
            raise ValueError("CRM notification receipt no longer matches its claim")


def receipt_counts(operations):
    path = _path()
    if not operations or not path.is_file():
        return {}
    counts = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notices'").fetchone():
            return counts
        for offset in range(0, len(operations), 500):
            batch = operations[offset:offset + 500]
            params = ",".join("?" for _ in batch)
            rows = db.execute(f"SELECT operation,state,COUNT(*) FROM notices WHERE operation IN ({params}) "
                              "GROUP BY operation,state", batch)
            for operation, state, count in rows:
                counts.setdefault(operation, {})[state] = count
    return counts
