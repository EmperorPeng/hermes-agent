"""Prepare a local draft from a selected personal commitment."""

from contextlib import ExitStack
from datetime import datetime, timezone
import json
import re
import time
from urllib.parse import quote

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import detail
from hermes_cli.kanban_document_review import PLAN_CONTRACT
from hermes_cli.kanban_document_sources import store_source_snapshot
from hermes_cli.kanban_operator_review import review_digest


_KINDS = {
    "report": ("보고서", r"reports?", ("현황과 범위", "근거와 분석", "후속 조치")),
    "proposal": ("제안서|기획서", r"proposals?|project briefs?", ("제안 목적", "요구사항과 대안", "추진 일정")),
    "minutes": ("회의록", r"meeting minutes", ("회의 개요", "확인된 논의와 결정", "담당자와 후속 조치")),
}
_EXCLUDED = re.compile(r"(?:하지\s*(?:않|말)|금지|불필요|작성\s*여부|대신|검토|검수|수신|열람|요청|부탁|"
                       r"\b(?:no|not|never|review|read|receive|request|ask|delegate|whether)\b)", re.I)


class WorkProposalChanged(ValueError):
    """The selected briefing entry is no longer eligible at its displayed revision."""


class WorkProposalExpired(ValueError):
    """The preparation deadline passed before the board write lock was acquired."""


def document_kind(title):
    if _EXCLUDED.search(title):
        return None
    matches = []
    for kind, (ko, en, _) in _KINDS.items():
        korean = rf"(?:{ko})(?:\s*초안)?(?:을|를)?\s*(?:작성|준비|제작)"
        english = rf"\b(?:draft|write|prepare|produce)\s+(?:[\w-]+\s+){{0,4}}(?:{en})\b"
        if re.search(korean, title) or re.search(english, title, re.I):
            matches.append(kind)
    return matches[0] if len(matches) == 1 else None


def _snapshot(work, kind):
    return {key: work[key] for key in ("task_id", "owner", "tenant", "due_at", "sources")} | {
        "title": kb.redact_review_value(work["title"]), "document_kind": kind}


def _previous_plan(conn, task_id, kind, proposal_id):
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='work_document_plan_created' "
        "AND (json_extract(payload,'$.document_kind')=? OR json_extract(payload,'$.proposal_id')=?) "
        "ORDER BY (json_extract(payload,'$.proposal_id')=?) DESC, id DESC LIMIT 1",
        (task_id, kind, proposal_id, proposal_id),
    ).fetchone()
    return json.loads(row[0]) if row else None


def suggestion(conn, work, tenant):
    if work["status"] in ("triage", "review", "blocked") or not work["has_source"] or "delegated" in work["flags"]:
        return None
    kind = document_kind(work["title"])
    if kind:
        snapshot = _snapshot(detail(conn, work["id"], tenant), kind)
        proposal_id = review_digest(snapshot)
        result = {"document_kind": kind, "proposal_id": proposal_id, "sections": list(_KINDS[kind][2]), "state": "suggested"}
        previous = _previous_plan(conn, work["id"], kind, proposal_id)
        if previous:
            plan = kb.get_task(conn, previous["plan_task_id"])
            if plan and plan.tenant == snapshot["tenant"]:
                result.update(state="prepared" if previous["proposal_id"] == proposal_id else "source_revised",
                              previous_plan_task_id=plan.id, previous_plan_status=plan.status)
            elif previous["proposal_id"] == proposal_id:
                result["state"] = "plan_unavailable"
        return result
    return None


def _draft(snapshot):
    blocks = [{"type": "heading", "level": 1, "text": snapshot["title"]},
              {"type": "paragraph", "text": f"담당자  {snapshot['owner']}"}]
    if snapshot["due_at"] is not None:
        due = datetime.fromtimestamp(snapshot["due_at"], timezone.utc).isoformat()
        blocks.append({"type": "paragraph", "text": f"기한  {due}"})
    blocks.append({"type": "heading", "level": 2, "text": "업무 근거"})
    for source in snapshot["sources"]:
        blocks.append({"type": "paragraph", "text": f"[{source['provider']} / {source['action_key']}] {source['evidence']}"})
    for section in _KINDS[snapshot["document_kind"]][2]:
        blocks.append({"type": "heading", "level": 2, "text": section})
        blocks.append({"type": "paragraph", "text": ""})
    return json.dumps({"blocks": blocks, "work_source": snapshot}, ensure_ascii=False, indent=2).encode("utf-8")


