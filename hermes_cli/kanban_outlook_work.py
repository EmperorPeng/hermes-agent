"""Identify passages in one explicitly selected Outlook item for personal commitment intake."""

import json
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text, track
from hermes_cli.kanban_graph_identity import mapped_organization, verify_organization
from hermes_cli.kanban_operator_review import review_digest
from hermes_cli.kanban_outlook_sources import OutlookSources


def inspect_selection(graph, args):
    outlook = OutlookSources(graph)
    organization = None
    if args.tenant is not None:
        organization = mapped_organization(args.tenant, "outlook_work_organizations")
        verify_organization(graph._json, organization)
    snapshot, origin = outlook.selected_snapshot(args.kind, args.mailbox_id, args.item_id, args.change_key)
    lines = [line.strip() for line in kb.redact_review_value(snapshot["body"]).splitlines() if line.strip()]
    return {"selection_id": review_digest([origin, args.tenant, organization]), "origin": origin,
            "tenant": args.tenant, "organization_id": organization,
            "subject": kb.redact_review_value(snapshot["subject"]),
            "sender": kb.redact_review_value(snapshot.get("from")), "organizer": kb.redact_review_value(snapshot.get("organizer")),
            "cancelled": snapshot.get("isCancelled"),
            "passages": [{"line": index, "text": line} for index, line in enumerate(lines, 1)]}


def read_actions(filename):
    path = Path(filename).expanduser()
    if not path.is_file():
        raise ValueError("Choose a local JSON file containing the selected Outlook actions")
    try:
        with path.open("rb") as stream:
            data = stream.read(128 * 1024 + 1)
    except OSError:
        raise ValueError("Could not read the selected actions file") from None
    if len(data) > 128 * 1024:
        raise ValueError("The selected actions file exceeds 128 KiB")
    request = json.loads(data)
    if (not isinstance(request, dict) or set(request) != {"selection_id", "actions"}
            or not isinstance(request["actions"], list) or not request["actions"]):
        raise ValueError("Supply the inspected selection_id and a nonempty actions array")
    return request


def track_actions(conn, selected, request):
    if selected["selection_id"] != request["selection_id"]:
        raise ValueError("The actions refer to a different Outlook selection or board tenant")
    origin = selected["origin"]
    provider = "outlook-mail" if origin["kind"] == "mail" else "outlook-event"
    passages = {row["line"]: row["text"] for row in selected["passages"]}
    passages[0] = selected["subject"] or ""
    planning = {"disposition", "title", "category", "task_id", "importance", "urgency",
                "due_at", "estimate_minutes", "awaiting_reply_from"}
    results, seen = [], set()
    with kb.write_txn(conn):
        for action in request["actions"]:
            if not isinstance(action, dict) or action.keys() - (planning | {"action_key", "line", "quote"}):
                raise ValueError("Each action requires its own key, source passage, quote and ownership disposition")
            key = _identity(action.get("action_key"), "action key")
            if key in seen:
                raise ValueError("Use each distinct action key only once in the submitted selection")
            seen.add(key)
            line = action.get("line")
            quote = _text(action.get("quote"), "selected source quote", 1800)
            if type(line) is not int or line not in passages or quote not in passages[line]:
                raise ValueError(f"The quote for action {key!r} does not match its selected source passage")
            source = {"provider": provider, "container_id": origin["mailbox_id"], "item_id": origin["item_id"],
                      "revision": origin["change_key"], "action_key": key}
            payload = {field: action[field] for field in planning if field in action}
            location = "subject" if line == 0 else f"body line {line}"
            payload.update(source=source, tenant=selected["tenant"], evidence=f"{location}: {quote}")
            result = track(conn, payload, allow_nested=True)
            results.append({"action_key": key, **result})
    return {"selection_id": selected["selection_id"], "actions": results}
