"""Operator terminal review and atomic registration of selected commitment evidence."""

import json
import os
import sys
from contextlib import contextmanager

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text, track


def register_passages(conn, source, passages, actions, *, tenant, board, locations):
    planning = {"disposition", "title", "category", "task_id", "importance", "urgency",
                "due_at", "estimate_minutes", "awaiting_reply_from"}
    results, seen = [], set()
    with kb.write_txn(conn):
        for action in actions:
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
            payload = {field: action[field] for field in planning if field in action}
            payload.update(source={**source, "action_key": key}, tenant=tenant, evidence=f"{locations[line]}: {quote}")
            result = track(conn, payload, board=board, allow_nested=True,
                           verified_transcript=source["provider"] == "teams-transcript")
            results.append({"action_key": key, **result})
    return results


def display_review(value):
    # Remote source text is untrusted. Keep controls in source material out of the terminal.
    rendered = json.dumps(value, ensure_ascii=False)
    print("".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in rendered))


def choose_actions(ask, passages, *, locations=None):
    for line, text in passages.items():
        print(locations[line] if locations else line, end=" ")
        display_review(text)
    actions = []
    while True:
        entry = ask("약속이 있는 줄 번호 (Enter=선택 마침)")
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


@contextmanager
def operator_terminal():
    if not sys.stdout.isatty():
        raise ValueError("Open this review in a local interactive terminal")
    # stdin belongs exclusively to the delegated token provider. Operator input uses the terminal.
    try:
        terminal = (open("CONIN$", encoding="utf-8") if os.name == "nt"
                    else open("/dev/tty", encoding=sys.stdout.encoding or "utf-8"))
    except OSError:
        raise ValueError("Open this review in a local interactive terminal") from None
    with terminal:
        def ask(label):
            print(f"{label}: ", end="", flush=True)
            answer = terminal.readline()
            if not answer:
                raise ValueError("입력이 종료되었습니다.")
            return answer.strip()

        yield ask
