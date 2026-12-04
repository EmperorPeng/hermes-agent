"""Personal commitments share the board's task lifecycle, assignment, and signed completion."""

from contextlib import nullcontext
from datetime import datetime, timezone
import json
import time

from hermes_cli import kanban_db as kb
from hermes_cli.profiles import current_profile_name


PROVIDERS = ("outlook-mail", "outlook-event", "conversation", "project", "microsoft-todo", "microsoft-planner",
             "teams-transcript")
CATEGORIES = ("routine", "customer", "important-project")
DISPOSITIONS = ("mine", "unclear", "mention", "other-owner")
_SOURCE_KEY = "owner=? AND tenant=? AND provider=? AND container_id=? AND item_id=? AND action_key=?"


def _text(value, field, limit=512):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError(f"Supply a nonempty {field} up to {limit} characters")
    return value.strip()


def _identity(value, field):
    value = _text(value, field, 2048)
    if not value.isprintable() or kb.redact_review_value(value) != value:
        raise ValueError(f"{field} must be a stable identifier without protected content")
    return value


def _integer(value, field, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer from {minimum} to {maximum}")
    return value


def _due(value):
    if value is None:
        return None
    stamp = datetime.fromisoformat(_text(value, "due_at").replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Include the UTC offset in due_at")
    return int(stamp.timestamp())


def _planning(data):
    estimate = data.get("estimate_minutes")
    waiting = data.get("awaiting_reply_from")
    return {
        "urgency": _integer(data.get("urgency", 0), "urgency", 0, 3),
        "due_at": _due(data.get("due_at")),
        "estimate_minutes": _integer(estimate, "estimate_minutes", 1, 525600) if estimate is not None else None,
        "awaiting_reply_from": kb.redact_review_value(_text(waiting, "awaiting_reply_from")) if waiting is not None else None,
    }


def _source(conn, source, tenant, board):
    if not isinstance(source, dict):
        raise ValueError("Select a supported personal-work source provider")
    if source.get("provider") == "outlook-attachment":
        from hermes_cli.kanban_document_review import _attachment_version, _task_directory
        aid = source.get("attachment_id")
        attachment = kb.get_attachment(conn, aid) if type(aid) is int else None
        card = attachment and kb.get_task(conn, attachment.task_id)
        if not card or (card.tenant or "") != tenant:
            raise ValueError("Select an Outlook attachment on a card in this tenant")
        with kb.scoped_current_board(board) if board else nullcontext():
            version, size, _ = _attachment_version(conn, _task_directory(conn, card.id), aid, output=False)
        origin = version.get("origin") or {}
        if (origin.get("provider") != "outlook" or origin.get("kind") not in ("mail", "meeting")
                or origin.get("sha256") != version["sha256"] or size != version["size"]):
            raise ValueError("The attachment is not an intact captured Outlook revision")
        source = {"provider": "outlook-mail" if origin["kind"] == "mail" else "outlook-event",
                  "container_id": origin["mailbox_id"], "item_id": origin["item_id"],
                  "revision": origin["change_key"], "action_key": source.get("action_key")}
    elif source.get("provider") == "current-message":
        from gateway.session_context import get_session_env
        channel = get_session_env("HERMES_SESSION_PLATFORM")
        chat = get_session_env("HERMES_SESSION_CHAT_ID")
        message = get_session_env("HERMES_SESSION_MESSAGE_ID")
        if not (channel and chat and message):
            raise ValueError("No current gateway message identity. Use an observed source identifier.")
        container = json.dumps([channel, chat, get_session_env("HERMES_SESSION_THREAD_ID")], ensure_ascii=False)
        source = {"provider": "conversation", "container_id": container, "item_id": message,
                  "action_key": source.get("action_key")}
    if source.get("provider") not in PROVIDERS:
        raise ValueError("Select a supported personal-work source provider")
    fields = ("provider", "container_id", "item_id", "action_key")
    values = tuple(_identity(source.get(field), field) for field in fields)
    revision = source.get("revision")
    return values, _identity(revision, "revision") if revision is not None else None


def _owner():
    return current_profile_name("default") or "default"


def track_external_task(conn, provider, user_id, container_id, task, evidence, *, tenant, disposition, category, link):
    """A selected native task represents a single action within the account and source container."""
    source = {"provider": provider, "container_id": json.dumps([user_id, container_id], separators=(",", ":")),
              "item_id": task["id"], "revision": task["revision"], "action_key": "task"}
    observed = {**evidence, "operator_disposition": disposition}
    return track(conn, {"source": source, "evidence": json.dumps(observed, ensure_ascii=False, sort_keys=True),
                        "title": task["title"], "tenant": tenant, "category": category,
                        "disposition": disposition, "task_id": link})


def track(conn, data, *, board=None, allow_nested=False, verified_transcript=False):
    if not isinstance(data, dict) or data.get("disposition") not in DISPOSITIONS:
        raise ValueError("Classify ownership as mine, unclear, mention, or other-owner")
    if data.keys() - {"disposition", "source", "evidence", "category", "title", "task_id", "tenant", "importance",
                      "urgency", "due_at", "estimate_minutes", "awaiting_reply_from"}:
        raise ValueError("Unrecognized commitment input field")
    if (isinstance(data.get("source"), dict) and data["source"].get("provider") == "teams-transcript"
            and not verified_transcript):
        raise ValueError("Review the selected Teams transcript in the local operator terminal")
    disposition = data["disposition"]
    if disposition in ("mention", "other-owner"):
        return {"result": "ignored", "disposition": disposition}
    evidence = kb.redact_review_value(_text(data.get("evidence"), "ownership and intent evidence", 2000))
    category = data.get("category", "routine")
    if category not in CATEGORIES:
        raise ValueError("Choose routine, customer, or important-project")
    owner = _owner()
    tenant = _identity(data["tenant"], "tenant") if data.get("tenant") is not None else ""
    link = data.get("task_id")
    with kb.write_txn(conn, allow_nested=allow_nested):
        identity, revision = _source(conn, data.get("source"), tenant, board)
        key = (owner, tenant, *identity)
        existing = conn.execute("SELECT task_id, revision FROM task_commitment_sources WHERE " + _SOURCE_KEY,
                                key).fetchone()
        if existing:
            card = kb.get_task(conn, existing["task_id"])
            if not card or (card.tenant or "") != tenant:
                raise ValueError("The original source is linked to a card outside the selected scope")
            if category != "routine" and not card.operator_review:
                raise ValueError("Update the existing task's category before treating it as customer or important project work")
            if link and existing["task_id"] != link:
                raise ValueError("This source action already belongs to another task")
            return {"result": "existing", "task_id": existing["task_id"], "recorded_revision": existing["revision"],
                    "source_revision_changed": existing["revision"] != revision}
        if disposition == "unclear":
            return {"result": "needs_clarification", "evidence": evidence, "action_key": identity[-1]}
        if link:
            task = conn.execute(
                "SELECT t.status,t.operator_review FROM tasks t JOIN task_commitments c ON c.task_id=t.id WHERE t.id=? "
                "AND c.owner=? AND COALESCE(t.tenant,'')=?", (link, owner, tenant),
            ).fetchone()
            if not task or task["status"] in ("done", "archived"):
                raise ValueError("Choose an open personal task for the same profile and tenant")
            if category != "routine" and not task["operator_review"]:
                raise ValueError("Choose a task with operator-reviewed closure for this source")
            task_id = link
        else:
            title = kb.redact_review_value(_text(data.get("title"), "title"))
            plan = _planning(data)
            priority = _integer(data.get("importance", 0), "importance", 0, 3)
            task_id = kb.create_task(conn, title=title, created_by=owner, tenant=tenant or None, priority=priority,
                                     workspace_kind="scratch", board=board,
                                     operator_review=category in ("customer", "important-project"))
            conn.execute(
                "INSERT INTO task_commitments(task_id,owner,category,urgency,due_at,estimate_minutes,awaiting_reply_from) "
                "VALUES (?,?,?,?,?,?,?)",
                (task_id, owner, category, plan["urgency"], plan["due_at"], plan["estimate_minutes"], plan["awaiting_reply_from"]),
            )
        conn.execute("INSERT INTO task_commitment_sources(owner,tenant,provider,container_id,item_id,action_key,"
                     "task_id,revision,evidence) VALUES (?,?,?,?,?,?,?,?,?)", (*key, task_id, revision, evidence))
        kb._append_event(conn, task_id, "commitment_source_linked",
                         {"provider": identity[0], "action_key": identity[-1], "disposition": disposition, "owner": owner})
        return {"result": "linked" if link else "created", "task_id": task_id, "status": kb.get_task(conn, task_id).status}


def commitment_snapshot(conn, task_id):
    # Signed proposals can be read directly from boards created by older versions.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_commitments'").fetchone():
        return None
    row = conn.execute("SELECT * FROM task_commitments WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        return None
    sources = conn.execute("SELECT provider,container_id,item_id,action_key,revision,evidence "
                           "FROM task_commitment_sources WHERE task_id=? ORDER BY provider,container_id,item_id,action_key",
                           (task_id,))
    return {**dict(row), "sources": [dict(source) for source in sources]}


def detail(conn, task_id, tenant=None):
    task = kb.get_task(conn, task_id)
    item = commitment_snapshot(conn, task_id)
    if not task or not item or item["owner"] != _owner() or (task.tenant or "") != (tenant or ""):
        raise ValueError("Personal task not found in the selected profile and tenant")
    return {**item, "title": task.title, "status": task.status, "importance": task.priority,
            "operator_review": task.operator_review, "tenant": task.tenant}


def update(conn, task_id, changes, tenant=None, *, allow_nested=False):
    fields = {"importance", "urgency", "due_at", "estimate_minutes", "awaiting_reply_from", "category"}
    if not isinstance(changes, dict) or not changes or changes.keys() - fields:
        raise ValueError("Specify planning fields to update: " + ", ".join(sorted(fields)))
    with kb.write_txn(conn, allow_nested=allow_nested):
        item = detail(conn, task_id, tenant)
        if item["status"] in ("done", "archived"):
            raise ValueError("Only open commitments can be updated")
        values = _planning(changes)
        values["importance"] = _integer(changes.get("importance", 0), "importance", 0, 3)
        values["category"] = changes.get("category", item["category"])
        if values["category"] not in CATEGORIES:
            raise ValueError("Choose a supported commitment category")
        edited = {key: values[key] for key in changes if item[key] != values[key]}
        if "importance" in edited:
            conn.execute("UPDATE tasks SET priority=? WHERE id=?", (edited["importance"], task_id))
        if "category" in edited and values["category"] != "routine":
            conn.execute("UPDATE tasks SET operator_review=1 WHERE id=?", (task_id,))
        columns = [key for key in edited if key != "importance"]
        if columns:
            conn.execute("UPDATE task_commitments SET " + ",".join(key + "=?" for key in columns) + " WHERE task_id=?",
                         (*[edited[key] for key in columns], task_id))
        if edited:
            kb._append_event(conn, task_id, "commitment_updated", {"owner": _owner(), "changed": sorted(edited)})
        return detail(conn, task_id, tenant)


def correct_source(conn, task_id, change, tenant=None, *, allow_nested=False):
    if not isinstance(change, dict) or "expected_revision" not in change:
        raise ValueError("Provide the recorded expected_revision (null for an unversioned source)")
    if change.keys() - {"source", "expected_revision", "task_id", "evidence", "reason"}:
        raise ValueError("Unrecognized source correction field")
    reason = kb.redact_review_value(_text(change.get("reason"), "correction reason", 2000))
    destination = _identity(change.get("task_id", task_id), "destination task")
    with kb.write_txn(conn, allow_nested=allow_nested):
        old_task = detail(conn, task_id, tenant)
        new_task = old_task if destination == task_id else detail(conn, destination, tenant)
        identity, revision = _source(conn, change.get("source"), tenant or "", None)
        key = (_owner(), tenant or "", *identity)
        current = conn.execute("SELECT task_id, revision, evidence FROM task_commitment_sources WHERE " + _SOURCE_KEY,
                               key).fetchone()
        if not current:
            raise ValueError("Source action not found in the selected profile and tenant")
        if "revision" not in change["source"] and change["source"].get("provider") != "outlook-attachment":
            revision = change["expected_revision"]
        if revision is not None:
            revision = _identity(revision, "revision")
        evidence = kb.redact_review_value(_text(change.get("evidence", current["evidence"]), "evidence", 2000))
        if tuple(current) == (destination, revision, evidence):
            return {"result": "unchanged", "task_id": destination, "revision": revision}
        if current["task_id"] != task_id or current["revision"] != change["expected_revision"]:
            raise ValueError("Source association or revision changed. Read work-detail before correcting it.")
        if any(task["status"] in ("done", "archived") for task in (old_task, new_task)):
            raise ValueError("Only open commitments can have their source associations corrected")
        if old_task["operator_review"] and not new_task["operator_review"]:
            raise ValueError("Choose a destination that also requires signed closure")
        conn.execute("UPDATE task_commitment_sources SET task_id=?, revision=?, evidence=? WHERE " + _SOURCE_KEY,
                     (destination, revision, evidence, *key))
        audit = {"owner": _owner(), "reason": reason, "provider": identity[0], "container_id": identity[1],
                 "item_id": identity[2], "action_key": identity[3], "previous_task": task_id, "task_id": destination,
                 "previous_revision": current["revision"], "revision": revision}
        for affected in dict.fromkeys((task_id, destination)):
            kb._append_event(conn, affected, "commitment_source_corrected", audit)
        return {"result": "corrected", "task_id": destination, "revision": revision}


def briefing(conn, *, tenant=None, horizon_hours=24, now=None, history_days=None, include_projects=False,
             explain_task=None, suggestion_key=None, include_suggestions=True):
    from hermes_cli.kanban_work_documents import suggestion
    horizon = _integer(horizon_hours, "horizon_hours", 1, 24 * 366) * 3600
    if history_days is not None:
        _integer(history_days, "history_days", 1, 366)
    if suggestion_key is not None:
        if explain_task is None:
            raise ValueError("Choose a task to explain with the suggestion key")
        if (not isinstance(suggestion_key, str) or len(suggestion_key) != 64
                or any(char not in "0123456789abcdef" for char in suggestion_key)):
            raise ValueError("Use the exact suggestion key from the alert")
    if explain_task is not None and (not isinstance(explain_task, str) or not explain_task.strip() or history_days is not None):
        raise ValueError("Choose one task ID for a current explanation, or omit it for a history report")
    now = int(time.time()) if now is None else now
    owner = _owner()
    rows = conn.execute(
        "SELECT t.id, t.title, t.status, t.assignee, t.priority AS importance, t.operator_review, c.category, c.urgency, "
        "c.due_at, c.estimate_minutes, c.awaiting_reply_from, EXISTS(SELECT 1 FROM task_commitment_sources s "
        "WHERE s.task_id=t.id) AS has_source FROM tasks t JOIN task_commitments c ON c.task_id=t.id "
        "WHERE c.owner=? AND COALESCE(t.tenant,'')=? AND t.status NOT IN ('done','archived')"
        + (" AND t.id=?" if explain_task is not None else "") + " ORDER BY t.id",
        (owner, tenant or "", explain_task) if explain_task is not None else (owner, tenant or ""),
    )
    work = []
    for row in rows:
        item = dict(row)
        due = item["due_at"]
        estimate = item["estimate_minutes"]
        flags = []
        if not item["has_source"]:
            flags.append("needs_source")
        if due is not None:
            if due < now:
                flags.append("overdue")
            elif estimate and due - now < estimate * 60:
                flags.append("insufficient_time")
            if now <= due <= now + horizon:
                flags.append("due_soon")
            item["due_at"] = datetime.fromtimestamp(due, timezone.utc).isoformat()
        if item["awaiting_reply_from"]:
            flags.append("awaiting_reply")
        if item["assignee"] and item["assignee"] != owner:
            flags.append("delegated")
        if row["operator_review"] and row["status"] == "review":
            flags.append("awaiting_approval")
        if row["status"] == "triage":
            flags.append("needs_clarification")
        item["flags"] = flags
        if explain_task is not None:
            from hermes_cli.kanban_attention import explain
            return explain(conn, item, tenant, horizon_hours, now, suggestion_key)
        if include_suggestions and (document := suggestion(conn, item, tenant)):
            item["document_suggestion"] = document
        deadline_risk = 0 if "overdue" in flags else 1 if "insufficient_time" in flags else 2 if "due_soon" in flags else 3
        order = (deadline_risk, -row["importance"], -row["urgency"], due if due is not None else float("inf"), row["id"])
        work.append((order, item))
    if explain_task is not None:
        return {"state": "not_available", "task_id": explain_task}
    result = {"as_of": datetime.fromtimestamp(now, timezone.utc).isoformat(), "horizon_hours": horizon_hours,
              "tenant": tenant, "items": [item for _, item in sorted(work, key=lambda pair: pair[0])]}
    if include_suggestions:
        from hermes_cli.kanban_work_research import for_work
        research = for_work(conn, tenant, result["items"])
        for item in result["items"]:
            if item["id"] in research:
                item["official_research"] = research[item["id"]]
    if include_projects and work:
        from hermes_cli.kanban_project_history import linked_records
        projects = linked_records(conn, owner, tenant)
        if projects is None:
            result["project_history_status"] = "unavailable"
        else:
            for item in result["items"]:
                if item["id"] in projects:
                    item["project_history"] = projects[item["id"]]
    if history_days is not None:
        from hermes_cli.kanban_work_history import history
        result["history"] = history(conn, owner, tenant, history_days, now)
    return result
