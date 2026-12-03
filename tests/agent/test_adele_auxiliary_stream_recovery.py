"""The MoA Codex stream shortcut must enforce the auxiliary client route policy."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import auxiliary_client
from agent.adele_model_policy import ModelRouteDenied
from agent.auxiliary_stream_recovery import _open


@pytest.mark.parametrize("outer,inner", [
    ("https://api.example.com/v1", "https://api.example.com/v1"),
    ("https://chatgpt.com/backend-api/codex", "https://api.example.com/v1"),
])
def test_moa_codex_shortcut_rejects_unapproved_client(outer, inner):
    send = Mock()
    client = object.__new__(auxiliary_client.CodexAuxiliaryClient)
    client.base_url = outer
    client._real_client = SimpleNamespace(base_url=inner)
    client.chat = SimpleNamespace(completions=SimpleNamespace(create=send))
    with pytest.raises(ModelRouteDenied):
        _open(auxiliary_client, client, {}, SimpleNamespace(), "moa_aggregator")
    send.assert_not_called()


def test_moa_codex_shortcut_allows_matching_codex_route():
    send = Mock(return_value="result")
    client = object.__new__(auxiliary_client.CodexAuxiliaryClient)
    client.base_url = "https://chatgpt.com/backend-api/codex"
    client._real_client = SimpleNamespace(base_url=client.base_url)
    client.chat = SimpleNamespace(completions=SimpleNamespace(create=send))
    assert _open(auxiliary_client, client, {}, SimpleNamespace(), "moa_aggregator") == "result"
    send.assert_called_once_with()
