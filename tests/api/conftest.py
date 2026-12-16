"""API-specific pytest fixtures for FastAPI testing with authentication support."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.testing import IdentityAwareTestClient

if TYPE_CHECKING:
    from collections.abc import Generator

    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.worker_client import WorkerClientRegistry


@pytest.fixture(scope="session")
def legacy_kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Create a Kwik application instance without an auth session store (kwik 1.13 behaviour)."""
    return Kwik(settings=settings, api_router=api_router)


@pytest.fixture
def legacy_client(
    legacy_kwik_app: Kwik, session: Session, _kwik_worker_clients: WorkerClientRegistry
) -> Generator[TestClient, None, None]:
    """Set up an HTTP client for the application without an auth session store."""
    with _kwik_worker_clients.worker_client(legacy_kwik_app.app).bind(session) as test_client:
        yield test_client


@pytest.fixture
def identity_aware_client(client: TestClient, settings: BaseKwikSettings) -> IdentityAwareTestClient:
    """TestClient with identity-aware authentication context switching; the session store is read from ``app.state``."""
    return IdentityAwareTestClient(client, settings)
