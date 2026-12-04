"""Read the indexed exact tool approvals attached to one personal Kanban card."""

from contextlib import closing
import re
import sqlite3
import time

from approval.task_status import task_approvals
from hermes_cli.kanban_desktop_card_scope import permitted, personal_card
from hermes_cli.kanban_operator_review import fleet_board_path, review_digest


PAGE = 20
EXACT_STATES = ("pending", "approved", "expired", "denied", "cancelled", "refused", "dispatching", "used")
STAGED_STATES = ("staging", "pending", "awaiting_decision", "expired", "applying", "applied", "refused", "denied")
COVERAGE = "indexed_tool_approvals"


def _date(value):
    return type(value) in (float, int) and 0 <= value <= 8_640_000_000_000


def valid_entry(row):
    if not isinstance(row, dict) or set(row) != {"approval_id", "lane", "status", "updated_at", "expires_at", "proposal_id",
                                                  "receipt_id", "dispatch_state", "reviewed_effect"}:
        return False
    receipt = row["receipt_id"]
    if row["lane"] in ("memory", "skills"):
        if (row["status"] not in STAGED_STATES or not isinstance(row["proposal_id"], str)
                or not re.fullmatch("[a-f0-9]{32}", row["proposal_id"])
                or not (row["expires_at"] is None or _date(row["expires_at"]))):
            return False
    elif (row["lane"] not in ("plugin", "terminal") or row["status"] not in EXACT_STATES
          or row["proposal_id"] is not None or not _date(row["expires_at"])):
        return False
    return (isinstance(row["approval_id"], str) and re.fullmatch("[a-f0-9]{64}", row["approval_id"]) is not None
            and _date(row["updated_at"])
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
        row = {k: raw[k] for k in ("approval_id", "lane", "status", "updated_at", "expires_at", "proposal_id",
                                    "receipt_id", "dispatch_state", "reviewed_effect")}
        if raw["lane"] == "staged":
            if raw.get("dispatch_role") != "proposal_creation":
                raise ValueError("Unverified proposal receipt")
            row["lane"] = {"memory": "memory", "skill_manage": "skills"}[raw["tool"]]
        if not valid_entry(row):
            raise ValueError("Unverified approval metadata")
        entries.append(row)
    next_before = ledger["next_before"]
    return {"tenant": tenant, "checked_at": int(time.time()), "coverage": COVERAGE, "entries": entries,
            "next": f"{next_before}.{binding}" if next_before is not None else None}
