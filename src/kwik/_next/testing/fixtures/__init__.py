"""
Pytest fixtures for testing kwik applications.

Load the package as a plugin, `pytest_plugins = ("kwik._next.testing.fixtures",)`, and set
`asyncio_default_fixture_loop_scope = "session"` in the pytest configuration. The plugin's hooks and the bcrypt memo
fixtures are part of the plugin but not of the public names.
"""

from __future__ import annotations

from kwik._next.testing.plugin import pytest_collection_modifyitems, pytest_configure  # noqa: F401
from kwik.testing.fixtures.bcrypt_memo import _kwik_bcrypt_memo, _kwik_bcrypt_memo_scope  # noqa: F401

__all__: list[str] = []
