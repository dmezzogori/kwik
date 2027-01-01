"""An auth session store on a table of the application, in the database session of the request."""

from dataclasses import fields
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import DateTime, ForeignKey, String, delete, func, or_, select, update
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from kwik.auth._records import AuthSession, _whole_seconds
from kwik.models._registry import noted

from .sql_limiter import _mapper_of

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy import ColumnElement, CursorResult
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["AuthSessionColumns", "SqlAuthSessionStore"]

_ID_LENGTH: Final = 64
_COLUMNS: Final = frozenset(field.name for field in fields(AuthSession))


def _record_of(row: AuthSessionColumns) -> AuthSession:
    """Return the record of a row, with its times in UTC, whatever the time zone of the database session is."""
    values: dict[str, Any] = {name: getattr(row, name) for name in _COLUMNS}
    for name, value in values.items():
        if isinstance(value, datetime):
            values[name] = value.astimezone(UTC)
    return AuthSession(**values)


class AuthSessionColumns:
    """
    The columns of a table for :class:`SqlAuthSessionStore`, for a model of the application.

    ``class UserSession(AuthSessionColumns, Base)`` with a ``__tablename__`` is enough, and may add columns of its own;
    the application makes the migration. The columns are the fields of `AuthSession`. Whoever deletes a user deletes the
    sessions with it, also those in which the user impersonates somebody. A model may declare a column again.
    """

    id: Mapped[str] = mapped_column(String(_ID_LENGTH), primary_key=True)
    parent_session_id: Mapped[str | None] = mapped_column(String(_ID_LENGTH), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_token_id: Mapped[str] = mapped_column(String(_ID_LENGTH))
    previous_refresh_token_id: Mapped[str | None] = mapped_column(String(_ID_LENGTH))
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Made for each model: SQLAlchemy copies a column of a mixin, and the foreign key of a copy goes by the name of the
    # table, which a base of the application with a `MetaData` of its own does not know.
    @declared_attr
    def user_id(cls) -> Mapped[int]:  # noqa: N805 - as SQLAlchemy calls it
        """Return the column with the account that the session is for."""
        return mapped_column(ForeignKey(noted("users").__table__.c.id, ondelete="CASCADE"), index=True)

    @declared_attr
    def impersonator_user_id(cls) -> Mapped[int | None]:  # noqa: N805 - as above
        """Return the column with the account of whoever impersonates the user, if somebody does."""
        return mapped_column(ForeignKey(noted("users").__table__.c.id, ondelete="CASCADE"), index=True)

    def as_auth_session(self) -> AuthSession:
        """Return the record that kwik knows, for a method of a derived store."""
        return _record_of(self)


class SqlAuthSessionStore[Row: AuthSessionColumns = Any]:
    """
    An `AuthSessionStore` that keeps the sessions in a table of the application.

    ``model`` is a class of the application with :class:`AuthSessionColumns`. The store works in the database session
    that it gets, so make one for each request, in the ``auth_session_store_factory`` of ``Kwik``. It commits nothing:
    under ``Kwik`` the request does, also when it is refused after a session was revoked. In a script commit yourself.

    ``lifetime`` ends a session so long after its login, however often it is refreshed. ``columns`` are the values that
    a new session gets for the columns of the application.

    For a rule of the application derive a class from it and replace a method. ``session`` and ``model`` are there for
    that. A ``rotate`` of your own may pass another ``expires_at`` on, and leaves the statement to this one.

    It is for the isolation level ``READ COMMITTED``, the default of PostgreSQL. At a stricter one a change of the
    password does not see, and does not revoke, a session that was opened since its transaction began.
    """

    def __init__(
        self,
        session: AsyncSession,
        model: type[Row],
        *,
        lifetime: timedelta | None = None,
        columns: Mapping[str, Any] | None = None,
    ) -> None:
        """
        Set the database session, the table, and what a new session gets.

        Raises:
            TypeError: If ``model`` is no mapped class with the columns of `AuthSessionColumns`, or if ``columns`` has
                one that kwik sets.
            ValueError: If ``lifetime`` is not above zero.

        """
        _mapper_of(model, AuthSessionColumns, _COLUMNS)
        if lifetime is not None and lifetime <= timedelta(0):
            msg = f"lifetime must be above zero, and {lifetime} is not"
            raise ValueError(msg)
        own = dict(columns or {})
        if taken := _COLUMNS & own.keys():
            msg = f"kwik sets these columns itself: {', '.join(sorted(taken))}"
            raise TypeError(msg)
        self.session = session
        self.model = model
        self._lifetime = lifetime
        self._columns = own

    async def create(self, session: AuthSession) -> None:
        """Add a row. With a ``lifetime`` the record ends no later than that, and so does its refresh token."""
        if self._lifetime is not None:
            session.expires_at = min(session.expires_at, _whole_seconds(session.created_at + self._lifetime))
        self.session.add(self.model(**vars(session), **self._columns))
        await self.session.flush()

    async def get(self, session_id: str) -> AuthSession | None:
        """Return the record, read again also when the database session holds the row, or None when there is none."""
        row = await self.session.get(self.model, session_id, populate_existing=True)
        return None if row is None else _record_of(row)

    async def update(self, session: AuthSession) -> None:
        """Write the record over that of the session with its id. The columns of the application stay."""
        await self._write(vars(session), self.model.id == session.id)

    async def rotate(
        self,
        session_id: str,
        *,
        expected_token_id: str,
        new_token_id: str,
        expires_at: datetime,
        rotated_at: datetime,
    ) -> AuthSession | None:
        """
        Install a new refresh token id, if the session goes on and has the expected one, and return the record.

        It is one statement, so of two refreshes at the same moment only one finds the expected id. With a ``lifetime``
        the session ends no later than that, which may have passed already.
        """
        end: ColumnElement[datetime] | datetime = expires_at
        if self._lifetime is not None:
            # In whole seconds, as the token has them.
            end = func.least(expires_at, func.date_trunc("second", self.model.created_at + self._lifetime))
        values = {
            "previous_refresh_token_id": expected_token_id,
            "refresh_token_id": new_token_id,
            "expires_at": end,
            "rotated_at": rotated_at,
        }
        row = await self._write(
            values,
            self.model.id == session_id,
            self.model.refresh_token_id == expected_token_id,
            self.model.revoked_at.is_(None),
        )
        return None if row is None else _record_of(row)

    async def _write(self, values: Mapping[str, object], *where: ColumnElement[bool]) -> Row | None:
        """Update a row, and return it as the database has it now, not as the database session would work it out."""
        statement = update(self.model).where(*where).values(**values).returning(self.model)
        options = {"synchronize_session": False, "populate_existing": True}
        return (await self.session.scalars(statement.execution_options(**options))).one_or_none()

    async def revoke(self, session_id: str, *, at: datetime) -> Sequence[str] | None:
        """End the session and those opened from it, and return the ids of those that went on until now."""
        return await self._end(at, or_(self.model.id == session_id, self.model.parent_session_id == session_id))

    async def revoke_user(
        self, user_id: int, *, at: datetime, except_session_id: str | None = None
    ) -> Sequence[str] | None:
        """
        End the sessions that the user signed in to, and those opened from them, and return their ids.

        Not ``except_session_id`` and what was opened from that one, nor a session in which somebody else impersonates
        the user.
        """
        own = select(self.model.id).where(self.model.user_id == user_id, self.model.impersonator_user_id.is_(None))
        if except_session_id is not None:
            own = own.where(self.model.id != except_session_id)
        return await self._end(at, or_(self.model.id.in_(own), self.model.parent_session_id.in_(own)))

    async def _end(self, at: datetime, which: ColumnElement[bool]) -> Sequence[str]:
        """
        Revoke the sessions, and return the ids of those that went on until now, which one that has expired did not.

        A row that the database session holds has the time of the revocation too.
        """
        statement = update(self.model).where(which, self.model.revoked_at.is_(None)).values(revoked_at=at)
        revoked = await self.session.execute(
            statement.returning(self.model.id, self.model.expires_at).execution_options(synchronize_session="fetch")
        )
        return [session_id for session_id, expires_at in revoked if expires_at > at]

    async def delete_ended(self, *, older_than: timedelta) -> int:
        """
        Delete the rows of the sessions that ended longer ago than `older_than`, and return how many they were.

        For a task of the application: kwik deletes no row by itself, which may be the record of who has signed in.

        Raises:
            ValueError: If `older_than` is below zero.

        """
        if older_than < timedelta(0):
            msg = f"older_than must not be below zero, and {older_than} is"
            raise ValueError(msg)
        before = datetime.now(UTC) - older_than
        ended = or_(self.model.revoked_at <= before, self.model.expires_at <= before)
        statement = delete(self.model).where(ended).execution_options(synchronize_session=False)
        return cast("CursorResult", await self.session.execute(statement)).rowcount