def review_sources(conn, plan_id, sources, tenant):
    """Compare personal work revisions visible to the current profile on this board."""
    results = []
    for source in sources:
        origin = source.get("origin") or {}
        if origin.get("provider") != "kanban-commitment":
            continue
        result = {"attachment_id": source["attachment_id"], "status": "unavailable"}
        results.append(result)
        row = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='work_document_draft_prepared' "
            "AND json_extract(payload,'$.attachment_id')=? ORDER BY id DESC LIMIT 1", (plan_id, source["attachment_id"])
        ).fetchone()
        if not row:
            continue
        receipt = json.loads(row[0])
        task_id = receipt["task_id"]
        expected = receipt["proposal_id"]
        if (receipt["sha256"] != source["sha256"] or receipt["plan_task_id"] != plan_id
                or origin.get("uri") != _source_uri(task_id, expected)):
            continue
        try:
            work = detail(conn, task_id, tenant)
        except ValueError:
            continue
        current = review_digest(_snapshot(work, receipt["document_kind"]))
        result.update(status="match" if current == expected else "changed", task_id=task_id,
                      work_status=work["status"], current_due_at=work["due_at"],
                      captured_revision=expected, current_revision=current)
    return results


def _source_uri(task_id, proposal_id):
    return f"kanban:commitments/{quote(task_id, safe='')}/{proposal_id}"


def prepare(conn, task_id, proposal_id, tenant=None, *, valid_until=None):
    with ExitStack() as cleanup, kb.write_txn(conn):
        if valid_until is not None and not 0 < valid_until - int(time.time()) <= 900:
            raise WorkProposalExpired("The signing window expired")
        work = detail(conn, task_id, tenant)
        task = kb.get_task(conn, task_id)
        if task.assignee and task.assignee != work["owner"]:
            raise WorkProposalChanged("The selected commitment has been delegated")
        kind = document_kind(work["title"])
        previous = _previous_plan(conn, task_id, kind, proposal_id)
        if previous and previous["proposal_id"] == proposal_id:
            plan = kb.get_task(conn, previous["plan_task_id"])
            if not plan or plan.tenant != task.tenant:
                raise ValueError("The recorded document plan is unavailable in this tenant")
            return {**previous, "replayed": True}
        if not kind or not work["sources"] or task.status in ("review", "archived", "done", "blocked", "triage"):
            raise WorkProposalChanged("This work is not eligible for a new draft")
        snapshot = _snapshot(work, kind)
        if review_digest(snapshot) != proposal_id:
            raise WorkProposalChanged("The work or its sources changed. Read work-brief and select the current proposal.")
        plan = kb.create_task(conn, title=snapshot["title"], assignee=work["owner"], created_by=work["owner"],
                              tenant=task.tenant, workspace_kind="scratch", skills=["microsoft-office"],
                              completion_contract=PLAN_CONTRACT,
                              body=f"Prepare a {kind} plan for personal work {task_id}. Review the attached draft "
                                   "outline and its evidence. Verify missing facts and submit the plan for signed "
                                   "review with the draft attachment as a source before starting production.")
        origin = {"provider": "kanban-commitment", "uri": _source_uri(task_id, proposal_id)}
        source = store_source_snapshot(conn, plan, f"{kind}-draft.json", _draft(snapshot), "application/json",
                                       origin, work["owner"], cleanup=cleanup)
        receipt = {"task_id": task_id, "plan_task_id": plan, "proposal_id": proposal_id,
                   "document_kind": kind, "attachment_id": source["attachment_id"], "sha256": source["sha256"]}
        if previous:
            earlier = kb.get_task(conn, previous["plan_task_id"])
            if earlier and earlier.tenant == task.tenant:
                receipt["previous_plan_task_id"] = earlier.id
        kb._append_event(conn, plan, "work_document_draft_prepared", receipt)
        kb._append_event(conn, task_id, "work_document_plan_created", receipt)
        return {**receipt, "replayed": False}
