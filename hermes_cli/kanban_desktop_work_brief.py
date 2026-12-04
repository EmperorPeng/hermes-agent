"""A narrow Windows projection of personal document suggestions and plan receipts."""

from contextlib import closing
import os
import re
import sqlite3
import time

from hermes_cli import kanban_db as kb, kanban_work_documents as documents
from hermes_cli.adele_control import valid_board, valid_task_target
from hermes_cli.kanban_commitments import _owner, briefing
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_operator_review import fleet_board_path, review_digest


PREPARE = "adele-work-document-prepare"
PAGE_SIZE = 16


def token(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def scope_matches(scope, home, profile):
    return (isinstance(scope, dict) and scope.get("gateway_home") == str(home.resolve()) and scope.get("profile") == profile
            and _owner() == profile and valid_board(scope.get("board")) and isinstance(scope.get("tenant"), str)
            and len(scope["tenant"]) <= 256 and (not scope["tenant"] or scope["tenant"].isprintable())
            and (not os.environ.get("HERMES_TENANT") or os.environ["HERMES_TENANT"] == scope["tenant"])
            and not os.environ.get("HERMES_KANBAN_TASK"))


def writable(key, scope):
    return isinstance(key, dict) and key.get(PREPARE) is True and key.get("work_documents_write") == scope


def measurements(root, home, policy, profile, days):
    from hermes_cli.kanban_work_history import history

    scope = policy.get("work_measurements")
    if not scope_matches(scope, home, profile) or type(days) is not int or days not in (7, 30):
        raise PermissionError("No personal measurement scope")
    board, tenant = scope["board"], scope["tenant"]
    now = int(time.time())
    with kb.scoped_current_board(board), closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        totals = history(conn, profile, tenant, days, now)

    def median_sample(group):
        return {"median": group["median"], "samples": group["sample_count"]}

    def metrics(group):
        return {"elapsed_seconds": median_sample(group["creation_to_completion_seconds"]),
                "estimate_minutes": median_sample(group["planning_estimate_minutes"])}

    groups = []
    for row in totals["repeated_title_candidates"]:
        # history already redacts the title. Return a short grouping label and one card reference.
        title = "".join(ch if ch.isprintable() else " " for ch in row["title"])
        groups.append({"title": " ".join(title.split())[:160], "cards": row["completed_cards"],
                       "latest": row["latest_task_id"], **metrics(row)})
    blocks = [{k: entry[k] for k in ("cause", "events", "distinct_cards", "loop_escalations")}
              for entry in totals["recorded_block_events"]]
    return {"profile": profile, "board": board, "tenant": tenant, "as_of": now, "since": totals["since"], "days": days,
            "completed": totals["completed_cards"], **metrics(totals), "repeated_count": totals["repeated_title_groups"],
            "repeated": groups, "blocks": blocks}


def listing(root, home, policy, profile, after):
    scope = policy.get("work_documents")
    if not scope_matches(scope, home, profile):
        raise PermissionError("No personal work document scope")
    board, tenant = scope["board"], scope["tenant"]
    with kb.scoped_current_board(board), closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        brief = briefing(conn, tenant=tenant)
    entries = []
    for item in brief["items"]:
        suggestion = item.get("document_suggestion")
        if suggestion:
            title = "".join(ch if ch.isprintable() else " " for ch in kb.redact_review_value(item["title"]))
            title = " ".join(title.split())[:200]
            entries.append({"task_id": item["id"], "title": title, "proposal_id": suggestion["proposal_id"],
                            "kind": suggestion["document_kind"], "state": suggestion["state"],
                            "prior_plan": suggestion.get("previous_plan_task_id")})
    # Pin continuation to ordering and visible proposal state; a refreshed briefing can reorder on deadlines.
    revision = review_digest([policy["fleet_id"], str(home.resolve()), profile, board, tenant,
                              [(e["proposal_id"], e["state"], e["prior_plan"]) for e in entries]])
    offset = 0
    if after != "start":
        pos, _, stamp = after.partition(".")
        if not pos.isdecimal() or len(pos) > 9 or stamp != revision or not 0 < int(pos) < len(entries):
            raise ValueError("Refresh the briefing")
        offset = int(pos)
    end = offset + PAGE_SIZE
    return {"board": board, "profile": profile, "tenant": tenant, "items": entries[offset:end], "as_of": brief["as_of"],
            "can_prepare": any(writable(key, scope) for key in policy["keys"].values()),
            "next": f"{end}.{revision}" if end < len(entries) else None}


def prepare(root, home, policy, request):
    scope = policy.get("work_documents")
    if (not scope_matches(scope, home, request["profile"]) or not writable(policy["keys"][request["key_id"]], scope)
            or scope["board"] != request["board"] or scope["tenant"] != request["tenant"]):
        raise PermissionError("Work document preparation is not authorized")
    if (not valid_task_target(request["board"], request["task_id"]) or not token(request["request_id"])
            or not re.fullmatch(r"[1-9][0-9]{0,10}", request["valid_until"])):
        raise ValueError("Invalid document proposal")
    board = scope["board"]
    with kb.scoped_current_board(board), connect_closing(db_path=fleet_board_path(root, board), board=board) as conn:
        receipt = documents.prepare(conn, request["task_id"], request["request_id"], scope["tenant"],
                                    valid_until=int(request["valid_until"]))
    return {"task_id": receipt["task_id"], "plan_task_id": receipt["plan_task_id"], "proposal_id": receipt["proposal_id"],
            "replayed": receipt["replayed"], "decision_sha256": review_digest(request)}
