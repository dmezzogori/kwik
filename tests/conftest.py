"""Activate the `kwik.testing.fixtures` pytest plugin for all tests."""

from __future__ import annotations

import pytest

pytest_plugins = ("kwik.testing.fixtures", "pytester")


@pytest.fixture
def production_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Production environment with no secret key configured."""
    monkeypatch.delenv("KWIK_SECRET_KEY", raising=False)
    monkeypatch.setenv("KWIK_APP_ENV", "production")
    return monkeypatch
