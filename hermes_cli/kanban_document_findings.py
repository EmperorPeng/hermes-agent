"""Locate and review existing Word source material without changing the original."""

from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import PLAN_CONTRACT, _attachment_version, _read_docx, _task_directory


def paragraph_page(conn, task_id, attachment_id, start, limit, expected_sha256, excerpts):
    task = kb.get_task(conn, task_id)
    if not task or task.completion_contract != PLAN_CONTRACT:
        raise ValueError("Select a document plan and one of its attached Word sources")
    if start < 1 or not 1 <= limit <= 100:
        raise ValueError("Start at paragraph 1 or later and request between 1 and 100 paragraphs")
    version, size, data = _attachment_version(conn, _task_directory(conn, task_id), attachment_id, output=False)
    if Path(version["filename"]).suffix.lower() != ".docx" or size != len(data):
        raise ValueError("Select an intact DOCX source attachment")
    if expected_sha256 is not None and expected_sha256 != version["sha256"]:
        raise ValueError("The selected source revision changed")
    body, ns = _read_docx(data)
    entries = []
    count = 0
    for count, paragraph in enumerate(body.iter(ns + "p"), 1):
        if start <= count < start + limit:
            style = paragraph.find(ns + "pPr/" + ns + "pStyle")
            item = {"paragraph": count, "style": style.get(ns + "val") if style is not None else None}
            if excerpts:
                # Redact before truncation so partially displayed secrets are also protected.
                content = "".join(node.text or "" for node in paragraph.iter(ns + "t"))
                item["excerpt"] = kb.redact_review_value(content)[:180]
            entries.append(item)
    return {"task_id": task_id, "source": version, "paragraph_count": count, "paragraphs": entries,
            "next_start": start + limit if count >= start + limit else None}


def source_findings(spec, version, data):
    if (Path(version["filename"]).suffix.lower() != ".docx" or version["sha256"] != spec.get("source_sha256")):
        raise ValueError("Bind the findings to the exact SHA-256 of the selected DOCX source")
    body, ns = _read_docx(data)
    count = sum(1 for _ in body.iter(ns + "p"))
    findings = spec.get("findings")
    if not isinstance(findings, list) or not findings:
        raise ValueError("Supply at least one source review finding")
    accepted = []
    for number, item in enumerate(findings, 1):
        if not isinstance(item, dict) or item.get("category") not in ("accuracy", "omission", "structure", "design"):
            raise ValueError("Choose accuracy, omission, structure or design for each finding")
        paragraph = item.get("paragraph")
        if "paragraph" not in item or (paragraph is not None and (type(paragraph) is not int or not 1 <= paragraph <= count)):
            raise ValueError("Identify a source paragraph or use null for a document-wide finding")
        notes = {}
        for key in ("observation", "requested_change"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise ValueError(f"Describe the {key} for finding {number}")
            notes[key] = kb.redact_review_value(item[key].strip())
        accepted.append({"number": number, "category": item["category"], "paragraph": paragraph, **notes})
    return {"source_attachment_id": version["attachment_id"], "source_sha256": version["sha256"], "findings": accepted}


def revision_responses(report, review, output):
    if not isinstance(report, dict) or report.get("output_sha256") != output["sha256"]:
        raise ValueError("Bind the revision responses to the submitted DOCX hash")
    responses = report.get("responses")
    if not isinstance(responses, list) or len(responses) != len(review["findings"]):
        raise ValueError("Respond to each finding from the approved source review")
    decisions = {}
    for row in responses:
        if not isinstance(row, dict) or row.get("decision") not in ("applied", "retained", "unresolved"):
            raise ValueError("Each finding needs an applied, retained or unresolved decision")
        number = row.get("number")
        note = row.get("note")
        if (type(number) is not int or not 1 <= number <= len(responses) or number in decisions
                or not isinstance(note, str) or not note.strip()):
            raise ValueError("Provide a single reason or location for each numbered finding")
        decisions[number] = {"number": number, "decision": row["decision"], "note": kb.redact_review_value(note.strip())}
    return {"output_sha256": output["sha256"], "responses": [decisions[n] for n in sorted(decisions)]}
