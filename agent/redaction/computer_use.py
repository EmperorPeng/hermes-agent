"""Storage projection for computer-use tool results. Live messages retain the observation."""

import json
from typing import Any


_OBSERVATION_NOTICE = "Screen details omitted from history. Observe current state before further input."


def is_computer_use_function(function: Any) -> bool:
    """Recognize a direct screen tool or a deferred tool_call containing it."""
    from session_rules.turns import _tc_field

    name = _tc_field(function, "name")
    if name == "computer_use":
        return True
    if name != "tool_call":
        return False
    args = _tc_field(function, "arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return False
    if not isinstance(args, dict):
        return False
    entries = args.get("calls")
    return args.get("name") == "computer_use" or (
        isinstance(entries, list) and any(isinstance(entry, dict) and entry.get("name") == "computer_use"
                                          for entry in entries))


def is_screen_call(name: str, args: Any) -> bool:
    """Recognize screen calls before rendering display copies of arguments and results."""
    return name == "computer_use" or (
        name == "tool_call" and is_computer_use_function({"name": name, "arguments": args})
    )


def has_computer_use_context(messages: Any) -> bool:
    """Inspect call and result identities, including Responses input items and deferred tool calls."""
    from session_rules.turns import _tc_field

    if not isinstance(messages, (list, tuple)):
        return False
    for row in messages:
        if not isinstance(row, dict):
            continue
        if row.get("role") == "tool" and "computer_use" in (row.get("name"), row.get("tool_name")):
            return True
        if row.get("type") == "function_call" and is_computer_use_function(row):
            return True
        if row.get("role") == "assistant" and any(
            is_computer_use_function(_tc_field(call, "function")) for call in row.get("tool_calls") or ()
        ):
            return True
    return False


def screen_action_receipt(content: Any) -> str:
    """Keep only typed action evidence. Even an error or a window listing can contain screen text."""
    if isinstance(content, dict) and content.get("_multimodal"):
        content = content.get("action_result") or content.get("content")
    if isinstance(content, list):
        content = next((part.get("text") for part in content
                        if isinstance(part, dict) and part.get("type") == "text"), None)
    if isinstance(content, str) and content.startswith("{"):
        # A follow-up capture prefixes the text part with its action JSON before the window summary.
        try:
            content, _ = json.JSONDecoder().raw_decode(content)
        except (ValueError, RecursionError):
            content = None
    receipt = {"observation": _OBSERVATION_NOTICE}
    if isinstance(content, dict):
        if content.get("error"):
            receipt["error"] = True
        for key in ("ok", "verified"):
            if type(content.get(key)) is bool:
                receipt[key] = content[key]
        if content.get("effect") in ("confirmed", "unverifiable", "suspected_noop"):
            receipt["effect"] = content["effect"]
    return json.dumps(receipt)


def computer_use_storage_row(row: dict[str, Any], *, paired_name: str | None = None) -> dict[str, Any]:
    """Return a receipt for a computer-use result identified by its row or its paired call."""
    if row.get("role") != "tool" or "computer_use" not in (row.get("tool_name"), row.get("name"), paired_name):
        return row
    stored = {**row, "tool_name": "computer_use", "content": screen_action_receipt(row.get("content"))}
    # These transient copies can accompany a live row sent to the shutdown recovery spool.
    stored.pop("_canonical_row", None)
    stored.pop("_canonical_content", None)
    # DB readers prefer the exact-wire sidecar. UI previews can contain titles, labels and paths.
    for key in ("api_content", "reasoning", "reasoning_content", "reasoning_details",
                "codex_reasoning_items", "codex_message_items"):
        if key in stored:
            stored[key] = None
    if "display_metadata" in stored:
        metadata = stored["display_metadata"]
        encoded = isinstance(metadata, str)
        if encoded:
            try:
                metadata = json.loads(metadata)
            except (ValueError, RecursionError):
                metadata = None
        # data_use survives replay and continues to constrain which models can receive the row.
        keep = {"data_use": metadata["data_use"]} if isinstance(metadata, dict) and "data_use" in metadata else None
        stored["display_metadata"] = json.dumps(keep) if encoded and keep else keep
    return stored


def computer_use_history_view(messages: list[dict[str, Any]], start: int = 0,
                              end: int | None = None) -> list[dict[str, Any]]:
    """Project the requested slice, resolving unnamed results against their assistant call."""
    from session_rules.turns import _tc_field, tool_call_id_variants, tool_result_id_variants

    screen_ids: set[str] = set()
    end = len(messages) if end is None else end
    first = start
    while first > 0 and first < end and isinstance(messages[first], dict) and messages[first].get("role") == "tool":
        first -= 1
    result = []
    for index in range(first, end):
        message = messages[index]
        role = message.get("role") if isinstance(message, dict) else None
        if role == "assistant":
            screen_ids = {
                key for call in message.get("tool_calls") or ()
                if is_computer_use_function(_tc_field(call, "function"))
                for key in tool_call_id_variants(call)
            }
        elif role == "tool" and index >= start:
            paired = bool(screen_ids and screen_ids.intersection(tool_result_id_variants(message.get("tool_call_id"))))
            message = computer_use_storage_row(message, paired_name="computer_use" if paired else None)
        elif role != "tool":
            screen_ids.clear()
        if index >= start:
            result.append(message)
    return result
