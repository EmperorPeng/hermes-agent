"""Project journal references visible on an explicitly allowed personal card."""

from contextlib import closing
import sqlite3

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _owner, detail
from hermes_cli.kanban_desktop_work_brief import scope_matches
from hermes_cli.kanban_operator_review import fleet_board_path, review_digest
from hermes_cli.kanban_project_history import linked_records


def enabled(scope, home, board, profile):
    return (scope_matches(scope, home, profile) and scope["board"] == board and bool(scope["tenant"])
            and scope.get("personal_project_records") is True and isinstance(scope.get("projects"), list))


def classification(conn, scope, profile, task):
    row = conn.execute(
        "SELECT p.customer,p.project FROM project_history_task_scope p JOIN task_commitments c ON c.task_id=p.task_id "
        "JOIN tasks t ON t.id=p.task_id AND t.tenant=p.tenant AND (t.project_id IS NULL OR t.project_id=p.project) "
        "WHERE p.task_id=? AND p.tenant=? AND c.owner=?", (task, scope["tenant"], profile),
    ).fetchone()
    if row and {"customer": row[0], "project": row[1]} in scope["projects"]:
        return row[0], row[1]
    return None


def available_profile(root, home, policy, board, task):
    scope, profile = policy.get("document_passage_search"), _owner()
    if not enabled(scope, home, board, profile):
        return None
    try:
        with closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
            return profile if classification(conn, scope, profile, task) else None
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None


def key_label(key):
    if not isinstance(key, str) or not key:
        return None
    value = kb.redact_review_value(key)
    if len(value) <= 96 and value.isprintable():
        return value
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())[:64] + "…#" + review_digest(key)[:16]


def read(root, home, policy, params):
    profile, board, task = params["profile"], params["board"], params["task_id"]
    scope = policy.get("document_passage_search")
    if not enabled(scope, home, board, profile) or params["mode"] not in ("current", "history"):
        raise PermissionError("Personal project record scope is unavailable")
    with kb.scoped_current_board(board), closing(sqlite3.connect(fleet_board_path(root, board).as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        pair = classification(conn, scope, profile, task)
        if pair is None:
            raise PermissionError("Card is outside selected project scope")
        card = detail(conn, task, scope["tenant"])
        owner = card["owner"]
        binding = review_digest([str(home.resolve()), policy["fleet_id"], owner, scope["tenant"], board, task, pair, params["mode"]])
        before = None
        if params["cursor"] != "start":
            anchor, _, stamp = params["cursor"].partition(".")
            if stamp != binding or not anchor.isdecimal() or len(anchor) > 19 or not 0 < int(anchor) <= 2**63 - 1:
                raise ValueError("Use the cursor for this personal card and project")
            before = int(anchor)
        linked = linked_records(conn, owner, scope["tenant"], task_id=task, before=before,
                                kinds=("decision", "requirement"), current=params["mode"] == "current")
    if linked is None:
        raise ValueError("Project journal unavailable")
    item = linked.get(task, {})
    entries = []
    for row in item.get("entries", []):
        summary = row.get("summary")
        if isinstance(summary, str):
            summary = " ".join("".join(c if c.isprintable() else " " for c in kb.redact_review_value(summary)).split())
            summary = summary if len(summary) <= 100 else summary[:99] + "…"
        else:
            summary = None
        entries.append({"id": row["id"], "key": key_label(row["entry_key"]), "kind": row["kind"], "relation": row["relation"],
                        "prior": key_label(row["supersedes"]), "successor": key_label(row["superseded_by"]),
                        "summary": summary or None})
    next_before = item.get("next_before")
    return {"customer": pair[0], "project": pair[1], "tenant": scope["tenant"], "entries": entries,
            "next": f"{next_before}.{binding}" if next_before else None}
