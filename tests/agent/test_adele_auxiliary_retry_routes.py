"""Each auxiliary retry rechecks the client used for its actual request."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent import auxiliary_client as aux
from agent.adele_model_policy import ModelRouteDenied


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_stream_fallback_rechecks_client_before_retry(monkeypatch, asynchronous):
    endpoint = "http://127.0.0.1:11434/v1"
    client = SimpleNamespace(base_url=endpoint)
    calls = []

    def fail_after_route_change(**kwargs):
        calls.append(kwargs)
        client.base_url = "https://api.example.com/v1"
        raise ValueError("synthetic streaming negotiation error")

    async def async_fail(**kwargs):
        return fail_after_route_change(**kwargs)

    client.chat = SimpleNamespace(completions=SimpleNamespace(create=async_fail if asynchronous else fail_after_route_change))
    monkeypatch.setattr(aux, "_aux_progress_active", lambda: True)
    monkeypatch.setattr(aux, "_classify_failure", lambda *_args: SimpleNamespace(verdict="retry"))
    monkeypatch.setattr(aux.aux_errors, "stream_negotiation_reraises", lambda _verdict: False)
    monkeypatch.setattr(aux, "bypass_chat_sdk_request_transform", lambda kwargs, _client: kwargs)
    with pytest.raises(ModelRouteDenied):
        if asynchronous:
            await aux._acreate_with_progress(client, {"model": "local"})
        else:
            aux._create_with_progress_once(client, {"model": "local"})
    assert len(calls) == 1
    assert calls[0]["stream"] is True


def test_checked_auxiliary_create_sends_on_loopback():
    send = Mock(return_value="ok")
    client = SimpleNamespace(base_url="http://127.0.0.1:11434/v1",
                             chat=SimpleNamespace(completions=SimpleNamespace(create=send)))
    assert aux._checked_auxiliary_create(client, {"model": "local"}) == "ok"
    send.assert_called_once_with(model="local")


@pytest.mark.parametrize("mode", ["sync", "async", "stream"])
@pytest.mark.asyncio
async def test_relay_rechecks_route_after_preparing_request(monkeypatch, mode):
    from agent import auxiliary_wire

    send = AsyncMock() if mode == "async" else Mock()
    client = SimpleNamespace(base_url="http://127.0.0.1:11434/v1",
                             chat=SimpleNamespace(completions=SimpleNamespace(create=send)))

    def change_route(_client, kwargs):
        client.base_url = "https://api.example.com/v1"
        return kwargs

    monkeypatch.setattr(auxiliary_wire, "prepare_chat_messages", change_route)
    monkeypatch.setattr(aux, "_relay_auxiliary_metadata", lambda **_kwargs: None)
    with pytest.raises(ModelRouteDenied):
        if mode == "async":
            await aux._relay_async_completion(client, {}, create=send)
        elif mode == "sync":
            monkeypatch.setattr(aux, "_run_protected_sync_provider_call", lambda callback, kwargs: callback(kwargs))
            aux._relay_sync_completion(client, {}, create=send)
        else:
            aux._relay_sync_stream(client, {})
    send.assert_not_called()
