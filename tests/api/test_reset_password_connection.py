"""An application with one database connection goes on answering while a forgotten password is replaced."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter
from sqlalchemy import text

import kwik.crud.users as users_module
from kwik.api.api import build_api_router
from kwik.applications import Kwik
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.security import generate_password_reset_token, hash_password

if TYPE_CHECKING:
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

API = "/api/v1"
ONE_CONNECTION = {"POSTGRES_POOL_SIZE": 1, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": 0.1}
NEW_PASSWORD = "the-password-of-later"

router = APIRouter()
router.include_router(build_api_router())


@router.get("/number")
async def read_number(session: Session) -> int:
    """Send one statement."""
    return await session.scalar(text("SELECT 1"))


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application whose requests share one connection."""
    return Kwik(settings=settings.model_copy(update=ONE_CONNECTION), api_router=router)


async def test_another_request_is_answered_during_the_hashing(
    concurrent_client: KwikClient, regular_user: User, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It gets the connection that the reset has given back, and the reset then writes the password."""
    meanwhile: list[HTTPStatus] = []

    async def hash_and_ask(password: str) -> str:
        meanwhile.append((await concurrent_client.get(f"{API}/number")).status_code)
        return await hash_password(password)

    monkeypatch.setattr(users_module, "hash_password", hash_and_ask)
    token = generate_password_reset_token(
        email=regular_user.email, settings=settings, password_hash=regular_user.hashed_password
    )

    reset = await concurrent_client.post(f"{API}/login/reset-password", json={"token": token, "password": NEW_PASSWORD})
    login = await concurrent_client.post(
        f"{API}/login/access-token", data={"username": regular_user.email, "password": NEW_PASSWORD}
    )

    assert meanwhile == [HTTPStatus.OK]
    assert reset.status_code == HTTPStatus.OK
    assert login.status_code == HTTPStatus.OK
