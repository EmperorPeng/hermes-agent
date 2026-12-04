"""Append and browse evidence-backed requirements, issues and decisions for one project."""

import json
import time

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text
from hermes_cli.kanban_document_library import project_reviews
from hermes_cli.kanban_document_review import CONTRACT, PLAN_CONTRACT
from hermes_cli.kanban_operator_review import review_digest


KINDS = ("requirement", "issue", "decision")
_SCOPE = "tenant=? AND customer=? AND project=?"


def project_scope(tenant, customer, project):
    return tuple(_identity(_text(v, k, 128), k) for k, v in
                 (("tenant", tenant), ("customer", customer), ("project", project)))


def _document(conn, scope, ref):
    fields = {"task_id", "approval_event_id", "attachment_id", "sha256"}
    if not isinstance(ref, dict) or set(ref) != fields:
        raise ValueError("Select a signed document's task, approval event, output attachment and SHA-256")
    if type(ref["approval_event_id"]) is not int or type(ref["attachment_id"]) is not int:
        raise ValueError("Select numeric approval and attachment IDs")
    for card, versions in project_reviews(conn, *scope):
        if (card["task_id"], card["approval_event_id"]) != (ref["task_id"], ref["approval_event_id"]):
            continue
        approval = conn.execute("SELECT json_extract(payload,'$.document_handoff_sha256') FROM task_events "
                                "WHERE id=? AND task_id=? AND kind='operator_completion_approved'",
                                (card["approval_event_id"], card["task_id"])).fetchone()
        output = versions.get("output") or {}
        if (approval and approval[0] and output.get("attachment_id") == ref["attachment_id"]
                and output.get("sha256") == ref["sha256"]):
            return {**ref, "filename": kb.redact_review_value(output["filename"])}
    raise ValueError("The selected signed output version is unavailable in this customer project")


def _task(conn, scope, task_id, bind):
    task = kb.get_task(conn, task_id)
    if (not task or task.tenant != scope[0] or task.project_id != scope[2]
            or task.completion_contract in (CONTRACT, PLAN_CONTRACT)):
        raise ValueError("Select an ordinary task with the matching tenant and project ID, or cite a signed output")
    prior = conn.execute("SELECT tenant,customer,project FROM project_history_task_scope WHERE task_id=?",
                         (task_id,)).fetchone()
    if prior is not None:
        if tuple(prior) != scope:
            raise ValueError("The task is classified in a different customer project")
    elif bind:
        conn.execute("INSERT INTO project_history_task_scope(task_id,tenant,customer,project) VALUES(?,?,?,?)",
                     (task_id, *scope))
    else:
        raise ValueError("Confirm this task's customer classification with bind_task=true on its first reference")


def record(conn, scope, request, author):
    fields = {"key", "kind", "summary", "basis", "decided_by", "related", "supersedes", "task_id", "bind_task", "document"}
    if not isinstance(request, dict) or request.keys() - fields or request.get("kind") not in KINDS:
        raise ValueError("Supply a requirement, issue or decision with a stable entry key, summary and basis")
    key = _identity(request.get("key"), "entry key")
    kind = request["kind"]
    payload = {k: kb.redact_review_value(_text(request.get(k), k, 4000)) for k in ("summary", "basis")}
    if kind == "decision":
        payload["decided_by"] = kb.redact_review_value(_text(request.get("decided_by"), "decision maker", 256))
    elif "decided_by" in request:
        raise ValueError("decided_by applies to decisions")
    related = request.get("related", [])
    if not isinstance(related, list) or len(related) > 32:
        raise ValueError("Select up to 32 existing project entry keys")
    payload["related"] = sorted({_identity(ref, "related entry key") for ref in related})
    previous = _identity(request["supersedes"], "superseded key") if "supersedes" in request else None
    task = _identity(request["task_id"], "task ID") if "task_id" in request else None
    bind = request.get("bind_task", False)
    if type(bind) is not bool or (bind and not task):
        raise ValueError("bind_task requires an explicitly selected task ID")
    if task:
        payload["task_id"] = task
    digest = review_digest([kind, previous, payload, request.get("document"), bind])
    with kb.write_txn(conn):
        recorded = conn.execute(f"SELECT id,request_digest FROM project_history_entries WHERE {_SCOPE} AND entry_key=?",
                                (*scope, key)).fetchone()
        if recorded:
            if recorded["request_digest"] != digest:
                raise ValueError("This key already records a different entry. Choose a new key to revise it.")
            return {"id": recorded["id"], "key": key, "result": "existing"}
        for link in payload["related"]:
            linked = conn.execute(f"SELECT 1 FROM project_history_entries WHERE {_SCOPE} AND entry_key=?",
                                  (*scope, link)).fetchone()
            if not linked:
                raise ValueError("Choose a related entry in this customer project")
        if previous is not None:
            old = conn.execute(f"SELECT kind FROM project_history_entries WHERE {_SCOPE} AND entry_key=?",
                               (*scope, previous)).fetchone()
            newer = conn.execute(f"SELECT 1 FROM project_history_entries WHERE {_SCOPE} AND supersedes=?",
                                 (*scope, previous)).fetchone()
            if not old or old["kind"] != kind or newer:
                raise ValueError("Choose the current entry of the same kind in this project before replacing it")
        if task:
            _task(conn, scope, task, bind)
        if "document" in request:
            payload["document"] = _document(conn, scope, request["document"])
        cur = conn.execute(
            "INSERT INTO project_history_entries(tenant,customer,project,entry_key,kind,supersedes,recorded_by,"
            "recorded_at,request_digest,payload) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (*scope, key, kind, previous, author, int(time.time()), digest, json.dumps(payload, ensure_ascii=False)),
        )
        return {"id": cur.lastrowid, "key": key, "result": "recorded"}


def browse(conn, scope, *, kind, key, current, before, limit):
    if not 1 <= limit <= 100 or (before is not None and before < 1):
        raise ValueError("Select a result limit from 1 to 100 and a positive page cursor")
    clauses = ["e.tenant=?", "e.customer=?", "e.project=?"]
    params = list(scope)
    for field, value in (("e.kind=?", kind), ("e.entry_key=?", key), ("e.id<?", before)):
        if value is not None:
            clauses.append(field)
            params.append(value)
    if current:
        clauses.append("s.id IS NULL")
    rows = conn.execute(
        "SELECT e.id,e.entry_key,e.kind,e.supersedes,e.recorded_by,e.recorded_at,e.payload,s.entry_key AS superseded_by "
        "FROM project_history_entries e LEFT JOIN project_history_entries s ON s.tenant=e.tenant "
        "AND s.customer=e.customer AND s.project=e.project AND s.supersedes=e.entry_key WHERE "
        + " AND ".join(clauses) + " ORDER BY e.id DESC LIMIT ?", (*params, limit + 1),
    ).fetchall()
    entries = []
    for row in rows[:limit]:
        entry = dict(row)
        entry.update(json.loads(entry.pop("payload")))
        entries.append(entry)
    return {"tenant": scope[0], "customer": scope[1], "project": scope[2], "entries": entries,
            "next_before": entries[-1]["id"] if len(rows) > limit else None}
