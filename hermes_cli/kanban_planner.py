"""Read the signed-in work or school user's assigned Microsoft Planner tasks."""

import hashlib

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_graph_sources import GRAPH, GraphRequestError, _segment, collect_graph_items


def assigned_to(row, user_id):
    assignments = row.get("assignments")
    if not isinstance(assignments, dict):
        raise ValueError("Planner did not return the task assignment map")
    for assignee, assignment in assignments.items():
        if assignee.casefold() == user_id.casefold():
            if not isinstance(assignment, dict):
                raise ValueError("Planner returned an unreadable assignment")
            return True
    return False


def read_task(read_json, plan_id, task_id):
    row = read_json(GRAPH + "/planner/tasks/" + _segment(task_id))
    if row.get("id") != task_id or row.get("planId") != plan_id:
        raise ValueError("The selected Planner task and plan do not match the current resource")
    return row


def task_revision(row):
    etag = row.get("@odata.etag")
    if not isinstance(etag, str) or not etag.strip():
        raise ValueError("Planner did not return a task version (ETag)")
    return hashlib.sha256(etag.encode()).hexdigest()


def task_summary(row):
    if not isinstance(row.get("title"), str):
        raise ValueError("Planner did not return the task title")
    return {"id": row["id"], "plan_id": row["planId"], "bucket_id": row.get("bucketId"),
            "title": kb.redact_review_value(row["title"]), "due_at": row.get("dueDateTime"), "due_reported": "dueDateTime" in row,
            "priority": row.get("priority"), "percent_complete": row.get("percentComplete"),
            "revision": task_revision(row)}


class PlannerSources:
    def __init__(self, graph):
        self.graph = graph
        self.user_id = self._read(GRAPH + "/me?$select=id").get("id")
        _segment(self.user_id)

    def _read(self, url):
        try:
            return self.graph._json(url)
        except GraphRequestError as exc:
            if exc.status in (401, 403):
                raise ValueError(f"Planner access denied (HTTP {exc.status}). Check the delegated work or school "
                                 "account, User.Read and Tasks.Read permissions, and access to Planner.") from None
            if exc.status == 404:
                raise ValueError("Planner resource unavailable (HTTP 404). Check the task and basic plan access.") from None
            raise ValueError(f"Planner read failed (HTTP {exc.status})") from None

    def _summary(self, row):
        _segment(row.get("planId"))
        if not assigned_to(row, self.user_id):
            raise ValueError("Planner did not confirm this task's assignment to the signed-in user")
        return task_summary(row)

    def assigned_tasks(self, limit):
        rows, more = collect_graph_items(self._read, GRAPH + "/me/planner/tasks", limit=limit,
                                         validate_id=_segment, service="Microsoft Planner")
        return {"user_id": self.user_id, "more": more, "tasks": [self._summary(row) for row in rows]}

    def selection(self, user_id, plan_id, task_id, revision):
        if user_id != self.user_id:
            raise ValueError("Select the Planner task with the account that listed it")
        row = read_task(self._read, plan_id, task_id)
        task = self._summary(row)  # A readable plan can also contain tasks assigned to other people.
        if task["revision"] != revision:
            raise ValueError("The Planner task changed. List assigned tasks again to select the current version.")
        return task
