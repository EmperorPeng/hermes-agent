"""Review the destinations of the catalog Mem0 provider before handing it content."""

from dataclasses import dataclass, field
import json
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from agent.adele_memory_transport import bind_memory_http
from agent.adele_model_policy import _is_loopback_endpoint, local_models_required


@dataclass
class MemoryTransfer:
    destinations: dict[str, str] = field(default_factory=dict)
    blocked: list[str] = field(default_factory=list)
    remote: bool = False

    def endpoint(self, role: str, url, *, model: bool = False) -> None:
        try:
            url = str(url or "")
            parsed = urlsplit(url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0
                    or parsed.username is not None or parsed.password is not None):
                raise ValueError
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            origin = f"{parsed.scheme}://{host}" + (f":{parsed.port}" if parsed.port else "")
        except ValueError:
            self.blocked.append(f"Unverified {role} endpoint.")
            return
        self.destinations[role] = origin
        if not _is_loopback_endpoint(url):
            self.remote = True
            if model:
                self.blocked.append(f"External {role} is outside the approved model routes.")


def _model_destination(review, role: str, memory, field_name: str, client_name: str) -> None:
    # MemoryConfig fills missing 'provider' fields. Its resolved provider and
    # initialized client include profile/env overrides the plugin's JSON omits.
    selected = getattr(getattr(memory.config, field_name, None), "provider", None)
    component = getattr(memory, client_name, None)
    client = getattr(component, "client", None)
    http = getattr(client, "_client", None)
    if selected in {"openai", "hermes_openai"}:
        url = getattr(client, "base_url", None)
    elif selected == "ollama":
        url = getattr(http, "base_url", None)
        model = str(getattr(getattr(component, "config", None), "model", "") or "").lower()
        if not model or model.endswith((":cloud", "-cloud")):
            review.blocked.append(f"Unverified or cloud Ollama {role}.")
    else:
        url = None
    review.endpoint(role, url, model=True)
    if _is_loopback_endpoint(str(url or "")) and not bind_memory_http(http, url):
        review.blocked.append(f"Cannot bind the {role} transport to its loopback endpoint.")


def _qdrant_destination(review: MemoryTransfer, store) -> None:
    if getattr(store, "is_local", None) is True:
        review.destinations["vector store"] = "embedded Qdrant"
        return
    qdrant = getattr(getattr(store, "client", None), "_client", None)
    if getattr(qdrant, "_prefer_grpc", None) is False:
        api = getattr(getattr(qdrant, "openapi_client", None), "client", None)
        url = getattr(api, "host", None)
        review.endpoint("vector store", url)
        if not bind_memory_http(getattr(api, "_client", None), url):
            review.blocked.append("Cannot bind the Qdrant HTTP transport to its endpoint.")
    else:
        review.blocked.append("Unverified Qdrant transport.")


def _require_disabled_telemetry(review: MemoryTransfer) -> None:
    # Check the SDK's captured setting, not a later environment change.
    telemetry = sys.modules.get("mem0.memory.telemetry")
    if getattr(telemetry, "MEM0_TELEMETRY", None) is not False:
        review.blocked.append("Mem0 usage telemetry must be disabled before SDK initialization.")


def _oss_transfer(provider) -> MemoryTransfer | None:
    backend = getattr(provider, "_backend", None)
    if backend is None:  # The catalog provider returns its initialization error before making any call.
        return None
    review = MemoryTransfer()
    memory = getattr(backend, "_memory", None)
    config = getattr(memory, "config", None)
    if config is None:
        review.blocked.append("Unverified Mem0 OSS runtime configuration.")
        return review
    _model_destination(review, "embedding model", memory, "embedder", "embedding_model")
    _model_destination(review, "extraction model", memory, "llm", "llm")
    if getattr(getattr(config, "vector_store", None), "provider", None) == "qdrant":
        _qdrant_destination(review, getattr(memory, "vector_store", None))
    else:
        review.blocked.append("Unverified Mem0 OSS vector store.")
    if getattr(memory, "reranker", None) is not None:
        review.blocked.append("Unverified Mem0 OSS reranker.")
    _require_disabled_telemetry(review)
    return review if review.remote or review.blocked else None


def mem0_transfer(provider, *, tool_name: str = "") -> MemoryTransfer | None:
    if provider.name != "mem0":
        return None
    if getattr(provider, "_mode", None) == "oss":
        return _oss_transfer(provider)
    review = MemoryTransfer()
    backend = getattr(provider, "_backend", None)
    if backend is None:
        return None
    client = getattr(backend, "_client", None)
    self_hosted = bool(getattr(provider, "_host", None))
    http = client if self_hosted else getattr(client, "client", None)
    url = getattr(http, "base_url", None)
    review.endpoint("Mem0 service", url)
    if not bind_memory_http(http, url):
        review.blocked.append("Cannot bind the Mem0 HTTP client to its endpoint.")
    # HTTP storage doesn't expose its embedding/extraction clients to Hermes.
    # The catalog delete handler only checks ownership and deletes the record.
    if tool_name != "mem0_delete":
        review.blocked.append("The Mem0 HTTP service's downstream model routes cannot be verified.")
    if not self_hosted:
        _require_disabled_telemetry(review)
    return review if review.remote or review.blocked else None


def review_remote_memory_tool(review: MemoryTransfer, tool_name: str, args: dict) -> str | None:
    from agent.redact import redact_approval_display
    from approval.gate import request_exact_tool_approval

    if review.blocked:
        return "Memory request deferred: " + " ".join(review.blocked)
    if local_models_required():
        return "Automatic local-only tasks cannot send a tool request to remote Mem0."
    payload = json.dumps({"destinations": review.destinations, "tool": tool_name, "arguments": args},
                         ensure_ascii=False, sort_keys=True, allow_nan=False)
    if redact_approval_display(payload, force=True) != payload:
        return "The full memory tool request cannot be displayed safely for review."
    answer = request_exact_tool_approval(payload, "Send this memory tool request to the displayed destinations?", uuid4().hex)
    return None if answer.get("approved") is True else "The remote memory request was not approved."
