"""Customer support evidence, distinct investigation approaches and escalation state."""

import json
import time
from datetime import datetime

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text, detail


SOURCES = ("microsoft", "internal", "test", "community", "customer-environment", "past-case")
DOCUMENTED_PRECEDENCE = {"microsoft": 1, "internal": 2, "test": 3}
KINDS = ("inquiry", "hypothesis", "evidence", "attempt", "missing-information", "risk",
         "resume", "resolution", "reopen", "reply-draft", "customer-reply", "field-recovery-check", "evidence-conflict",
         "case-environment", "evidence-scope", "information-delivered", "information-received", "hypothesis-assessment")


def customer_case(conn, task_id, tenant, *, writable=False):
    case = detail(conn, task_id, tenant)
    if case["category"] != "customer" or not case["operator_review"]:
        raise ValueError("Select a customer commitment with signed closure")
    if writable and case["status"] in ("done", "archived"):
        raise ValueError("This support case is closed")
    return case


def _instant(value):
    stamp = datetime.fromisoformat(_text(value, "investigation timestamp").replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Investigation timestamps require a UTC offset")
    return int(stamp.timestamp())


def _payload(data):
    if not isinstance(data, dict) or data.get("kind") not in KINDS:
        raise ValueError("Choose a supported investigation entry kind")
    kind = data["kind"]
    payload = {"kind": kind, "summary": kb.redact_review_value(_text(data.get("summary"), "summary", 4000))}
    if kind in ("case-environment", "evidence-scope"):
        from hermes_cli.kanban_evidence_applicability import metadata
        return {**payload, **metadata(data)}
    allowed = {"key", "kind", "summary"}
    if (kind in ("information-delivered", "information-received")
            or (kind == "missing-information" and ("question" in data or "requested_from" in data))
            or (kind == "resume" and "request_key" in data)):
        from hermes_cli.kanban_support_information import fields
        information = fields(data)
        allowed.update(information)
        payload.update(information)
    elif kind == "hypothesis":
        for field in ("expected_observation", "contrary_observation"):
            if field in data:
                allowed.add(field)
                payload[field] = kb.redact_review_value(_text(data[field], field, 1500))
    elif kind == "hypothesis-assessment":
        from hermes_cli.kanban_support_hypotheses import assessment_fields
        assessment = assessment_fields(data)
        allowed.update(assessment.keys() - {"recorded_by"})
        payload.update(assessment)
    elif kind == "evidence":
        allowed.update(("source_type", "reference", "claim"))
        if data.get("source_type") not in SOURCES:
            raise ValueError("Choose a supported evidence source type")
        payload.update(source_type=data["source_type"], reference=_identity(data.get("reference"), "source reference"))
        if "claim" in data:
            payload["claim"] = _identity(data["claim"], "claim key")
    elif kind == "evidence-conflict":
        from hermes_cli.kanban_support_conflicts import positions
        allowed.update(("claim", "positions"))
        payload.update(claim=_identity(data.get("claim"), "claim key"), positions=positions(data.get("positions")))
    elif kind in ("customer-reply", "field-recovery-check"):
        allowed.update(("issue_evidence_key", "reference", "observed_at"))
        observed = _instant(data.get("observed_at"))
        if observed > int(time.time()):
            raise ValueError("Supply the time of an observation already made")
        payload.update(issue_evidence_key=_identity(data.get("issue_evidence_key"), "linked service issue evidence key"),
                       reference=_identity(data.get("reference"), "local evidence reference"), observed_at=observed)
        if kind == "field-recovery-check":
            allowed.add("outcome")
            if data.get("outcome") not in ("restored", "still_affected", "inconclusive"):
                raise ValueError("Record the observed field outcome as restored, still_affected or inconclusive")
            payload["outcome"] = data["outcome"]
    elif kind == "reply-draft" and "evidence_keys" in data:
        allowed.add("evidence_keys")
        if not isinstance(data["evidence_keys"], list):
            raise ValueError("Supply the cited evidence keys as a list")
        payload["evidence_keys"] = list(dict.fromkeys(_identity(key, "evidence key") for key in data["evidence_keys"]))
    elif kind == "attempt":
        allowed.update(("method", "started_at", "ended_at"))
        method = " ".join(_identity(data.get("method"), "method key").casefold().split())
        start, end = _instant(data.get("started_at")), _instant(data.get("ended_at"))
        if not start < end <= int(time.time()):
            raise ValueError("Report a completed investigation interval with a positive duration")
        payload.update(method=method, started_at=start, ended_at=end)
    if data.keys() - allowed:
        raise ValueError("Unrecognized fields for this support entry kind")
    return payload


def record_entry(conn, task_id, tenant, data, *, learn_article=None, learn_review=None, service_issue=None,
                 verified_intake=None, allow_nested=False):
    if learn_review is None:
        payload = _payload(data)
    else:
        if not isinstance(data, dict) or set(data) != {"key", "summary"}:
            raise ValueError("Supply a local Learn review key and assessment summary")
        payload = {"kind": "learn-review", "summary": kb.redact_review_value(_text(data["summary"], "assessment", 4000)),
                   "learn_review": kb.redact_review_value(learn_review)}
    if learn_article is not None:
        if payload.get("source_type") != "microsoft" or payload["reference"] != learn_article["canonical_url"]:
            raise ValueError("The pinned Learn article must match the Microsoft evidence reference")
        payload["learn_article"] = kb.redact_review_value(learn_article)
    if service_issue is not None:
        reference = f"urn:microsoft:service-health:{service_issue['organization_id']}:{service_issue['id']}"
        if payload.get("source_type") != "customer-environment" or payload["reference"] != reference:
            raise ValueError("The support evidence must identify the observed organization and service issue")
        payload["service_health_issue"] = kb.redact_review_value(service_issue)
    if verified_intake is not None:
        if payload["kind"] != "inquiry":
            raise ValueError("Only inquiry entries may include a reviewed original message")
        payload["inquiry_intake"] = verified_intake
    key = _identity(data.get("key"), "entry key")
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    with kb.write_txn(conn, allow_nested=allow_nested):
        case = customer_case(conn, task_id, tenant)
        prior = conn.execute("SELECT id,payload FROM task_support_entries WHERE task_id=? AND entry_key=?",
                             (task_id, key)).fetchone()
        if prior:
            if prior["payload"] != encoded:
                raise ValueError("The entry key already identifies a different observation")
            return {"entry_id": prior["id"], "result": "existing"}
        if case["status"] in ("done", "archived"):
            raise ValueError("This support case is closed")
        entries = history(conn, task_id)
        if payload["kind"] == "hypothesis-assessment":
            from hermes_cli.kanban_support_hypotheses import validate as validate_assessment
            validate_assessment(payload, entries)
        if payload["kind"] in ("case-environment", "evidence-scope"):
            from hermes_cli.kanban_evidence_applicability import validate as validate_applicability
            validate_applicability(payload, entries, case["tenant"])
        from hermes_cli.kanban_support_information import validate as validate_information
        validate_information(payload, entries)
        if payload["kind"] == "evidence-conflict":
            from hermes_cli.kanban_support_conflicts import validate_evidence
            validate_evidence(payload, entries)
        if "issue_evidence_key" in payload and not any(
            row["key"] == payload["issue_evidence_key"] and row["kind"] == "evidence" and row.get("service_health_issue")
            for row in entries
        ):
            raise ValueError("Choose a service health notice already pinned to this support case")
        if learn_review is not None:
            evidence_key = learn_review["evidence_key"]
            evidence = next((row for row in entries if row["key"] == evidence_key and row["kind"] == "evidence"), None)
            citations = [row["key"] for row in entries if row["kind"] == "reply-draft"
                         and evidence_key in row.get("evidence_keys", [])]
            if (not evidence or (evidence.get("learn_article") or {}).get("revision") != learn_review["pinned_revision"]
                    or citations != learn_review["citing_drafts"]):
                raise ValueError("The evidence or its draft citations changed. Check the Learn sources again.")
        if "evidence_keys" in payload:
            available = {entry["key"] for entry in entries if entry["kind"] == "evidence"}
            if set(payload["evidence_keys"]) - available:
                raise ValueError("A cited evidence key was not recorded on this support case")
        state = investigation(entries)
        if payload["kind"] == "reopen" and state["state"] != "resolved":
            raise ValueError("Only a resolved investigation can start a new episode")
        if payload["kind"] in ("attempt", "missing-information", "risk") and state["state"] == "resolved":
            raise ValueError("Reopen the investigation before recording new investigative work")
        if payload["kind"] == "resume" and state["state"] not in ("missing-information", "risk"):
            raise ValueError("Resume an investigation that was waiting for information or risk review")
        if (payload["kind"] == "resume" and "request_key" not in payload and state.get("structured_wait")):
            raise ValueError("Select the request_key and its receipt_keys, or record why the information is no longer needed")
        row = conn.execute("INSERT INTO task_support_entries(task_id,entry_key,payload,recorded_at) VALUES(?,?,?,?)",
                           (task_id, key, encoded, int(time.time())))
        kb._append_event(conn, task_id, "support_entry_recorded", {"id": row.lastrowid, "kind": payload["kind"]})
        return {"entry_id": row.lastrowid, "result": "recorded"}


def history(conn, task_id):
    return [{"id": row["id"], "key": row["entry_key"], "recorded_at": row["recorded_at"], **json.loads(row["payload"])}
            for row in conn.execute("SELECT * FROM task_support_entries WHERE task_id=? ORDER BY id", (task_id,))]


def investigation(entries):
    state = "investigating"
    intervals, methods = [], set()
    for entry in entries:
        kind = entry["kind"]
        if kind == "reopen":
            intervals.clear()
            methods.clear()
            state = "investigating"
        elif kind == "attempt":
            intervals.append((entry["started_at"], entry["ended_at"]))
            methods.add(entry["method"])
        elif kind in ("missing-information", "risk") and not entry.get("question"):
            state = kind
        elif kind == "resume" and not entry.get("request_key"):
            state = "investigating"
        elif kind == "resolution":
            state = "resolved"
    from hermes_cli.kanban_work_history import covered_seconds
    seconds = covered_seconds(intervals)
    action = {"missing-information": "ask_for_information", "risk": "report_risk", "resolved": "record_follow_up"}.get(state)
    from hermes_cli.kanban_support_information import requests
    questions = requests(entries)
    waiting = {q["status"] for q in questions.values()} - {"resumed", "case_resolved"}
    structured_wait = bool(waiting) and state == "investigating"
    if structured_wait:
        state = "missing-information"
        if "ready_to_ask" in waiting:
            action = "ask_for_information"
        elif "information_received" in waiting:
            action = "review_received_information"
        else:
            action = "await_information"
    if not action:
        action = "report_unresolved" if seconds >= 600 and len(methods) >= 5 else "continue_investigation"
    return {"state": state, "investigation_seconds": seconds, "distinct_methods": sorted(methods), "next_action": action,
            "structured_wait": structured_wait, "information_requests": list(questions.values())}


def support_status(conn, task_id, tenant):
    case = customer_case(conn, task_id, tenant)
    entries = history(conn, task_id)
    groups = {}
    for entry in entries:
        if entry["kind"] == "evidence" and "claim" in entry:
            groups.setdefault(entry["claim"], []).append(entry)
    evidence = {claim: [{"entry_id": row["id"], "source_type": row["source_type"],
                         "documented_precedence": DOCUMENTED_PRECEDENCE.get(row["source_type"])}
                        for row in rows] for claim, rows in groups.items()}
    from hermes_cli.kanban_support_crm import crm_status
    from hermes_cli.kanban_service_health_followup import case_followups
    return {"task_id": task_id, "tenant": tenant, "card_status": case["status"], "sources": case["sources"],
            "crm": crm_status(conn, task_id, include_notice_receipts=True),
            "service_health_followup": list(case_followups(entries).values()),
            "investigation": investigation(entries), "entries": entries, "evidence_by_claim": evidence}


def closure_snapshot(conn, task_id):
    """Summarize the case for the signer and bind the full evidence to this review."""
    from hermes_cli.kanban_operator_review import review_digest
    from hermes_cli.kanban_support_crm import crm_status

    # A Windows operator can open an older board read-only before it is migrated.
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name IN ('task_support_entries','task_support_crm')")}
    entries = history(conn, task_id) if "task_support_entries" in tables else []
    crm = crm_status(conn, task_id) if "task_support_crm" in tables else None
    if not entries and crm is None:
        return None
    state = investigation(entries)
    review = {"state": state["state"], "next_action": state["next_action"],
              "investigation_seconds": state["investigation_seconds"], "method_count": len(state["distinct_methods"]),
              "entry_count": len(entries), "latest_entry": entries[-1] if entries else None,
              "history_sha256": review_digest(entries)}
    if state["information_requests"]:
        review["information_requests"] = [{"request_key": q["request_key"], "status": q["status"],
                                           "receipts": [r["key"] for r in q["receipts"]]}
                                          for q in state["information_requests"]]
    from hermes_cli.kanban_service_health_followup import case_followups
    followups = list(case_followups(entries).values())
    if followups:
        review["service_health_followup"] = followups
    if crm is not None:
        updates = crm.pop("updates")
        sent = crm.pop("sent_replies")
        confirmed = next((row for row in reversed(updates) if row["state"] == "confirmed"), None)
        review["crm"] = {**crm, "sent_reply_count": len(sent), "pending_versions": sum(
            row["state"] == "pending" for row in updates), "latest_version": updates[-1]["version"] if updates else None,
            "last_confirmed": json.loads(confirmed["receipt"]) if confirmed else None,
            "history_sha256": review_digest({"replies": sent, "updates": updates})}
    return review
