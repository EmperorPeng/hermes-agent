"""Search signed, locally retained Word paragraphs without indexing their text on disk."""

from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_library import cited_files, project_reviews
from hermes_cli.kanban_document_review import PLAN_CONTRACT, _approved_review, _attachment_version, _read_docx, _task_directory


def word_paragraphs(body, ns):
    """Keep Word XML paragraph numbers stable while omitting deleted or directly hidden runs."""
    paragraph, run, prop = ns + "p", ns + "r", ns + "rPr"
    removed = {ns + "del", ns + "moveFrom"}
    space = {ns + "tab", ns + "br", ns + "cr"}
    paragraphs = []
    pending = [(body, False, None)]
    while pending:
        node, hidden, parts = pending.pop()
        hidden = hidden or node.tag in removed
        if node.tag == run and not hidden:
            flag = node.find(prop + "/" + ns + "vanish")
            hidden = flag is not None and flag.get(ns + "val", "1").lower() not in ("0", "false", "off")
        if node.tag == paragraph:
            parts = []
            paragraphs.append(parts)
        elif parts is not None and not hidden:
            if node.tag == ns + "t":
                parts.append(node.text or "")
            elif node.tag in space:
                parts.append(" ")
        pending.extend((child, hidden, parts) for child in reversed(node))
    for number, parts in enumerate(paragraphs, 1):
        yield number, " ".join("".join(parts).split())


def _paragraphs(conn, task_id, version):
    current, size, data = _attachment_version(conn, _task_directory(conn, task_id), version["attachment_id"], output=False)
    if (size != current["size"] or any(current[key] != version[key] for key in ("size", "sha256", "filename"))):
        raise ChangedDocument
    body, ns = _read_docx(data)
    for number, text in word_paragraphs(body, ns):
        yield number, kb.redact_review_value(text)


class ChangedDocument(ValueError):
    pass


def _passages(conn, task_id, version, terms):
    hits = []
    for number, text in _paragraphs(conn, task_id, version):
        folded = text.casefold()
        if not all(term in folded for term in terms):
            continue
        offset = max(0, folded.index(terms[0]) - 60)
        hits.append({"paragraph": number, "excerpt": text[offset:offset + 240]})
        if len(hits) == 6:
            break
    return "match", hits


def _same_project(conn, parent, card):
    try:
        row, binding, metadata = _approved_review(conn, parent["task_id"], PLAN_CONTRACT)
    except ValueError:
        return False
    filing = metadata["document_versions"].get("filing")
    return (row["status"] == "done" and row["handoff_digest"] is not None and binding == parent and filing
            and all(filing.get(k) == card["filing"][k] for k in ("tenant", "customer", "project")))


def search_body(conn, tenant, customer, project, document_type, query, limit, before=None):
    if (not isinstance(query, str) or not query.strip() or len(query) > 512 or type(limit) is not int
            or not 1 <= limit <= 100 or (before is not None and (type(before) is not int or before < 1))):
        raise ValueError("Choose a search phrase up to 512 characters, 1–100 results and a positive approval cursor")
    terms = query.casefold().split()
    from hermes_cli.kanban_document_search_index import index_reader
    excludes = index_reader(conn, tenant, customer, project, terms)
    matches, cache, skipped = [], {}, {}
    excluded = 0
    for card, versions in project_reviews(conn, tenant, customer, project):
        if (before is not None and card["approval_event_id"] >= before
                or document_type and card["filing"]["document_type"] != document_type):
            continue
        if card["handoff_integrity"] != "match" or card["card_status"] != "done":
            skipped["inactive_or_unbound_card"] = skipped.get("inactive_or_unbound_card", 0) + 1
            continue
        files = []
        if output := versions.get("output"):
            files.append(("output", card["task_id"], output))
        plan = versions.get("plan")
        if plan and not _same_project(conn, plan, card):
            skipped["unavailable_source_plan"] = skipped.get("unavailable_source_plan", 0) + 1
        else:
            source_task = plan["task_id"] if plan else card["task_id"]
            files.extend((role, source_task, version) for role, version in cited_files(versions))
        results = []
        extra = False
        for role, task_id, file in files:
            if Path(file["filename"]).suffix.lower() != ".docx":
                continue
            key = (task_id, file["attachment_id"], file["sha256"], file["filename"], file["size"])
            if key not in cache:
                approval = plan["approval_event_id"] if plan and role != "output" else card["approval_event_id"]
                if excludes(task_id, file, approval):
                    cache[key] = ("match", [])
                    excluded += 1
                    continue
                try:
                    cache[key] = _passages(conn, task_id, file, terms)
                except ChangedDocument:
                    cache[key] = ("changed", [])
                except (ValueError, OSError, RuntimeError):
                    cache[key] = ("unavailable", [])
            state, hits = cache[key]
            if state != "match":
                skipped[state] = skipped.get(state, 0) + 1
            for hit in hits:
                if len(results) >= 5:
                    extra = True
                    break
                results.append({"role": role, "attachment_task_id": task_id, "attachment_id": file["attachment_id"],
                                "filename": file["filename"], "sha256": file["sha256"], **hit})
            if extra:
                break
        if results:
            if len(matches) == limit:
                return {"documents": matches, "next_before": matches[-1]["approval_event_id"], "skipped": skipped,
                        "excluded_without_reading": excluded}
            matches.append({**card, "passages": results, "more_passages": extra})
    return {"documents": matches, "next_before": None, "skipped": skipped, "excluded_without_reading": excluded}
