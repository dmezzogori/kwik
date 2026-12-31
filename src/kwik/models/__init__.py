"""
Data models package for kwik framework.

It has the columns of kwik's tables for users, roles, permissions and API keys, from which the application declares its
classes: ``class User(UserColumns, Base)``. `kwik.models.plain` has a class without additions for each of them.
"""

from typing import TYPE_CHECKING

from kwik._removed_names import removed_names

from . import _audit_user  # noqa: F401 - its events belong to every model
from ._registry import ModelNotDeclaredError, check_models
from .api_key import ApiKeyColumns
from .base import Base
from .mixins import RecordInfoMixin, TimeStampsMixin, UserMixin
from .user import PermissionColumns, RoleColumns, RolePermission, UserColumns, UserRole

__all__ = [
    "ApiKeyColumns",
    "Base",
    "ModelNotDeclaredError",
    "PermissionColumns",
    "RecordInfoMixin",
    "RoleColumns",
    "RolePermission",
    "TimeStampsMixin",
    "UserColumns",
    "UserMixin",
    "UserRole",
    "check_models",
]

if not TYPE_CHECKING:
    __getattr__ = removed_names(
        __name__, in_3_0={name: f"kwik.models.plain.{name}" for name in ("ApiKey", "Permission", "Role", "User")}
    )
