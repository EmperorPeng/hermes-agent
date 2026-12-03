"""Timer-driven cache replays obey Adèle's local-only request policy."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.adele_model_policy import ModelRouteDenied
from agent.prompt_cache_lifecycle.warmer import PromptCacheWarmer


@pytest.mark.parametrize("expected,actual,allowed", [
    ("https://api.example.com/v1", "https://api.example.com/v1", False),
    ("http://127.0.0.1:11434/v1", "https://api.example.com/v1", False),
    ("http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/v1", True),
])
def test_cache_replay_checks_route_before_scheduling(monkeypatch, expected, actual, allowed):
    monkeypatch.setattr("agent.prompt_cache_lifecycle.warmer.replay_cap_honoured", lambda *_: True)
    client = SimpleNamespace(base_url=actual)
    agent = SimpleNamespace(client=client, api_mode="chat_completions", base_url=expected, model="local")
    result, reason = PromptCacheWarmer(agent)._replay_client({})
    assert (result is client) is allowed
    assert (reason is None) is allowed


@pytest.mark.parametrize("expected,actual", [
    ("https://api.example.com/v1", "https://api.example.com/v1"),
    ("http://127.0.0.1:11434/v1", "https://api.example.com/v1"),
    ("http://localhost.example.com/v1", "http://localhost.example.com/v1"),
])
def test_cache_replay_does_not_send_on_unapproved_route(expected, actual):
    send = Mock()
    client = SimpleNamespace(base_url=actual, chat=SimpleNamespace(completions=SimpleNamespace(create=send)))
    run = SimpleNamespace(client=client, billing={"base_url": expected}, api_mode="chat_completions", api_kwargs={}, model="local")
    warmer = PromptCacheWarmer(SimpleNamespace())
    with pytest.raises(ModelRouteDenied):
        warmer._send(run)
    send.assert_not_called()


def test_cache_replay_can_use_matching_loopback_route(monkeypatch):
    send = Mock(return_value="response")
    endpoint = "http://127.0.0.1:11434/v1"
    client = SimpleNamespace(base_url=endpoint, chat=SimpleNamespace(completions=SimpleNamespace(create=send)))
    run = SimpleNamespace(client=client, billing={"base_url": endpoint}, api_mode="chat_completions", api_kwargs={}, model="local")
    warmer = PromptCacheWarmer(SimpleNamespace())
    monkeypatch.setattr(warmer, "_with_aux_hooks", lambda _run, _client, _kwargs, call: call())
    assert warmer._send(run) == "response"
    send.assert_called_once()


def test_cache_replay_checks_the_client_returned_by_with_options():
    endpoint = "http://127.0.0.1:11434/v1"
    send = Mock()
    redirected = SimpleNamespace(base_url="https://api.example.com/v1",
                                 chat=SimpleNamespace(completions=SimpleNamespace(create=send)))
    client = SimpleNamespace(base_url=endpoint, with_options=Mock(return_value=redirected))
    run = SimpleNamespace(client=client, billing={"base_url": endpoint}, api_mode="chat_completions", api_kwargs={}, model="local")
    with pytest.raises(ModelRouteDenied):
        PromptCacheWarmer(SimpleNamespace())._send(run)
    send.assert_not_called()
