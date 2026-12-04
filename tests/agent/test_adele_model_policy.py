"""Adèle's configured fallback candidate boundary."""

import asyncio
import sys
import time
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace

import pytest

from agent.adele_model_policy import ModelRouteDenied, fallback_candidate_allowed, require_primary_client, require_primary_route
from agent.agent_init_fallback import _fallback_entries, walk_init_fallback_chain
from hermes_cli.fallback_config import get_fallback_chain


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434/v1", "http://localhost:1234/v1", "http://[::1]:8080/v1"])
def test_explicit_loopback_candidates_are_allowed(url):
    assert fallback_candidate_allowed({"provider": "custom", "base_url": url})


@pytest.mark.parametrize("entry", [
    {"provider": "openai"},
    {"provider": "ollama-cloud", "base_url": "https://ollama.com/v1"},
    {"provider": "custom", "base_url": "http://localhost.example.com/v1"},
    {"provider": "custom", "base_url": "http://127.0.0.1@paid.example/v1"},
    {"provider": "custom"},
    {"provider": "openai-codex", "base_url": "https://api.openai.com/v1"},
    {"provider": "openai-codex", "key_env": "OPENAI_API_KEY"},
])
def test_paid_or_ambiguous_candidates_are_rejected(entry):
    assert not fallback_candidate_allowed(entry)


def test_configured_fallback_walk_preserves_configuration_and_filters_at_initialization():
    paid = {"provider": "openai", "model": "paid"}
    local = {"provider": "custom", "model": "local", "base_url": "http://127.0.0.1:11434/v1"}
    codex = {"provider": "openai-codex", "model": "subscription"}
    assert _fallback_entries([paid, local, codex]) == [local, codex]
    assert get_fallback_chain({"fallback_providers": [paid, local, codex]}) == [paid, local, codex]


def test_init_never_resolves_rejected_provider(monkeypatch):
    attempted = []
    auxiliary = ModuleType("agent.auxiliary_client")
    auxiliary.resolve_provider_client = lambda provider, **kwargs: attempted.append(provider)
    monkeypatch.setitem(sys.modules, "agent.auxiliary_client", auxiliary)

    result = walk_init_fallback_chain(
        SimpleNamespace(), [{"provider": "openai", "model": "paid"}]
    )

    assert attempted == []
    assert result.client is None
    assert result.bound is False


@pytest.mark.parametrize("provider,url,mode", [
    ("openai", "https://api.openai.com/v1", "chat_completions"),
    ("openai-codex", "https://api.openai.com/v1", "codex_responses"),
    ("custom", "https://remote.example/v1", "chat_completions"),
    ("openai-codex", "https://chatgpt.com/backend-api/codex", "codex_app_server"),
])
def test_primary_route_rejects_unapproved_endpoints(provider, url, mode):
    with pytest.raises(ModelRouteDenied):
        require_primary_route(provider, url, mode)


def test_primary_route_accepts_local_and_codex():
    require_primary_route("custom", "http://127.0.0.1:11434/v1", "chat_completions")
    require_primary_route("openai-codex", "https://chatgpt.com/backend-api/codex", "codex_responses")


@pytest.mark.parametrize("streaming", [False, True])
def test_primary_turn_does_not_dispatch_denied_route(monkeypatch, streaming):
    from agent import turn_api_call
    from hermes_cli import middleware

    calls = []
    monkeypatch.setattr(turn_api_call, "_should_stream", lambda agent: streaming)
    monkeypatch.setattr(middleware, "run_llm_execution_middleware", lambda payload, callback, **kwargs: callback(payload))
    agent = SimpleNamespace(
        provider="openai", base_url="https://api.openai.com/v1", api_mode="chat_completions",
        session_id="test", platform="test", model="test", _has_pending_redirect=lambda: False,
        _interruptible_streaming_api_call=lambda *args, **kwargs: calls.append("sent"),
        _interruptible_api_call=lambda *args, **kwargs: calls.append("sent"),
    )
    with pytest.raises(ModelRouteDenied):
        turn_api_call.perform_api_call(
            agent, api_kwargs={}, _original_api_kwargs={}, _llm_middleware_trace=[],
            _moa_prepared_request=None, _retry=None, thinking_spinner=None, retry_count=0,
            api_call_count=0, api_request_id="r", effective_task_id="t", turn_id="turn",
            interrupted=False,
        )
    assert calls == []


