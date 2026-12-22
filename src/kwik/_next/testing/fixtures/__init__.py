"""
Pytest fixtures for testing kwik applications.

Load the package as a plugin, `pytest_plugins = ("kwik._next.testing.fixtures",)`, and set
`asyncio_default_fixture_loop_scope = "session"` in the pytest configuration. The plugin's hooks, the bcrypt memo
fixtures and the engine registry are part of the plugin but not of the public names.
"""

from __future__ import annotations

from kwik._next.testing.fixtures.core_fixtures import (
    admin_context,
    admin_user,
    engine,
    engine_registry,  # noqa: F401
    kwik_schema,
    no_user_context,
    postgres,
    regular_user,
    session,
    settings,
)
from kwik._next.testing.fixtures.factories import permission_factory, role_factory, user_factory
from kwik._next.testing.fixtures.runner_fixture import task_runner
from kwik._next.testing.fixtures.transactions import bind_app_sessions, rolled_back_session
from kwik._next.testing.plugin import pytest_collection_modifyitems, pytest_configure  # noqa: F401
from kwik._next.testing.seed import seed_admin_user
from kwik.testing.fixtures.bcrypt_memo import _kwik_bcrypt_memo, _kwik_bcrypt_memo_scope  # noqa: F401

__all__ = [
    "admin_context",
    "admin_user",
    "bind_app_sessions",
    "engine",
    "kwik_schema",
    "no_user_context",
    "permission_factory",
    "postgres",
    "regular_user",
    "role_factory",
    "rolled_back_session",
    "seed_admin_user",
    "session",
    "settings",
    "task_runner",
    "user_factory",
]
