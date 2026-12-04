"""Review an exact CRM destination and record operator corrections in the existing outbox."""

import json
import time
from contextlib import nullcontext
from urllib.parse import urlsplit

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text
from hermes_cli.kanban_crm_delivery import route_for
from hermes_cli.kanban_operator_review import review_digest
from hermes_cli.kanban_support import customer_case
from hermes_cli.kanban_support_crm import _configuration, _estimate, _queue, _require_source, crm_status


_FIELDS = ("summary", "estimate", "estimate_minutes", "basis", "mailbox_id", "inquiry_id")


def review(conn, task, tenant):
    case = customer_case(conn, task, tenant)
    status = crm_status(conn, task)
    if not status:
        raise ValueError("Configure the original inquiry and estimated human effort first")
    bound = conn.execute("SELECT url FROM task_support_crm_routes WHERE task_id=?", (task,)).fetchone()
    try:
        route = route_for(tenant)
        routing = "configured" if route else "not_configured"
    except ValueError:
        route = None
        routing = "invalid_configuration"
    configured_url = route[0] if route else None
    bound_url = bound[0] if bound else None
    approval = conn.execute("SELECT id FROM task_events WHERE task_id=? AND kind='operator_completion_approved' "
                            "ORDER BY id DESC LIMIT 1", (task,)).fetchone()
    confirmed = next((v for v in reversed(status["updates"]) if v["state"] == "confirmed"), None)
    local_only = not (status["sent_replies"] or status["updates"] or bound)
    target = {"tenant": tenant, "case_key": status["case_key"], "routing": routing,
              "configured_bridge_host": urlsplit(configured_url).netloc if configured_url else None,
              "bound_bridge_host": urlsplit(bound_url).netloc if bound_url else None,
              "configured_matches_bound": configured_url == bound_url if bound_url else None,
              "remote_record": confirmed["remote_record"] if confirmed else None}
    corrections = [json.loads(r[0]) for r in conn.execute(
        "SELECT receipt FROM task_support_crm_corrections WHERE task_id=? ORDER BY rowid DESC", (task,))]
    record = {"task_id": task, "owner": case["owner"], "card_status": case["status"], "target": target,
              "saved_fields": {k: status[k] for k in _FIELDS}, "sent_reply_count": len(status["sent_replies"]),
              "can_relink_inquiry": local_only and case["status"] not in ("done", "archived"),
              "closing_approval_id": approval[0] if approval else None,
              "last_confirmed": {"version": confirmed["version"], "operation_id": confirmed["operation_id"],
                                 "fields": confirmed["payload"], "receipt": json.loads(confirmed["receipt"])} if confirmed else None,
              "pending": [{"version": v["version"], "operation_id": v["operation_id"], "fields": v["payload"]}
                          for v in status["updates"] if v["state"] == "pending"],
              "corrections": corrections}
    record["review_id"] = review_digest([record, configured_url, bound_url])
    return record


def correct(conn, task, tenant, request, *, preview=False):
    if not isinstance(request, dict) or set(request) != {"key", "review_id", "reason", "changes"}:
        raise ValueError("Supply the reviewed snapshot ID, correction key, reason and changed fields")
    key = _identity(request["key"], "correction key")
    review_id = _identity(request["review_id"], "review ID")
    reason = kb.redact_review_value(_text(request["reason"], "correction reason", 2000))
    changes = request["changes"]
    if (not isinstance(changes, dict) or not changes
            or changes.keys() - {"summary", "estimated_human_minutes", "basis", "inquiry"}):
        raise ValueError("Choose summary, estimated_human_minutes, basis or the linked original inquiry")
    transaction = nullcontext() if preview else kb.write_txn(conn)
    with transaction:
        case = customer_case(conn, task, tenant)
        digest = review_digest([review_id, case["owner"], tenant, reason, changes])
        prior = conn.execute("SELECT request_digest,receipt FROM task_support_crm_corrections "
                             "WHERE task_id=? AND correction_key=?", (task, key)).fetchone()
        if prior:
            if prior[0] != digest:
                raise ValueError("This correction key already identifies a different change")
            return json.loads(prior[1])
        view = review(conn, task, tenant)
        if view["review_id"] != review_id:
            raise ValueError("The CRM destination, estimate, queue or receipt changed. Review the current version.")
        closed = case["status"] in ("done", "archived")
        if closed and (not kb.get_task(conn, task).completed_at or not view["closing_approval_id"] or not view["last_confirmed"]):
            raise ValueError("Post-closure corrections require the signed case and an existing confirmed CRM record")
        before = view["saved_fields"]
        after = dict(before)
        for field, limit in (("summary", 4000), ("basis", 2000)):
            if field in changes:
                after[field] = kb.redact_review_value(_text(changes[field], field, limit))
        if "estimated_human_minutes" in changes:
            after["estimate"], after["estimate_minutes"] = _estimate(changes["estimated_human_minutes"])
        if "inquiry" in changes:
            ref = changes["inquiry"]
            if not isinstance(ref, dict) or set(ref) != {"mailbox_id", "inquiry_id"}:
                raise ValueError("Identify the replacement inquiry with its mailbox and immutable message ID")
            after.update({f: _identity(ref[f], f) for f in ("mailbox_id", "inquiry_id")})
            if any(before[f] != after[f] for f in ref) and not view["can_relink_inquiry"]:
                raise ValueError("This inquiry already has a reply, bridge binding or queued operation")
        _require_source(case, after["mailbox_id"], after["inquiry_id"])
        changed = [f for f in _FIELDS if before[f] != after[f]]
        if not changed:
            raise ValueError("The submitted values already match the reviewed CRM fields")
        if preview:
            return {"task_id": task, "review_id": review_id, "preview": True, "target": view["target"], "reason": reason,
                    "before": {k: before[k] for k in changed}, "after": {k: after[k] for k in changed},
                    "would_queue_version": bool(view["sent_reply_count"]), "prior_pending_versions": [
                        entry["version"] for entry in view["pending"]]}
        conn.execute("UPDATE task_support_crm SET " + ",".join(f + "=?" for f in changed) + " WHERE task_id=?",
                     (*[after[f] for f in changed], task))
        latest = conn.execute("SELECT proof FROM task_support_replies WHERE task_id=? ORDER BY "
                              "json_extract(proof,'$.sent_at') DESC, reply_id LIMIT 1", (task,)).fetchone()
        queued = _queue(conn, _configuration(conn, task), json.loads(latest[0]), "operator_correction") if latest else None
        receipt = {"key": key, "task_id": task, "review_id": review_id, "actor": case["owner"], "recorded_at": int(time.time()),
                   "reason": reason, "target": view["target"], "closed_case_approval_id": view["closing_approval_id"] if closed else None,
                   "changed": changed, "before": {k: before[k] for k in changed}, "after": {k: after[k] for k in changed},
                   "prior_confirmed_version": (view["last_confirmed"] or {}).get("version"), "queued": queued}
        conn.execute("INSERT INTO task_support_crm_corrections(task_id,correction_key,request_digest,receipt) VALUES(?,?,?,?)",
                     (task, key, digest, json.dumps(receipt, ensure_ascii=False)))
        kb._append_event(conn, task, "support_crm_corrected", {"key": key, "changed": changed, "queued": queued})
        return receipt
