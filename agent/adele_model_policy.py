"""Conservative admission for configured fallback candidates in Adèle.

This is a candidate filter, not a network or billing boundary. Resolved routes,
primary calls, and tool/plugin calls need their own enforcement before use.
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlsplit


def _is_loopback_endpoint(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        url = urlsplit(value.strip())
        host = (url.hostname or "").lower()
        if url.scheme.lower() not in {"http", "https"} or url.username or url.password:
            return False
        if url.port is not None and not 1 <= url.port <= 65535:
            return False
        if host == "localhost":
            return True
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def fallback_candidate_allowed(entry: Any) -> bool:
    """Reject paid/ambiguous candidates before a configured fallback is resolved.

    Only an explicitly local endpoint or the standard Codex subscription route
    is eligible. Resolution and actual network dispatch remain separate checks.
    """
    if not isinstance(entry, dict):
        return False
    provider = str(entry.get("provider") or "").strip().lower()
    base_url = entry.get("base_url")
    if provider in {"custom", "local", "ollama", "vllm", "llamacpp", "llama.cpp", "llama-cpp", "lmstudio"}:
        return _is_loopback_endpoint(base_url)
    if provider != "openai-codex":
        return False
    if any(entry.get(key) for key in ("api_key", "key_env", "api_key_env")):
        return False
    if not base_url:
        return True
    if not isinstance(base_url, str):
        return False
    return base_url.strip().rstrip("/") == "https://chatgpt.com/backend-api/codex"
