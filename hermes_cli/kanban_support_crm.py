"""Generate CRM upserts from confirmed sent replies and case-level human effort estimates."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import uuid

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text
from hermes_cli.kanban_support import customer_case


def _estimate(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Supply estimated human work in minutes") from None
    if not number.is_finite() or number < 0 or number > 2**31 - 1:
        raise ValueError("Expected nonnegative human effort within the CRM minute field range")
    minutes = max(30, int(number.to_integral_value(rounding=ROUND_HALF_UP)))
    if number and number.as_tuple().exponent < -100:
        raise ValueError("Supply the estimate with at most 100 decimal places")
    digits = format(number, "f").rstrip("0").rstrip(".") if number and number.as_tuple().exponent < 0 else str(int(number))
    return digits, minutes


def _configuration(conn, task_id):
    row = conn.execute("SELECT * FROM task_support_crm WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        raise ValueError("Configure the support inquiry and human effort estimate first")
    return dict(row)


def _queue(conn, config, reply, reason):
    task_id = config["task_id"]
    version = conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM task_support_crm_updates WHERE task_id=?",
                           (task_id,)).fetchone()[0]
    payload = {key: config[key] for key in ("case_key", "summary", "estimate", "estimate_minutes", "basis")}
    payload.update(version=version, sent_reply=reply, reason=reason)
    operation = uuid.uuid4().hex
    conn.execute("INSERT INTO task_support_crm_updates(task_id,version,operation_id,payload,state) "
                 "VALUES (?,?,?,?,'pending')", (task_id, version, operation, json.dumps(payload, ensure_ascii=False)))
    kb._append_event(conn, task_id, "support_crm_pending", {"version": version, "operation_id": operation})
    return {"state": "pending", "version": version, "operation_id": operation}


def _require_source(case, mailbox, inquiry):
    if not any(source["provider"] == "outlook-mail" and source["container_id"] == mailbox
               and source["item_id"] == inquiry for source in case["sources"]):
        raise ValueError("The original Outlook inquiry must be linked to this customer task")


def configure(conn, task_id, tenant, data):
    if not isinstance(data, dict) or set(data) != {"mailbox_id", "inquiry_id", "estimated_human_minutes", "basis", "summary"}:
        raise ValueError("Supply mailbox_id, inquiry_id, estimated_human_minutes, basis and summary")
    mailbox = _identity(data["mailbox_id"], "mailbox ID")
    inquiry = _identity(data["inquiry_id"], "original inquiry ID")
    estimate, minutes = _estimate(data["estimated_human_minutes"])
    basis = kb.redact_review_value(_text(data["basis"], "estimate basis", 2000))
    summary = kb.redact_review_value(_text(data["summary"], "case summary", 4000))
    with kb.write_txn(conn):
        case = customer_case(conn, task_id, tenant, writable=True)
        _require_source(case, mailbox, inquiry)
        old = conn.execute("SELECT * FROM task_support_crm WHERE task_id=?", (task_id,)).fetchone()
        if old and (old["mailbox_id"], old["inquiry_id"]) != (mailbox, inquiry):
            raise ValueError("This CRM case already tracks a different inquiry")
        if not old:
            conn.execute("INSERT INTO task_support_crm VALUES (?,?,?,?,?,?,?,?)",
                         (task_id, uuid.uuid4().hex, mailbox, inquiry, estimate, minutes, basis, summary))
            kb._append_event(conn, task_id, "support_estimate_configured", {"estimate_minutes": minutes})
        elif (old["estimate"], old["basis"], old["summary"]) != (estimate, basis, summary):
            conn.execute("UPDATE task_support_crm SET estimate=?,estimate_minutes=?,basis=?,summary=? WHERE task_id=?",
                         (estimate, minutes, basis, summary, task_id))
            kb._append_event(conn, task_id, "support_estimate_changed", {"estimate_minutes": minutes})
            latest = conn.execute("SELECT proof FROM task_support_replies WHERE task_id=? "
                                  "ORDER BY json_extract(proof,'$.sent_at') DESC, reply_id LIMIT 1", (task_id,)).fetchone()
            if latest:
                _queue(conn, _configuration(conn, task_id), json.loads(latest[0]), "case_updated")
        return crm_status(conn, task_id)


def accept_reply(conn, task_id, tenant, proof):
    with kb.write_txn(conn):
        case = customer_case(conn, task_id, tenant)
        config = _configuration(conn, task_id)
        if (config["mailbox_id"], config["inquiry_id"]) != (proof["mailbox_id"], proof["inquiry_id"]):
            raise ValueError("The sent reply and tracked inquiry disagree")
        _require_source(case, config["mailbox_id"], config["inquiry_id"])
        old = conn.execute("SELECT task_id FROM task_support_replies WHERE mailbox_id=? AND reply_id=?",
                           (proof["mailbox_id"], proof["reply_id"])).fetchone()
        if old:
            if old[0] != task_id:
                raise ValueError("This sent reply is already assigned to another support case")
            return {"state": "already_recorded", "reply_id": proof["reply_id"]}
        if case["status"] in ("done", "archived"):
            raise ValueError("This support case is closed")
        conn.execute("INSERT INTO task_support_replies VALUES (?,?,?,?)",
                     (task_id, proof["mailbox_id"], proof["reply_id"], json.dumps(proof)))
        return _queue(conn, config, proof, "reply_sent")


def crm_status(conn, task_id, *, include_notice_receipts=False):
    config = conn.execute("SELECT * FROM task_support_crm WHERE task_id=?", (task_id,)).fetchone()
    if not config:
        return None
    updates = [dict(row) for row in conn.execute("SELECT version,operation_id,state,remote_record,receipt,payload "
               "FROM task_support_crm_updates WHERE task_id=? ORDER BY version", (task_id,))]
    from hermes_cli.kanban_crm_notices import receipt_counts

    notices = receipt_counts([update["operation_id"] for update in updates]) if include_notice_receipts else {}
    for update in updates:
        update["payload"] = json.loads(update["payload"])
        if update["operation_id"] in notices:
            update["notification_receipts"] = notices[update["operation_id"]]
    replies = [json.loads(row[0]) for row in conn.execute(
        "SELECT proof FROM task_support_replies WHERE task_id=? ORDER BY mailbox_id,reply_id", (task_id,))]
    return {**dict(config), "updates": updates, "sent_replies": replies,
            "state": updates[-1]["state"] if updates else "awaiting_sent_reply"}