def test_primary_turn_dispatches_allowed_local_stream(monkeypatch):
    from agent import turn_api_call
    from hermes_cli import middleware

    calls = []
    monkeypatch.setattr(turn_api_call, "_should_stream", lambda agent: True)
    monkeypatch.setattr(middleware, "run_llm_execution_middleware", lambda payload, callback, **kwargs: callback(payload))
    agent = SimpleNamespace(
        provider="custom", base_url="http://127.0.0.1:11434/v1", api_mode="chat_completions",
        session_id="test", platform="test", model="test", _has_pending_redirect=lambda: False,
        _interruptible_streaming_api_call=lambda request, **kwargs: calls.append(request) or "response",
    )
    result = turn_api_call.perform_api_call(
        agent, api_kwargs={"model": "local"}, _original_api_kwargs={}, _llm_middleware_trace=[],
        _moa_prepared_request=None, _retry=None, thinking_spinner=None, retry_count=0,
        api_call_count=0, api_request_id="r", effective_task_id="t", turn_id="turn",
        interrupted=False,
    )
    assert calls == [{"model": "local"}]
    assert result.response == "response"


@pytest.mark.parametrize("kind", ["sync", "async", "stream"])
def test_auxiliary_dispatch_rejects_paid_endpoint_before_callback(monkeypatch, kind):
    from agent import auxiliary_client

    calls = []
    completions = SimpleNamespace(create=lambda **kwargs: calls.append("sent"))
    client = SimpleNamespace(base_url="https://api.openai.com/v1", chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(auxiliary_client, "_relay_auxiliary_metadata", lambda **kwargs: None)

    async def async_send(request):
        calls.append("sent")

    with pytest.raises(ModelRouteDenied):
        if kind == "sync":
            auxiliary_client._relay_sync_completion(client, {}, create=lambda request: calls.append("sent"))
        elif kind == "async":
            asyncio.run(auxiliary_client._relay_async_completion(client, {}, create=async_send))
        else:
            auxiliary_client._relay_sync_stream(client, {})
    assert calls == []


def test_auxiliary_local_dispatch_succeeds(monkeypatch):
    from agent import auxiliary_client

    client = SimpleNamespace(base_url="http://127.0.0.1:11434/v1")
    monkeypatch.setattr(auxiliary_client, "_relay_auxiliary_metadata", lambda **kwargs: None)
    monkeypatch.setattr(auxiliary_client, "_run_protected_sync_provider_call", lambda callback, kwargs: callback(kwargs))
    response = auxiliary_client._relay_sync_completion(client, {"model": "local"}, create=lambda request: request)
    assert response == {"model": "local"}


@pytest.mark.parametrize("asynchronous", [False, True])
def test_codex_auxiliary_requires_matching_wrapped_endpoint(asynchronous):
    from agent.adele_model_policy import require_auxiliary_client
    from agent.auxiliary_client import AsyncCodexAuxiliaryClient, CodexAuxiliaryClient

    real = SimpleNamespace(base_url="https://chatgpt.com/backend-api/codex", api_key="synthetic")
    client = CodexAuxiliaryClient(real, "test")
    if asynchronous:
        client = AsyncCodexAuxiliaryClient(client)
    require_auxiliary_client(client, codex_client=True)
    real.base_url = "https://api.openai.com/v1"
    with pytest.raises(ModelRouteDenied):
        require_auxiliary_client(client, codex_client=True)


def test_primary_client_must_match_resolved_route():
    client = SimpleNamespace(base_url="https://api.openai.com/v1")
    with pytest.raises(ModelRouteDenied):
        require_primary_client("openai-codex", "https://chatgpt.com/backend-api/codex", "codex_responses", client)
    client.base_url = "https://chatgpt.com/backend-api/codex/"
    require_primary_client("openai-codex", "https://chatgpt.com/backend-api/codex", "codex_responses", client)


def test_request_factory_rejects_mismatched_configuration_before_checkout():
    from agent.client_lifecycle import ClientLifecycleMixin

    checkouts = []
    agent = SimpleNamespace(
        provider="custom", base_url="http://127.0.0.1:11434/v1", api_mode="chat_completions",
        _client_kwargs={"base_url": "https://api.openai.com/v1"},
        _ensure_primary_openai_client=lambda **kwargs: SimpleNamespace(),
        _openai_client_lock=nullcontext,
        _checkout_request_slot=lambda *args: checkouts.append(args),
    )
    with pytest.raises(ModelRouteDenied):
        ClientLifecycleMixin._create_request_openai_client(agent, reason="test")
    assert checkouts == []


@pytest.mark.parametrize("cached", [False, True])
def test_request_factory_releases_inconsistent_client(cached):
    from agent.client_lifecycle import ClientLifecycleMixin

    refused = SimpleNamespace(base_url="https://api.openai.com/v1")
    closed = []
    stored = []
    agent = SimpleNamespace(
        provider="custom", base_url="http://127.0.0.1:11434/v1", api_mode="chat_completions",
        _client_kwargs={"base_url": "http://127.0.0.1:11434/v1"},
        _ensure_primary_openai_client=lambda **kwargs: SimpleNamespace(),
        _openai_client_lock=nullcontext,
        _api_kwargs_have_image_parts=lambda kwargs: False,
        _checkout_request_slot=lambda *args: (refused, None) if cached else (None, None),
        _create_openai_client=lambda *args, **kwargs: refused,
        _close_request_openai_client=lambda client, **kwargs: closed.append(client),
        _close_openai_client=lambda client, **kwargs: closed.append(client),
        _store_request_slot=lambda *args: stored.append(args),
    )
    with pytest.raises(ModelRouteDenied):
        ClientLifecycleMixin._create_request_openai_client(agent, reason="test")
    assert closed == [refused]
    assert stored == []


@pytest.mark.parametrize("cached", [False, True])
def test_request_factory_accepts_matching_local_client(cached):
    from agent.client_lifecycle import ClientLifecycleMixin

    client = SimpleNamespace(base_url="http://127.0.0.1:11434/v1/")
    stored = []
    agent = SimpleNamespace(
        provider="custom", base_url="http://127.0.0.1:11434/v1", api_mode="chat_completions",
        _client_kwargs={"base_url": "http://127.0.0.1:11434/v1"},
        _ensure_primary_openai_client=lambda **kwargs: SimpleNamespace(),
        _openai_client_lock=nullcontext,
        _api_kwargs_have_image_parts=lambda kwargs: False,
        _checkout_request_slot=lambda *args: (client, None) if cached else (None, None),
        _create_openai_client=lambda *args, **kwargs: client,
        _store_request_slot=lambda *args: stored.append(args),
    )
    assert ClientLifecycleMixin._create_request_openai_client(agent, reason="test") is client
    assert bool(stored) is not cached


@pytest.mark.parametrize("account", [
    {"type": "apiKey"},
    {"type": "amazonBedrock"},
    {"type": "chatgpt", "planType": "self_serve_business_usage_based"},
    {"type": "chatgpt", "planType": "unknown"},
    None,
])
def test_codex_app_server_denies_unverified_account_before_turn(account):
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    def request(method, params, timeout):
        methods.append(method)
        return {"account": account, "requiresOpenaiAuth": True}

    session = CodexAppServerSession()
    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=request)
    result = session.run_turn("synthetic")
    assert result.error
    assert methods == ["account/read"]


