"""Project the personal card's saved Outlook availability, without querying a calendar."""

from contextlib import closing
import sqlite3

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _owner
from hermes_cli.kanban_desktop_work_brief import scope_matches
from hermes_cli.kanban_meeting_times import card_candidates
from hermes_cli.kanban_operator_review import fleet_board_path
from hermes_cli.kanban_outlook_sources import _timestamp


def permitted(home, scope, board, profile):
    return scope_matches(scope, home, profile) and scope["board"] == board and bool(scope["tenant"])


def available_profile(root, home, policy, board, task):
    scope, profile = policy.get("meeting_candidates"), _owner()
    if not permitted(home, scope, board, profile):
        return None
    try:
        with closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
            row = conn.execute("SELECT 1 FROM task_commitments c JOIN tasks t ON t.id=c.task_id "
                               "WHERE t.id=? AND c.owner=? AND t.tenant=?", (task, profile, scope["tenant"])).fetchone()
            return profile if row else None
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None


def read(root, home, policy, params):
    board, profile = params["board"], params["profile"]
    scope = policy.get("meeting_candidates")
    if not permitted(home, scope, board, profile):
        raise PermissionError("No personal meeting candidate scope")
    with kb.scoped_current_board(board), closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        card = card_candidates(conn, params["task_id"], scope["tenant"])
    view = {"snapshot": card["status"], "tenant": scope["tenant"], "as_of": card["as_of"]}
    if card["status"] == "no_shared_review":
        return view
    if (card["observed_status"] not in ("candidates", "no_confirmed_candidate")
            or any(type(card[k]) is not int or card[k] < 1 for k in ("duration_minutes", "required_participants"))
            or type(card["elapsed_candidates"]) is not int or card["elapsed_candidates"] < 0):
        raise ValueError("Unverified availability snapshot")
    times = [{"start": _timestamp(slot["start"]).isoformat(), "end": _timestamp(slot["end"]).isoformat()}
             for slot in card["upcoming_candidates"][:10]]
    # This event records availability sharing only. A later calendar booking, if any, is unknown.
    return {**view, "checked_at": _timestamp(card["checked_at"]).isoformat(), "shared_at": card["shared_at"],
            "observed_status": card["observed_status"], "duration_minutes": card["duration_minutes"],
            "required_participants": card["required_participants"], "upcoming": times, "upcoming_count": len(card["upcoming_candidates"]),
            "elapsed": card["elapsed_candidates"], "calendar_creation": "not_recorded"}
