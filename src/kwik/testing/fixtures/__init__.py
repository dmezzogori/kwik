"""
Testing fixtures for Kwik application.

This package provides pytest fixtures and factory functions for testing,
including database sessions, user management, and authentication contexts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .bcrypt_memo import _kwik_bcrypt_memo, _kwik_bcrypt_memo_scope
from .core_fixtures import (
    admin_context,
    admin_user,
    engine,
    no_user_context,
    postgres,
    regular_user,
    seed_admin_user,
    session,
    settings,
)
from .factories import permission_factory, role_factory, user_factory
from .transactions import rolled_back_session
from .worker_client import (
    DEFAULT_ALLOWED_THREAD_PREFIXES,
    WorkerClient,
    _kwik_worker_clients,
    auth_store,
    client,
    kwik_allowed_thread_prefixes,
    kwik_app,
)

if TYPE_CHECKING:
    import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Register the markers the kwik testing plugin defines."""
    config.addinivalue_line(
        "markers",
        "real_bcrypt: run with the real bcrypt functions, bypassing the memo of salts, hashes and checks",
    )


__all__ = [
    "DEFAULT_ALLOWED_THREAD_PREFIXES",
    "WorkerClient",
    "_kwik_bcrypt_memo",
    "_kwik_bcrypt_memo_scope",
    "_kwik_worker_clients",
    "admin_context",
    "admin_user",
    "auth_store",
    "client",
    "engine",
    "kwik_allowed_thread_prefixes",
    "kwik_app",
    "no_user_context",
    "permission_factory",
    "postgres",
    "regular_user",
    "role_factory",
    "rolled_back_session",
    "seed_admin_user",
    "session",
    "settings",
    "user_factory",
]
