"""Conservative route admission for Adèle model requests.

Endpoint checks are not a complete network or billing boundary: local proxies,
credentials, quota, and tool/plugin calls need independent enforcement.
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlsplit

_LOCAL_PROVIDERS = frozenset({
    "custom", "local", "ollama", "vllm", "llamacpp", "llama.cpp", "llama-cpp", "lmstudio",
})


class ModelRouteDenied(RuntimeError):
    """A model request cannot be sent on its currently resolved route."""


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
    if provider in _LOCAL_PROVIDERS:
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


def require_primary_route(provider: Any, base_url: Any, api_mode: Any) -> None:
    """Admit only a resolved loopback route or the official Codex endpoint.

    This checks routing metadata, not the actual socket, authentication or quota.
    Unknown and process-based transports fail closed at this particular boundary.
    """
    name = str(provider or "").strip().lower()
    mode = str(api_mode or "").strip().lower()
    if name in _LOCAL_PROVIDERS and mode in {"chat_completions", "codex_responses"}:
        if _is_loopback_endpoint(base_url):
            return
    elif name == "openai-codex" and mode == "codex_responses":
        if isinstance(base_url, str) and base_url.strip().rstrip("/") == "https://chatgpt.com/backend-api/codex":
            return
    raise ModelRouteDenied("Adèle blocked an unapproved primary model route; check provider and endpoint")


def require_primary_client(provider: Any, base_url: Any, api_mode: Any, client: Any) -> None:
    """Check the request client's endpoint against the permitted agent route."""
    require_primary_route(provider, base_url, api_mode)
    expected = str(base_url or "").strip().rstrip("/")
    actual = str(getattr(client, "base_url", "") or "").strip().rstrip("/")
    if not actual or actual != expected:
        raise ModelRouteDenied("Adèle blocked a primary client with an inconsistent endpoint")


def require_auxiliary_client(client: Any, *, codex_client: bool) -> None:
    """Check the resolved auxiliary client, including a wrapped client's URL.

    A loopback service can itself forward requests; socket, proxy, credentials,
    quota, and calls that bypass the auxiliary dispatcher still need controls.
    """
    base_url = str(getattr(client, "base_url", "") or "").strip().rstrip("/")
    wrapped = getattr(client, "_real_client", None)
    if wrapped is not None:
        inner_url = str(getattr(wrapped, "base_url", "") or "").strip().rstrip("/")
        if inner_url != base_url:
            raise ModelRouteDenied("Adèle blocked an auxiliary client with inconsistent endpoints")
    if _is_loopback_endpoint(base_url):
        return
    if codex_client and base_url == "https://chatgpt.com/backend-api/codex":
        return
    raise ModelRouteDenied("Adèle blocked an unapproved auxiliary model route")


def included_codex_usage_available(response: Any) -> bool:
    """Conservatively admit a Codex turn from a fresh usage response.

    This is a preflight, not a reservation: limits can change during a turn.
    Absence of credits here does not prove that all postpaid billing is disabled.
    """
    if not isinstance(response, dict) or response.get("ordinaryUsageAllowed") is not True:
        return False
    primary = response.get("rateLimits")
    if not isinstance(primary, dict):
        return False
    credits = primary.get("credits")
    if not isinstance(credits, dict) or credits.get("hasCredits") is not False or credits.get("unlimited") is not False:
        return False
    by_id = response.get("rateLimitsByLimitId")
    if by_id is not None and (not isinstance(by_id, dict) or not by_id):
        return False
    snapshots = [primary, *(by_id.values() if by_id else ())]
    for snapshot in snapshots:
        if not isinstance(snapshot, dict) or snapshot.get("rateLimitReachedType") is not None:
            return False
        spend_control = snapshot.get("spendControlReached")
        if spend_control is not None and spend_control is not False:
            return False
        windows = [snapshot.get(key) for key in ("primary", "secondary") if snapshot.get(key) is not None]
        if not windows:
            return False
        for window in windows:
            if not isinstance(window, dict):
                return False
            used = window.get("usedPercent")
            if type(used) is not int or not 0 <= used < 100:
                return False
        extra_credits = snapshot.get("credits")
        if extra_credits is not None and (
            not isinstance(extra_credits, dict)
            or extra_credits.get("hasCredits") is not False
            or extra_credits.get("unlimited") is not False
        ):
            return False
    return True
