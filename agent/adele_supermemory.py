"""Host only Supermemory's ID-addressed document read and forget operations."""

from contextlib import suppress
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from agent.adele_memory_policy import MemoryTransfer, review_remote_memory_tool
from agent.adele_memory_transport import bind_memory_http
from agent.adele_model_policy import local_models_required
from agent.memory_provider import MemoryProvider
from agent.secret_scope import get_secret
from tools.registry import tool_error

_PIN = "2b5eb2e9d23eb998925b2b2e2639fa2c0052d90a"
_READ = "supermemory-read-document"
_FORGET = "supermemory-forget"


def verified_supermemory(provider):
    from hermes_cli.plugins_cmd_catalog import at_catalog_pin, catalog_install_record

    source = getattr(sys.modules.get(type(provider).__module__), "__file__", None)
    record = (catalog_install_record(Path(source).parent) or {}) if source else {}
    return (record.get("catalog_name") == "supermemory" and at_catalog_pin(record, _PIN)
            and type(provider).__name__ == "SupermemoryMemoryProvider")


class SupermemoryDataAccess(MemoryProvider):
    """The host's lifecycle is intentionally the base provider's no-op lifecycle.

    No turn, memory mirror, close or shutdown callback reaches the vendor's capture queue.
    Construct a separate instance per manager so no previous profile's jobs or retry buffer
    are inherited. Operator-run plugin setup/status remain with the catalog provider.
    """

    def __init__(self, provider):
        self._provider = type(provider)()
        self._module = sys.modules[type(provider).__module__]
        self._config = None

    @property
    def name(self):
        return "supermemory"

    def is_available(self):
        return self._provider.is_available()

    def initialize(self, session_id, **kwargs):
        # Use the catalog's namespace/config helpers, but never run its initialize():
        # that method creates the SDK and starts its first profile-fetch worker.
        self._config = None
        p = self._provider
        config = self._module._load_supermemory_config(kwargs["hermes_home"])
        p._base_namespace = self._module._expand_namespace(config, kwargs.get("agent_identity", "default"))
        p._platform, p._user_id, p._chat_id = (
            str(kwargs.get(k) or "").strip() for k in ("platform", "user_id", "chat_id")
        )
        p._namespace = self._module._scoped_namespace(
            p._base_namespace, config["memory_scope"], p._platform, p._user_id, p._chat_id)
        p._per_speaker = (config["memory_scope"] == "user" and bool(p._user_id)
                          and (kwargs.get("chat_type") or "dm") != "dm")
        p._speaker = ""
        p._apply_config(config)
        self._config = {**config, "base_url": p._base_url}

    def identity_signature(self):
        return self._provider.identity_signature()

    def on_turn_start(self, turn_number, message, **kwargs):
        # Keep group membership scoping without handing the SDK any message.
        self._provider._speaker = str(kwargs.get("author_id") or "").strip()

    def get_tool_schemas(self):
        result = []
        for schema in self._provider.get_tool_schemas():
            if schema["name"] == _READ:
                schema["description"] = "Read one Supermemory document by its known ID after user review."
                schema["parameters"]["properties"]["document_id"]["description"] = "Exact ID of the document to read."
            if schema["name"] == _FORGET:
                schema["description"] = "Forget one Supermemory record by its exact ID after user review."
                schema["parameters"]["properties"].pop("query", None)
                schema["parameters"]["required"] = ["id"]
            if schema["name"] in {_READ, _FORGET}:
                result.append(schema)
        return result

    def handle_tool_call(self, tool_name, args, **kwargs):
        provider = self._provider
        if self._config is None or local_models_required():
            return tool_error("Supermemory data access requires an initialized, user-reviewed request.")
        config = self._config
        endpoint = config["base_url"]
        if tool_name not in {_READ, _FORGET}:
            return tool_error("Model-backed Supermemory operations are unavailable.")
        key = "document_id" if tool_name == _READ else "id"
        identifier = args.get(key)
        allowed = {key, "namespace", "container_tag"} | ({"offset"} if tool_name == _READ else set())
        if (not isinstance(identifier, str) or identifier.strip() in {"", ".", ".."} or args.keys() - allowed):
            return tool_error(f"An exact {key} and supported arguments are required.")
        identifier = identifier.strip()
        try:
            parsed = urlsplit(endpoint)
            if parsed.query or parsed.fragment:
                return tool_error("Supermemory needs a base URL without a query string or fragment.")
            requested = provider._tool_namespace(args)
            namespace = provider._tool_target(requested)
            if not isinstance(namespace, str) or not namespace:
                return tool_error("Supermemory could not resolve the target namespace.")
            offset = min(10**9, max(0, int(args.get("offset") or 0)))
        except (self._module._NamespaceError, ValueError, TypeError, OverflowError):
            return tool_error("Invalid Supermemory namespace or offset.")
        reviewed = {key: identifier, "namespace": namespace, "base_url": endpoint}
        if tool_name == _READ:
            reviewed["offset"] = offset
        transfer = MemoryTransfer()
        transfer.endpoint("Supermemory", endpoint)
        if refusal := review_remote_memory_tool(transfer, tool_name, reviewed):
            return tool_error(refusal)
        key_value = get_secret("SUPERMEMORY_API_KEY", "")
        if not key_value:
            return tool_error("The Supermemory credential is unavailable for this profile.")
        client = self._module._build_client(key_value, config, namespace)
        sdk = client._client
        try:
            actual = str(getattr(sdk, "base_url", "")).rstrip("/")
            http = getattr(sdk, "_client", None)
            if actual != endpoint.rstrip("/") or not bind_memory_http(http, actual):
                return tool_error("Supermemory request deferred: the SDK did not bind to the reviewed endpoint.")
            http.follow_redirects = False
            if tool_name == _READ:
                result = client.read_document(identifier, offset, namespace=namespace)
                if requested:
                    result["namespace"] = requested
            else:
                if error := client.forget_memory(identifier, namespace=namespace):
                    return tool_error(f"Forget failed: {error}")
                result = {"forgotten": True, "id": identifier}
            return json.dumps(result, ensure_ascii=False)
        finally:
            # Cleanup failure must not turn an acknowledged forget into a retry.
            with suppress(Exception):
                sdk.close()
