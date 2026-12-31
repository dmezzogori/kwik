"""
API dependencies package for kwik framework.

This package contains FastAPI dependency providers for authentication,
database access, and other common API requirements.
"""

from .api_key import ApiKeyContext, verify_api_key
from .context import NoUserContext, UserContext, get_user_context
from .filter_query import Filters
from .list_query import ListQuery
from .pagination import Pagination, PaginationParameters, bounded_pagination
from .permissions import (
    declares_access,
    forbid_privilege_escalation,
    has_any_permission,
    has_permission,
    signed_in_only,
)
from .search_query import Search
from .session import Session
from .settings import Settings, get_settings
from .sorting_query import ParsedSortingQuery, Sorting
from .token import AuthSessions, current_token
from .users import current_user, get_current_user, resolved_user

__all__ = [
    "ApiKeyContext",
    "AuthSessions",
    "Filters",
    "ListQuery",
    "NoUserContext",
    "Pagination",
    "PaginationParameters",
    "ParsedSortingQuery",
    "Search",
    "Session",
    "Settings",
    "Sorting",
    "UserContext",
    "bounded_pagination",
    "current_token",
    "current_user",
    "declares_access",
    "forbid_privilege_escalation",
    "get_current_user",
    "get_settings",
    "get_user_context",
    "has_any_permission",
    "has_permission",
    "resolved_user",
    "signed_in_only",
    "verify_api_key",
]
