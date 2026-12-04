"""Classify a selected incoming message and keep a versioned reply draft on its personal card."""

from datetime import datetime, timezone
import json
from types import SimpleNamespace

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _integer, _text, detail, track, update
from hermes_cli.kanban_graph_sources import GRAPH
from hermes_cli.kanban_operator_review import review_digest
from hermes_cli.kanban_outlook_sources import OutlookSources, _PREFER
from hermes_cli.kanban_outlook_work import inspect_selection
from hermes_cli.kanban_passage_review import display_review, operator_terminal


def _addresses(recipients):
    return {address.strip().casefold() for recipient in recipients if isinstance(recipient, dict)
            and isinstance((person := recipient.get("emailAddress")), dict)
            and isinstance((address := person.get("address")), str) and address.strip()}


def _routing(outlook, args):
    url, _ = outlook._addresses("mail", args.mailbox_id, args.item_id)
    msg = outlook.graph._json(url + "?$select=id,changeKey,isDraft,from,toRecipients,ccRecipients,importance", prefer=_PREFER)
    if (msg.get("id") != args.item_id or msg.get("changeKey") != args.change_key or msg.get("isDraft") is not False):
        raise ValueError("Select the current revision of an incoming message")
    account = outlook.graph._json(GRAPH + "/me?$select=id,mail,userPrincipalName")
    own = {s.casefold() for s in (account.get("mail"), account.get("userPrincipalName")) if isinstance(s, str) and s}
    sender = _addresses([msg.get("from")])
    if account.get("id") != args.mailbox_id or not own or not sender or sender & own:
        raise ValueError("The selected message must be incoming mail from another sender")
    direct = bool(own & _addresses(msg.get("toRecipients") or []))
    copied = bool(own & _addresses(msg.get("ccRecipients") or []))
    return {"delivery": "direct" if direct else "cc" if copied else "group_or_other",
            "sender_importance": msg.get("importance"), "suggested_importance": {"high": 3, "low": 0}.get(msg.get("importance"), 1)}


def _latest(conn, task, owner, tenant, source_key):
    row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='personal_mail_draft' "
                       "AND json_extract(payload,'$.owner')=? AND json_extract(payload,'$.tenant')=? "
                       "AND json_extract(payload,'$.source_key')=? ORDER BY id DESC LIMIT 1",
                       (task, owner, tenant, source_key)).fetchone()
    return json.loads(row[0]) if row else None


def drafts(conn, task, tenant):
    card = detail(conn, task, tenant)
    latest = conn.execute(
        "SELECT payload FROM task_events WHERE id IN (SELECT MAX(id) FROM task_events WHERE task_id=? "
        "AND kind='personal_mail_draft' AND json_extract(payload,'$.tenant')=? AND json_extract(payload,'$.owner')=? "
        "GROUP BY json_extract(payload,'$.source_key')) ORDER BY id DESC", (task, tenant, card["owner"]),
    )
    items = []
    for row in latest:
        draft = json.loads(row[0])
        origin = draft["source"]
        attached = next((s for s in card["sources"] if s["provider"] == "outlook-mail"
                         and (s["container_id"], s["item_id"], s["action_key"]) ==
                         (origin["container_id"], origin["item_id"], origin["action_key"])), None)
        draft["local_source_status"] = ("unlinked" if not attached else "matching_recorded_revision"
                                        if attached["revision"] == origin["revision"] else "different_recorded_revision")
        items.append(draft)
    return {"task_id": task, "card_status": card["status"], "operator_review": card["operator_review"], "drafts": items}


def _save(conn, selected, args, draft, title, *, board):
    origin = selected["origin"]
    source = {"provider": "outlook-mail", "container_id": origin["mailbox_id"], "item_id": origin["item_id"],
              "revision": origin["change_key"], "action_key": "personal-reply"}
    source_key = review_digest([origin["mailbox_id"], origin["item_id"]])
    with kb.write_txn(conn):
        registration = track(conn, {"disposition": "mine", "source": source, "evidence": draft["selected_quote"],
                                    "tenant": args.tenant, "title": title, "task_id": args.task_id,
                                    "category": draft["card_category"],
                                    "importance": draft["importance"], "urgency": draft["urgency"]},
                             board=board, allow_nested=True)
        task = registration["task_id"]
        card = detail(conn, task, args.tenant)
        if registration.get("source_revision_changed") or card["status"] in ("done", "archived"):
            raise ValueError("Review the open card and its recorded Outlook source revision before changing this draft")
        latest = _latest(conn, task, card["owner"], args.tenant, source_key)
        content_digest = review_digest([task, card["owner"], args.tenant, selected["selection_id"], draft])
        if latest and latest["content_digest"] == content_digest:
            return {"task_id": task, "draft_id": latest["draft_id"], "result": "existing"}
        previous = latest["draft_id"] if latest else None
        if previous != args.replace:
            raise ValueError("Open personal-mail-drafts and select the current draft ID with --replace before revising it")
        update(conn, task, {"importance": draft["importance"], "urgency": draft["urgency"]}, args.tenant, allow_nested=True)
        digest = review_digest([previous, content_digest])
        payload = {**draft, "source": source, "source_key": source_key, "draft_id": digest, "supersedes": previous,
                   "content_digest": content_digest,
                   "owner": card["owner"], "tenant": args.tenant, "review_state": "local_draft",
                   "sent_check": "no_direct_sent_reply_observed", "checked_at": datetime.now(timezone.utc).isoformat()}
        kb._append_event(conn, task, "personal_mail_draft", payload)
        return {"task_id": task, "draft_id": digest, "result": "saved_for_review"}


