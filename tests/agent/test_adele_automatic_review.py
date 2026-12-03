"""Unattended review must not start an unrequested cloud model fork."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import background_review as review


@pytest.mark.parametrize("base_url", ["https://chatgpt.com/backend-api/codex", "", None])
def test_automatic_review_does_not_construct_cloud_fork(monkeypatch, base_url):
    parent, token = SimpleNamespace(), object()
    build = Mock()
    finish = Mock()
    monkeypatch.setattr(review, "_resolve_review_runtime", lambda *_args: {"base_url": base_url})
    monkeypatch.setattr(review, "build_cache_parity_fork", build)
    monkeypatch.setattr(review, "finish_background_review_run", finish)
    review._run_review_fork(parent, [], "prompt", {}, token, review._ReviewForkState(), explicit=False)
    build.assert_not_called()
    finish.assert_called_once_with(parent, token)


@pytest.mark.parametrize("base_url,explicit", [
    ("http://127.0.0.1:11434/v1", False),
    ("https://chatgpt.com/backend-api/codex", True),
])
def test_local_or_explicit_review_reaches_fork(monkeypatch, base_url, explicit):
    route = {"base_url": base_url}
    monkeypatch.setattr(review, "_resolve_review_runtime", lambda *_args: route)
    build = Mock(side_effect=RuntimeError("fork reached"))
    monkeypatch.setattr(review, "build_cache_parity_fork", build)
    with pytest.raises(RuntimeError, match="fork reached"):
        review._run_review_fork(SimpleNamespace(), [], "prompt", {}, None, review._ReviewForkState(), explicit=explicit)
    assert build.call_args.kwargs["resolved_runtime"] is route
