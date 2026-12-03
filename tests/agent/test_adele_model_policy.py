"""Adèle's configured fallback candidate boundary."""

import sys
from types import ModuleType, SimpleNamespace

import pytest

from agent.adele_model_policy import fallback_candidate_allowed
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
