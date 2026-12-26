"""
CRUD operations package for kwik framework.

This package provides Create, Read, Update, Delete operations for database models,
including automatic CRUD generation and specialized operations for user management and permissions.
Every operation that touches the database is a coroutine.
"""

from ._duplicates import refuse_duplicate
from .autocrud import ALL_FIELDS, AllFields, AutoCRUD, NoDatabaseConnectionError, sort_query
from .context import Context, MaybeUserCtx, NoUserCtx, UserCtx
from .permissions import crud_permissions
from .roles import crud_roles
from .users import CRUDUsers, crud_users

__all__ = [
    "ALL_FIELDS",
    "AllFields",
    "AutoCRUD",
    "CRUDUsers",
    "Context",
    "MaybeUserCtx",
    "NoDatabaseConnectionError",
    "NoUserCtx",
    "UserCtx",
    "crud_permissions",
    "crud_roles",
    "crud_users",
    "refuse_duplicate",
    "sort_query",
]
