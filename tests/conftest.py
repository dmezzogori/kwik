"""Activate the `kwik.testing.fixtures` pytest plugin for all tests, and the fixtures shared by both test suites."""

from __future__ import annotations

from tests.shared import *  # noqa: F403

pytest_plugins = ("kwik.testing.fixtures", "kwik._next.testing.plugin", "pytester")
