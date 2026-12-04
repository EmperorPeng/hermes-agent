"""Decide whether the catalog Mem0 backend can be constructed without a network probe."""

from importlib import metadata
import os
from pathlib import Path
import sys
from threading import RLock
from urllib.parse import urlsplit

from agent.adele_model_policy import _is_loopback_endpoint


class Mem0StartupDeferred(RuntimeError):
    pass


_init_lock = RLock()
_CATALOG_PIN = "43849c6e9d4d773b83a8144b6373aedc67241a5d"


def verified_mem0_install(directory: Path | None) -> bool:
    from hermes_cli.plugins_cmd_catalog import at_catalog_pin, catalog_install_record

    return directory is not None and at_catalog_pin(catalog_install_record(directory) or {}, _CATALOG_PIN)


def verified_mem0_provider(provider) -> bool:
    module_file = getattr(sys.modules.get(type(provider).__module__), "__file__", None)
    return bool(module_file and verified_mem0_install(Path(module_file).parent)
                and callable(getattr(type(provider), "_create_backend", None)))


def _startup_reason(config: dict) -> str | None:
    if config.get("mode") != "oss":
        # The catalog's HTTP adapter only constructs an HTTPX client. The
        # Platform SDK authenticates with a ping as part of its constructor.
        host = config.get("host")
        try:
            target = urlsplit(host or "")
            if (target.scheme in {"http", "https"} and target.hostname and target.port != 0
                    and target.username is None and target.password is None):
                return None
        except (TypeError, ValueError):
            pass
        return "the Mem0 Platform constructor requires a connection or the HTTP service address is invalid"

    oss = config.get("oss")
    if not isinstance(oss, dict):
        return "the OSS backend configuration is missing"
    for role in ("embedder", "llm"):
        block = oss.get(role)
        if not isinstance(block, dict) or block.get("provider") != "openai":
            return f"the {role} constructor may contact a provider or download a model"
        settings = block.get("config")
        if not isinstance(settings, dict) or not _is_loopback_endpoint(settings.get("openai_base_url")):
            return f"the {role} needs an explicit loopback openai_base_url"
    store = oss.get("vector_store")
    if not isinstance(store, dict) or store.get("provider") != "qdrant":
        return "the vector store may connect while checking its schema"
    settings = store.get("config")
    if not isinstance(settings, dict) or not isinstance(settings.get("path"), str) or not settings["path"].strip():
        return "embedded Qdrant needs an explicit local path"
    if os.path.abspath(os.path.expanduser(settings["path"])).replace("\\", "/").startswith("//"):
        return "the Qdrant path is a network share"
    if any(settings.get(key) is not None for key in ("url", "host", "port", "client", "api_key", "https")):
        return "the Qdrant configuration includes a network destination"
    telemetry = sys.modules.get("mem0.memory.telemetry")
    if (os.environ.get("MEM0_TELEMETRY", "").lower() not in {"false", "0", "no"}
            or (telemetry is not None and getattr(telemetry, "MEM0_TELEMETRY", None) is not False)):
        return "Mem0 SDK telemetry must be off before importing the SDK"
    try:
        sdk_version = metadata.version("mem0ai")
    except metadata.PackageNotFoundError:
        return "the Mem0 SDK is not installed"
    if sdk_version != "2.0.10":
        return "this Mem0 SDK version has no verified offline OSS constructor"
    return None


def mem0_profile_startup_reason() -> str | None:
    from agent.secret_scope import get_secret
    from hermes_constants import get_hermes_home
    from utils import read_json_or_empty

    config = {"mode": get_secret("MEM0_MODE", "") or "platform", "host": get_secret("MEM0_HOST", "") or ""}
    saved = read_json_or_empty(get_hermes_home() / "mem0.json")
    config.update({k: v for k, v in saved.items() if v is not None and v != ""})
    return _startup_reason(config)


def initialize_mem0(provider, session_id: str, kwargs: dict) -> None:
    """Check the plugin's actual resolved config between identity setup and SDK construction.

    The catalog plugin rereads its profile inside initialize(). A check made
    only at discovery could admit a different backend after a profile edit.
    Intercept only this provider instance for the duration of its synchronous
    initialize, serializing two managers that were given the same instance.
    """
    if not verified_mem0_provider(provider):
        raise Mem0StartupDeferred("the installed provider constructor could not be verified")
    if reason := mem0_profile_startup_reason():
        raise Mem0StartupDeferred(reason)
    with _init_lock:
        namespace = getattr(provider, "__dict__", None)
        if not isinstance(namespace, dict) or "_create_backend" in namespace:
            raise Mem0StartupDeferred("the catalog backend constructor was replaced")
        factory = provider._create_backend

        def checked_factory():
            config = getattr(provider, "_config", None)
            if (not isinstance(config, dict) or provider._mode != config.get("mode", "platform")
                    or provider._host != config.get("host", "")):
                raise Mem0StartupDeferred("the initialized provider route could not be verified")
            if reason := _startup_reason(config):
                raise Mem0StartupDeferred(reason)
            return factory()

        provider._create_backend = checked_factory
        try:
            provider.initialize(session_id=session_id, **kwargs)
            if getattr(provider, "_backend", None) is None:
                raise Mem0StartupDeferred("the local backend did not initialize")
        finally:
            del provider._create_backend
