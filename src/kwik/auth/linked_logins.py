"""
Links from accounts to logins at somebody else, such as Google or Microsoft, and the sessions that are opened by them.

The application talks to the provider and checks its answer. kwik keeps which account belongs to which person there, and
opens the session. A link is found by the provider and by the id that the person has there, and by nothing else: an
email address can be changed at some providers, and would then lead to the account of somebody else.

Everything here locks the user first, then the link, and then the sessions, as a change of the password does.
"""

from datetime import datetime  # noqa: TC003 - SQLAlchemy resolves the annotations of the columns
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import (
    Column,
    DateTime,
    Enum,
    ForeignKey,
    String,
    UniqueConstraint,
    func,
    inspect,
    select,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, declared_attr, mapped_column
from sqlalchemy.orm.exc import ObjectDeletedError

from kwik.crud import Context, crud_users
from kwik.crud._duplicates import refuse_duplicate
from kwik.crud._written_rows import WrittenRow, read_parts, written_object, written_rows
from kwik.crud.users import _UserRow
from kwik.database import _session_itself
from kwik.exceptions import AuthenticationFailedError, DuplicatedEntityError, LastLoginError, UserNotFoundError
from kwik.models._registry import noted

from .checked import _open, _read_before
from .service import _revoke_user_sessions
from .sql_limiter import _mapper_of

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy import FromClause, Row
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.models import UserColumns
    from kwik.settings import BaseKwikSettings

    from .service import IssuedSession
    from .store import AuthSessionStore

__all__ = ["LinkedLoginColumns", "LinkedLogins", "open_linked_session"]

_LENGTH: Final = 255
_COLUMNS: Final = frozenset({"id", "user_id", "provider", "subject", "created_at"})


class LinkedLoginColumns:
    """
    The columns of a table for :class:`LinkedLogins`, for a model of the application.

    ``class LinkedLogin(LinkedLoginColumns, Base)`` with a ``__tablename__`` is enough, and may add columns of its own;
    the application makes the migration. ``provider`` and ``subject`` are unique together, so a person there has one
    account here, and an account may have several links. Whoever deletes a user deletes the links with it. A model may
    declare a column again, ``provider`` and ``subject`` with a ``String`` or a ``Text``: with another type
    `LinkedLogins` is a `TypeError`. A ``__table_args__`` of its own replaces this one, and has to have the constraint
    too.
    """

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(_LENGTH))
    subject: Mapped[str] = mapped_column(String(_LENGTH))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Made for each model, as in `AuthSessionColumns`.
    @declared_attr
    def user_id(cls) -> Mapped[int]:  # noqa: N805 - as SQLAlchemy calls it
        """Return the column with the account that the link leads to."""
        return mapped_column(ForeignKey(noted("users").__table__.c.id, ondelete="CASCADE"), index=True)

    @declared_attr.directive
    def __table_args__(cls) -> tuple[Any, ...]:  # noqa: N805 - as above
        """Return the constraint, without which a person there could have two accounts here."""
        return (UniqueConstraint("provider", "subject"),)


def _limit_of(model: type, name: str, column: Column) -> int:
    """
    Return how many characters of a text the column of a `model` takes, and 255 at most.

    PostgreSQL cuts spaces at the end that are too many for a ``varchar``, without an error. What it keeps could be the
    name of somebody else.

    Raises:
        TypeError: If the type of the column does not keep a text as it is, or if nobody can tell, as of a
            `TypeDecorator`

    """
    dialect = postgresql.dialect()
    # What a variant of the type is there.
    kept = column.type.dialect_impl(dialect)
    if (
        not isinstance(kept, String)
        or isinstance(kept, Enum)
        # Only its text in a `CREATE TABLE` has the name of the type, and an `Enum` without a name has no such text.
        or column.type.compile(dialect=dialect).startswith(("CHAR", "NCHAR"))
    ):
        msg = (
            f"the {name} of {model.__name__} must keep a text as it is, or a login there could lead to the account of "
            f"somebody else: give the column a String or a Text, and not {column.type!r}"
        )
        raise TypeError(msg)
    return min(kept.length or _LENGTH, _LENGTH)


