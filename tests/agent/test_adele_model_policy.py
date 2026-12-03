"""Adèle's configured fallback candidate boundary."""

import sys
from types import ModuleType, SimpleNamespace

import pytest

from agent.adele_model_policy import ModelRouteDenied, fallback_candidate_allowed, require_primary_route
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
