"""API-specific pytest fixtures for FastAPI testing with authentication support."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter

from kwik._next.applications import Kwik
from kwik._next.testing import IdentityAwareTestClient
from kwik._next.testing.fixtures.app_client import bound_client

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from kwik._next.testing.client import KwikClient
    from kwik._next.testing.fixtures.app_client import LifespanRegistry
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings


@pytest.fixture(scope="session")
def legacy_kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Create a Kwik application instance without an auth session store (kwik 1.13 behaviour)."""
    # Without endpoints until kwik's own are complete in 2.0, like the plugin's `kwik_app`.
    return Kwik(settings=settings, api_router=APIRouter())


@pytest.fixture
async def legacy_client(
    legacy_kwik_app: Kwik,
    session: KwikAsyncSession,
    _kwik_lifespans: LifespanRegistry,
    kwik_allowed_thread_prefixes: tuple[str, ...],
) -> AsyncGenerator[KwikClient, None]:
    """Set up an HTTP client for the application without an auth session store."""
    async with bound_client(
        legacy_kwik_app.app,
        session,
        lifespans=_kwik_lifespans,
        allowed_thread_prefixes=kwik_allowed_thread_prefixes,
    ) as client:
        yield client


@pytest.fixture
def identity_aware_client(client: KwikClient, settings: BaseKwikSettings) -> IdentityAwareTestClient:
    """Client with identity-aware authentication context switching; the session store is read from ``app.state``."""
    return IdentityAwareTestClient(client, settings)
