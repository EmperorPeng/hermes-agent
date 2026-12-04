"""Review the customer's stated intent, symptoms, service and requirements against one incoming mail revision."""

import re
from types import SimpleNamespace

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _text
from hermes_cli.kanban_operator_review import review_digest
from hermes_cli.kanban_outlook_sources import OutlookSources
from hermes_cli.kanban_outlook_work import inspect_selection
from hermes_cli.kanban_passage_review import display_review, operator_terminal
from hermes_cli.kanban_personal_mail import _routing
from hermes_cli.kanban_support import customer_case, history, record_entry


FIELDS = {"intent": ("문의 목적", "요청 목적", "intent", "goal"),
          "symptoms": ("증상", "오류", "symptom", "symptoms", "error"),
          "service": ("서비스", "제품", "service", "product"),
          "requirements": ("기술 요구사항", "요구사항", "requirements", "technical requirements")}


def _recorded(case, origin):
    refs = [s for s in case["sources"] if s["provider"] == "outlook-mail" and
            (s["container_id"], s["item_id"]) == (origin["mailbox_id"], origin["item_id"])]
    if any(s["revision"] == origin["change_key"] for s in refs):
        return "matching_recorded_revision"
    return "different_recorded_revision" if refs else "unlinked"


def case_intakes(case, episode):
    result = []
    for row in episode:
        intake = row.get("inquiry_intake")
        if intake:
            result.append({"entry_key": row["key"], **intake, "recorded_at": row["recorded_at"],
                           "local_source_status": _recorded(case, intake["origin"])})
    return result


def _select(ask, selected):
    lines = {0: selected["subject"] or ""}
    lines.update((p["line"], p["text"]) for p in selected["passages"])
    for number, line in lines.items():
        print(number, end=" ")
        display_review(line)
    result = {}
    for field, labels in FIELDS.items():
        suggestions = [number for number, line in lines.items()
                       if re.match(r"^\s*(?:" + "|".join(map(re.escape, labels)) + r")\s*[:：]", line, re.I)]
        display_review({"field": field, "labeled_lines": suggestions})
        choice = ask(f"{labels[0]}의 원문 줄 번호 (여러 개는 쉼표 구분, Enter=미확인)")
        facts = []
        if choice:
            for number in dict.fromkeys(int(part.strip()) for part in choice.split(",")):
                if number not in lines:
                    raise ValueError("Select a displayed line or leave the field unconfirmed")
                quote = _text(ask(f"{number}번 줄 인용 (Enter=줄 전체)") or lines[number], "source quote", 1000)
                if quote not in lines[number]:
                    raise ValueError("The quote must match the selected source line")
                facts.append({"line": number, "quote": quote})
        result[field] = facts
    if not any(result.values()):
        raise ValueError("Select at least one supported intake field")
    return result


def review(graph_session, connect, args):
    source = SimpleNamespace(kind="mail", mailbox_id=args.mailbox_id, item_id=args.item_id,
                             tenant=args.tenant, change_key=args.change_key)
    source_fields = {"mailbox_id": source.mailbox_id, "item_id": source.item_id, "change_key": source.change_key}
    board = kb.get_current_board()
    with operator_terminal() as ask:
        with connect(board=board) as conn:
            case = customer_case(conn, args.task_id, args.tenant, writable=True)
            if _recorded(case, source_fields) != "matching_recorded_revision":
                raise ValueError("Select an incoming message revision already linked to this customer card")
            initial = history(conn, args.task_id)
            previous = _latest(initial, source_fields)
            episode_key = next((e["key"] for e in reversed(initial) if e["kind"] == "reopen"), None)
        graph = graph_session()
        selected = inspect_selection(graph, source)
        _routing(OutlookSources(graph), source)
        display_review({"task_id": args.task_id, "board": board, "tenant": args.tenant,
                        "mailbox_id": source.mailbox_id, "sender": selected["sender"], "subject": selected["subject"],
                        "previous_intake": previous["key"] if previous else None})
        facts = _select(ask, selected)
        display_review({"selected": facts, "unconfirmed": [f for f, quotes in facts.items() if not quotes]})
        if ask("원문에서 확인한 이 항목들을 고객 문의 접수로 기록하려면 yes") != "yes":
            return
        current = inspect_selection(graph, source)
        lines = {0: current["subject"] or "", **{p["line"]: p["text"] for p in current["passages"]}}
        if current["selection_id"] != selected["selection_id"] or any(
            q["quote"] not in lines.get(q["line"], "") for quotes in facts.values() for q in quotes
        ):
            raise ValueError("The reviewed inquiry changed; inspect its current revision")
        with connect(board=board) as conn, kb.write_txn(conn):
            case = customer_case(conn, args.task_id, args.tenant, writable=True)
            if _recorded(case, source_fields) != "matching_recorded_revision":
                raise ValueError("The case's linked inquiry was changed during review")
            entries = history(conn, args.task_id)
            latest = _latest(entries, source_fields)
            episode = next((e["key"] for e in reversed(entries) if e["kind"] == "reopen"), None)
            if episode != episode_key:
                raise ValueError("The investigation episode changed during intake")
            digest = review_digest([args.task_id, current["selection_id"], facts])
            if latest and latest["inquiry_intake"]["content_digest"] == digest:
                display_review({"result": "existing", "entry_key": latest["key"]})
                return
            if (latest or {}).get("key") != (previous or {}).get("key"):
                raise ValueError("The case intake was revised during review")
            key = "inquiry-" + review_digest([digest, episode, (latest or {}).get("key")])
            intake = {"origin": source_fields, "organization_id": current["organization_id"], "fields": facts,
                      "unconfirmed": [f for f, quotes in facts.items() if not quotes], "content_digest": digest,
                      "recorded_by": case["owner"], "replaces": (latest or {}).get("key")}
            summary = next(q["quote"] for quotes in facts.values() for q in quotes)
            receipt = record_entry(conn, args.task_id, args.tenant, {"kind": "inquiry", "key": key, "summary": summary},
                                   verified_intake=intake, allow_nested=True)
            display_review({**receipt, "entry_key": key})


def _latest(entries, origin):
    for entry in reversed(entries):
        if entry["kind"] == "reopen":
            break
        intake = entry.get("inquiry_intake")
        if intake and all(intake["origin"][f] == origin[f] for f in ("mailbox_id", "item_id")):
            return entry
    return None
