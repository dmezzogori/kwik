"""Every endpoint that sets a password enforces the minimum length, and none hashes one on the event loop."""

from __future__ import annotations

import threading
from http import HTTPStatus
from typing import TYPE_CHECKING

import bcrypt
import pytest

from kwik._next.api.api import api_router
from kwik._next.applications import Kwik
from kwik._next.security import configure_password_policy, generate_password_reset_token
from kwik._next.testing.client import KwikClient
from kwik._next.testing.fixtures import bind_app_sessions
from kwik.core import DEFAULT_PASSWORD_MIN_LENGTH
from tests._next.support import running

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from kwik._next.testing import IdentityAwareTestClient
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

API = "/api/v1"
SHORT = "a" * (DEFAULT_PASSWORD_MIN_LENGTH - 1)
LONG_ENOUGH = "b" * DEFAULT_PASSWORD_MIN_LENGTH
LONGER_MINIMUM = DEFAULT_PASSWORD_MIN_LENGTH + 1
REGULAR_PASSWORD = "regularpassword123"
FIRST_PASSWORD = "the-first-new-password"
SECOND_PASSWORD = "the-second-new-password"


def _registration(email: str, password: str) -> dict[str, object]:
    """User creation payload."""
    return {"name": "p", "surname": "p", "email": email, "password": password, "is_active": True}


