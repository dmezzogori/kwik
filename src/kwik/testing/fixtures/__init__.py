"""
Testing fixtures for Kwik application.

This package provides pytest fixtures and factory functions for testing,
including database sessions, user management, and authentication contexts.
"""

from .core_fixtures import (
    admin_context,
    admin_user,
    engine,
    no_user_context,
    postgres,
    regular_user,
    session,
    settings,
)
from .factories import permission_factory, role_factory, user_factory
from .transactions import rolled_back_session

__all__ = [
    "admin_context",
    "admin_user",
    "engine",
    "no_user_context",
    "permission_factory",
    "postgres",
    "regular_user",
    "role_factory",
    "rolled_back_session",
    "session",
    "settings",
    "user_factory",
]
