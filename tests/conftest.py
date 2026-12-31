"""Activate the kwik testing plugin for all tests, and the fixtures shared by the test suite."""

import pytest

# Every test runs with a class for each of kwik's tables, whether or not it imports one.
import tests.app_models  # noqa: F401

# Tests that several modules take over, whose asserts are to say what they have compared too.
pytest.register_assert_rewrite("tests.limiter_rules", "tests.store_rules")

# The modules with the suite's own fixtures are plugins too. An import of them here would import the testing plugin
# before pytest can rewrite its asserts.
pytest_plugins = ("kwik.testing.fixtures", "pytester", "tests.support", "tests.shared")
