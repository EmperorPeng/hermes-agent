"""Read the indexed exact tool approvals attached to one personal Kanban card."""

from contextlib import closing
import re
import sqlite3
import time

from approval.task_status import task_approvals
from hermes_cli.kanban_desktop_card_scope import permitted, personal_card
from hermes_cli.kanban_operator_review import fleet_board_path, review_digest


PAGE = 20
STATES = ("pending", "approved", "expired", "denied", "cancelled", "refused", "dispatching", "used")
COVERAGE = "indexed_exact_tool_approvals"


def _date(value):
    return type(value) in (float, int) and 0 <= value <= 8_640_000_000_000


def valid_entry(row):
    if not isinstance(row, dict) or set(row) != {"approval_id", "lane", "status", "updated_at", "expires_at",
                                                  "receipt_id", "dispatch_state", "reviewed_effect"}:
        return False
    receipt = row["receipt_id"]
    return (isinstance(row["approval_id"], str) and re.fullmatch("[a-f0-9]{64}", row["approval_id"]) is not None
            and row["lane"] in ("terminal", "plugin") and row["status"] in STATES
            and _date(row["updated_at"]) and _date(row["expires_at"])
            and ((receipt is None and row["dispatch_state"] is None and row["reviewed_effect"] is None)
                 or (isinstance(receipt, str) and re.fullmatch("[a-f0-9]{32}", receipt) is not None
                     and row["dispatch_state"] in ("dispatching", "returned", "outcome_unknown")
                     and row["reviewed_effect"] in (None, "applied", "no_effect"))))


def read(root, home, policy, params):
    board, task, profile = params["board"], params["task_id"], params["profile"]
    scope = policy.get("card_approval_history")
    if not permitted(home, scope, board, profile):
        raise PermissionError("No personal card approval history scope")
    path = fleet_board_path(root, board)
    tenant = scope["tenant"]
    binding = review_digest(["card-approval-history", policy["fleet_id"], str(home.resolve()), tenant, str(path), task])
    before = None
    if params["cursor"] != "start":
        anchor, _, stamp = params["cursor"].partition(".")
        if binding != stamp or not re.fullmatch("[1-9][0-9]{0,18}", anchor) or int(anchor) > 2**63 - 1:
            raise ValueError("Use a cursor for the selected card")
        before = int(anchor)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if not personal_card(conn, task, profile, tenant):
            raise PermissionError("Personal card unavailable")
        # An unqualified runtime task ID can occur on another board. Only request the worker-card index.
        ledger = task_approvals(root, home.resolve(), task, board=path, before=before, limit=PAGE)
    if ledger["coverage"] != COVERAGE or ledger["task_id"] != task:
        raise ValueError("Unverified approval history")
    entries = []
    for raw in ledger["approvals"]:
        row = {k: raw[k] for k in ("approval_id", "lane", "status", "updated_at", "expires_at",
                                    "receipt_id", "dispatch_state", "reviewed_effect")}
        if not valid_entry(row):
            raise ValueError("Unverified approval metadata")
        entries.append(row)
    next_before = ledger["next_before"]
    return {"tenant": tenant, "checked_at": int(time.time()), "coverage": COVERAGE, "entries": entries,
            "next": f"{next_before}.{binding}" if next_before is not None else None}
