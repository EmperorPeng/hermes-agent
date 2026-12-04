"""Propose local planning changes from a newly observed Microsoft task revision."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import correct_source, detail, update
from hermes_cli.kanban_db_connect import _main_db_file
from hermes_cli.kanban_operator_review import review_digest
from hermes_cli.kanban_work_sources import tracked_sources


def _deadline(provider, observed):
    if not observed.get("due_reported"):
        return {"state": "not_reported"}
    value = observed["due_at" if provider == "microsoft-planner" else "dueDateTime"]
    if value is None:
        return {"state": "known", "value": None}
    try:
        zone = None
        if provider == "microsoft-todo":
            zone = value["timeZone"]
            value = value["dateTime"]
        if not isinstance(value, str) or "T" not in value:
            raise ValueError
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.utcoffset() is None:
            if not isinstance(zone, str) or not zone:
                raise ValueError
            # Only offer a wall-clock time if it identifies exactly one UTC instant.
            tz = ZoneInfo({"Korea Standard Time": "Asia/Seoul"}.get(zone, zone))
            candidates = {stamp.replace(tzinfo=tz, fold=fold).astimezone(UTC) for fold in (0, 1)}
            valid = [instant for instant in candidates if instant.astimezone(tz).replace(tzinfo=None) == stamp]
            if len(valid) != 1:
                raise ValueError
            stamp = valid[0]
        return {"state": "known", "value": stamp.astimezone(UTC).replace(microsecond=0).isoformat()}
    except (KeyError, TypeError, ValueError, OSError, OverflowError, ZoneInfoNotFoundError):
        return {"state": "needs_time_review"}


def card_for_comparison(conn, task_id, tenant):
    return {**detail(conn, task_id, tenant), "board_file": _main_db_file(conn)}


def proposal(case, check):
    if check["state"] not in ("changed", "unchanged", "unversioned") or case["status"] in ("done", "archived"):
        return None
    observed = check["observed"]
    local_due = datetime.fromtimestamp(case["due_at"], UTC).isoformat() if case["due_at"] is not None else None
    deadline = _deadline(check["provider"], observed)
    fields = [] if check["state"] == "unchanged" else ["source_revision"]
    if deadline["state"] == "known" and deadline["value"] != local_due:
        fields.append("due_at")
    progress_field = "percent_complete" if check["provider"] == "microsoft-planner" else "status"
    comparison = {"due_at": {"card": local_due, "source": deadline},
                  "progress": {"card_status": case["status"], progress_field: observed.get(progress_field),
                               "requires_signed_closure": bool(case["operator_review"])}}
    identity = {key: check[key] for key in ("provider", "container_id", "item_id", "action_key", "revision")}
    retained = next((source for source in case["sources"] if all(source[k] == v for k, v in identity.items())), None)
    if retained is None:
        return None
    version = review_digest([case["board_file"], case["owner"], case["tenant"], case["task_id"],
                             retained, check["observed_revision"], observed, comparison, fields])
    return {"id": version if fields else None, "comparison": comparison, "available_fields": fields}


def apply(conn, task_id, tenant, check, proposal_id, fields):
    """Bind every local change to the displayed source, baseline and card under one write lock."""
    selected = set(fields)
    with kb.write_txn(conn):
        case = card_for_comparison(conn, task_id, tenant)
        identities = tracked_sources(conn, case)
        if not any(all(check[key] == value for key, value in item.items()) for item in identities):
            raise ValueError("The source binding changed. Check the card's sources again.")
        offer = proposal(case, check)
        if not offer or offer["id"] != proposal_id or not selected or selected.difference(offer["available_fields"]):
            raise ValueError("The proposal or selected fields no longer match. Check the card's sources again.")
        if "due_at" in selected:
            deadline = offer["comparison"]["due_at"]["source"]["value"]
            update(conn, task_id, {"due_at": deadline}, tenant, allow_nested=True)
        if "source_revision" in selected:
            source = {key: check[key] for key in ("provider", "container_id", "item_id", "action_key")}
            source["revision"] = check["observed_revision"]
            correct_source(conn, task_id, {"source": source, "expected_revision": check["revision"],
                                          "reason": "Operator accepted the observed Microsoft task revision."},
                           tenant, allow_nested=True)
        receipt = {"proposal_id": proposal_id, "fields": sorted(selected),
                   "source": {key: check[key] for key in ("provider", "container_id", "item_id", "action_key", "revision")},
                   "observed_revision": check["observed_revision"], "observed": kb.redact_review_value(check["observed"]),
                   "comparison": offer["comparison"]}
        kb._append_event(conn, task_id, "work_source_applied", receipt)
        return receipt
