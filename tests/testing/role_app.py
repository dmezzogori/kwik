"""
An application for the tests of the test client: endpoints that read and write roles on the request's session.

`role_application` builds it. `DatabaseAuthSessionStore` keeps auth sessions in a table, through the database session it
is given, as an application's own store does.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - SQLAlchemy resolves the mapped annotations at runtime
from typing import TYPE_CHECKING

from fastapi import APIRouter, BackgroundTasks, Request
from sqlalchemy import DateTime, String, delete, func, select, text, update
from sqlalchemy.orm import Mapped, mapped_column

from kwik.applications import Kwik
from kwik.auth import AuthSession, InMemoryAuthSessionStore
from kwik.dependencies import (  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
    Session,
    current_token,
    current_user,
)
from kwik.models import Base, Role

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik.settings import BaseKwikSettings

API = "/api/v1"
HEALTH_PATH = f"{API}/health"
ROLES_PATH = f"{API}/roles"
CRASH_PATH = f"{API}/crash"
HELD_PATH = f"{API}/held"
ASLEEP_PATH = f"{API}/asleep"
ACT_PATH = f"{API}/act"
CALLER_PATH = f"{API}/caller"
IMPERSONATION_PATH = f"{API}/impersonation"
CRASH = "the endpoint failed after its commit"
HEALTHY = {"status": "ok"}
ID_LENGTH = 100
# A statement that runs far longer than any test waits.
SLEEP = "SELECT pg_sleep(60)"

router = APIRouter()


class SavedAuthSession(Base):
    """An auth session in the database."""

    __tablename__ = "kwik_test_auth_session"

    id: Mapped[str] = mapped_column(String(ID_LENGTH), primary_key=True)
    user_id: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_token_id: Mapped[str] = mapped_column(String(ID_LENGTH))
    impersonator_user_id: Mapped[int | None]
    parent_session_id: Mapped[str | None] = mapped_column(String(ID_LENGTH))


class DatabaseAuthSessionStore(InMemoryAuthSessionStore):
    """
    An auth session store that writes through the database session it is given, and leaves the flush to it.

    Only `create` and `get` use the database. The other methods are inherited to complete the store: no test here
    reaches them, and they would find no record.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Keep the records in `SavedAuthSession` rows of `session`."""
        super().__init__()
        self._session = session

    async def create(self, session: AuthSession) -> None:
        """Add the record's row, without a flush."""
        self._session.add(
            SavedAuthSession(
                id=session.id,
                user_id=session.user_id,
                created_at=session.created_at,
                expires_at=session.expires_at,
                refresh_token_id=session.refresh_token_id,
                impersonator_user_id=session.impersonator_user_id,
                parent_session_id=session.parent_session_id,
            )
        )

    async def get(self, session_id: str) -> AuthSession | None:
        """Read the record's row."""
        row = await self._session.get(SavedAuthSession, session_id)
        if row is None:
            return None
        return AuthSession(
            id=row.id,
            user_id=row.user_id,
            created_at=row.created_at,
            expires_at=row.expires_at,
            refresh_token_id=row.refresh_token_id,
            impersonator_user_id=row.impersonator_user_id,
            parent_session_id=row.parent_session_id,
        )


def database_store(
    _request: Request | None, session: AsyncSession, _settings: BaseKwikSettings
) -> DatabaseAuthSessionStore:
    """Build the store of a request, or of a caller outside a request, on its database session."""
    return DatabaseAuthSessionStore(session)


@router.get("/health")
async def health() -> dict[str, str]:
    """Answer without the database."""
    return HEALTHY


@router.get("/roles")
async def read_role_count(name: str, session: Session) -> dict[str, int]:
    """Count the roles named `name` that the request's session sees."""
    return {"count": await count_roles(session, name)}


@router.post("/roles")
async def create_role(name: str, creator_id: int, session: Session) -> dict[str, int]:
    """Add a role."""
    role = Role(name=name, is_active=True, creator_user_id=creator_id)
    session.add(role)
    await session.flush()
    return {"id": role.id}


@router.put("/roles/{role_id}")
async def rename_role(role_id: int, name: str, session: Session) -> None:
    """Give the role another name."""
    await session.execute(update(Role).where(Role.id == role_id).values(name=name))


@router.delete("/roles/{role_id}")
async def delete_role(role_id: int, session: Session) -> None:
    """Delete the role."""
    await session.execute(delete(Role).where(Role.id == role_id))


@router.put("/roles/{role_id}/deactivation")
async def deactivate_role(role_id: int, session: Session) -> None:
    """Deactivate the role."""
    await session.execute(update(Role).where(Role.id == role_id).values(is_active=False))


@router.put("/held/{role_id}")
async def rename_role_and_wait(request: Request, role_id: int, name: str, session: Session) -> None:
    """Give the role another name, commit, call the state's `reached`, and wait for its `release` event."""
    await session.execute(update(Role).where(Role.id == role_id).values(name=name))
    await session.commit()
    request.app.state.reached()
    await request.app.state.release.wait()


@router.post("/act")
async def act(request: Request, background: BackgroundTasks) -> None:
    """Do what the test put into the state as `act`."""
    await request.app.state.act(background)


@router.get("/asleep")
async def sleep_in_the_database(session: Session) -> None:
    """Wait for a statement that does not end."""
    await session.execute(text(SLEEP))


@router.put("/crash/{role_id}")
async def rename_role_and_crash(role_id: int, name: str, session: Session) -> None:
    """Give the role another name, commit, and fail."""
    await session.execute(update(Role).where(Role.id == role_id).values(name=name))
    await session.commit()
    raise RuntimeError(CRASH)


@router.api_route("/caller", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def describe_caller(request: Request, user: current_user) -> dict[str, object]:
    """Say who sent the request, from where and with which method."""
    assert request.client is not None
    return {"method": request.method, "user_id": user.id, "peer": [request.client.host, request.client.port]}


@router.api_route("/impersonation", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def describe_impersonation(user: current_user, token: current_token) -> dict[str, object]:
    """Say whose account the request has, and who impersonates that user."""
    return {"user_id": user.id, "impersonator": token.kwik_impersonate}


def role_application(settings: BaseKwikSettings, **stores: object) -> Kwik:
    """Return a new application with the endpoints of this module; `stores` are the store arguments of `Kwik`."""
    return Kwik(settings=settings, api_router=router, **stores)


async def count_roles(session: AsyncSession, name: str) -> int:
    """Return how many roles named `name` the session sees."""
    return await session.scalar(select(func.count()).select_from(Role).where(Role.name == name)) or 0


async def count_roles_outside(engine: AsyncEngine, name: str) -> int:
    """Return how many roles named `name` another connection sees: only committed ones."""
    async with engine.connect() as connection:
        return await connection.scalar(select(func.count()).select_from(Role).where(Role.name == name)) or 0