def _has_unique(table: FromClause, pair: set[Column]) -> bool:
    """Return whether the database takes no second row of `table` with the same two values in the columns of `pair`."""
    constraints = (
        set(each.columns) for each in getattr(table, "constraints", ()) if isinstance(each, UniqueConstraint)
    )
    # An expression is none of the columns, and an index with a condition is not for every row.
    indexes = (
        {*each.expressions}
        for each in getattr(table, "indexes", ())
        if each.unique and each.dialect_options["postgresql"]["where"] is None
    )
    return pair in (*constraints, *indexes)


def _check_names(provider: str, subject: str, limits: Mapping[str, int]) -> None:
    """
    Refuse what names no provider or nobody there, before anything is sent. No text has the value.

    Raises:
        TypeError: If one of the two is no text
        ValueError: If it is missing, empty, only spaces or too long, or a text that the database cannot keep

    """
    for name, value in (("provider", provider), ("subject", subject)):
        if value is None or (isinstance(value, str) and not value.strip()):
            msg = f"{name} is missing or empty: every account that is linked without one would be that of one person"
            raise ValueError(msg)
        if not isinstance(value, str):
            msg = f"{name} must be a str, and {type(value).__name__} is not: hand an id that is a number on as str(...)"
            raise TypeError(msg)
        if len(value) > limits[name]:
            msg = f"{name} must not have more than {limits[name]} characters, and has {len(value)}"
            raise ValueError(msg)
        # PostgreSQL keeps no NUL, and nothing has a half of a surrogate pair in UTF-8.
        if any(each == "\0" or "\ud800" <= each <= "\udfff" for each in value):
            msg = f"{name} has a character that PostgreSQL cannot keep in a text"
            raise ValueError(msg)


