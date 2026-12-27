"""A login limiter that counts in a table of the application, which all workers share."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime  # noqa: TC003 - SQLAlchemy resolves the annotations of the columns
from typing import TYPE_CHECKING, Final, cast

from sqlalchemy import (
    DateTime,
    Engine,
    Integer,
    Interval,
    String,
    and_,
    bindparam,
    case,
    delete,
    extract,
    func,
    inspect,
    literal,
    null,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from kwik._security_core import _signing_key
from kwik._sqlalchemy_private import has_free_connection
from kwik.auth.limiter import (
    _FORGET_FEW_AFTER,
    _FORGET_MANY_AFTER,
    _MAX_DOUBLINGS,
    _CountingLimiter,
    _digest,
)
from kwik.database import async_session_scope

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable
    from datetime import timedelta

    from sqlalchemy import ColumnElement, CursorResult, Table
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from kwik.auth.limiter import LoginAttempt

__all__ = ["LoginLimitColumns", "SqlLoginLimiter"]

# A SHA-256 in hexadecimal digits.
_HASH_LENGTH: Final = 64

_COLUMNS: Final = ("key", "account", "failures", "blocked_until", "updated_at")

# Keeps the hashes of the table apart from whatever else is made with the secret key.
_USE_OF_THE_KEY: Final = "kwik login limit"

# How long a session of the limiter waits until somebody gives a connection back. The request may hold one already, so
# when each request waits for a second one, none would give its own back before the timeout of the pool, which is much
# longer.
_CONNECTION_SECONDS: Final = 1.0

_SERIALIZATION_FAILURE: Final = "40001"

# How many forgotten rows an attempt deletes, and how long it is until the next one looks for some.
_PORTION = 1000
_SECONDS_BETWEEN_PORTIONS: Final = 60

_now = time.monotonic


class LoginLimitColumns:
    """
    The columns of the table in which :class:`SqlLoginLimiter` counts, for a model of the application.

    ``class LoginLimit(LoginLimitColumns, Base)`` with a ``__tablename__`` is the whole model; the application makes the
    migration. A row stands for one account at one address. ``key`` is a hash of both, and ``account`` a hash of the
    account alone, with which a later kwik can count or clear one account. Nobody can tell from them who it was without
    the ``SECRET_KEY``.
    """

    key: Mapped[str] = mapped_column(String(_HASH_LENGTH), primary_key=True)
    account: Mapped[str] = mapped_column(String(_HASH_LENGTH), index=True)
    failures: Mapped[int] = mapped_column(Integer)
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


def _mapper_of(model: object, mixin: type, columns: Iterable[str]) -> Mapper:
    """
    Return the mapper of a model that has the `columns` of `mixin`.

    Raises:
        TypeError: If it is no mapped class, or lacks one of the columns.

    """
    mapper = inspect(model, raiseerr=False) if isinstance(model, type) else None
    if not isinstance(mapper, Mapper) or any(name not in mapper.columns for name in columns):
        msg = f"model must be a mapped class with the columns of {mixin.__name__}, and {model!r} is not"
        raise TypeError(msg)
    return mapper


def _seconds(seconds: float | ColumnElement[float]) -> ColumnElement[timedelta]:
    """Return an interval."""
    years_to_minutes = [0] * 6
    return func.make_interval(*years_to_minutes, seconds, type_=Interval)


class SqlLoginLimiter(_CountingLimiter):
    """
    A :class:`LoginLimiter` that counts in a table of the application, so that all workers share the count.

    The rule is that of :class:`InMemoryLoginLimiter`, and a restart changes nothing. ``model`` is a class of the
    application with :class:`LoginLimitColumns`. The hashes in the table are made with the ``SECRET_KEY``, so set one:
    otherwise each process makes its own, and finds nothing that another has counted.

    Every step is a short transaction of its own, which lasts although the request is refused. It needs a connection
    besides the one that a request with a signed-in user holds. When the pool has none within a second, the request
    answers 503. A ``session_factory`` with another engine gives the limiter connections of its own.
    """

    def __init__(
        self,
        model: type[LoginLimitColumns],
        *,
        failures: int = 5,
        wait: float = 30,
        longest_wait: float = 900,
        session_factory: async_sessionmaker | None = None,
    ) -> None:
        """
        Set the table and the rule: after `failures` failures in a row wait `wait` seconds, then twice as long.

        Raises:
            TypeError: If `model` is no mapped class with the columns.
            ValueError: If `failures` is below 1, `wait` is not above 0, or `longest_wait` is shorter than `wait`.

        """
        super().__init__(failures=failures, wait=wait, longest_wait=longest_wait)
        self._session_factory = session_factory
        self._next_portion_at = 0.0
        self._make_statements(_mapper_of(model, LoginLimitColumns, _COLUMNS))
        # What a session needs to find the database of the table, where it has more than one.
        self._bind_arguments = {"clause": self._count}

    def _make_statements(self, mapper: Mapper) -> None:
        """Make the four statements, which go by the clock of the database."""
        table = cast("Table", mapper.local_table)
        key, account, failures, blocked_until, updated_at = (mapper.columns[name] for name in _COLUMNS)
        this_key = key == bindparam("this_key")

        def wait_from(now: ColumnElement[datetime], count: ColumnElement[int]) -> ColumnElement[datetime | None]:
            doublings = func.least(count - self._rule.failures, _MAX_DOUBLINGS)
            seconds = func.least(float(self._rule.longest_wait), float(self._rule.wait) * func.power(2.0, doublings))
            return case((count >= self._rule.failures, now + _seconds(seconds)), else_=null())

        def is_forgotten(now: ColumnElement[datetime]) -> ColumnElement[bool]:
            # A row that has never been in a wait has no end of one.
            return and_(
                or_(blocked_until.is_(None), blocked_until <= now),
                or_(
                    updated_at < now - _seconds(_FORGET_MANY_AFTER),
                    and_(blocked_until.is_(None), updated_at < now - _seconds(_FORGET_FEW_AFTER)),
                ),
            )

        # One statement decides and counts, so that attempts at the same moment wait for each other here. It reads the
        # clock once: an update sees that time as the one of the row that could not be inserted.
        clock = select(func.clock_timestamp().label("now")).subquery("clock")
        first = literal(1, Integer)
        added = insert(table).from_select(
            [key, account, failures, blocked_until, updated_at],
            select(
                bindparam("this_key", type_=String),
                bindparam("this_account", type_=String),
                first,
                wait_from(clock.c.now, first),
                clock.c.now,
            ),
        )
        now = added.excluded[updated_at.key]
        count = case((is_forgotten(now), 1), else_=failures + 1)
        self._count = added.on_conflict_do_update(
            index_elements=[key],
            set_={failures: count, blocked_until: wait_from(now, count), updated_at: now},
            where=or_(blocked_until.is_(None), blocked_until <= now),
        ).returning(failures)
        self._remaining = select(extract("epoch", blocked_until - func.clock_timestamp())).where(this_key)
        self._clear = delete(table).where(this_key)
        # The rows that another transaction works on are passed over, so this waits for nobody.
        portion = select(key).where(is_forgotten(func.now())).limit(bindparam("portion", type_=Integer))
        self._delete_forgotten = delete(table).where(key.in_(portion.with_for_update(skip_locked=True)))

    async def admit(self, attempt: LoginAttempt) -> float | None:
        """
        Count the attempt and return None, or return the seconds that are left of the wait.

        Raises:
            TypeError: If the attempt has no request, whose application has the key and the database.
            sqlalchemy.exc.TimeoutError: If no connection is free within a second, which answers 503.

        """
        self._note_missing_address(attempt)
        hashes = self._hashes(attempt)
        # Where transactions do not see what others commit meanwhile, one can fail once for each attempt that is
        # admitted at the same moment. After as many as are free somebody has to wait, and no more are admitted.
        for tries_left in reversed(range(self._rule.failures + 1)):
            try:
                count, seconds = await self._admit_once(attempt, hashes)
            except DBAPIError as error:
                if tries_left and getattr(error.orig, "sqlstate", None) == _SERIALIZATION_FAILURE:
                    continue
                raise
            break
        if count is None:
            return seconds
        if self._rule.wait_after(count):
            self._note_wait(attempt, hashes["this_key"], count)
        return None

    async def succeeded(self, attempt: LoginAttempt) -> None:
        """
        Clear the count.

        Raises:
            sqlalchemy.exc.TimeoutError: If no connection is free within a second, which answers 503.

        """
        async with self._session(attempt) as session:
            await session.execute(self._clear, {"this_key": self._hashes(attempt)["this_key"]})

    async def _admit_once(self, attempt: LoginAttempt, hashes: dict[str, str]) -> tuple[int | None, float]:
        """Return the failures in a row with this attempt, or None and the seconds to wait, in one transaction."""
        async with self._session(attempt) as session:
            count = await session.scalar(self._count, hashes)
            if count is not None:
                await self._delete_a_portion(session)
                return count, 0.0
            remaining = await session.scalar(self._remaining, {"this_key": hashes["this_key"]})
        # The wait may have ended since, or somebody has cleared the count: then the next attempt is admitted.
        return None, float(remaining) if remaining is not None and remaining > 0 else 1.0

    async def _delete_a_portion(self, session: AsyncSession) -> None:
        """Delete some forgotten rows, once a minute, and at each attempt while there are more."""
        now = _now()
        if now < self._next_portion_at:
            return
        self._next_portion_at = now + _SECONDS_BETWEEN_PORTIONS
        deleted = cast("CursorResult", await session.execute(self._delete_forgotten, {"portion": _PORTION}))
        if deleted.rowcount >= _PORTION:
            self._next_portion_at = now

    def _hashes(self, attempt: LoginAttempt) -> dict[str, str]:
        """Return what the table has in place of the account and the address."""
        if attempt.request is None:
            msg = "SqlLoginLimiter needs the request of an attempt, whose application has the key and the database"
            raise TypeError(msg)
        secret = _signing_key(attempt.request.app.state.settings).encode()
        purpose, network, account = attempt.counted
        return {
            "this_key": _digest(secret, _USE_OF_THE_KEY, purpose, network, account),
            "this_account": _digest(secret, _USE_OF_THE_KEY, purpose, account),
        }

    @asynccontextmanager
    async def _session(self, attempt: LoginAttempt) -> AsyncGenerator[AsyncSession, None]:
        """
        Open a session with a connection, commit it when the block completes, and close it.

        Raises:
            sqlalchemy.exc.TimeoutError: If no connection is free within a second.

        """
        factory = self._session_factory or attempt.request.app.state.SessionLocal  # type: ignore[union-attr]
        async with async_session_scope(session=factory(), commit=True) as session:
            bind = session.sync_session.get_bind(**self._bind_arguments)
            # Only the wait for a connection that somebody else has is cut short. One that is being opened is not: cut
            # off each time, a database that takes long to answer would never get one.
            has_to_wait = isinstance(bind, Engine) and not has_free_connection(bind.pool)
            try:
                async with asyncio.timeout(_CONNECTION_SECONDS if has_to_wait else None):
                    await session.connection(bind_arguments=self._bind_arguments)
            except TimeoutError:
                msg = f"The login limiter got no connection of the pool within {_CONNECTION_SECONDS:g} second"
                raise PoolTimeoutError(msg) from None
            yield session
