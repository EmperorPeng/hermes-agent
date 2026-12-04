"""Append and browse evidence-backed requirements, issues and decisions for one project."""

import json
import sqlite3
import time

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _owner, _text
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
    personal = conn.execute("SELECT owner FROM task_commitments WHERE task_id=?", (task_id,)).fetchone()
    if (not task or task.tenant != scope[0] or task.completion_contract in (CONTRACT, PLAN_CONTRACT)
            or (personal and personal["owner"] != _owner())
            or (task.project_id != scope[2] and not (task.project_id is None and personal))):
        raise ValueError("Choose your personal card or an ordinary task in the selected tenant and project")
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


def link_work(conn, scope, task_id, key, bind, author):
    with kb.write_txn(conn):
        row = conn.execute("SELECT entry_key,id FROM project_history_entries WHERE " + _SCOPE + " AND entry_key=?",
                           (*scope, key)).fetchone()
        if not row or not conn.execute("SELECT 1 FROM task_commitments WHERE task_id=? AND owner=?",
                                       (task_id, _owner())).fetchone():
            raise ValueError("Choose an existing project entry and a personal card belonging to this profile")
        _task(conn, scope, task_id, bind)
        inserted = conn.execute("INSERT OR IGNORE INTO project_history_task_entries(task_id,entry_id,recorded_by,recorded_at) "
                                "VALUES(?,?,?,?)", (task_id, row["id"], author, int(time.time())))
        return {"task_id": task_id, "entry_key": row["entry_key"], "result": "linked" if inserted.rowcount else "existing"}


def record(conn, scope, request, author, *, reviewed_pr=None):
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
    if reviewed_pr is not None:
        payload["github_pr"] = {"revision": reviewed_pr["revision"], **reviewed_pr["source"]}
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


def linked_records(conn, owner, tenant, *, task_id=None, before=None, current=False, kinds=None, pr_evidence=False):
    """Read linked entries and same-project successors. The brief includes current entries only."""
    if before is not None and before < 1:
        raise ValueError("Supply a positive project history cursor")
    if not tenant:
        return {}
    card_filter = "t.id=:task" if task_id else "t.status NOT IN ('done','archived')"
    row_filter = "(:before IS NULL OR e.id<:before)" if task_id else "s.id IS NULL"
    filters = {}
    if task_id and current:
        row_filter += " AND s.id IS NULL"
    if pr_evidence:
        if not task_id:
            raise ValueError("Select one card for its project PR evidence.")
        row_filter += " AND CASE WHEN json_valid(e.payload) THEN json_type(e.payload,'$.github_pr') END='object'"
    if kinds is not None:
        if not kinds or any(kind not in KINDS for kind in kinds):
            raise ValueError("Select supported project record kinds")
        filters = {f"kind{i}": kind for i, kind in enumerate(kinds)}
        row_filter += " AND e.kind IN (" + ",".join(":" + key for key in filters) + ")"
    limit = 30 if task_id else 3
    query = f"""
        WITH RECURSIVE cards AS (
            SELECT p.* FROM project_history_task_scope p JOIN task_commitments c ON c.task_id=p.task_id
            JOIN tasks t ON t.id=p.task_id AND t.tenant=p.tenant AND (t.project_id IS NULL OR t.project_id=p.project)
            WHERE c.owner=:owner AND p.tenant=:tenant AND {card_filter}
        ), anchors(task_id,entry_id) AS (
            SELECT p.task_id,e.id FROM cards p JOIN project_history_entries e
            ON (e.tenant,e.customer,e.project)=(p.tenant,p.customer,p.project)
            WHERE CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.task_id') END=p.task_id
            UNION
            SELECT p.task_id,e.id FROM cards p JOIN project_history_task_entries x ON x.task_id=p.task_id
            JOIN project_history_entries e ON e.id=x.entry_id AND (e.tenant,e.customer,e.project)=(p.tenant,p.customer,p.project)
        ), linked(task_id,entry_id) AS (
            SELECT task_id,entry_id FROM anchors
            UNION
            SELECT l.task_id,n.id FROM linked l JOIN project_history_entries p ON p.id=l.entry_id
            JOIN project_history_entries n ON (n.tenant,n.customer,n.project)=(p.tenant,p.customer,p.project)
            AND n.supersedes=p.entry_key AND n.id>p.id
        ), ranked AS (
            SELECT l.task_id,e.id,e.customer,e.project,e.entry_key,e.kind,e.supersedes,s.entry_key AS superseded_by,
            e.payload,e.recorded_by,e.recorded_at, a.entry_id IS NOT NULL AS direct,
            ROW_NUMBER() OVER(PARTITION BY l.task_id ORDER BY e.id DESC) AS position,
            COUNT(*) OVER(PARTITION BY l.task_id) AS total
            FROM linked l JOIN project_history_entries e ON e.id=l.entry_id LEFT JOIN anchors a
            ON (a.task_id,a.entry_id)=(l.task_id,l.entry_id) LEFT JOIN project_history_entries s
            ON (s.tenant,s.customer,s.project,s.supersedes)=(e.tenant,e.customer,e.project,e.entry_key)
            WHERE {row_filter}
        ) SELECT * FROM ranked WHERE position<=:limit ORDER BY task_id,id DESC
    """
    result = {}
    try:
        rows = conn.execute(query, {"owner": owner, "tenant": tenant, "task": task_id, "before": before, "limit": limit, **filters})
        for row in rows:
            item = result.setdefault(row["task_id"], {"tenant": tenant, "customer": row["customer"], "project": row["project"],
                                                     "entries": [], "has_more": row["total"] > limit})
            entry = {k: row[k] for k in ("id", "entry_key", "kind", "supersedes", "superseded_by")}
            entry["relation"] = "direct" if row["direct"] else "successor"
            try:
                payload = json.loads(row["payload"])
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict):
                keys = ("summary", "basis", "decided_by", "related", "document") if task_id else ("summary",)
                if pr_evidence:
                    keys = ("github_pr",)
                entry.update({k: payload[k] for k in keys if k in payload})
            else:
                entry["contents_unavailable"] = True
            if task_id:
                entry.update(recorded_by=row["recorded_by"], recorded_at=row["recorded_at"])
                item["next_before"] = row["id"] if item["has_more"] else None
            item["entries"].append(entry)
    except sqlite3.DatabaseError:
        # Older/read-only boards can have valid personal tasks without the project journal schema.
        return None
    return result
