"""Carry selected, approved project passages through a document plan and its Word handoff."""

from contextlib import ExitStack
import hashlib
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_library import cited_files
from hermes_cli.kanban_document_review import CONTRACT, PLAN_CONTRACT, _approved_review
from hermes_cli.kanban_document_search import _paragraphs, _same_project
from hermes_cli.kanban_document_sources import require_open_plan, store_source_snapshot


PROVIDER = "kanban-project-passage"


def _resolve(conn, scope, source_task_id, approval_event_id, attachment_id, sha256, paragraph, excerpt):
    if (any(type(value) is not int or value < 1 for value in (approval_event_id, attachment_id, paragraph))
            or not isinstance(excerpt, str) or not excerpt.strip() or len(excerpt) > 240):
        raise ValueError("Select a numbered search result and an exact excerpt of up to 240 characters")
    task = kb.get_task(conn, source_task_id)
    if (not task or task.tenant != scope["tenant"] or task.completion_contract not in (CONTRACT, PLAN_CONTRACT)):
        raise ValueError("The selected document is unavailable in this project")
    row, binding, metadata = _approved_review(conn, source_task_id, task.completion_contract)
    versions = metadata["document_versions"]
    filing = versions.get("filing")
    if (not filing or any(filing[k] != value for k, value in scope.items()) or row["status"] != "done"
            or not row["handoff_digest"] or binding["approval_event_id"] != approval_event_id):
        raise ValueError("The selected approval is no longer current in this project")
    files = []
    if versions.get("output"):
        files.append((source_task_id, versions["output"]))
    plan = versions.get("plan")
    if not plan or _same_project(conn, plan, {"filing": filing}):
        files.extend(((plan or binding)["task_id"], version) for _, version in cited_files(versions))
    for owner, version in files:
        if (version["attachment_id"] != attachment_id or version["sha256"] != sha256
                or Path(version["filename"]).suffix.lower() != ".docx"):
            continue
        for number, text in _paragraphs(conn, owner, version):
            if number == paragraph:
                if excerpt not in text:
                    break
                name = " ".join(kb.redact_review_value(version["filename"]).split())
                attribution = f'{name} [approval {approval_event_id}, paragraph {paragraph}]'
                return {"scope": scope, "source_task_id": source_task_id, "review_event_id": binding["review_event_id"],
                        "approval_event_id": approval_event_id, "source_attachment_id": attachment_id,
                        "source_sha256": sha256, "paragraph": paragraph, "excerpt": excerpt, "attribution": attribution}
        break
    raise ValueError("The selected passage does not match the retained, approved Word file")


def import_citation(conn, task_id, tenant, customer, project, source_task_id, approval_event_id, attachment_id,
                    sha256, paragraph, excerpt, author):
    scope = {"tenant": tenant, "customer": customer, "project": project}
    with ExitStack() as cleanup, kb.write_txn(conn):
        require_open_plan(conn, task_id)
        target = kb.get_task(conn, task_id)
        if (target.tenant != tenant or task_id == source_task_id
                or any(not isinstance(s, str) or not s.strip() for s in (customer, project, source_task_id))
                or (target.project_id and target.project_id != project)):
            raise ValueError("Choose an open document plan in the selected tenant and project")
        prior = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='document_source_imported' "
            "AND json_extract(payload,'$.provider')=? AND (json_extract(payload,'$.citation.scope.tenant') IS NOT ? "
            "OR json_extract(payload,'$.citation.scope.customer') IS NOT ? "
            "OR json_extract(payload,'$.citation.scope.project') IS NOT ?) LIMIT 1",
            (task_id, PROVIDER, tenant, customer, project),
        ).fetchone()
        if prior:
            raise ValueError("This plan already cites a different customer project")
        citation = _resolve(conn, scope, source_task_id, approval_event_id, attachment_id, sha256, paragraph, excerpt)
        data = (citation["excerpt"] + "\n" + citation["attribution"] + "\n").encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        uri = f"kanban-passage:{approval_event_id}/{attachment_id}/{paragraph}/{digest}"
        return store_source_snapshot(conn, task_id, f"citation-{approval_event_id}-{paragraph}-{digest[:12]}.txt",
                                     data, "text/plain", {"provider": PROVIDER, "uri": uri, "citation": citation},
                                     author, cleanup=cleanup)


def citation_status(conn, citation, filing):
    scope = citation["scope"]
    if not filing or scope != {key: filing[key] for key in ("tenant", "customer", "project")}:
        return "different_project"
    try:
        observed = _resolve(conn, scope, citation["source_task_id"], citation["approval_event_id"],
                            citation["source_attachment_id"], citation["source_sha256"], citation["paragraph"],
                            citation["excerpt"])
    except (OSError, ValueError, RuntimeError):
        return "unavailable_or_changed"
    return "match" if observed == citation else "unavailable_or_changed"


def check_output(body, ns, citations):
    from hermes_cli.kanban_document_search import word_paragraphs

    needed = {(c["excerpt"].strip(), c["attribution"]) for c in citations}
    previous = ""
    for _, current in word_paragraphs(body, ns):
        for quote, attribution in tuple(needed):
            if attribution in current and (quote in previous or quote in current.replace(attribution, "", 1)):
                needed.remove((quote, attribution))
        if not needed:
            return
        previous = current
    raise ValueError("Include each approved excerpt and its attribution in the same or immediately following paragraph")
