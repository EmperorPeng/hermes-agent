"""Resolve a Windows reader's named-tenant personal card under an explicit fleet grant."""

from contextlib import closing
import sqlite3

from hermes_cli.kanban_commitments import _owner
from hermes_cli.kanban_desktop_work_brief import scope_matches
from hermes_cli.kanban_operator_review import fleet_board_path


def permitted(home, scope, board, profile):
    return scope_matches(scope, home, profile) and scope["board"] == board and bool(scope["tenant"])


def personal_card(conn, task, profile, tenant):
    return conn.execute("SELECT 1 FROM task_commitments c JOIN tasks t ON t.id=c.task_id "
                        "WHERE t.id=? AND c.owner=? AND t.tenant=?", (task, profile, tenant)).fetchone() is not None


def available_profile(root, home, scope, board, task):
    profile = _owner()
    if not permitted(home, scope, board, profile):
        return None
    try:
        with closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
            return profile if personal_card(conn, task, profile, scope["tenant"]) else None
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None