def review(graph_session, connect, args):
    with operator_terminal() as ask:
        graph = graph_session()
        source = SimpleNamespace(kind="mail", tenant=args.tenant, mailbox_id=args.mailbox_id,
                                 item_id=args.item_id, change_key=args.change_key)
        selected = inspect_selection(graph, source)
        outlook = OutlookSources(graph)
        routing = _routing(outlook, args)
        board = kb.get_current_board()
        display_review({"board": board, "tenant": args.tenant, "mailbox": outlook.mailbox_id,
                        "sender": selected["sender"], "subject": selected["subject"], **routing})
        if ask("이 메일에 직접 회신한 보낸 항목 기록을 확인하려면 yes") != "yes":
            return
        if next(outlook.sent_replies(args.mailbox_id, args.item_id), None):
            display_review({"status": "direct_sent_reply_found"})
            return
        print("이 사서함에서 원문에 직접 연결된 회신을 찾지 못했습니다.")
        disposition = ask("담당 분류 (mine, unclear, other-owner, mention)")
        if disposition in ("unclear", "other-owner", "mention"):
            display_review({"result": "needs_clarification" if disposition == "unclear" else "ignored",
                            "disposition": disposition})
            return
        if disposition != "mine":
            raise ValueError("Choose an explicit ownership classification")
        passages = {0: selected["subject"] or ""}
        passages.update((p["line"], p["text"]) for p in selected["passages"])
        for number, value in passages.items():
            print(number, end=" ")
            display_review(value)
        number = int(ask("회신이 필요한 원문 줄 번호 (0=제목)"))
        quote = _text(ask("선택한 줄에서 근거 문구"), "source quote", 1500)
        if number not in passages or quote not in passages[number]:
            raise ValueError("Choose an exact quote from the displayed passage")
        intent = ask("회신 유형 (answer, request-information)")
        if intent not in ("answer", "request-information"):
            raise ValueError("Choose an answer or a request for information")
        substance = _text(ask("회신에 담을 확인된 답변" if intent == "answer" else "확인이 필요한 질문"), "reply content", 4000)
        follow_up = ask("추가할 다음 단계 (Enter=생략)")
        body = kb.redact_review_value("안녕하세요.\n\n" + substance + ("\n\n" + _text(follow_up, "next step", 1000) if follow_up else "")
                                      + "\n\n감사합니다.")
        display_review({"reply_draft": body})
        replacement = ask("대신 사용할 전체 문안 (Enter=표시한 초안 사용)")
        if replacement:
            body = kb.redact_review_value(_text(replacement, "replacement draft", 6000))
        proposed = routing["suggested_importance"]
        importance = _integer(int(ask(f"업무 중요도 0~3 (Enter={proposed})") or proposed), "importance", 0, 3)
        urgency = _integer(int(ask("업무 긴급도 0~3 (Enter=0)") or "0"), "urgency", 0, 3)
        category = ask("업무 분류 (routine, important-project, customer, Enter=routine)") or "routine"
        if category not in ("routine", "important-project", "customer"):
            raise ValueError("Choose a supported work classification")
        draft = {**routing, "kind": intent, "importance": importance, "urgency": urgency, "line": number,
                 "card_category": category, "selected_quote": quote, "body": body}
        display_review(draft)
        if ask("확인한 초안과 우선순위를 개인 업무 카드에 저장하려면 yes") != "yes":
            return
        current = inspect_selection(graph, source)
        current_lines = {p["line"]: p["text"] for p in current["passages"]}
        current_lines[0] = current["subject"] or ""
        if (current["selection_id"] != selected["selection_id"]
                or quote not in current_lines.get(number, "")
                or next(outlook.sent_replies(args.mailbox_id, args.item_id), None)):
            raise ValueError("The Outlook selection or sent reply state changed during review")
        with kb.scoped_current_board(board), connect(board=board) as conn:
            if kb.get_current_board() != board:
                raise ValueError("The selected board is no longer available")
            title = "메일 회신 · " + (selected["subject"] or "제목 없음")[:350]
            display_review(_save(conn, current, args, draft, title, board=board))
