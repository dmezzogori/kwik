"""
An application with one database connection: a password that is hashed holds none, and may then get none.

Others go on being answered, and the auth session store gets one at a login. When the method finds no connection
afterwards, it has failed, and nothing that the caller does later writes its password.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter
from sqlalchemy import select, text, update
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

import kwik.crud.users as users_module
from kwik.api.api import build_api_router
from kwik.applications import Kwik
from kwik.auth import InMemoryAuthSessionStore
from kwik.crud import Context, CRUDUsers, crud_users
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import AuthenticationFailedError
from kwik.exceptions.base import TokenValidationError
from kwik.schemas import UserPasswordChange
from kwik.security import generate_password_reset_token, hash_password, verify_password, verify_password_reset_token
from tests.app_models import Role, User
from tests.shared import marker_name

if TYPE_CHECKING:
    from kwik.auth import AuthSession
    from kwik.crud import MaybeUserCtx
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from tests.shared import ReplaceCRUDUsers

API = "/api/v1"
ONE_CONNECTION = {"POSTGRES_POOL_SIZE": 1, "POSTGRES_MAX_OVERFLOW": 0, "POSTGRES_POOL_TIMEOUT": 0.1}
# The one that the seed gives to `regular_user`.
OLD_PASSWORD = "regularpassword123"
NEW_PASSWORD = "the-password-of-later"
OTHER_PASSWORD = "the-password-of-meanwhile"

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


class StampingCRUDUsers(CRUDUsers):
    """A class that sets something on the user at each login."""

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Check the password, and set the surname."""
        user = await super().authenticate(email=email, password=password, context=context)
        user.surname = "Stamped"
        return user


@pytest.mark.parametrize("replaced", [CRUDUsers, StampingCRUDUsers])
async def test_a_login_leaves_the_connection_to_the_store(
    concurrent_client: KwikClient,
    regular_user: User,
    replace_crud_users: ReplaceCRUDUsers,
    replaced: type,
) -> None:
    """A store that saves the session on a connection of its own gets the only one, as many logins at once need it."""
    replace_crud_users(replaced)
    state = concurrent_client.app.state

    class BusyStore(InMemoryAuthSessionStore):
        async def create(self, session: AuthSession) -> None:
            async with state.SessionLocal() as own:
                await own.execute(text("SELECT 1"))
            await super().create(session)

    state.auth_session_store = BusyStore()

    login = await concurrent_client.post(
        f"{API}/login/access-token", data={"username": regular_user.email, "password": OLD_PASSWORD}
    )

    assert login.status_code == HTTPStatus.OK


@pytest.mark.parametrize(("with_token", "refusal"), [(False, AuthenticationFailedError), (True, TokenValidationError)])
async def test_a_password_without_a_connection_is_not_written_later(  # noqa: PLR0913
    concurrent_client: KwikClient,
    regular_user: User,
    settings: BaseKwikSettings,
    monkeypatch: pytest.MonkeyPatch,
    refusal: type[Exception],
    *,
    with_token: bool,
) -> None:
    """The caller goes on after the error, and after that of a second try, and commits what else it has."""
    sessions = concurrent_client.app.state.SessionLocal
    names = [marker_name(), marker_name()]
    other_hash = await hash_password(OTHER_PASSWORD)

    async with sessions() as holder, sessions() as session:
        context = Context(session=session, user=None)

        async def hash_and_lose(password: str) -> str:
            monkeypatch.setattr(users_module, "hash_password", hash_password)
            await holder.execute(update(User).where(User.id == regular_user.id).values(hashed_password=other_hash))
            await holder.commit()
            await holder.execute(text("SELECT 1"))
            return await hash_password(password)

        async def change() -> None:
            if with_token:
                await crud_users.reset_password(email=regular_user.email, password=NEW_PASSWORD, context=context)
            else:
                passwords = UserPasswordChange(old_password=OLD_PASSWORD, new_password=NEW_PASSWORD)
                await crud_users.change_password(user_id=regular_user.id, obj_in=passwords, context=context)

        user = await session.get(User, regular_user.id)
        await session.commit()
        if with_token:
            token = generate_password_reset_token(
                email=user.email, settings=settings, password_hash=user.hashed_password
            )
            assert await verify_password_reset_token(token, settings=settings, context=context) == user.email
        monkeypatch.setattr(users_module, "hash_password", hash_and_lose)

        for name, error in zip(names, (PoolTimeoutError, refusal), strict=True):
            with pytest.raises(error):
                await change()
            await holder.rollback()
            session.add(Role(name=name, is_active=True, creator_user_id=user.id))
            await session.commit()

        assert set(await session.scalars(select(Role.name).where(Role.name.in_(names)))) == set(names)
        written = await session.scalar(select(User.hashed_password).where(User.id == user.id))
    assert verify_password(OTHER_PASSWORD, written)
