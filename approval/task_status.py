"""Read-only task attribution for exact plugin and terminal approvals."""

from contextlib import closing
import os
from pathlib import Path
import re
import time

from approval.dispatch_journal import TERMINAL_APPROVAL_LANE, digest, encode
from approval.intent_journal import read_intent_journal


def _lookup_key(profile, task, board=None):
    if not task:
        return None
    path = os.path.normcase(str(Path(board).resolve())) if board is not None else None
    return digest(encode([os.path.normcase(str(profile)), path, task]))


def record_task(conn, identity, lane, name, *, staged_key=None):
    board = os.environ.get("HERMES_KANBAN_DB", "").strip()
    card = os.environ.get("HERMES_KANBAN_TASK", "").strip()
    run = os.environ.get("HERMES_KANBAN_RUN_ID", "").strip()
    worker = board and card and run.isdecimal() and os.environ.get("HERMES_KANBAN_CLAIM_LOCK")
    # This identifies the originating worker context. Authorization still uses the
    # full execution identity, live claim and reviewed arguments in their own gates.
    conn.execute(
        "INSERT INTO tool_approval_tasks(approval_key,dispatch_key,tool,lane,task_key,board_task_key) "
        "VALUES (?,?,?,?,?,?)",
        (staged_key or identity.key(lane), identity.key(), name if re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", name) else "tool",
         "staged" if staged_key else ("terminal" if lane == TERMINAL_APPROVAL_LANE else "plugin"),
         _lookup_key(identity.profile, identity.task),
         _lookup_key(identity.profile, card, board) if worker else None),
    )


def task_approvals(root, profile, task, *, board=None, before=None, limit=50):
    if not isinstance(task, str) or not task.strip() or limit < 1 or limit > 200 or (before is not None and before < 1):
        raise ValueError("Supply a task ID, a positive cursor and a limit between 1 and 200.")
    result = {"task_id": task, "coverage": "indexed_tool_approvals", "approvals": [], "next_before": None}
    conn = read_intent_journal(root)
    if conn is None:
        return result
    with closing(conn):
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_approval_tasks'").fetchone():
            return result
        column = "task_key" if board is None else "board_task_key"
        staged = "staged_task_states"
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (staged,)).fetchone():
            staged = "(SELECT NULL AS approval_key,NULL AS proposal,NULL AS state,NULL AS expires_at,NULL AS updated_at)"
        rows = conn.execute(
            f"""SELECT t.rowid AS seq,t.approval_key AS approval_id,t.tool,t.lane,
                       COALESCE(s.state,a.status) AS status, COALESCE(s.expires_at,a.expires_at) AS expires_at,
                       COALESCE(s.updated_at,a.updated_at) AS updated_at,s.proposal AS proposal_id,
                       d.receipt_id,d.state AS dispatch_state,
                       r.outcome AS reviewed_effect
                  FROM tool_approval_tasks t LEFT JOIN tool_approvals a ON a.call_key=t.approval_key
                  LEFT JOIN {staged} s ON s.approval_key=t.approval_key
                  LEFT JOIN tool_dispatches d ON d.call_key=t.dispatch_key
                  LEFT JOIN tool_dispatch_reviews r ON r.receipt_id=d.receipt_id
                 WHERE t.{column}=? AND (? IS NULL OR t.rowid<?)
                 ORDER BY t.rowid DESC LIMIT ?""",
            (_lookup_key(profile, task, board), before, before, limit + 1),
        ).fetchall()
    now = time.time()
    for row in rows[:limit]:
        entry = dict(row)
        entry.pop("seq")
        status = entry["status"]
        if entry["proposal_id"] is not None:
            entry["dispatch_role"] = "proposal_creation"
        if status in {"approved", "reviewing", "awaiting_decision"} and entry["expires_at"] <= now:
            entry["status"] = "expired"
        elif status == "reviewing":
            entry["status"] = "pending"
        elif status == "returned":
            entry["status"] = "used"
        result["approvals"].append(entry)
    if len(rows) > limit:
        result["next_before"] = rows[limit - 1]["seq"]
    return result
