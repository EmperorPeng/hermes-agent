"""Match an operator-supplied terminal event to one identified, pending Codex operation."""

from __future__ import annotations

import re


def terminal_status(hold: dict, event: dict) -> str | None:
    turn_id = hold.get("turn_id")
    if (not isinstance(turn_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", turn_id)
            or not isinstance(event, dict)):
        return None
    operation = hold.get("operation")
    if operation in ("turn/start", "thread/compact/start"):
        params = event.get("params")
        if event.get("method") != "turn/completed" or not isinstance(params, dict):
            return None
        turn, thread_id = params.get("turn"), hold.get("thread_id")
        if (not isinstance(turn, dict) or not isinstance(thread_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", thread_id)
                or params.get("threadId") != thread_id or turn.get("id") != turn_id):
            return None
        for source in (params, turn):
            if any(source[key] != thread_id for key in ("threadId", "thread_id") if key in source):
                return None
            if any(source[key] != turn_id for key in ("turnId", "turn_id") if key in source):
                return None
        state = turn.get("status")
        return state if state in ("completed", "interrupted", "failed") else None
    if operation in ("responses/create", "responses/create (inline compaction enabled)"):
        response = event.get("response")
        if isinstance(response, dict) and response.get("id") == turn_id:
            state = response.get("status")
            if state in ("completed", "incomplete", "failed") and event.get("type") == f"response.{state}":
                return state
    return None
