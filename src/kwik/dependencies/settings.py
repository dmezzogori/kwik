"""
Kwik dependency injection for application settings.

This module provides:
- Settings: Annotated dependency for injecting current settings into Kwik app routes
- get_settings: the function behind it, for an application that annotates its own class of settings
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from fastapi.requests import HTTPConnection  # noqa: TC002 - FastAPI resolves annotations at runtime

from kwik.settings import BaseKwikSettings


async def _get_settings(request: HTTPConnection) -> BaseKwikSettings:
    """
    Return the application's settings, for an HTTP request or a WebSocket.

    An application with a class of its own gives a type checker that one::

        AppSettings = Annotated[MySettings, Depends(get_settings)]
    """
    return request.app.state.settings


# One function under both names: an override of either in `app.dependency_overrides` counts for the other too.
get_settings = _get_settings

Settings = Annotated[BaseKwikSettings, Depends(_get_settings)]

# For an endpoint of kwik that did not have the settings once: an application may call it without them.
_SettingsIfGiven = Annotated[BaseKwikSettings | None, Depends(_get_settings)]

__all__ = ["Settings", "get_settings"]
