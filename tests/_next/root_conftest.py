"""Activate the kwik testing plugin for all tests, and the fixtures shared by the test suite."""

from __future__ import annotations

from tests._next.support import *  # noqa: F403
from tests.shared import *  # noqa: F403

pytest_plugins = ("kwik._next.testing.fixtures", "pytester")
