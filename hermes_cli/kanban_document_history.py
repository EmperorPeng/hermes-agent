"""Track explicitly designated DOCX drafts and the review events for a production card."""

import json

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import CONTRACT, _attachment_version, _task_directory


def _production_card(conn, task_id):
    task = kb.get_task(conn, task_id)
    if not task or task.completion_contract != CONTRACT:
        raise ValueError("Choose a DOCX production card")
    return task


def record_draft(conn, task_id, attachment_id):
    with kb.write_txn(conn):
        task = _production_card(conn, task_id)
        if task.status in ("done", "archived", "review"):
            raise ValueError("Record a draft before submitting the card for review")
        version, size, _ = _attachment_version(conn, _task_directory(conn, task_id), attachment_id, output=True)
        if size != version["size"]:
            raise ValueError("The attached draft differs from its stored size")
        previous = conn.execute(
            "SELECT id FROM task_events WHERE task_id=? AND kind='document_draft_recorded' "
            "AND json_extract(payload,'$.attachment_id')=? AND json_extract(payload,'$.sha256')=?",
            (task_id, attachment_id, version["sha256"]),
        ).fetchone()
        if previous:
            event_id = previous[0]
        else:
            kb._append_event(conn, task_id, "document_draft_recorded", version)
            event_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        return {"task_id": task_id, "draft_event_id": event_id, "output": version}


def history(conn, task_id):
    _production_card(conn, task_id)
    versions = []
    reviews = {}
    rows = conn.execute(
        "SELECT e.id, e.kind, e.created_at, e.payload, e.run_id, r.metadata FROM task_events e "
        "LEFT JOIN task_runs r ON e.kind='review_requested' AND r.task_id=e.task_id AND r.id=e.run_id "
        "WHERE e.task_id=? AND e.kind IN ('document_draft_recorded','review_requested',"
        "'document_quality_decided','operator_completion_approved','document_saved') ORDER BY e.id", (task_id,),
    )
    for event, kind, created, payload, run, metadata in rows:
        if kind == "document_draft_recorded":
            versions.append({"stage": "draft", "event_id": event, "created_at": created,
                             "output": json.loads(payload)})
        elif kind == "review_requested":
            manifest = json.loads(metadata or "{}").get("document_versions") or {}
            output = manifest.get("output")
            if output:
                reviews[event] = (run, output)
                versions.append({"stage": "review", "event_id": event, "created_at": created, "output": output,
                                 **({"self_review": manifest["self_review"]} if "self_review" in manifest else {})})
        elif kind == "document_quality_decided":
            receipt = json.loads(payload)
            review_id = receipt["review_event_id"]
            if review_id in reviews and reviews[review_id][0] == run:
                versions.append({"stage": "independent_review", "event_id": event, "created_at": created,
                                 "review_event_id": review_id, "verdict": receipt["verdict"],
                                 "findings": receipt["findings"], "quality_task_id": receipt["quality_task_id"]})
        elif kind == "operator_completion_approved":
            review_id = json.loads(payload or "{}").get("review_event")
            review = reviews.get(review_id)
            if review and review[0] == run:
                versions.append({"stage": "final", "event_id": event, "created_at": created,
                                 "review_event_id": review_id, "output": review[1]})
        elif kind == "document_saved":
            receipt = json.loads(payload)
            versions.append({"stage": "saved", "event_id": event, "created_at": created, "receipt": receipt})
    return {"task_id": task_id, "history": versions}
