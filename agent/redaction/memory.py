"""Privacy boundary for built-in notes and the exact proposals that can change them."""

from typing import Any


MEMORY_PRIVACY_ERROR = "This memory change contains protected data. Remove it before submitting the change."


class MemoryPrivacyError(ValueError):
    """Refuse a sensitive proposal without echoing its contents."""


def memory_projection(value: Any) -> Any:
    from agent.redaction.transcript import transcript_value
    return transcript_value(value, keep_phone_numbers=False)


def contains_protected_memory(value: Any) -> bool:
    return memory_projection(value) != value