class TestPasswordPolicyRouter:
    """Short new passwords are a 422 on every route that sets one."""

    async def test_create_user(self, identity_aware_client: IdentityAwareTestClient, admin_user: User) -> None:
        """``POST /users/`` refuses a short password and accepts one of the minimum length."""
        short = await identity_aware_client.post_as(
            admin_user, f"{API}/users/", json=_registration("s@example.com", SHORT)
        )
        assert short.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        ok = await identity_aware_client.post_as(
            admin_user, f"{API}/users/", json=_registration("l@example.com", LONG_ENOUGH)
        )
        assert ok.status_code == HTTPStatus.OK

    async def test_change_own_password(
        self, identity_aware_client: IdentityAwareTestClient, regular_user: User
    ) -> None:
        """``PUT /users/me/password`` refuses a short new password."""
        response = await identity_aware_client.put_as(
            regular_user,
            f"{API}/users/me/password",
            json={"old_password": "regularpassword123", "new_password": SHORT},
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_change_password_by_id(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """``PUT /users/{id}/password`` refuses a short new password."""
        response = await identity_aware_client.put_as(
            admin_user,
            f"{API}/users/{regular_user.id}/password",
            json={"old_password": "regularpassword123", "new_password": SHORT},
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_admin_reset(
        self, identity_aware_client: IdentityAwareTestClient, admin_user: User, regular_user: User
    ) -> None:
        """``PUT /users/{id}/reset-password`` refuses a short new password."""
        response = await identity_aware_client.put_as(
            admin_user, f"{API}/users/{regular_user.id}/reset-password", json={"new_password": SHORT}
        )
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_token_reset(self, client: KwikClient) -> None:
        """``POST /login/reset-password`` refuses a short password before looking at the token."""
        response = await client.post(f"{API}/login/reset-password", json={"token": "irrelevant", "password": SHORT})
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY

    async def test_admin_seeded_with_short_password_can_log_in(self, client: KwikClient, settings: object) -> None:
        """The development superuser, seeded with "admin" through the bypass, still signs in."""
        response = await client.post(
            f"{API}/login/access-token",
            data={"username": settings.FIRST_SUPERUSER, "password": settings.FIRST_SUPERUSER_PASSWORD},  # type: ignore[attr-defined]
        )
        assert response.status_code == HTTPStatus.OK


@pytest.fixture
def _default_policy_afterwards() -> Generator[None, None, None]:
    """Put the process-wide minimum length back after a test that configures another."""
    yield
    configure_password_policy(min_length=DEFAULT_PASSWORD_MIN_LENGTH)


@pytest.mark.usefixtures("_default_policy_afterwards")
async def test_minimum_length_is_the_setting_of_the_application(
    settings: BaseKwikSettings, session: KwikAsyncSession
) -> None:
    """An application built with another PASSWORD_MIN_LENGTH refuses passwords of the default minimum length."""
    kwik = Kwik(settings=settings.model_copy(update={"PASSWORD_MIN_LENGTH": LONGER_MINIMUM}), api_router=api_router)
    async with running(kwik.app), bind_app_sessions(kwik.app, session), KwikClient(kwik.app) as client:
        response = await client.post(
            f"{API}/login/reset-password", json={"token": "irrelevant", "password": LONG_ENOUGH}
        )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", "password"]
    assert f"at least {LONGER_MINIMUM} characters" in error["msg"]


@pytest.fixture
def bcrypt_threads(monkeypatch: pytest.MonkeyPatch) -> list[threading.Thread]:
    """Record the thread of every bcrypt hash and check made during the test."""
    threads: list[threading.Thread] = []

    def recorded(function: Callable[..., object]) -> Callable[..., object]:
        def call(*args: object) -> object:
            threads.append(threading.current_thread())
            return function(*args)

        return call

    monkeypatch.setattr(bcrypt, "hashpw", recorded(bcrypt.hashpw))
    monkeypatch.setattr(bcrypt, "checkpw", recorded(bcrypt.checkpw))
    return threads


async def test_no_endpoint_uses_bcrypt_on_the_event_loop(  # noqa: PLR0913, PLR0917
    client: KwikClient,
    identity_aware_client: IdentityAwareTestClient,
    settings: BaseKwikSettings,
    admin_user: User,
    regular_user: User,
    bcrypt_threads: list[threading.Thread],
) -> None:
    """Every endpoint that checks or hashes a password does it in a worker thread, so other requests go on."""
    reset_token = generate_password_reset_token(
        email=regular_user.email, settings=settings, password_hash=regular_user.hashed_password
    )
    client.headers["Authorization"] = f"Bearer {await identity_aware_client.token_for(admin_user)}"
    regular_url = f"/users/{regular_user.id}"
    # In this order: each request needs the password that the ones before it left.
    requests = [
        ("POST", "/login/access-token", {"data": {"username": regular_user.email, "password": REGULAR_PASSWORD}}),
        ("POST", "/login/reset-password", {"json": {"token": reset_token, "password": FIRST_PASSWORD}}),
        (
            "PUT",
            f"{regular_url}/password",
            {"json": {"old_password": FIRST_PASSWORD, "new_password": SECOND_PASSWORD}},
        ),
        ("PUT", f"{regular_url}/reset-password", {"json": {"new_password": FIRST_PASSWORD}}),
        ("POST", "/users/", {"json": _registration("new@example.com", LONG_ENOUGH)}),
        (
            "PUT",
            "/users/me",
            {"json": {"email": "moved@example.com", "current_password": settings.FIRST_SUPERUSER_PASSWORD}},
        ),
        (
            "PUT",
            "/users/me/password",
            {"json": {"old_password": settings.FIRST_SUPERUSER_PASSWORD, "new_password": FIRST_PASSWORD}},
        ),
    ]
    for method, path, arguments in requests:
        bcrypt_threads.clear()

        response = await client.request(method, f"{API}{path}", **arguments)

        assert response.status_code == HTTPStatus.OK, (path, response.text)
        assert bcrypt_threads, path
        assert threading.current_thread() not in bcrypt_threads, path

    bcrypt_threads.clear()
    unknown = await client.post(
        f"{API}/login/access-token", data={"username": "nobody@example.com", "password": LONG_ENOUGH}
    )
    assert unknown.status_code == HTTPStatus.UNAUTHORIZED
    assert bcrypt_threads
    assert threading.current_thread() not in bcrypt_threads
