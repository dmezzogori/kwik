"""
Pydantic schemas package for kwik framework.

This package contains Pydantic models for request/response validation, data serialization,
and API schema definitions across the kwik web framework.
"""

from __future__ import annotations

from .api_key import ApiKeyDefinition, ApiKeyIssued, ApiKeyProfile
from .auth import PasswordResetRequest, RefreshRequest, ResetTokenCheck
from .error import ErrorResponse
from .mixins import ORMMixin, RecordInfoMixin
from .pagination import Page, Paginated
from .permission import PermissionDefinition, PermissionProfile, PermissionUpdate
from .role import RoleDefinition, RolePermissionAssignment, RoleProfile, RoleUpdate, RoleUserAssignment
from .token import Token, TokenPayload
from .user import (
    AdminPasswordReset,
    NewPassword,
    UserPasswordChange,
    UserProfile,
    UserProfileUpdate,
    UserRegistration,
    UserSelfUpdate,
)

__all__ = [
    "AdminPasswordReset",
    "ApiKeyDefinition",
    "ApiKeyIssued",
    "ApiKeyProfile",
    "ErrorResponse",
    "NewPassword",
    "ORMMixin",
    "Page",
    "Paginated",
    "PasswordResetRequest",
    "PermissionDefinition",
    "PermissionProfile",
    "PermissionUpdate",
    "RecordInfoMixin",
    "RefreshRequest",
    "ResetTokenCheck",
    "RoleDefinition",
    "RolePermissionAssignment",
    "RoleProfile",
    "RoleUpdate",
    "RoleUserAssignment",
    "Token",
    "TokenPayload",
    "UserPasswordChange",
    "UserProfile",
    "UserProfileUpdate",
    "UserRegistration",
    "UserSelfUpdate",
]
