"""Project provider payloads into diagnostics without retaining attachment originals."""

import json
import re
from typing import Any

from agent.redaction.transcript import unique_json_object


_ATTACHMENT_TYPES = frozenset({
    "image", "image_url", "input_image", "output_image", "audio", "input_audio", "output_audio",
    "document", "file", "input_file", "video", "video_url", "input_video", "base64",
})
_ATTACHMENT_FIELDS = frozenset({
    "inline_data", "inlineData", "file_data", "fileData", "image_url", "audio_url", "video_url",
    "file_id", "file_url", "attachments",
})
_DATA_URI = re.compile(r"\bdata:(?:[\w.+-]+/[\w.+-]+)?(?:;[\w.+%=-]+)*,", re.IGNORECASE)
_OMITTED = "[attachment omitted]"


def diagnostic_payload(payload: Any) -> tuple[Any, bool]:
    """Return a diagnostic copy and whether it contains material an error could echo."""
    omitted = False

    def project(value: Any, depth: int) -> Any:
        nonlocal omitted
        if depth >= 48:
            omitted = True
            return "[nesting limit]"
        if isinstance(value, dict):
            kind = value.get("type")
            if isinstance(kind, str) and kind in _ATTACHMENT_TYPES:
                omitted = True
                return {"type": kind, "omitted": True}
            result = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    omitted = True
                    continue
                # Tool definitions can contain an ordinary JSON Schema property named "file_id".
                schema_property = (isinstance(item, dict) and isinstance(item.get("type"), str)
                                   and item["type"] in ("string", "array", "object")
                                   and set(item) <= {"type", "description", "title", "items", "properties", "required"})
                if key in _ATTACHMENT_FIELDS and item is not None and not schema_property:
                    omitted = True
                    result[key] = _OMITTED
                else:
                    result[key] = project(item, depth + 1)
            return result
        if isinstance(value, (list, tuple)):
            return [project(item, depth + 1) for item in value]
        if isinstance(value, str):
            if _DATA_URI.search(value):
                omitted = True
                return _OMITTED
            # Tool arguments and provider error bodies can carry content blocks as serialized JSON.
            candidate = value.lstrip()
            if candidate.startswith(("{", "[")):
                try:
                    parsed = json.loads(value, object_pairs_hook=unique_json_object)
                except json.JSONDecodeError:
                    # Preserve ordinary bracketed prose such as "[system] Continue".
                    if '"' not in candidate and "'" not in candidate:
                        return value
                    omitted = True
                    return "[unparsed structured text omitted]"
                except (ValueError, RecursionError):
                    omitted = True
                    return "[unparsed structured text omitted]"
                projected = project(parsed, depth + 1)
                return value if projected == parsed else json.dumps(projected, ensure_ascii=True)
            return value
        if value is None or isinstance(value, (bool, int, float)):
            return value
        omitted = True
        return "[binary or unsupported value omitted]"

    safe = project(payload, 0)
    return safe, omitted
