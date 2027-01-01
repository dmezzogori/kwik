"""
CRUD operations package for kwik framework.

This package provides Create, Read, Update, Delete operations for database models,
including automatic CRUD generation and specialized operations for user management and permissions.
Every operation that touches the database is a coroutine.
"""

from ._duplicates import refuse_duplicate
from .api_keys import CRUDApiKeys, NewApiKey, crud_api_keys, use_crud_api_keys
from .autocrud import ALL_FIELDS, AllFields, AutoCRUD, NoDatabaseConnectionError, sort_query
from .context import Context, MaybeUserCtx, NoUserCtx, UserCtx
from .permissions import CRUDPermissions, crud_permissions, use_crud_permissions
from .roles import CRUDRoles, crud_roles, use_crud_roles
from .users import CRUDUsers, Invitation, crud_users, use_crud_users

__all__ = [
    "ALL_FIELDS",
    "AllFields",
    "AutoCRUD",
    "CRUDApiKeys",
    "CRUDPermissions",
    "CRUDRoles",
    "CRUDUsers",
    "Context",
    "Invitation",
    "MaybeUserCtx",
    "NewApiKey",
    "NoDatabaseConnectionError",
    "NoUserCtx",
    "UserCtx",
    "crud_api_keys",
    "crud_permissions",
    "crud_roles",
    "crud_users",
    "refuse_duplicate",
    "sort_query",
    "use_crud_api_keys",
    "use_crud_permissions",
    "use_crud_roles",
    "use_crud_users",
]
