"""
Fixtures and helpers shared by the 1.x and the 2.0 test suites.

They have no 2.0 counterpart, so both root conftests star-import this module.
"""

from __future__ import annotations

import pytest

__all__ = ["production_env"]


@pytest.fixture
def production_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Production environment with no secret key configured."""
    monkeypatch.delenv("KWIK_SECRET_KEY", raising=False)
    monkeypatch.setenv("KWIK_APP_ENV", "production")
    return monkeypatch