def test_codex_app_server_checks_subscription_for_each_turn(monkeypatch):
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    def request(method, params, timeout):
        methods.append(method)
        if method == "account/read":
            return {"account": {"type": "chatgpt", "planType": "pro"}, "requiresOpenaiAuth": True}
        if method == "account/rateLimits/read":
            return {"ordinaryUsageAllowed": True, "rateLimits": {
                "primary": {"usedPercent": 10, "resetsAt": int(time.time()) + 3600},
                "credits": {"hasCredits": False, "unlimited": False}}}
        return {"turn": {"id": "synthetic"}}

    session = CodexAppServerSession()
    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=request)
    monkeypatch.setattr(session, "_run_started_turn", lambda *args: None)
    assert session.run_turn("first").error is None
    assert session.run_turn("second").error is None
    assert methods == ["account/read", "account/rateLimits/read", "turn/start"] * 2


def test_codex_app_server_blocks_account_changed_between_turns(monkeypatch):
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    account = {"type": "chatgpt", "planType": "pro"}
    def request(method, params, timeout):
        methods.append(method)
        if method == "account/read":
            return {"account": account.copy(), "requiresOpenaiAuth": True}
        if method == "account/rateLimits/read":
            return {"ordinaryUsageAllowed": True, "rateLimits": {
                "primary": {"usedPercent": 10, "resetsAt": int(time.time()) + 3600},
                "credits": {"hasCredits": False, "unlimited": False}}}
        return {"turn": {"id": "synthetic"}}

    session = CodexAppServerSession()
    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=request)
    monkeypatch.setattr(session, "_run_started_turn", lambda *args: None)
    assert session.run_turn("first").error is None
    account.clear()
    account["type"] = "apiKey"
    assert session.run_turn("second").error
    assert methods == ["account/read", "account/rateLimits/read", "turn/start", "account/read"]


def test_codex_app_server_rejects_named_custom_provider():
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    session = CodexAppServerSession(model_provider="custom-provider")
    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=lambda method, params, timeout: methods.append(method))
    result = session.run_turn("synthetic")
    assert result.error
    assert methods == []


