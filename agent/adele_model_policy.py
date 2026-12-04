"""Conservative route admission for Adèle model requests.

Endpoint checks are not a complete network or billing boundary: local proxies,
credentials, quota, and tool/plugin calls need independent enforcement.
"""

from __future__ import annotations

import ipaddress
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

_LOCAL_PROVIDERS = frozenset({
    "custom", "local", "ollama", "vllm", "llamacpp", "llama.cpp", "llama-cpp", "lmstudio",
})
CODEX_MODEL_BASE_URL = "https://chatgpt.com/backend-api/codex"
_CODEX_MODEL_REQUESTS = frozenset({
    ("POST", b"/backend-api/codex/responses"),
    ("POST", b"/backend-api/codex/responses/compact"),
    ("GET", b"/backend-api/codex/models"),
})


class ModelRouteDenied(RuntimeError):
    """A model request cannot be sent on its currently resolved route."""


_LOCAL_MODELS_REQUIRED = ContextVar("adele_local_models_required", default=False)


@contextmanager
def local_model_scope():
    """Restrict host-managed calls made by an automatic task, including nested callbacks."""
    token = _LOCAL_MODELS_REQUIRED.set(True)
    try:
        yield
    finally:
        _LOCAL_MODELS_REQUIRED.reset(token)


def local_models_required() -> bool:
    return _LOCAL_MODELS_REQUIRED.get()


def codex_app_server_refusal() -> str | None:
    if local_models_required():
        return "Adèle deferred Codex App Server because this automatic task requires a local model"
    return None


def _is_loopback_endpoint(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        url = urlsplit(value.strip())
        host = (url.hostname or "").lower()
        if (url.scheme.lower() not in {"http", "https"}
                or url.username is not None or url.password is not None or "%" in host):
            return False
        if url.port is not None and not 1 <= url.port <= 65535:
            return False
        if host == "localhost":
            return True
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ModelHttpBoundary:
    scheme: str
    host: str
    port: int
    loopback: bool

    def require_request(self, request: Any) -> None:
        """Check the wire request, including any redirect or SDK retry."""
        if local_models_required() and not self.loopback:
            raise ModelRouteDenied("Adèle requires a loopback endpoint for this automatic model request")
        url = request.url
        default_port = 443 if url.scheme == "https" else 80
        port = url.port if url.port is not None else default_port
        if (url.scheme, url.host, port) != (self.scheme, self.host, self.port):
            raise ModelRouteDenied("Adèle blocked a model request outside its approved HTTP origin")
        authority = f"[{self.host}]" if ":" in self.host else self.host
        host_headers = request.headers.get_list("host")
        allowed_hosts = {f"{authority}:{port}"}
        if port == default_port:
            allowed_hosts.add(authority)
        if (url.username or url.password or "proxy-authorization" in request.headers
                or len(host_headers) != 1 or host_headers[0].lower() not in allowed_hosts
                or request.extensions.get("sni_hostname") not in (None, self.host)):
            raise ModelRouteDenied("Adèle blocked conflicting host, proxy, or TLS identity on a model request")
        if not self.loopback and (request.method, url.raw_path) not in _CODEX_MODEL_REQUESTS:
            raise ModelRouteDenied("Adèle blocked an HTTP operation outside the approved Codex model paths")
        if not self.loopback:
            from agent.adele_codex_sdk_usage import check_reserved_request

            check_reserved_request(request)

    async def require_async_request(self, request: Any) -> None:
        self.require_request(request)


def model_http_boundary(base_url: Any) -> ModelHttpBoundary | None:
    """Describe SDK destinations that can use direct, route-bound HTTP."""
    if not isinstance(base_url, str):
        return None
    if base_url.strip().rstrip("/") == CODEX_MODEL_BASE_URL:
        return ModelHttpBoundary("https", "chatgpt.com", 443, False)
    if _is_loopback_endpoint(base_url):
        url = urlsplit(base_url.strip())
        return ModelHttpBoundary(url.scheme, url.hostname or "", url.port or (443 if url.scheme == "https" else 80), True)
    return None


def require_bound_sdk_http_client(client: Any, base_url: Any) -> None:
    """Require the boundary on SDK clients that expose an HTTPX transport."""
    from httpx import AsyncClient, Client

    http = getattr(client, "_client", None)
    if isinstance(http, (Client, AsyncClient)):
        boundary = model_http_boundary(base_url)
        if boundary is None or getattr(http, "_adele_model_boundary", None) != boundary:
            raise ModelRouteDenied("Adèle blocked a model SDK client without its approved HTTP boundary")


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
    if local_models_required() or provider != "openai-codex":
        return False
    if any(entry.get(key) for key in ("api_key", "key_env", "api_key_env")):
        return False
    if not base_url:
        return True
    if not isinstance(base_url, str):
        return False
    return base_url.strip().rstrip("/") == CODEX_MODEL_BASE_URL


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
    elif not local_models_required() and name == "openai-codex" and mode == "codex_responses":
        if isinstance(base_url, str) and base_url.strip().rstrip("/") == CODEX_MODEL_BASE_URL:
            return
    raise ModelRouteDenied("Adèle blocked an unapproved primary model route; check provider and endpoint")


def require_primary_client(provider: Any, base_url: Any, api_mode: Any, client: Any) -> None:
    """Check the request client's endpoint against the permitted agent route."""
    require_primary_route(provider, base_url, api_mode)
    expected = str(base_url or "").strip().rstrip("/")
    actual = str(getattr(client, "base_url", "") or "").strip().rstrip("/")
    if not actual or actual != expected:
        raise ModelRouteDenied("Adèle blocked a primary client with an inconsistent endpoint")
    require_bound_sdk_http_client(client, actual)


def require_auxiliary_client(client: Any, *, codex_client: bool) -> None:
    """Check the resolved auxiliary client, including a wrapped client's URL.

    A loopback service can itself forward requests. Credentials, quota, and
    independent tool and plugin calls still need controls.
    """
    base_url = str(getattr(client, "base_url", "") or "").strip().rstrip("/")
    wrapped = getattr(client, "_real_client", None)
    if wrapped is not None:
        inner_url = str(getattr(wrapped, "base_url", "") or "").strip().rstrip("/")
        if inner_url != base_url:
            raise ModelRouteDenied("Adèle blocked an auxiliary client with inconsistent endpoints")
    if _is_loopback_endpoint(base_url) or (not local_models_required() and codex_client and base_url == CODEX_MODEL_BASE_URL):
        require_bound_sdk_http_client(wrapped if wrapped is not None else client, base_url)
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
    checked_at = time.time()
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
            resets_at = window.get("resetsAt")
            if resets_at is not None and (type(resets_at) is not int or resets_at <= checked_at):
                return False
        extra_credits = snapshot.get("credits")
        if extra_credits is not None and (
            not isinstance(extra_credits, dict)
            or extra_credits.get("hasCredits") is not False
            or extra_credits.get("unlimited") is not False
        ):
            return False
    return True