class LinkedLogins[L: LinkedLoginColumns = Any]:
    """
    The links of an application from its accounts to logins at somebody else.

    ``model`` is a class of the application with :class:`LinkedLoginColumns`. ``provider`` is a name for whoever vouches
    for the person, best the issuer of the tokens with its tenant, and ``subject`` the id that the person has there, the
    claim ``sub``. Both are compared exactly as they are, with their case and their spaces. Never take an email for
    the ``subject``.

    Nothing here commits. It is for the isolation level ``READ COMMITTED``, the default of PostgreSQL: at a stricter one
    two requests that remove the last two links of an account at once do not see each other.
    """

    def __init__(self, model: type[L]) -> None:
        """
        Set the table.

        Raises:
            TypeError: If ``model`` is no mapped class with the columns of `LinkedLoginColumns`, if ``provider`` and
                ``subject`` are not unique together in its table, or if the type of one of them does not keep a text as
                it is, as a ``CHAR``

        """
        mapper = _mapper_of(model, LinkedLoginColumns, _COLUMNS)
        columns = mapper.columns
        table = columns["provider"].table
        if not _has_unique(table, {columns["provider"], columns["subject"]}):
            msg = (
                f"the provider and subject of {model.__name__} must be unique together, or a login there could lead to "
                'two accounts: add UniqueConstraint("provider", "subject") to its __table_args__, which replaces that '
                "of LinkedLoginColumns"
            )
            raise TypeError(msg)
        self._limits = {name: _limit_of(model, name, columns[name]) for name in ("provider", "subject")}
        self.model = model
        self._attributes = frozenset(mapper.column_attrs.keys())
        self._parts = read_parts(table, "kwik_link")
        self._written = {name: self._parts.row.c[columns[name].key] for name in _COLUMNS}

    async def find(self, *, provider: str, subject: str, session: AsyncSession) -> L | None:
        """
        Return the link of a person at a provider, or None when there is none.

        It is read again also when the database session holds it.

        Raises:
            TypeError: If one of the two is no text
            ValueError: If one of the two is None, empty, only spaces, longer than its column and than 255 characters in
                any case, or a text that the database cannot keep

        """
        _check_names(provider, subject, self._limits)
        statement = select(self.model).where(self.model.provider == provider, self.model.subject == subject)
        links = await session.scalars(statement.execution_options(populate_existing=True))
        # A column of the application may have a collation for which two people are the same.
        return next((link for link in links if (link.provider, link.subject) == (provider, subject)), None)

    async def link(
        self,
        *,
        user: UserColumns,
        provider: str,
        subject: str,
        session: AsyncSession,
        columns: Mapping[str, Any] | None = None,
    ) -> L:
        """
        Link a user to a person at a provider, flush it, and return the link, or the one that the user has already.

        From then on that person signs in to the account. So call it only for somebody who has just shown to both sides
        who they are, and never because an email is the same. An account that is not active can be linked too.

        ``columns`` are values for the columns of the application in a new link. One that is there stays as it is.

        Raises:
            DuplicatedEntityError: If the person is linked to another account, if another unique constraint of the model
                refuses the link, or if the user has the link and a rule of the session hides it. Also for the user's
                own link, where ``get_bind`` goes by the kind of the statement and a replica lags behind. The
                transaction can go on
            UserNotFoundError: If the user is gone
            TypeError: If ``columns`` has one that kwik sets, or a name that is no column; as `find`
            ValueError: If the user has no id, since nothing has flushed them yet; as `find`
            RuntimeError: If the database has another ``provider`` or ``subject`` than it was given, as when it has cut
                one whose column is shorter than the class says. There is no link then, and the transaction can go on

        """
        _check_names(provider, subject, self._limits)
        own = self._own(columns or {}) | {"provider": provider, "subject": subject}
        holder = _session_itself(session)
        await holder.flush()
        user_id = await holder.run_sync(lambda _: user.id)
        if user_id is None:
            msg = "the user has no id, which the link needs: add the user to the session before it is linked"
            raise ValueError(msg)
        own["user_id"] = user_id
        if await self._row_of(user_id, session).lock() is None:
            raise UserNotFoundError
        there = await self._look_up(provider, subject, session)
        if there is None:
            try:
                async with refuse_duplicate(session, self.model):  # type: ignore[arg-type]
                    link = self.model(**own)
                    session.add(link)
                    await session.flush()
                    await self._refuse_cut(link.id, provider=provider, subject=subject, session=session)
            except IntegrityError:
                # Another request was first, and the constraint has no name in the model by which it would be known.
                there = await self._look_up(provider, subject, session)
                if there is None:
                    raise
            else:
                return link
        held = await written_object(session, self.model, there.id) if there.user_id == user_id else None
        if held is None:
            raise DuplicatedEntityError
        return held

    async def of(self, *, user: UserColumns, session: AsyncSession) -> list[L]:
        """Return the links of a user, the oldest first."""
        user_id = await _session_itself(session).run_sync(lambda _: user.id)
        statement = select(self.model).where(self.model.user_id == user_id)
        return list(await session.scalars(statement.order_by(self.model.created_at, self.model.id)))

    async def unlink(
        self, link: L, *, session: AsyncSession, store: AuthSessionStore | None, even_if_last: bool = False
    ) -> tuple[str, ...]:
        """
        Delete a link, and end every session of its user, since a session does not know by which link it was opened.

        It returns the ids of the sessions that have ended, and none when the store does not say. It sends no sign-in
        event: a route of the application does, with these ids.

        With None as the ``store`` no session ends: whoever is signed in by this link stays so for as long as they
        refresh their session. That is right only for an application that has no sessions, or ends them itself.

        A link that is gone already is no error, and the sessions end all the same. They cannot when `link` has to be
        read again, as after a rollback: nobody knows then whose link it was, so nothing happens, and the answer is
        empty.

        The row of the user is locked until the commit, so a store with a connection of its own must not lock that row
        in ``revoke_user``, as for a change of the password.

        Raises:
            LastLoginError: If the account has no password and no other link, so that nobody could sign in any more.
                Nothing is changed then. API keys and open sessions do not count. ``even_if_last`` deletes the link
                all the same

        """
        holder = _session_itself(session)
        await holder.flush()
        written = self._written
        try:
            link_id, user_id = await holder.run_sync(lambda _: (link.id, link.user_id))
        except ObjectDeletedError:
            # Or only a replica that lags behind does not have it.
            (link_id,) = inspect(link).identity
            whose = await written_rows(session, self.model, select(written["user_id"]).where(written["id"] == link_id))
            if not whose:
                return ()
            user_id = whose[0][0]
        account = await self._row_of(user_id, session).lock()
        # After the lock: of two requests that remove the last two links, the second one sees what the first has left.
        links = await written_rows(session, self.model, select(written["id"]).where(written["user_id"] == user_id))
        ids = {row[0] for row in links}
        if link_id in ids:
            # Without the account, as in a table that has no foreign key, there is nobody to sign in.
            if not even_if_last and len(ids) == 1 and account is not None and account.hashed_password is None:
                raise LastLoginError
            # The session may have another object for a link that was read elsewhere.
            await holder.delete(holder.identity_map.get(inspect(link).key, link))
            await holder.flush()
        return await _revoke_user_sessions(user_id=user_id, store=store)

    def _own(self, columns: Mapping[str, Any]) -> dict[str, Any]:
        """Return the values for the columns of the application, or raise a `TypeError` for a name that is none."""
        if taken := _COLUMNS & columns.keys():
            msg = f"kwik sets these columns itself: {', '.join(sorted(taken))}"
            raise TypeError(msg)
        if unknown := columns.keys() - self._attributes:
            msg = f"{self.model.__name__} has no column for: {', '.join(sorted(unknown))}"
            raise TypeError(msg)
        return dict(columns)

    @staticmethod
    def _row_of(user_id: int, session: AsyncSession) -> _UserRow:
        """Return the row of a user whose links change."""
        return _UserRow(
            user_id,
            session,
            doing="changes the links of an account",
            risk="two requests that remove the last two links of an account at once can both succeed, and a session "
            "that is opened meanwhile can stay open",
        )

    async def _look_up(self, provider: str, subject: str, session: AsyncSession) -> Row | None:
        """
        Return the id of a link and whose it is, as the database has it to which a new one would go.

        Raises:
            DuplicatedEntityError: If the database takes another person for the same, as a column of the application
                with a collation may: it would refuse the link, and nobody may get that of the other one

        """
        written = self._written
        names = (written["provider"], written["subject"])
        statement = select(written["id"].label("id"), written["user_id"].label("user_id"), *names)
        statement = statement.where(names[0] == provider, names[1] == subject)
        rows = await written_rows(session, self.model, statement)
        there = next((row for row in rows if tuple(row[2:]) == (provider, subject)), None)
        if there is None and rows:
            raise DuplicatedEntityError
        return there

    async def _refuse_cut(self, link_id: int, *, session: AsyncSession, **given: str) -> None:
        """
        Raise if a link that was written just now has another ``provider`` or ``subject`` than it was `given`.

        `_limit_of` goes by the class, and a migration may have made the column shorter. PostgreSQL cuts spaces off then
        without an error, and the link would be that of another person. It fills a ``CHAR`` with spaces, and a listener
        may change the value.
        """
        statement = select(*(self._written[name].label(name) for name in given)).where(self._written["id"] == link_id)
        for row in await written_rows(session, self.model, statement):
            for name, value in given.items():
                if getattr(row, name) != value:
                    msg = (
                        f"the database has another {name} of {self.model.__name__} than it was given, and the link "
                        "could lead somebody else to the account. Usually the column is shorter there than the class "
                        "says: make it as long, or write its length into the class. Or something has changed the value"
                    )
                    raise RuntimeError(msg)

    async def _still_leads(self, link: Mapping[str, object], session: AsyncSession, account: Row | None) -> bool:
        """
        Return whether the account is there and active and `link` is as it was, and lock the link until the commit.

        For `_save_session`, which has locked the row of the account. That alone keeps `unlink` waiting; the lock of
        the link is for statements of the application. So where the database does not allow it, it is no loss.
        """
        if account is None or not account.is_active:
            return False
        where = [self._written[name] == value for name, value in link.items()]
        row = WrittenRow(session, self.model, self._parts, columns=(self._written["id"],), where=where)
        return await row.lock() is not None


