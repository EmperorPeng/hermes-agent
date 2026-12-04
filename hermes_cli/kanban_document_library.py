"""Find signed document handoffs and their cited material within a project."""

import json

from hermes_cli.kanban_document_review import CONTRACT, PLAN_CONTRACT


def project_reviews(conn, tenant, customer, project):
    if not customer or not project:
        raise ValueError("Choose both a customer and a project")
    # Choose the last signed review for each card before filtering its filing. This
    # prevents a reclassified card from remaining searchable in its former project.
    rows = conn.execute(
        "SELECT t.id, t.title, t.status, t.completion_contract, a.id, a.created_at, e.id, r.metadata "
        "FROM tasks t JOIN task_events a ON a.id=(SELECT MAX(id) FROM task_events "
        "WHERE task_id=t.id AND kind='operator_completion_approved') "
        "JOIN task_events e ON e.task_id=t.id AND e.kind='review_requested' AND e.run_id=a.run_id "
        "AND e.id=json_extract(a.payload,'$.review_event') "
        "JOIN task_runs r ON r.id=e.run_id AND r.task_id=t.id AND r.outcome='review_requested' "
        "WHERE t.tenant IS ? AND t.operator_review=1 AND t.completion_contract IN (?,?) "
        "AND json_extract(r.metadata,'$.document_versions.filing.customer')=? "
        "AND json_extract(r.metadata,'$.document_versions.filing.project')=? "
        "AND json_extract(r.metadata,'$.document_versions.filing.tenant') IS ? ORDER BY a.id DESC",
        (tenant, CONTRACT, PLAN_CONTRACT, customer, project, tenant),
    )
    for task, title, status, contract, approval, signed_at, review, metadata in rows:
        versions = json.loads(metadata)["document_versions"]
        yield ({"task_id": task, "title": title, "card_status": status, "contract": contract,
                "filing": versions["filing"], "approval_event_id": approval, "approved_at": signed_at,
                "review_event_id": review}, versions)


def cited_files(versions):
    for source in versions["sources"]:
        yield "source", source
    if versions.get("template"):
        yield "template", versions["template"]


def find_documents(conn, tenant, customer, project, document_type, query, limit):
    if not 1 <= limit <= 100:
        raise ValueError("Choose a result limit from 1 to 100")
    terms = query.casefold().split()
    matches = []
    for card, versions in project_reviews(conn, tenant, customer, project):
        filing = card["filing"]
        if document_type and filing["document_type"] != document_type:
            continue
        inputs = [{"role": role, "attachment_id": file["attachment_id"], "filename": file["filename"],
                   "sha256": file["sha256"], "origin": file.get("origin")} for role, file in cited_files(versions)]
        output = versions.get("output")
        searchable = [card["title"], filing["document_type"], output["filename"] if output else ""]
        for item in inputs:
            searchable.extend((item["filename"], (item["origin"] or {}).get("uri", "")))
        haystack = " ".join(searchable).casefold()
        if all(term in haystack for term in terms):
            if len(matches) == limit:
                return {"documents": matches, "has_more": True}
            matches.append({**card, "sources": inputs, "output": output,
                            "input_task_id": (versions.get("plan") or card)["task_id"]})
    return {"documents": matches, "has_more": False}
