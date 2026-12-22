"""Activate the kwik testing plugin for all tests, and the fixtures shared by the test suite."""

from __future__ import annotations

# The modules with the suite's own fixtures are plugins too. An import of them here would import the testing plugin
# before pytest can rewrite its asserts.
pytest_plugins = ("kwik._next.testing.fixtures", "pytester", "tests._next.support", "tests.shared")