@pytest.mark.parametrize("usage", [
    {},
    {"ordinaryUsageAllowed": False},
    {"ordinaryUsageAllowed": None},
    {"ordinaryUsageAllowed": True, "rateLimits": {}},
    {"ordinaryUsageAllowed": True, "rateLimits": {"primary": {"usedPercent": 0}}},
    {"ordinaryUsageAllowed": True, "rateLimits": {"primary": {"usedPercent": 100},
        "credits": {"hasCredits": False, "unlimited": False}}},
    {"ordinaryUsageAllowed": True, "rateLimits": {"primary": {"usedPercent": True},
        "credits": {"hasCredits": False, "unlimited": False}}},
    {"ordinaryUsageAllowed": True, "rateLimits": {"primary": {"usedPercent": 0},
        "credits": {"hasCredits": True, "unlimited": False}}},
    {"ordinaryUsageAllowed": True, "rateLimits": {"primary": {"usedPercent": 0},
        "credits": {"hasCredits": False, "unlimited": False}},
        "rateLimitsByLimitId": {"other": {"primary": {"usedPercent": 100}}}},
])
def test_codex_usage_preflight_refuses_missing_exhausted_or_credit_routes(usage):
    from agent.adele_model_policy import included_codex_usage_available

    assert not included_codex_usage_available(usage)


def test_codex_app_server_does_not_start_turn_if_usage_unknown():
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    def request(method, params, timeout):
        methods.append(method)
        if method == "account/read":
            return {"account": {"type": "chatgpt", "planType": "pro"}, "requiresOpenaiAuth": True}
        return {"ordinaryUsageAllowed": None, "rateLimits": {}}

    session = CodexAppServerSession()
    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=request)
    result = session.run_turn("synthetic")
    assert result.error
    assert methods == ["account/read", "account/rateLimits/read"]


@pytest.mark.parametrize("account,usage,expected", [
    ({"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}, {}, ["account/read"]),
    ({"account": {"type": "chatgpt", "planType": "pro"}, "requiresOpenaiAuth": True}, {},
     ["account/read", "account/rateLimits/read"]),
])
def test_codex_compaction_refuses_unverified_account_or_usage(account, usage, expected):
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []

    def request(method, params, timeout):
        methods.append(method)
        return account if method == "account/read" else usage

    session = CodexAppServerSession()
    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=request)
    result = session.compact_thread()
    assert result.error
    assert methods == expected


def test_codex_compaction_honors_interrupt_during_usage_check():
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    session = CodexAppServerSession()

    def request(method, params, timeout):
        methods.append(method)
        if method == "account/read":
            return {"account": {"type": "chatgpt", "planType": "pro"}, "requiresOpenaiAuth": True}
        session._interrupt_event.set()
        return {"ordinaryUsageAllowed": True, "rateLimits": {
            "primary": {"usedPercent": 10, "resetsAt": int(time.time()) + 3600},
            "credits": {"hasCredits": False, "unlimited": False}}}

    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=request)
    result = session.compact_thread()
    assert result.interrupted
    assert methods == ["account/read", "account/rateLimits/read"]


def test_codex_app_server_honors_stop_during_usage_check():
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    session = CodexAppServerSession()
    def request(method, params, timeout):
        methods.append(method)
        if method == "account/read":
            return {"account": {"type": "chatgpt", "planType": "pro"}, "requiresOpenaiAuth": True}
        session._interrupt_event.set()
        return {"ordinaryUsageAllowed": True, "rateLimits": {
            "primary": {"usedPercent": 10, "resetsAt": int(time.time()) + 3600},
            "credits": {"hasCredits": False, "unlimited": False}}}

    session._thread_id = "existing"
    session._resolved_model_provider = "openai"
    session._client = SimpleNamespace(request=request)
    result = session.run_turn("synthetic")
    assert result.interrupted
    assert methods == ["account/read", "account/rateLimits/read"]


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("provider_data", [
    {},
    {"modelProvider": "third-party"},
    {"modelProvider": "openai", "thread_provider": "third-party"},
])
def test_codex_app_server_blocks_unknown_or_conflicting_resolved_provider(resume, provider_data):
    from agent.transports.codex_app_server_session import CodexAppServerSession

    methods = []
    class Client:
        def initialize(self, **kwargs):
            return {}

        def request(self, method, params, timeout):
            methods.append(method)
            thread = {"id": "thread-1"}
            if "thread_provider" in provider_data:
                thread["modelProvider"] = provider_data["thread_provider"]
            result = {"thread": thread}
            if "modelProvider" in provider_data:
                result["modelProvider"] = provider_data["modelProvider"]
            return result

    session = CodexAppServerSession(
        resume_thread_id="thread-1" if resume else None, client_factory=lambda **kwargs: Client()
    )
    result = session.run_turn("synthetic")
    assert result.error
    assert methods == ["thread/resume" if resume else "thread/start"]
