"""
Sessions in a cookie, for people outside ``users``: the application has a table for them, and kwik does the rest.

`CookieSessions` works in the database session of the request. Only a hash of what is in the cookie is in the table.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import ColumnElement, DateTime, Engine, String, and_, delete, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, mapped_column

from kwik._routes import AccessRule, with_rule
from kwik._sqlalchemy_private import has_free_connection
from kwik._state import state_of
from kwik.database import _commit_own_transaction, _session_itself, async_session_scope
from kwik.exceptions import NotSignedInError
from kwik.logging import logger
from kwik.settings import _check_cookie_name

from ._cookies import _deletion, _read_cookie, _refuse_other_sites, _write_cookie
from .sql_limiter import _mapper_of

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from fastapi import Request, Response
    from sqlalchemy import CursorResult, Update
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["CookieSessionColumns", "CookieSessions"]

_TOKEN_BYTES: Final = 32
# A SHA-256 in hexadecimal digits.
_KEY_LENGTH: Final = 64

# The most that Chrome keeps a cookie, whatever it is asked for.
_LONGEST_COOKIE: Final = timedelta(days=400)

# The use is written when this part of the idle time has passed since the last one.
_PART_OF_IDLE: Final = 30


def _now() -> datetime:
    return datetime.now(UTC)


def _key_of(token: str) -> str:
    """Return the hash of a token, as the table has it. It needs no salt, since nobody can guess the token."""
    return hashlib.sha256(token.encode()).hexdigest()


class CookieSessionColumns:
    """
    The columns of a table for :class:`CookieSessions`, for a model of the application.

    ``class MemberSession(CookieSessionColumns, Base)`` with a ``__tablename__`` adds its own columns beside them, such
    as whose session it is; the application makes the migration. ``key`` is the SHA-256 of what is in the cookie, in
    hexadecimal. ``last_seen_at`` is the last use that was written, which lags behind by a thirtieth of the idle time,
    and stays the time of the login where there is none. ``expires_at`` is set where there is a lifetime.
    """

    key: Mapped[str] = mapped_column(String(_KEY_LENGTH), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


_COLUMNS: Final = frozenset({"key", "created_at", "last_seen_at", "expires_at", "revoked_at"})


def _check_cookie(name: str, path: str) -> None:
    """Raise `ValueError` for a cookie that no browser would keep."""
    _check_cookie_name(name)
    if not path.startswith("/") or ";" in path or not path.isprintable():
        msg = f"path must begin with / and have no semicolon, and {path!r} does not"
        raise ValueError(msg)
    if name.lower().startswith("__host-") and path != "/":
        msg = f"a browser takes a cookie with __Host- only for the path /, and not for {path!r}"
        raise ValueError(msg)


def _check_limits(idle: timedelta | None, lifetime: timedelta | None) -> None:
    """Raise `ValueError` without a limit, or for one that ends a session at once."""
    if idle is None and lifetime is None:
        msg = "give idle, lifetime or both: a session would never end"
        raise ValueError(msg)
    for name, limit in (("idle", idle), ("lifetime", lifetime)):
        if limit is not None and limit <= timedelta(0):
            msg = f"{name} must be above zero, and {limit} is not"
            raise ValueError(msg)


class CookieSessions[Row: CookieSessionColumns = Any]:
    """
    Sessions in a cookie, for people who are no users of kwik, on a table of the application.

    ``model`` is a class of the application with :class:`CookieSessionColumns`, and each object needs one of its own:
    two on one table would accept each other's sessions. ``idle`` ends a session that nobody has used for so long, and
    ``lifetime`` ends it in any case; at least one is needed.

    ``cookie`` is the name of the cookie, best with ``__Host-`` in front, for which a browser takes it from no other
    host. It then needs the ``path`` ``/``. The cookie is ``HttpOnly``, ``Secure`` and ``SameSite=Strict``. A request
    that a page of another origin has caused is refused with an `OtherOriginError` wherever the cookie counts, unless
    the origin is in ``BACKEND_CORS_ORIGINS`` or the request changes nothing, as a ``GET``.

    ``Depends(member_sessions.current)`` gives a route the row of the session of the request.
    """

    current: Callable[[Request, AsyncSession], Coroutine[Any, Any, Row]]
    """
    A dependency that returns the row of the session of the request, or raises `NotSignedInError`, a 401.

    A route may call it itself, with the request and the database session. The transaction that has read the row is
    committed, so the route begins outside of one, and the time of the use is written and committed before that too: it
    counts also if the route fails, and nobody waits for a slow one. A database session that is in a transaction already
    is not committed: the time is written on a second connection then, or by a later request when none is free. The row
    that it returns has the time of the use before.
    """

    def __init__(
        self,
        model: type[Row],
        *,
        cookie: str,
        path: str = "/",
        idle: timedelta | None = None,
        lifetime: timedelta | None = None,
    ) -> None:
        """
        Set the table, the cookie and the limits.

        Raises:
            TypeError: If ``model`` is no mapped class with the columns of `CookieSessionColumns`.
            ValueError: If there is no limit or one that is not above zero, a cookie cannot have the name or the path,
                or the name begins with ``__Host-`` and the path is not ``/``.

        """
        self._mapper = _mapper_of(model, CookieSessionColumns, _COLUMNS)
        _check_cookie(cookie, path)
        _check_limits(idle, lifetime)
        self._model = model
        self._cookie = cookie
        self._path = path
        self._idle = idle
        self._lifetime = lifetime
        self.current = self._make_dependency()

    async def open(self, request: Request, response: Response, session: AsyncSession, **columns: Any) -> Row:  # noqa: ANN401 - the columns of the application
        """
        Open a session, set its cookie on `response`, and return its row, which has `columns` as well.

        Call it once you know who it is. The session that the browser had ends, whoever it belongs to. `response` is the
        one that the client gets: the parameter of the route, or the response that the route returns itself. All of it
        is in the transaction of the request, so a route that fails afterwards has opened no session and ended none.

        Every further argument is a column of yours. For a session that ends sooner than the others, set ``expires_at``
        on the row.

        Raises:
            OtherOriginError: If a page of another origin has caused the request.
            TypeError: If `columns` has one that kwik sets.

        """
        settings = state_of(request).settings
        _refuse_other_sites(request, settings)
        if taken := _COLUMNS & columns.keys():
            msg = f"kwik sets these columns itself: {', '.join(sorted(taken))}"
            raise TypeError(msg)
        now = _now()
        before = _read_cookie(request, self._cookie, settings)
        if before is not None:
            await session.execute(self._revocation(now, self._model.key == _key_of(before)))
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        own = {
            "key": _key_of(token),
            "created_at": now,
            "last_seen_at": now,
            "expires_at": None if self._lifetime is None else now + self._lifetime,
        }
        row = self._model(**own, **columns)
        session.add(row)
        await session.flush()
        max_age = int((self._lifetime or _LONGEST_COOKIE).total_seconds())
        _write_cookie(response, self._cookie, token, path=self._path, max_age=max_age, settings=settings)
        return row

    async def close(self, request: Request, response: Response, session: AsyncSession) -> Row | None:
        """
        End the session of the request, let `response` delete the cookie, and return the row that ended.

        It returns None when there was no session that still worked. `response` is the one that the client gets, as for
        `open`.

        Raises:
            OtherOriginError: If a page of another origin has caused the request.

        """
        settings = state_of(request).settings
        _refuse_other_sites(request, settings)
        response.headers.append("Set-Cookie", _deletion(self._cookie, path=self._path, settings=settings))
        token = _read_cookie(request, self._cookie, settings)
        if token is None:
            return None
        now = _now()
        ending = self._revocation(now, self._model.key == _key_of(token)).returning(self._model)
        row = (await session.scalars(ending)).one_or_none()
        # One that has reached a limit is revoked too, as somebody may set a longer one later, but it had ended before.
        return None if row is None or self._is_over(row, now) else row

    async def close_all(self, session: AsyncSession, *where: ColumnElement[bool], keep: Row | None = None) -> int:
        """
        End all sessions that `where` finds, but for the row `keep`, and return how many still worked.

        ``close_all(session, MemberSession.member_id == member.id, keep=row)`` is for a new password.

        Raises:
            TypeError: Without a condition. ``sqlalchemy.true()`` is one that finds all.

        """
        if not where:
            msg = "close_all needs a condition, as MemberSession.member_id == member.id"
            raise TypeError(msg)
        now = _now()
        others = () if keep is None else (self._model.key != keep.key,)
        ending = self._revocation(now, *where, *others).returning(self._ended_by_limit(now))
        return sum(not was_over for was_over in await session.scalars(ending))

    async def delete_ended(self, session: AsyncSession, *, older_than: timedelta) -> int:
        """
        Delete the rows of the sessions that ended longer ago than `older_than`, and return how many they were.

        For a task of the application: kwik deletes no row by itself, which may be the record of who has signed in.

        Raises:
            ValueError: If `older_than` is below zero.

        """
        if older_than < timedelta(0):
            msg = f"older_than must not be below zero, and {older_than} is"
            raise ValueError(msg)
        before = _now() - older_than
        ended = or_(self._model.revoked_at <= before, self._ended_by_limit(before))
        statement = delete(self._model).where(ended).execution_options(synchronize_session=False)
        return cast("CursorResult", await session.execute(statement)).rowcount

    def _revocation(self, now: datetime, *where: ColumnElement[bool]) -> Update:
        """Return the statement that revokes the sessions that `where` finds. One that was revoked keeps its time."""
        return update(self._model).where(*where, self._model.revoked_at.is_(None)).values(revoked_at=now)

    def _ended_by_limit(self, moment: datetime) -> ColumnElement[bool]:
        """Return the condition that a session had reached one of its limits at `moment`."""
        limits = [and_(self._model.expires_at.is_not(None), self._model.expires_at <= moment)]
        if self._idle is not None:
            limits.append(self._model.last_seen_at <= moment - self._idle)
        return or_(*limits)

    def _is_over(self, row: Row, now: datetime) -> bool:
        """Return whether a session has reached one of its limits."""
        if row.expires_at is not None and row.expires_at <= now:
            return True
        return self._idle is not None and row.last_seen_at <= now - self._idle

    def _make_dependency(self) -> Callable[[Request, AsyncSession], Coroutine[Any, Any, Row]]:
        """Return `current`. It is a function, since a bound method cannot have the rule that `route_access` reads."""
        # These modules import `kwik.auth` themselves.
        from fastapi import Depends  # noqa: PLC0415

        from kwik.dependencies.session import _get_session  # noqa: PLC0415
        from kwik.dependencies.token import _http_request  # noqa: PLC0415

        # Defaults, and no annotations: FastAPI could not resolve the names of this function in one.
        async def current(
            request: Any = Depends(_http_request),  # noqa: ANN401, B008
            session: Any = Depends(_get_session),  # noqa: ANN401, B008
        ) -> Any:  # noqa: ANN401
            return await self._find(request, session)

        return with_rule(current, AccessRule("own"))

    async def _find(self, request: Request, session: AsyncSession) -> Row:
        """Return the row of the session of the request, and write the time of its use."""
        settings = state_of(request).settings
        _refuse_other_sites(request, settings)
        token = _read_cookie(request, self._cookie, settings)
        if token is None:
            raise NotSignedInError
        now = _now()
        has_begun = _session_itself(session).in_transaction()
        row = (await session.scalars(select(self._model).where(self._model.key == _key_of(token)))).one_or_none()
        if row is None or row.revoked_at is not None or self._is_over(row, now):
            raise NotSignedInError
        # As for an API key: whether the time is due or not, and before the write.
        if not has_begun:
            await _commit_own_transaction(session)
        if self._idle is not None and row.last_seen_at <= now - self._idle / _PART_OF_IDLE:
            write = self._write_of_use(row.key, now, self._idle)
            if has_begun:
                await self._execute_apart(write, state_of(request).SessionLocal)
            else:
                await session.execute(write)
                await _commit_own_transaction(session)
        return row

    async def _execute_apart(self, write: Update, sessions: Callable[[], AsyncSession]) -> None:
        """
        Write the use in a session of its own, since the transaction of the request goes on.

        In that one the row would stay locked until the request ends, and a logout of the same person would wait for it.
        The request holds a connection already, so it does not wait for a second one: a later request writes the use
        then, as it does after an error.
        """
        try:
            async with async_session_scope(session=sessions(), commit=True) as session:
                bind = session.sync_session.get_bind(mapper=self._mapper)
                if not isinstance(bind, Engine) or has_free_connection(bind.pool):
                    await session.execute(write)
        except SQLAlchemyError as error:
            logger.warning(
                "The last use of a {} could not be written: {}",
                self._model.__name__,
                type(error).__name__,
            )

    def _write_of_use(self, key: str, now: datetime, idle: timedelta) -> Update:
        """
        Return the statement that writes when a session was used.

        Requests of one person come at the same time and must not wait for each other. So it leaves a row alone that
        another transaction holds, and a time that another request has written meanwhile.
        """
        is_old = self._model.last_seen_at <= now - idle / _PART_OF_IDLE
        free = select(self._model.key).where(self._model.key == key, is_old)
        locked = free.with_for_update(skip_locked=True, key_share=True).scalar_subquery()
        write = update(self._model).where(self._model.key == locked).values(last_seen_at=now)
        return write.execution_options(synchronize_session=False)
