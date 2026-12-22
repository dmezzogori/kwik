"""
Kwik dependency injection for application settings.

This module provides:
- Settings: Annotated dependency for injecting current settings into Kwik app routes
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from fastapi.requests import HTTPConnection  # noqa: TC002 - FastAPI resolves annotations at runtime

from kwik.settings import BaseKwikSettings


async def _get_settings(request: HTTPConnection) -> BaseKwikSettings:
    """Return the application's settings, for an HTTP request or a WebSocket."""
    return request.app.state.settings


Settings = Annotated[BaseKwikSettings, Depends(_get_settings)]

__all__ = ["Settings"]
