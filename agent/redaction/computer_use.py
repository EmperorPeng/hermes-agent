"""Storage projection for computer-use tool results. Live messages retain the observation."""

import json
from typing import Any


_OBSERVATION_NOTICE = "Screen details omitted from history. Observe current state before further input."


def _action_receipt(content: Any) -> str:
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
    stored = {**row, "content": _action_receipt(row.get("content"))}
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
