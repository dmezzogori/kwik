"""
API package for kwik framework.

This package contains FastAPI route definitions and API endpoints
for the kwik web framework.
"""

from ._schemas import PermissionSchemas, RoleSchemas, UserSchemas
from .api import api_router, build_api_router
from .health import build_health_router

__all__ = [
    "PermissionSchemas",
    "RoleSchemas",
    "UserSchemas",
    "api_router",
    "build_api_router",
    "build_health_router",
]
