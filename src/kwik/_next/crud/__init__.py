"""
CRUD operations package for kwik framework.

This package provides Create, Read, Update, Delete operations for database models,
including automatic CRUD generation and specialized operations for user management and permissions.
Every operation that touches the database is a coroutine.
"""

from .autocrud import AutoCRUD, NoDatabaseConnectionError, sort_query
from .context import Context, MaybeUserCtx, NoUserCtx, UserCtx
from .users import crud_users

__all__ = [
    "AutoCRUD",
    "Context",
    "MaybeUserCtx",
    "NoDatabaseConnectionError",
    "NoUserCtx",
    "UserCtx",
    "crud_users",
    "sort_query",
]
