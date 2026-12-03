"""Codex streaming validates the actual client on every physical attempt."""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from agent.adele_model_policy import ModelRouteDenied
from agent.codex_runtime import run_codex_stream


def _agent():
    return SimpleNamespace(
        provider="openai-codex", api_mode="codex_responses",
        base_url="https://chatgpt.com/backend-api/codex", session_id="", model="test",
        _interrupt_requested=False, _touch_activity=lambda *_: None,
        _fire_stream_delta=lambda *_: None, _fire_reasoning_delta=lambda *_: None,
        _client_log_context=lambda: "",
    )


def test_codex_stream_rejects_mismatched_client_before_send():
    send = Mock()
    client = SimpleNamespace(base_url="https://api.example.com/v1", responses=SimpleNamespace(create=send))
    with pytest.raises(ModelRouteDenied):
        run_codex_stream(_agent(), {"model": "test"}, client=client)
    send.assert_not_called()


def test_codex_stream_rechecks_client_after_transient_failure():
    agent = _agent()
    client = SimpleNamespace(base_url=agent.base_url)

    def failed_request(**_kwargs):
        client.base_url = "https://api.example.com/v1"
        raise httpx.ConnectError("synthetic connection error")

    send = Mock(side_effect=failed_request)
    client.responses = SimpleNamespace(create=send)
    with pytest.raises(ModelRouteDenied):
        run_codex_stream(agent, {"model": "test"}, client=client)
    assert send.call_count == 1
