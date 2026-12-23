"""
The application of every scenario but `minimal`: kwik's own routes and two routes of the benchmark.

It serves both versions: what a user of each writes differently is in the two branches of the `if` below. With
`BENCH_STORE=1` it has an auth session store that works in the database session of the request.
"""

import os
from dataclasses import fields
from datetime import datetime
from importlib.util import find_spec

from fastapi import APIRouter
from sqlalchemy import DateTime, ForeignKey, String, select
from sqlalchemy.orm import Mapped, mapped_column

from kwik import Kwik
from kwik.api import build_api_router
from kwik.auth import AuthSession
from kwik.dependencies import Session
from kwik.models import Base, TimeStampsMixin
from kwik.settings import BaseKwikSettings

WITH_STORE = os.environ.get("BENCH_STORE") == "1"
# About 40 ms on a processor of 2019.
BURN_STEPS = 800_000
AUTH_SESSION_FIELDS = [field.name for field in fields(AuthSession)]


class Item(Base, TimeStampsMixin):
    """A row that the scenario `bulk_update` changes. The items of one group are changed together."""

    __tablename__ = "bench_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(index=True)
    name: Mapped[str] = mapped_column(String(64))
    quantity: Mapped[int]


class AuthSessionRow(Base):
    """An auth session as the store keeps it."""

    __tablename__ = "bench_auth_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_token_id: Mapped[str] = mapped_column(String(64))
    impersonator_user_id: Mapped[int | None]
    parent_session_id: Mapped[str | None] = mapped_column(String(64), index=True)
    previous_refresh_token_id: Mapped[str | None] = mapped_column(String(64))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def record(self) -> AuthSession:
        """Return the row as the record that kwik works with."""
        return AuthSession(**{name: getattr(self, name) for name in AUTH_SESSION_FIELDS})


def burn() -> int:
    """Keep a processor busy with a fixed amount of work in Python, which holds the interpreter's lock."""
    total = 0
    for step in range(BURN_STEPS):
        total += step % 7
    return total


router = APIRouter()
router.include_router(build_api_router())
settings = BaseKwikSettings()

if find_spec("kwik.concurrency") is None:  # kwik 1.18
    from kwik.dependencies.token import _get_auth_session_store

    class SqlStore:
        """The part of a store that signing in and authenticated requests use."""

        def __init__(self, session: Session) -> None:
            """Work in `session`, which kwik commits or rolls back."""
            self.session = session

        def create(self, session: AuthSession) -> None:
            """Add the record of a new session."""
            self.session.add(AuthSessionRow(**vars(session)))
            self.session.flush()

        def get(self, session_id: str) -> AuthSession | None:
            """Return the record of a session."""
            row = self.session.get(AuthSessionRow, session_id)
            return None if row is None else row.record()

    def sql_store(session: Session) -> SqlStore:
        """Return the store of a request."""
        return SqlStore(session)

    @router.post("/items/{group_id}/update")
    def update_items(group_id: int, session: Session) -> dict[str, int]:
        """Change every item of a group."""
        items = session.scalars(select(Item).where(Item.group_id == group_id).order_by(Item.id)).all()
        for item in items:
            item.quantity += 1
        session.flush()
        return {"updated": len(items)}

    @router.get("/burn")
    def run_burn() -> int:
        """Answer after `burn`."""
        return burn()

    app = Kwik(settings=settings, api_router=router)
    if WITH_STORE:
        app.app.dependency_overrides[_get_auth_session_store] = sql_store

else:
    from kwik.concurrency import run_blocking

    class SqlStore:
        """
        The part of a store that signing in and authenticated requests use.

        kwik refuses a store that lacks one of the other methods; no scenario calls them.
        """

        def __init__(self, session: Session) -> None:
            """Work in `session`, which kwik commits or rolls back."""
            self.session = session

        async def create(self, session: AuthSession) -> None:
            """Add the record of a new session."""
            self.session.add(AuthSessionRow(**vars(session)))
            await self.session.flush()

        async def get(self, session_id: str) -> AuthSession | None:
            """Return the record of a session."""
            row = await self.session.get(AuthSessionRow, session_id)
            return None if row is None else row.record()

        async def update(self, session: AuthSession) -> None:
            """Not needed here."""
            raise NotImplementedError

        async def rotate(self, session_id: str, **change: object) -> AuthSession | None:
            """Not needed here."""
            raise NotImplementedError

        async def revoke(self, session_id: str, *, at: datetime) -> None:
            """Not needed here."""
            raise NotImplementedError

        async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
            """Not needed here."""
            raise NotImplementedError

    def sql_store(_request: object, session: Session, _settings: BaseKwikSettings) -> SqlStore:
        """Return the store of a request."""
        return SqlStore(session)

    @router.post("/items/{group_id}/update")
    async def update_items(group_id: int, session: Session) -> dict[str, int]:
        """Change every item of a group."""
        items = (await session.scalars(select(Item).where(Item.group_id == group_id).order_by(Item.id))).all()
        for item in items:
            item.quantity += 1
        await session.flush()
        return {"updated": len(items)}

    @router.get("/burn")
    async def run_burn() -> int:
        """Answer after `burn`, which runs in a thread so that the event loop goes on."""
        return await run_blocking(burn)

    app = Kwik(settings=settings, api_router=router, auth_session_store_factory=sql_store if WITH_STORE else None)
