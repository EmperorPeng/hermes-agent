"""Identify passages in one explicitly selected Outlook item for personal commitment intake."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text, track
from hermes_cli.kanban_graph_identity import mapped_organization, verify_organization
from hermes_cli.kanban_operator_review import review_digest
from hermes_cli.kanban_outlook_sources import OutlookSources


def _organization(graph, tenant):
    if tenant is None:
        return None
    organization = mapped_organization(tenant, "outlook_work_organizations")
    verify_organization(graph._json, organization)
    return organization


def inspect_selection(graph, args):
    organization = _organization(graph, args.tenant)
    outlook = OutlookSources(graph)
    snapshot, origin = outlook.selected_snapshot(args.kind, args.mailbox_id, args.item_id, args.change_key)
    lines = [line.strip() for line in kb.redact_review_value(snapshot["body"]).splitlines() if line.strip()]
    return {"selection_id": review_digest([origin, args.tenant, organization]), "origin": origin,
            "tenant": args.tenant, "organization_id": organization,
            "subject": kb.redact_review_value(snapshot["subject"]),
            "sender": kb.redact_review_value(snapshot.get("from")), "organizer": kb.redact_review_value(snapshot.get("organizer")),
            "cancelled": snapshot.get("isCancelled"),
            "passages": [{"line": index, "text": line} for index, line in enumerate(lines, 1)]}


def read_actions(filename):
    path = Path(filename).expanduser()
    if not path.is_file():
        raise ValueError("Choose a local JSON file containing the selected Outlook actions")
    try:
        with path.open("rb") as stream:
            data = stream.read(128 * 1024 + 1)
    except OSError:
        raise ValueError("Could not read the selected actions file") from None
    if len(data) > 128 * 1024:
        raise ValueError("The selected actions file exceeds 128 KiB")
    request = json.loads(data)
    if (not isinstance(request, dict) or set(request) != {"selection_id", "actions"}
            or not isinstance(request["actions"], list) or not request["actions"]):
        raise ValueError("Supply the inspected selection_id and a nonempty actions array")
    return request


def track_actions(conn, selected, request, *, board=None):
    if selected["selection_id"] != request["selection_id"]:
        raise ValueError("The actions refer to a different Outlook selection or board tenant")
    origin = selected["origin"]
    provider = "outlook-mail" if origin["kind"] == "mail" else "outlook-event"
    passages = {row["line"]: row["text"] for row in selected["passages"]}
    passages[0] = selected["subject"] or ""
    planning = {"disposition", "title", "category", "task_id", "importance", "urgency",
                "due_at", "estimate_minutes", "awaiting_reply_from"}
    results, seen = [], set()
    with kb.write_txn(conn):
        for action in request["actions"]:
            if not isinstance(action, dict) or action.keys() - (planning | {"action_key", "line", "quote"}):
                raise ValueError("Each action requires its own key, source passage, quote and ownership disposition")
            key = _identity(action.get("action_key"), "action key")
            if key in seen:
                raise ValueError("Use each distinct action key only once in the submitted selection")
            seen.add(key)
            line = action.get("line")
            quote = _text(action.get("quote"), "selected source quote", 1800)
            if type(line) is not int or line not in passages or quote not in passages[line]:
                raise ValueError(f"The quote for action {key!r} does not match its selected source passage")
            source = {"provider": provider, "container_id": origin["mailbox_id"], "item_id": origin["item_id"],
                      "revision": origin["change_key"], "action_key": key}
            payload = {field: action[field] for field in planning if field in action}
            location = "subject" if line == 0 else f"body line {line}"
            payload.update(source=source, tenant=selected["tenant"], evidence=f"{location}: {quote}")
            result = track(conn, payload, board=board, allow_nested=True)
            results.append({"action_key": key, **result})
    return {"selection_id": selected["selection_id"], "actions": results}


def _display(value):
    # Outlook text is untrusted. Keep controls in source material out of the terminal.
    rendered = json.dumps(value, ensure_ascii=False)
    print("".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in rendered))


def _choose_actions(ask, selected):
    _display({key: selected[key] for key in ("subject", "sender", "organizer", "cancelled")})
    passages = {0: selected["subject"] or ""}
    passages.update((row["line"], row["text"]) for row in selected["passages"])
    for line, text in passages.items():
        print(line, end=" ")
        _display(text)
    actions = []
    while True:
        entry = ask("약속이 있는 줄 번호 (0=제목, Enter=선택 마침)")
        if not entry:
            return actions
        line = int(entry)
        if line not in passages:
            raise ValueError("표시된 줄 번호를 선택하세요.")
        quote = ask("선택한 줄의 근거 문구 (Enter=줄 전체)") or passages[line]
        if not quote or quote not in passages[line]:
            raise ValueError("선택한 줄에서 일치하는 문구를 입력하세요.")
        action = {"line": line, "quote": quote, "action_key": ask("이 약속의 고유 키"),
                  "disposition": ask("담당 판단 (mine, unclear, mention, other-owner)")}
        if action["disposition"] not in ("mine", "unclear", "mention", "other-owner"):
            raise ValueError("표시된 담당 판단 중 하나를 입력하세요.")
        if action["disposition"] == "mine":
            link = ask("연결할 기존 개인 업무 ID (Enter=새 업무)")
            if link:
                action["task_id"] = link
            else:
                action["title"] = ask("새 업무 제목")
            action["category"] = ask("분류 (routine, customer, important-project, Enter=routine)") or "routine"
        actions.append(action)


def review_in_terminal(graph_session, connect, kind, tenant):
    if not sys.stdout.isatty():
        raise ValueError("Open Outlook review in a local interactive terminal")
    # stdin belongs exclusively to the delegated token provider. Operator input uses the terminal.
    try:
        terminal = (open("CONIN$", encoding="utf-8") if os.name == "nt"
                    else open("/dev/tty", encoding=sys.stdout.encoding or "utf-8"))
    except OSError:
        raise ValueError("Open Outlook review in a local interactive terminal") from None
    with terminal:
        def ask(label):
            print(f"{label}: ", end="", flush=True)
            answer = terminal.readline()
            if not answer:
                raise ValueError("입력이 종료되었습니다.")
            return answer.strip()

        graph = graph_session()
        organization = _organization(graph, tenant)
        outlook = OutlookSources(graph, show_account=True)
        board = kb.get_current_board()
        _display({"board": board, "tenant": tenant, "organization": organization, "mailbox_id": outlook.mailbox_id,
                  "account": outlook.account.get("userPrincipalName"), "name": outlook.account.get("displayName")})
        if ask("이 계정으로 검색하려면 yes") != "yes":
            return
        if kind == "mail":
            found = outlook.find_mail(ask("메일 검색어"), 30)
        else:
            start, end = ask("시작 시각 (UTC 오프셋 포함)"), ask("종료 시각 (UTC 오프셋 포함)")
            found = outlook.find_meetings(start, end, ask("제목에 포함된 문구 (생략 가능)"), 30)
        matches = found["matches"]
        if not matches:
            print("검색 결과가 없습니다.")
            return
        for index, row in enumerate(matches, 1):
            print(index, end=" ")
            _display({key: value for key, value in row.items() if key not in ("id", "changeKey")})
        if found["more"]:
            print("첫 30개 결과입니다. 다른 항목을 찾으려면 검색 범위를 좁혀 주세요.")
        choice = ask("검토할 항목 번호 (Enter=종료)")
        if not choice:
            return
        number = int(choice)
        if not 1 <= number <= len(matches):
            raise ValueError("표시된 항목 번호를 선택하세요.")
        row = matches[number - 1]
        source = SimpleNamespace(kind=kind, tenant=tenant, mailbox_id=outlook.mailbox_id,
                                 item_id=row["id"], change_key=row["changeKey"])
        selected = inspect_selection(graph, source)
        actions = _choose_actions(ask, selected)
        if not actions:
            return
        for action in actions:
            _display(action)
        if ask("표시된 약속을 검토한 대로 처리하려면 yes") != "yes":
            return
        current = inspect_selection(graph, source)
        with kb.scoped_current_board(board):
            if kb.get_current_board() != board:
                raise ValueError("The selected board is no longer available")
            with connect(board=board) as conn:
                request = {"selection_id": selected["selection_id"], "actions": actions}
                receipt = track_actions(conn, current, request, board=board)
        _display(receipt)
