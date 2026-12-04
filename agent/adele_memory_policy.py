"""Adèle's automatic memory routing for the catalog Mem0 backends."""

from urllib.parse import urlsplit
from uuid import uuid4
import json

from agent.adele_model_policy import _is_loopback_endpoint, local_models_required

_UNKNOWN_EMBEDDER = "unverified Mem0 OSS OpenAI embedding endpoint"


def remote_mem0_target(provider) -> str | None:
    """Use the initialized provider's route, including a manager reused by the gateway.

    The catalog plugin selects OSS first, then the explicit HTTP host, then Mem0 Platform.
    """
    if provider.name != "mem0":
        return None
    oss_embedder = getattr(provider, "_mode", None) == "oss"
    if oss_embedder:
        # OpenAIEmbedding resolves its own base URL from config, environment or
        # the public OpenAI default. Use the live SDK target, including on reuse.
        backend = getattr(provider, "_backend", None)
        oss = (getattr(provider, "_config", None) or {}).get("oss") or {}
        if backend is None or (oss.get("embedder") or {}).get("provider") != "openai":
            return None
        memory = getattr(backend, "_memory", None)
        embedder = getattr(memory, "embedding_model", None)
        client = getattr(embedder, "client", None)
        host = str(getattr(client, "base_url", "") or "")
    else:
        host = getattr(provider, "_host", None)
        if not host:
            return "Mem0 Platform"
    if _is_loopback_endpoint(host):
        return None
    try:
        endpoint = urlsplit(host)
        if endpoint.hostname and endpoint.scheme in ("http", "https"):
            hostname = f"[{endpoint.hostname}]" if ":" in endpoint.hostname else endpoint.hostname
            origin = f"{endpoint.scheme}://{hostname}" + (f":{endpoint.port}" if endpoint.port else "")
            return f"Mem0 OSS OpenAI embedder ({origin})" if oss_embedder else origin
    except (ValueError, TypeError):
        pass
    return _UNKNOWN_EMBEDDER if oss_embedder else "the configured external Mem0 backend"


def review_remote_memory_tool(target: str, tool_name: str, args: dict) -> str | None:
    from agent.redact import redact_approval_display
    from approval.gate import request_exact_tool_approval

    if local_models_required():
        return "Automatic local-only tasks cannot send a tool request to remote Mem0."
    if target == _UNKNOWN_EMBEDDER:
        return "Mem0 OSS embedding request deferred because its OpenAI SDK endpoint could not be verified."
    payload = json.dumps({"destination": target, "tool": tool_name, "arguments": args}, ensure_ascii=False,
                         sort_keys=True, allow_nan=False)
    if redact_approval_display(payload, force=True) != payload:
        return "The full memory tool request cannot be displayed safely for review."
    answer = request_exact_tool_approval(payload, "Send this memory tool request to the displayed destination?", uuid4().hex)
    return None if answer.get("approved") is True else "The remote memory request was not approved."
