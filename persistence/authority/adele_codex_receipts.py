"""Host-local audit of confirmed operator reconciliation, scoped to its issuing Gateway."""

from contextlib import closing
from datetime import UTC, datetime, timedelta

from approval.intent_journal import open_intent_journal, read_intent_journal
from hermes_cli.audit_retention import AUDIT_RETENTION_DAYS
from hermes_cli.sqlite_util import transaction


def cutoff():
    return (datetime.now(UTC) - timedelta(days=AUDIT_RETENTION_DAYS)).isoformat()


def _initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS codex_reconciliation_receipts (
        scope TEXT NOT NULL, decision TEXT NOT NULL, hold_id TEXT NOT NULL, operation TEXT NOT NULL,
        resolved_at TEXT NOT NULL, PRIMARY KEY(scope, decision))""")
    conn.execute("CREATE INDEX IF NOT EXISTS codex_receipt_age ON codex_reconciliation_receipts(resolved_at)")


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='codex_reconciliation_receipts'").fetchone()


def save_receipt(root, record):
    if record["resolved_at"] <= cutoff():
        return
    with transaction(open_intent_journal(_initialize, root=root), immediate=True) as conn:
        conn.execute("""INSERT INTO codex_reconciliation_receipts(scope, decision, hold_id, operation, resolved_at)
                        VALUES (?, ?, ?, ?, ?) ON CONFLICT(scope, decision) DO NOTHING""",
                     (record["scope"], record["decision"], record["hold_id"], record["operation"], record["resolved_at"]))


def read_receipt(root, scope, decision):
    conn = read_intent_journal(root)
    if conn is None:
        return None
    with closing(conn):
        if _exists(conn):
            row = conn.execute("""SELECT hold_id, operation, resolved_at FROM codex_reconciliation_receipts
                                  WHERE scope=? AND decision=? AND resolved_at>?""", (scope, decision, cutoff())).fetchone()
            if row is not None:
                return dict(row)
    return None


def prune_receipts(root):
    conn = read_intent_journal(root)
    if conn is None:
        return
    with closing(conn):
        if not _exists(conn) or not conn.execute(
            "SELECT 1 FROM codex_reconciliation_receipts WHERE resolved_at<=? LIMIT 1", (cutoff(),)
        ).fetchone():
            return
    with transaction(open_intent_journal(_initialize, root=root), immediate=True) as conn:
        conn.execute("DELETE FROM codex_reconciliation_receipts WHERE resolved_at<=?", (cutoff(),))
