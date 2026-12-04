"""Match an operator-selected Microsoft 365 item to a signed local publication."""

import hashlib
import json
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import CONTRACT, _approved_review
from hermes_cli.kanban_document_storage import reopen_receipt
from hermes_cli.kanban_graph_identity import mapped_organization, verify_organization


def _publication(conn, task_id, tenant, event):
    row, binding, metadata = _approved_review(conn, task_id, CONTRACT)
    versions = metadata["document_versions"]
    if (row["tenant"] != tenant or row["handoff_digest"] is None or not versions.get("filing")
            or versions["filing"]["tenant"] != tenant):
        raise ValueError("Choose a signed project document in this tenant")
    saved = conn.execute("SELECT payload FROM task_events WHERE id=? AND task_id=? AND kind='document_saved'",
                         (event, task_id)).fetchone()
    if not saved:
        raise ValueError("Select the publication's recorded save event")
    receipt = {**json.loads(saved[0]), "save_event_id": event}
    if receipt.get("filing") != versions["filing"]:
        raise ValueError("The save event belongs to a different project classification")
    review = {**binding, "saved_copies": [receipt], "files": [{"role": "output", "expected": versions["output"]}]}
    if reopen_receipt(review, event)["status"] != "match":
        raise ValueError("The current local copy must match the approved output")
    return receipt


def link_copy(conn, graph, task_id, tenant, event, drive, item, etag, author):
    if not etag:
        raise ValueError("Select the exact eTag from the drive search")
    receipt = _publication(conn, task_id, tenant, event)
    organization = mapped_organization(tenant, "document_copy_organizations")
    verify_organization(graph._json, organization)
    name, data, _, origin = graph.selected_file(drive, item, etag)
    output = receipt["output"]
    if (Path(name).suffix.lower() != ".docx" or len(data) != output["size"]
            or hashlib.sha256(data).hexdigest() != output["sha256"]):
        raise ValueError("The selected Microsoft 365 item is not the saved DOCX revision")
    match = {"save_event_id": event, "approval_event_id": receipt["approval_event_id"],
             "review_event_id": receipt["review_event_id"], "local_uri": receipt["uri"],
             "sha256": output["sha256"], "size": output["size"], "organization_id": organization,
             "filename": name, "origin": origin}
    with kb.write_txn(conn):
        if _publication(conn, task_id, tenant, event) != receipt:
            raise ValueError("The local publication changed while comparing the Microsoft 365 item")
        for previous in linked_copies(conn, task_id, receipt):
            if previous["origin"] == origin and previous["organization_id"] == organization:
                return {**previous, "replayed": True}
        kb._append_event(conn, task_id, "document_drive_copy_linked", {**match, "author": author})
        event_id, at = conn.execute("SELECT id,created_at FROM task_events WHERE id=last_insert_rowid()").fetchone()
        return {**match, "author": author, "link_event_id": event_id, "linked_at": at, "replayed": False}


def linked_copies(conn, task_id, receipt):
    rows = conn.execute(
        "SELECT id,payload,created_at FROM task_events WHERE task_id=? AND kind='document_drive_copy_linked' "
        "AND json_extract(payload,'$.save_event_id')=? ORDER BY id", (task_id, receipt["save_event_id"]),
    )
    for event, raw, at in rows:
        record = json.loads(raw)
        if (record["approval_event_id"] == receipt["approval_event_id"] and record["review_event_id"] == receipt["review_event_id"]
                and record["local_uri"] == receipt["uri"] and record["sha256"] == receipt["output"]["sha256"]
                and record["size"] == receipt["output"]["size"]):
            yield {**record, "link_event_id": event, "linked_at": at}


def check_linked_copies(graph, tenant, links):
    organization = mapped_organization(tenant, "document_copy_organizations")
    verify_organization(graph._json, organization)
    for link in links:
        if link["organization_id"] != organization:
            link["current_revision"] = {"status": "outside_organization"}
        else:
            link["current_revision"] = graph.compare_source(link)
