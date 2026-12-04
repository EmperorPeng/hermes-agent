"""Credential filtering for durable conversation payloads."""
import hashlib
import json
import re
from typing import Any

from agent.redact import is_secret_field_name, redact_for_egress
from agent.redaction.computer_use import computer_use_storage_row


_MASK = "[redacted]"
_CREDENTIAL_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
_TRANSCRIPT_PAYLOAD_FIELDS = (
    "content", "api_content", "tool_calls", "display_metadata", "reasoning", "reasoning_content",
    "reasoning_details", "codex_reasoning_items", "codex_message_items",
    "_canonical_content", "_canonical_row", "_retired_durable_rows",
)


def redact_transcript_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Project message payloads for storage, carrying row identity and routing fields through."""
    row = computer_use_storage_row(row)
    return {key: transcript_value(item) if key in _TRANSCRIPT_PAYLOAD_FIELDS else item for key, item in row.items()}


def is_transcript_secret_field(key: object) -> bool:
    return isinstance(key, str) and (is_secret_field_name(key) or key.casefold() in _CREDENTIAL_HEADERS)


def export_session_id(value: str, *, filename: bool = True) -> str:
    """Use a stable pseudonym for a sensitive ID or an unsuitable generated filename."""
    portable = re.fullmatch(r"[\w-]{1,96}", value) and not re.fullmatch(
        r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", value, re.IGNORECASE
    )
    if (not filename or portable) and transcript_value(value, keep_phone_numbers=False) == value:
        return value
    digest = hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
    return f"session-{digest[:24]}"


class _DuplicateKey(ValueError):
    pass


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous objects when projecting serialized content for storage."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _DuplicateKey
    return obj


def transcript_value(value: Any, *, keep_phone_numbers: bool = True, _depth: int = 0) -> Any:
    """Return a storage copy, preserving clean JSON argument strings byte for byte."""
    if _depth >= 64:
        return _MASK
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return _MASK
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            safe_key = key
            if isinstance(key, str):
                safe_key = redact_for_egress(key, urls=True, keep_phone_numbers=keep_phone_numbers)
                base_key = safe_key
                suffix = 2
                while safe_key in result:
                    safe_key = f"{base_key}#{suffix}"
                    suffix += 1
                if item is not None and is_transcript_secret_field(key):
                    result[safe_key] = _MASK
                    continue
            result[safe_key] = transcript_value(item, keep_phone_numbers=keep_phone_numbers, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [transcript_value(item, keep_phone_numbers=keep_phone_numbers, _depth=_depth + 1) for item in value]
    if not isinstance(value, str):
        return value
    if value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value, object_pairs_hook=unique_json_object)
        except (_DuplicateKey, RecursionError):
            # A normal decode could silently discard the credential-bearing occurrence.
            return "null"
        except ValueError:
            pass  # Free-form transcript text can also begin with a bracket.
        else:
            safe = transcript_value(parsed, keep_phone_numbers=keep_phone_numbers, _depth=_depth + 1)
            return value if safe == parsed else json.dumps(safe, ensure_ascii=True)
    return redact_for_egress(value, urls=True, keep_phone_numbers=keep_phone_numbers)
