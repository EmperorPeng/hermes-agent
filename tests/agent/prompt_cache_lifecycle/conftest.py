"""Exercise upstream cache mechanics with synthetic routes; Adèle policy is tested separately."""

import pytest


@pytest.fixture(autouse=True)
def isolate_lifecycle_from_adele_route_policy(monkeypatch):
    monkeypatch.setattr("agent.prompt_cache_lifecycle.warmer._require_local_cache_warm_route", lambda *_: None)
