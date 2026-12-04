"""Read task metadata from the signed-in user's Microsoft To Do lists."""

import hashlib
import json
import re
from urllib.parse import quote, urlencode

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_graph_sources import GRAPH, _segment


_LIST_FIELDS = ("id", "displayName", "isOwner", "isShared")
_TASK_FIELDS = ("id", "title", "status", "importance", "dueDateTime", "lastModifiedDateTime")


def _todo_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_+/=~-]{1,1024}", value):
        raise ValueError("Expected a Microsoft To Do resource ID")
    return quote(value, safe="")


def _task_summary(row):
    metadata = {field: row.get(field) for field in _TASK_FIELDS}
    if not isinstance(metadata["title"], str) or not isinstance(metadata["lastModifiedDateTime"], str):
        raise ValueError("Microsoft To Do did not return a task title and modification timestamp")
    canonical = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return {**metadata, "title": kb.redact_review_value(metadata["title"]),
            "revision": hashlib.sha256(canonical).hexdigest()}


class ToDoSources:
    def __init__(self, graph):
        self.graph = graph
        self.user_id = graph._json(GRAPH + "/me?$select=id").get("id")
        _segment(self.user_id)

    def _collection(self, path, fields, limit):
        if limit < 1:
            raise ValueError("Supply a positive result limit")
        url = GRAPH + "/me/todo/lists" + path + "?" + urlencode({"$select": ",".join(fields)})
        pages, items = set(), set()
        results = []
        while url:
            if not isinstance(url, str) or url in pages:
                raise ValueError("Microsoft To Do returned an invalid continuation")
            pages.add(url)
            page = self.graph._json(url)
            if not isinstance(page.get("value"), list):
                raise ValueError("Invalid Microsoft To Do collection")
            for row in page["value"]:
                if not isinstance(row, dict):
                    raise ValueError("Invalid Microsoft To Do item")
                _todo_id(row.get("id"))
                if row["id"] in items:
                    continue
                if len(results) == limit:
                    return results, True
                items.add(row["id"])
                results.append(row)
            url = page.get("@odata.nextLink")
        return results, False

    def lists(self, limit):
        rows, more = self._collection("", _LIST_FIELDS, limit)
        return {"user_id": self.user_id, "more": more, "lists": [
            {"id": row["id"], "displayName": kb.redact_review_value(row.get("displayName")),
             "isOwner": row.get("isOwner"), "isShared": row.get("isShared")} for row in rows]}

    def _tasks_path(self, user_id, list_id):
        if user_id != self.user_id:
            raise ValueError("The selected To Do list belongs to a different signed-in user")
        return "/" + _todo_id(list_id) + "/tasks"

    def tasks(self, user_id, list_id, limit):
        rows, more = self._collection(self._tasks_path(user_id, list_id), _TASK_FIELDS, limit)
        return {"user_id": user_id, "list_id": list_id, "more": more, "tasks": [_task_summary(row) for row in rows]}
