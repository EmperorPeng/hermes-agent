"""Find signed document handoffs and their cited material within a project."""

import json

from hermes_cli.kanban_document_review import CONTRACT, PLAN_CONTRACT, _approved_review


def project_reviews(conn, tenant, customer, project):
    if not customer or not project:
        raise ValueError("Choose both a customer and a project")
    # Choose the last signed review for each card before filtering its filing. This
    # prevents a reclassified card from remaining searchable in its former project.
    rows = conn.execute(
        "SELECT t.id, t.title, t.status, t.completion_contract, a.id, a.created_at, e.id, r.metadata, "
        "json_extract(a.payload,'$.document_handoff_sha256'), r.id, r.summary "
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
    from hermes_cli.kanban_operator_review import document_handoff_digest
    for task, title, status, contract, approval, signed_at, review, metadata, digest, run_id, summary in rows:
        if digest is not None:
            observed = document_handoff_digest({"id": task, "title": title, "tenant": tenant},
                                              {"id": run_id, "summary": summary, "metadata": metadata})
            if digest != observed:
                continue
        versions = json.loads(metadata)["document_versions"]
        yield ({"task_id": task, "title": title, "card_status": status, "contract": contract,
                "filing": versions["filing"], "approval_event_id": approval, "approved_at": signed_at,
                "review_event_id": review, "handoff_integrity": "match" if digest is not None else "not_recorded"}, versions)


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


def _source_key(origin):
    if not origin:
        return None
    provider = origin.get("provider")
    fields = {"microsoft-graph": ("drive_id", "item_id"),
              "outlook": ("mailbox_id", "kind", "item_id"),
              "teams-transcript": ("user_id", "meeting_id", "transcript_id")}
    if provider in fields:
        parts = tuple(origin.get(field) for field in fields[provider])
        return (provider, *parts) if all(parts) else None
    if provider is None and isinstance(origin.get("uri"), str) and origin["uri"].startswith("file:"):
        return ("file", origin["uri"])
    return None


def _project_copies(conn, task_id, filing):
    from hermes_cli.kanban_document_copies import linked_copies
    from hermes_cli.kanban_operator_review import document_handoff_digest
    # Include prior versioned filenames when looking for documents in need of revision.
    rows = conn.execute(
        "SELECT s.id,s.payload,r.metadata,r.id,r.summary,t.title,t.tenant,json_extract(a.payload,'$.document_handoff_sha256') "
        "FROM task_events s JOIN tasks t ON t.id=s.task_id JOIN task_events a "
        "ON a.task_id=s.task_id AND a.id=json_extract(s.payload,'$.approval_event_id') "
        "AND a.kind='operator_completion_approved' JOIN task_events e ON e.task_id=a.task_id AND e.run_id=a.run_id "
        "AND e.id=json_extract(a.payload,'$.review_event') AND e.id=json_extract(s.payload,'$.review_event_id') "
        "AND e.kind='review_requested' JOIN task_runs r ON r.task_id=e.task_id AND r.id=e.run_id "
        "WHERE s.task_id=? AND s.kind='document_saved'", (task_id,),
    )
    copies = {}
    for save_id, receipt_data, metadata, run_id, summary, title, tenant, digest in rows:
        if digest and digest != document_handoff_digest({"id": task_id, "title": title, "tenant": tenant},
                                                       {"id": run_id, "summary": summary, "metadata": metadata}):
            continue
        versions = json.loads(metadata)["document_versions"]
        previous = versions.get("filing") or {}
        if any(previous.get(key) != filing[key] for key in ("customer", "project", "tenant")):
            continue
        receipt = {**json.loads(receipt_data), "save_event_id": save_id}
        if receipt["output"] == versions["output"]:
            key = _source_key({"uri": receipt["uri"]})
            if key:
                copies.setdefault(key, set()).add(versions["output"]["sha256"])
            if digest:
                for link in linked_copies(conn, task_id, receipt):
                    remote = _source_key(link["origin"])
                    if remote:
                        copies.setdefault(remote, set()).add(link["sha256"])
    return copies


def dependents(conn, task_id, tenant, attachment_id):
    row = conn.execute("SELECT completion_contract FROM tasks WHERE id=? AND tenant IS ?", (task_id, tenant)).fetchone()
    if not row or row[0] not in (PLAN_CONTRACT, CONTRACT):
        raise ValueError("Choose a signed document card in the selected tenant")
    _, binding, metadata = _approved_review(conn, task_id, row[0])
    versions = metadata["document_versions"]
    filing = versions.get("filing")
    if not filing or filing["tenant"] != tenant:
        raise ValueError("The selected review requires a signed project classification for this tenant")
    if attachment_id is None:
        output = versions["output"]
        if not output:
            raise ValueError("On a plan, select a cited source or template with --source-attachment")
        origins = _project_copies(conn, task_id, filing)
        reference = {"role": "published_output", "attachment_id": output["attachment_id"], "sha256": output["sha256"]}
    else:
        selected = next(((role, f) for role, f in cited_files(versions) if f["attachment_id"] == attachment_id), None)
        if not selected:
            raise ValueError("Select the attachment ID of a source or template from this signed review")
        role, file = selected
        key = _source_key(file.get("origin"))
        origins = {key: {file["sha256"]}} if key else {}
        reference = {"role": role, "attachment_id": attachment_id, "sha256": file["sha256"]}
        if key:
            # Expand only from a publication where this exact revision was observed at this location.
            for card, target in project_reviews(conn, tenant, filing["customer"], filing["project"]):
                if not target.get("output"):
                    continue
                copies = _project_copies(conn, card["task_id"], filing)
                if file["sha256"] in copies.get(key, ()):
                    for alias, hashes in copies.items():
                        if file["sha256"] in hashes:
                            origins.setdefault(alias, set()).add(file["sha256"])
    matches = []
    scope = {k: filing[k] for k in ("tenant", "customer", "project")}
    for card, target in project_reviews(conn, tenant, filing["customer"], filing["project"]):
        if card["task_id"] == task_id:
            continue
        inputs = []
        for role, version in cited_files(target):
            origin = version.get("origin") or {}
            key = _source_key(origin)
            if key in origins:
                inputs.append({"role": role, "attachment_id": version["attachment_id"],
                               "filename": version["filename"], "origin": origin,
                               "same_as_reference": version["sha256"] == reference["sha256"],
                               "recorded_version_match": version["sha256"] in origins[key]})
            elif origin.get("provider") == "kanban-project-passage" and card["handoff_integrity"] == "match":
                citation = origin["citation"]
                if (citation["scope"] != scope or citation["source_task_id"] != task_id or
                        citation["source_attachment_id"] != reference["attachment_id"]):
                    continue
                same_file = citation["source_sha256"] == reference["sha256"]
                inputs.append({"role": role, "attachment_id": version["attachment_id"], "filename": version["filename"],
                               "source_approval_event_id": citation["approval_event_id"], "paragraph": citation["paragraph"],
                               "same_as_reference": same_file,
                               "recorded_version_match": same_file and citation["approval_event_id"] == binding["approval_event_id"]})
        if inputs:
            matches.append({**card, "matching_inputs": inputs, "output": target["output"],
                            "input_task_id": (target.get("plan") or card)["task_id"]})
    return {**binding, "reference": reference, "traceable_origins": len(origins), "dependents": matches}
