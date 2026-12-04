"""Adèle's automatic memory routing for the catalog Mem0 HTTP backends."""

from urllib.parse import urlsplit
from uuid import uuid4
import json

from agent.adele_model_policy import _is_loopback_endpoint, local_models_required


def remote_mem0_target(provider) -> str | None:
    """Use the initialized provider's route, including a manager reused by the gateway.

    The catalog plugin selects OSS first, then the explicit HTTP host, then Mem0 Platform.
    OSS runs a separate, operator-configured backend stack.
    """
    if provider.name != "mem0" or getattr(provider, "_mode", None) == "oss":
        return None
    host = getattr(provider, "_host", None)
    if _is_loopback_endpoint(host):
        return None
    if not host:
        return "Mem0 Platform"
    try:
        endpoint = urlsplit(host)
        if endpoint.hostname and endpoint.scheme in ("http", "https"):
            hostname = f"[{endpoint.hostname}]" if ":" in endpoint.hostname else endpoint.hostname
            return f"{endpoint.scheme}://{hostname}" + (f":{endpoint.port}" if endpoint.port else "")
    except (ValueError, TypeError):
        pass
    return "the configured external Mem0 backend"


def review_remote_memory_tool(target: str, tool_name: str, args: dict) -> str | None:
    from agent.redact import redact_approval_display
    from approval.gate import request_exact_tool_approval

    if local_models_required():
        return "Automatic local-only tasks cannot send a tool request to remote Mem0."
    payload = json.dumps({"destination": target, "tool": tool_name, "arguments": args}, ensure_ascii=False,
                         sort_keys=True, allow_nan=False)
    if redact_approval_display(payload, force=True) != payload:
        return "The full memory tool request cannot be displayed safely for review."
    answer = request_exact_tool_approval(payload, "Send this memory tool request to the displayed destination?", uuid4().hex)
    return None if answer.get("approved") is True else "The remote memory request was not approved."
