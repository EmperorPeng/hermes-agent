"""Recheck a personal card's recorded Microsoft task sources under its delegated account."""

import json

from hermes_cli import kanban_planner, kanban_todo
from hermes_cli.kanban_graph_sources import GRAPH, GraphRequestError, _segment


def tracked_sources(conn, case):
    return [dict(row) for row in conn.execute(
        "SELECT provider, container_id, item_id, action_key, revision FROM task_commitment_sources "
        "WHERE owner=? AND tenant=? AND task_id=? AND provider IN ('microsoft-todo','microsoft-planner') "
        "ORDER BY provider, container_id, item_id, action_key", (case["owner"], case["tenant"] or "", case["task_id"]))]


def _failure(error, operation):
    if isinstance(error, GraphRequestError):
        states = {401: "authentication_required", 403: "access_denied"}
        if operation == "read_source":
            states.update({404: "not_found_or_inaccessible", 410: "source_address_gone"})
        return {"state": states.get(error.status, "unavailable"), "http_status": error.status, "operation": operation}
    return {"state": "unavailable", "operation": operation}


def _compare(graph, user_id, source, include_unchanged):
    try:
        pair = json.loads(source["container_id"])
    except (TypeError, ValueError, RecursionError):
        return {"state": "invalid_source"}
    if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(s, str) and s for s in pair):
        return {"state": "invalid_source"}
    account, container = pair
    if account != user_id:
        return {"state": "different_account"}
    try:
        if source["provider"] == "microsoft-planner":
            row = kanban_planner.read_task(graph._json, container, source["item_id"])
            if not kanban_planner.assigned_to(row, user_id):
                return {"state": "unassigned"}
            task = kanban_planner.task_summary(row)
        else:
            task = kanban_todo.read_task(graph, container, source["item_id"])
    except (ValueError, RecursionError) as exc:
        return _failure(exc, "read_source")
    current = task["revision"]
    if source["revision"] == current and not include_unchanged:
        return {"state": "unchanged", "observed_revision": current}
    state = "unchanged" if source["revision"] == current else "changed"
    return {"state": state if source["revision"] else "unversioned", "observed_revision": current,
            "observed": {key: value for key, value in task.items() if key not in ("id", "revision")}}


def compare_sources(graph, sources, *, include_unchanged=False):
    try:
        user_id = graph._json(GRAPH + "/me?$select=id").get("id")
        _segment(user_id)
    except (ValueError, RecursionError) as exc:
        failure = _failure(exc, "read_account")
        return [{**source, **failure} for source in sources]
    return [{**source, **_compare(graph, user_id, source, include_unchanged)} for source in sources]
