"""Link operator questions, delivery evidence, incoming material and resumption to one case."""

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text


def _keys(values, name):
    if not isinstance(values, list) or not values:
        raise ValueError(f"Select at least one {name}")
    return list(dict.fromkeys(_identity(v, name) for v in values))


def fields(data):
    from hermes_cli.kanban_support import _instant
    import time

    kind = data["kind"]
    if kind == "missing-information":
        return {"question": kb.redact_review_value(_text(data.get("question"), "question", 1500)),
                "requested_from": kb.redact_review_value(_text(data.get("requested_from"), "requested from", 256))}
    result = {"request_key": _identity(data.get("request_key"), "information request key")}
    if kind == "resume":
        if "continue_without" in data:
            if "receipt_keys" in data:
                raise ValueError("Select the received information or record why the requirement changed")
            result["continue_without"] = kb.redact_review_value(_text(data["continue_without"], "reason to continue", 1500))
        else:
            result["receipt_keys"] = _keys(data.get("receipt_keys"), "received information key")
        return result
    observed = _instant(data.get("observed_at"))
    if observed > int(time.time()):
        raise ValueError("Record an actual past information exchange")
    result["observed_at"] = observed
    if kind == "information-delivered":
        result["reference"] = _identity(data.get("reference"), "delivery evidence reference")
    else:
        result["received_from"] = kb.redact_review_value(_text(data.get("received_from"), "information provider", 256))
        result["evidence_keys"] = _keys(data.get("evidence_keys"), "case evidence key")
    return result


def requests(entries):
    questions = {}
    for row in entries:
        kind = row["kind"]
        if kind == "reopen":
            questions.clear()
        elif kind == "missing-information" and row.get("question"):
            questions[row["key"]] = {"request_key": row["key"], "question": row["question"], "reason": row["summary"],
                                     "requested_from": row["requested_from"], "status": "ready_to_ask",
                                     "deliveries": [], "receipts": []}
        elif kind == "resolution":
            for question in questions.values():
                if question["status"] != "resumed":
                    question["status"] = "case_resolved"
        elif row.get("request_key") in questions:
            question = questions[row["request_key"]]
            if kind == "information-delivered":
                question["deliveries"].append({k: row[k] for k in ("key", "reference", "observed_at", "summary")})
                if not question["receipts"]:
                    question["status"] = "waiting_for_information"
            elif kind == "information-received":
                question["receipts"].append({k: row[k] for k in ("key", "evidence_keys", "received_from", "observed_at", "summary")})
                question["status"] = "information_received"
            elif kind == "resume":
                question.update(status="resumed", resume_key=row["key"], resume_reason=row["summary"],
                                accepted_receipts=row.get("receipt_keys", []), continue_without=row.get("continue_without"))
    return questions


def validate(payload, entries):
    kind = payload["kind"]
    if kind not in ("information-delivered", "information-received", "resume") or not payload.get("request_key"):
        return
    question = requests(entries).get(payload["request_key"])
    if not question or question["status"] in ("resumed", "case_resolved"):
        raise ValueError("Select an outstanding information request from this case and investigation episode")
    if kind == "resume":
        received = {r["key"] for r in question["receipts"]}
        if set(payload.get("receipt_keys", [])) - received:
            raise ValueError("Select receipts recorded for this specific request before resuming it")