async def open_linked_session(  # noqa: PLR0913
    *,
    provider: str,
    subject: str,
    links: LinkedLogins[Any],
    session: AsyncSession,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    now: datetime | None = None,
) -> IssuedSession:
    """
    Open an auth session for the account that is linked to a person at a provider, if it is active.

    Call it when the provider has said who it is, and its answer was checked: whoever is named here is signed in.
    `session` is the database session of the request. The rows of the user and of the link stay locked until its commit,
    so that `LinkedLogins.unlink`, when it comes later, finds the new session and ends it: commit soon after.

    A transaction that `session` has begun before the call goes on, with what you have written in it, as an account and
    its link at a first sign-in. A store with a connection of its own does not see these before the commit, and waits
    without end if it locks the row of the user and that transaction holds it: commit first. Without such a transaction
    none is open while the store saves the session.

    It sends no sign-in event, and no login limiter counts it. ``now`` is that of ``open_session``.

    The account is looked up with ``crud_users.get``, which does not ask a rule of the session about a user whom the
    session holds already. What an override of it raises comes out as it is, and no session is saved.

    Raises:
        AuthenticationFailedError: With the reason ``"not_linked"``, if no account is linked to the person; with
            ``"inactive"``, if the account is not active, or if ``crud_users.get`` does not find it, as one that a rule
            of the application hides; with ``"changed"``, if the link was removed, or the user
            deactivated or deleted, while the session was opened. No session is left, and `session` has been rolled
            back, with all that the request has written in this transaction. The error has the id of the user, if there
            is one.
        TypeError: As `LinkedLogins.find`. Nothing is rolled back
        ValueError: As `LinkedLogins.find`. Nothing is rolled back

    """
    goes_on = _session_itself(session).in_transaction()
    # Also in a session without autoflush: the link may have been made just now.
    await session.flush()
    link = await links.find(provider=provider, subject=subject, session=session)
    if link is None:
        await session.rollback()
        raise AuthenticationFailedError(reason="not_linked")
    user_id = link.user_id
    found = {"id": link.id, "user_id": user_id, "provider": provider, "subject": subject}
    # As everywhere else: whom the application does not find does not sign in. With the `select_options`, since a rule
    # of `get` may go by a `with_expression` of theirs, which is None without them and refuses nobody.
    if await crud_users.get(entity_id=user_id, context=Context(session=session, user=None)) is None:
        await session.rollback()
        raise AuthenticationFailedError(reason="inactive", user_id=user_id)
    row = _UserRow(user_id, session, risk="a session that is opened while the link is removed can stay open after that")
    account = await _read_before(row, goes_on=goes_on, session=session)
    changed = AuthenticationFailedError(reason="changed", user_id=user_id)
    if account is None or not account.is_active:
        await session.rollback()
        raise changed if account is None else AuthenticationFailedError(reason="inactive", user_id=user_id)
    return await _open(
        user_id,
        row=row,
        may_open=lambda now_there: links._still_leads(found, session, now_there),  # noqa: SLF001 - of this module
        refusal=changed,
        session=session,
        settings=settings,
        store=store,
        now=now,
    )
