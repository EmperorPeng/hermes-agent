"""Route an important document revision to its designated reviewer before operator sign-off."""

import json

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import CONTRACT, document_versions


DIMENSIONS = ("accuracy", "requirements", "editability", "office_compatibility", "design", "user_rework")


def producer_review(report, output):
    if not isinstance(report, dict) or report.get("output_sha256") != output["sha256"]:
        raise ValueError("Bind metadata.document.self_review to the submitted DOCX with output_sha256")
    result = {"output_sha256": output["sha256"]}
    for key in ("checks", "changes", "remaining_issues"):
        notes = report.get(key)
        if (not isinstance(notes, list) or (key == "checks" and not notes)
                or any(not isinstance(note, str) or not note.strip() for note in notes)):
            raise ValueError(f"Supply a list of observations for self_review.{key}; checks must be nonempty")
        result[key] = [kb.redact_review_value(note.strip()) for note in notes]
    return result


def assign_quality_review(conn, task_id, run_id, producer_run_id, manifest):
    reviewer = manifest["independent_reviewer"]
    producer = conn.execute(
        "SELECT profile FROM task_runs WHERE id=? AND task_id=? AND outcome='review_requested' AND claim_lock IS NOT NULL",
        (producer_run_id, task_id),
    ).fetchone()
    if producer_run_id != run_id or not producer or not producer[0]:
        raise ValueError("Important customer documents require a handoff from the producer's claimed run")
    if conn.execute("SELECT 1 FROM task_runs WHERE task_id=? AND lower(profile)=?", (task_id, reviewer)).fetchone():
        raise ValueError("The designated reviewer participated in production; use an independent reviewer")
    review_id = conn.execute("SELECT id FROM task_events WHERE task_id=? AND run_id=? AND kind='review_requested'",
                             (task_id, run_id)).fetchone()[0]
    plan_id = manifest["plan"]["task_id"]
    output = manifest["output"]
    body = (
        f"Independently review DOCX attachment {output['attachment_id']} on production card {task_id} "
        f"for review event {review_id}. Its SHA-256 is {output['sha256']}. Check the file against the "
        f"signed plan and references on {plan_id}. Use kanban document-status on the production card "
        "to identify each input and its version. Open the saved output and record what you observe. "
        "Inspect all pages of the PDF referenced by document-status if the producer supplied render evidence. "
        "Otherwise use the microsoft-office docx_render.py helper with --sha256 set to the assigned hash. "
        "Identify the rendering engine in the findings and cite the pages with issues. "
        "Use kanban_complete on this review card with metadata.document_quality containing verdict "
        "(accept or revise), output_sha256, and findings. For each of "
        + ", ".join(DIMENSIONS)
        + ", provide an object with status (pass, issue, or unassessed) and a nonempty evidence string. "
        "Request revision for unresolved issues or missing evidence. State what the producer needs to change."
    )
    quality_id = kb.create_task(conn, title=f"Review DOCX: {output['filename']}", body=body, assignee=reviewer,
                                created_by=producer[0], parents=(plan_id,), creator_task_id=task_id,
                                workspace_kind="scratch", skills=["microsoft-office"])
    binding = {"production_task_id": task_id, "review_event_id": review_id, "quality_task_id": quality_id,
               "reviewer": reviewer, "producer": producer[0], "output": output}
    kb._append_event(conn, quality_id, "document_quality_assignment", binding)
    kb._append_event(conn, task_id, "document_quality_requested", binding, run_id=run_id)


def quality_status(conn, task_id, review_id):
    rows = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id=? "
        "AND kind IN ('document_quality_requested','document_quality_decided') "
        "AND json_extract(payload,'$.review_event_id')=? ORDER BY id DESC LIMIT 1",
        (task_id, review_id),
    ).fetchone()
    if not rows:
        return None
    return json.loads(rows["payload"])


def record_quality_decision(conn, quality_id, expected_run_id, metadata):
    """Called after the completion CAS, while its claimed run is still open, in the same transaction."""
    assignment = kb._latest_event(conn, quality_id, "document_quality_assignment")
    if not assignment:
        return
    binding = json.loads(assignment["payload"])
    run = conn.execute(
        "SELECT r.profile FROM tasks t JOIN task_runs r ON r.task_id=t.id AND r.id=t.current_run_id "
        "WHERE t.id=? AND r.id=? AND r.ended_at IS NULL AND r.claim_lock IS NOT NULL",
        (quality_id, expected_run_id),
    ).fetchone()
    if not run or run[0] != binding["reviewer"]:
        raise ValueError("This decision requires the claimed run of the reviewer designated in the signed plan")
    task_id = binding["production_task_id"]
    review = conn.execute(
        "SELECT e.id, e.run_id, r.metadata FROM tasks t JOIN task_events e ON e.task_id=t.id "
        "JOIN task_runs r ON r.task_id=e.task_id AND r.id=e.run_id WHERE t.id=? AND t.status='review' "
        "AND e.kind='review_requested' ORDER BY e.id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if not review or review["id"] != binding["review_event_id"] or quality_status(conn, task_id, review["id"]) != binding:
        raise ValueError("This quality assignment is no longer the pending review of the current revision")
    report = metadata.get("document_quality") if isinstance(metadata, dict) else None
    if not isinstance(report, dict) or report.get("verdict") not in ("accept", "revise"):
        raise ValueError("Submit metadata.document_quality with verdict accept or revise")
    if report.get("output_sha256") != binding["output"]["sha256"]:
        raise ValueError("Identify the revision under review with its assigned output_sha256")
    findings = report.get("findings")
    if not isinstance(findings, dict) or set(findings) != set(DIMENSIONS):
        raise ValueError("Supply findings for " + ", ".join(DIMENSIONS))
    evidence = {}
    for dimension, finding in findings.items():
        if not isinstance(finding, dict) or finding.get("status") not in ("pass", "issue", "unassessed"):
            raise ValueError(f"Invalid assessment for {dimension}")
        note = finding.get("evidence")
        if not isinstance(note, str) or not note.strip():
            raise ValueError(f"Describe the evidence or missing check for {dimension}")
        evidence[dimension] = {"status": finding["status"], "evidence": kb.redact_review_value(note.strip())}
    accepted = report["verdict"] == "accept"
    if accepted != all(finding["status"] == "pass" for finding in evidence.values()):
        raise ValueError("Accept only when all findings pass; identify unresolved findings for a revision")
    if accepted:
        handoff = json.loads(review["metadata"])
        if document_versions(conn, task_id, handoff, CONTRACT) != handoff["document_versions"]:
            raise ValueError("Submitted files changed during the independent review")
    else:
        feedback = "\n".join(f"{dimension}: {finding['evidence']}" for dimension, finding in evidence.items()
                             if finding["status"] != "pass")
        kb.add_comment(conn, task_id, binding["reviewer"], f"Revision requested for review {review['id']}.\n{feedback}")
        if not kb.reopen_review_task(conn, task_id):
            raise ValueError("Could not return the reviewed document to its producer")
    receipt = {**binding, "reviewer_run_id": expected_run_id, "verdict": report["verdict"], "findings": evidence}
    kb._append_event(conn, task_id, "document_quality_decided", receipt, run_id=review["run_id"])
