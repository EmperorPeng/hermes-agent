"""Identify passages in one explicitly selected Outlook item for personal commitment intake."""

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_graph_identity import mapped_organization, verify_organization
from hermes_cli.kanban_outlook_sources import OutlookSources


def inspect_selection(graph, args):
    outlook = OutlookSources(graph)
    organization = None
    if args.tenant is not None:
        organization = mapped_organization(args.tenant, "outlook_work_organizations")
        verify_organization(graph._json, organization)
    snapshot, origin = outlook.selected_snapshot(args.kind, args.mailbox_id, args.item_id, args.change_key)
    lines = [line.strip() for line in kb.redact_review_value(snapshot["body"]).splitlines() if line.strip()]
    return {"origin": origin, "tenant": args.tenant, "organization_id": organization,
            "subject": kb.redact_review_value(snapshot["subject"]), "cancelled": snapshot.get("isCancelled"),
            "passages": [{"line": index, "text": line} for index, line in enumerate(lines, 1)]}
