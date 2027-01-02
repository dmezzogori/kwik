"""
CRUD operations for users database entities.

Every operation that touches the database is a coroutine; password hashing and checking run in a worker thread, so
the event loop stays free. The permission and role checks take a context and query through its session, so they work
whatever the user object has loaded, and on a user detached from any session.

Hashing and checking take long, and no database connection is held meanwhile when the session is in no transaction at
the call. A transaction that the caller has begun may hold work that is not committed, so it stays open, and keeps its
connection. Whatever has changed meanwhile, a new password is written only for a user who is still there and active.

An email belongs to one user. `create` and `update` raise ``DuplicatedEntityError`` for one that another user has, also
when another transaction writes it at the same time, and the transaction of the context can go on.

A class of an application may replace what says what a user may do, and a column may decide about it then. So `create`,
`update` and the two methods that take values look at what the account and the caller hold before and after such a
write, in a savepoint, and refuse what the caller lacks. The password of a new user is hashed inside of it then, and the
connection is held meanwhile. The rule in use counts, that of `crud_users`, also when another object of a class derived
from `CRUDUsers` writes.

The schemas write the domain of an email in lower case. `create_if_not_exist` looks for an email as it was given, and
then as the schemas write it. `get_by_email`, and with it the login, compares exactly.
"""

import asyncio
from annotationlib import Format
from collections.abc import Collection
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache, partial, wraps
from inspect import Parameter, getattr_static, isfunction, signature
from typing import TYPE_CHECKING, Any, ClassVar, Final, NamedTuple, cast
from weakref import WeakSet

from sqlalchemy import event, inspect, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import flag_dirty, set_committed_value
from sqlalchemy.orm.util import identity_key

from kwik._parts import PARTS, Part, handle_of
from kwik._removed_names import removed_names
from kwik._security_core import _make_invitation_token, burn_password_check_async, check_password, hash_password
from kwik.core.enum import Permissions
from kwik.database import _connection_given_back, _session_itself
from kwik.exceptions import (
    AccessDeniedError,
    AuthenticationFailedError,
    InactiveUserError,
    KwikError,
    PasswordAlreadySetError,
    UserNotFoundError,
)
from kwik.exceptions.base import TokenValidationError
from kwik.logging import logger
from kwik.models import RolePermission, UserColumns, UserRole
from kwik.models._registry import declared, refuse_other_model
from kwik.schemas import UserPasswordChange, UserProfileUpdate, UserRegistration
from kwik.settings import _current_settings, _require_settings

from ._duplicates import refuse_duplicate, savepoint
from ._loading import criteria_of, loaded_of, one_or_none, options_of, roles_with_user_count
from ._names import ExactName, by_each_spelling, email_spelling, exact_names, schema_spelling
from ._query import is_out_of_range
from ._values import values_from
from ._written_rows import ReadParts, WrittenRow, named, read_parts
from .autocrud import AutoCRUD
from .context import Context, MaybeUserCtx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Mapping, Sequence
    from datetime import datetime

    from pydantic import BaseModel
    from sqlalchemy import ColumnElement, FromClause, Row, Select
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session, UOWTransaction

    from kwik.models import PermissionColumns, RoleColumns
    from kwik.settings import BaseKwikSettings

# In the `info` of a session: the id of the user whose reset token was checked last, and the hash that it was made for.
_CHECKED_RESET_KEY = "kwik_checked_reset"
# In the place of the key of an account: one that is not there yet, or none at all.
_NO_ACCOUNT: Final = ()
# The methods of a class of users that write one, and those that say what somebody may do.
_WRITES: Final = ("create", "update", "create_from_values", "update_from_values")
_RULES: Final = ("permission_names", "dormant_permission_names", "get_permissions")
# Together the right to administer access control: with both, a caller can give a role any permission.
ACCESS_ADMINISTRATION: Final = (Permissions.role_update, Permissions.permission_update)


class _UserRead(NamedTuple):
    """What the statements of `_UserRow` are made of."""

    parts: ReadParts
    id: ColumnElement[int]
    columns: list[ColumnElement]


@cache
def _account_in(table: FromClause, *names: str) -> tuple[ColumnElement[int], list[ColumnElement]]:
    """
    Return the id and the attributes `names` of the class for users, as a statement reads them from `table`.

    By the attributes, since the columns may have other names in the database. And from `table` alone: a class may say
    that the tables of those derived from it are joined to each statement, and PostgreSQL locks no row of such a join.
    """
    user: Any = aliased(declared.User, table)
    return user.id, [named(getattr(user, name), name) for name in names]


@cache
def _user_read() -> _UserRead:
    """Return the parts of the statements of `_UserRow`, made at the first use, when the class for users is there."""
    parts = read_parts(declared.User.__table__, "kwik_user")
    return _UserRead(parts, *_account_in(parts.row, "is_active", "hashed_password"))


class _Account(NamedTuple):
    """What has become of an account while a password was hashed or checked."""

    # An account that was inactive before is none: a class that replaces `is_active` may give it a password.
    was_deactivated: bool
    hashed_password: str | None
    email: str


class _RowLocked(BaseException):
    """
    Ends the flush in which a row was locked, before that writes anything.

    No `Exception`, because the session class of an application may handle those in a `flush` of its own.
    """


async def _hold_account(user: UserColumns, session: AsyncSession, *, changes_email: bool = False) -> _Account:
    """
    Lock the row of `user` until the transaction ends, and return what it has now, whatever the object has loaded.

    For a write after a password was hashed or checked, which leaves others the time to change the row. The caller looks
    at the account first and changes the object only then: whatever fails before that, no later flush can write it.

    The lock needs the connection to which the write will go. A session may send all but its flushes to a replica, which
    can lock nothing, and `get_bind` tells the two apart only inside of a flush. So this begins a flush of its own,
    locks the row in a listener, and ends the flush there. What other listeners have set or added by then waits for the
    next flush. That one also takes the user, with changes or without: SQLAlchemy calls a `before_update` listener for
    both, so after a refusal that the caller commits, one that does not ask `session.is_modified` writes what it sets.

    Raises:
        UserNotFoundError: If the row is gone

    """
    session = _session_itself(session)
    # What the caller has changed counts, also in a session without autoflush.
    await session.flush()
    held = user if user in session else await session.get(declared.User, user.id)
    if held is None:
        raise UserNotFoundError
    user_id, columns = _account_in(declared.User.__table__, "is_active", "hashed_password", "email")
    statement = select(*columns).where(user_id == user.id)
    # As the update that follows locks it. For a password, rows that refer to the user can still be added. The email has
    # a unique index, so its update waits for those who have added such rows: better here, before this holds anything.
    statement = statement.with_for_update(key_share=not changes_email)
    rows: list[Row] = []

    def lock(flushing: Session, _flush_context: UOWTransaction, _instances: object) -> None:
        connection = flushing.connection(bind_arguments={"mapper": inspect(declared.User)})
        rows.extend(connection.execute(statement))
        raise _RowLocked

    # It comes after the listeners of the application, whose errors end the flush too.
    event.listen(session.sync_session, "before_flush", lock)
    try:
        # A flush calls its listeners only when there is something to do.
        flag_dirty(held)
        with suppress(_RowLocked):
            await session.flush()
    finally:
        event.remove(session.sync_session, "before_flush", lock)
    if not rows:
        raise UserNotFoundError
    now = rows[0]
    return _Account(
        was_deactivated=user.is_active and not now.is_active, hashed_password=now.hashed_password, email=now.email
    )


class _UserRow(WrittenRow):
    """
    The row of a user, which is read and locked where a flush would write it, but without a flush.

    For whatever opens an auth session, as each login does, and for the links to external logins. `_hold_account` needs
    the flush for what it does besides the lock; here no listener of the application may take the user for one that is
    written.
    """

    def __init__(
        self,
        user_id: int,
        session: AsyncSession,
        *,
        doing: str = "opens an auth session",
        risk: str = "a session that is opened while the password is changed can stay open after the change",
    ) -> None:
        """
        Keep whose row it is, and the session whose transaction has the lock.

        ``doing`` and ``risk`` are for the log, where the row cannot be locked: what the request does, and what can
        happen without the lock.
        """
        read = _user_read()
        super().__init__(session, declared.User, read.parts, columns=read.columns, where=(read.id == user_id,))
        self._doing = doing
        self._risk = risk

    def _say_unlocked(self, why: str) -> None:
        """Write a warning that says what stays open."""
        logger.warning(
            "The database lets a request that {} read the row of the user, but not lock it: {}. "
            "The request goes on, but {}, see https://davide.mezzogori.com/kwik/authentication/#store",
            self._doing,
            why,
            self._risk,
        )


async def _read_again(session: AsyncSession, *user_ids: int) -> None:
    """
    Read again what the check of an account goes by, for each of the users, unless `session` holds nothing at all.

    `get` gives a user whom the session holds as they were read before. So what the check compares is refreshed. A user
    whose row is gone leaves the session. What the caller has set on the user and not flushed yet is flushed first,
    since the refresh would drop it, and so counts.

    A rule of the application may go by what the ``select_options`` load, as the permissions of a role, and `get` leaves
    related rows that the session holds as they are. So these are read again too, also for a user whom the session does
    not hold: it may have read the role through somebody else. Without options, and with an empty session, as at the
    start of a request, nothing more is sent.

    This unloads from each of these rows what the options do not name, and it stays unloaded: the rule is asked after
    the check, and one that loads what is missing would otherwise find what was there before.
    """
    holder = _session_itself(session)
    users, context = _part.current(), Context(session=session, user=None)
    # A mock has another mock there, which is true and says nothing.
    has_options = isinstance(users.select_options, Collection) and len(users.select_options) > 0
    reads_related = has_options and len(holder.identity_map) > 0
    for user_id in user_ids:
        held = holder.identity_map.get(identity_key(declared.User, user_id))
        if held is not None:
            if held in holder.dirty:
                await holder.flush()
            try:
                await holder.refresh(held, ["is_active", "hashed_password"])
            except InvalidRequestError:  # "Could not refresh instance"
                holder.expunge(held)
                continue
        if reads_related and not is_out_of_range(user_id, declared.User.id.type):
            await users._all(users._reload_statement((user_id,)), context)  # noqa: SLF001


def _expect_reset(user: UserColumns, session: AsyncSession) -> None:
    """Let resets of `user` in `session` replace only the password that they have now, which a reset token is for."""
    _session_itself(session).info[_CHECKED_RESET_KEY] = (user.id, user.hashed_password)


def _account_of_reset(session: AsyncSession) -> int | None:
    """Return the id of the user for whom `_expect_reset` was called last, or None."""
    return _session_itself(session).info.get(_CHECKED_RESET_KEY, (None,))[0]


def _passes_as_active[U: UserColumns](user: U, users: CRUDUsers[U]) -> bool:
    """Return whether `is_active` of `users` lets the user pass, which an application may replace, as may its error."""
    try:
        users.is_active(user)
    except KwikError:
        return False
    return True


def _forget_reset_token(session: AsyncSession, user: UserColumns | None = None) -> None:
    """Undo `_expect_reset`, for whichever user, or only if it was for `user`."""
    info = _session_itself(session).info
    if user is None or info.get(_CHECKED_RESET_KEY, (None,))[0] == user.id:
        info.pop(_CHECKED_RESET_KEY, None)


def _grants(user: UserColumns) -> Select[str, bool]:
    """Return the select of the names that the roles of `user` grant, each with whether the role is active."""
    return (
        select(declared.Permission.name, declared.Role.is_active)
        .join(RolePermission, RolePermission.permission_id == declared.Permission.id)
        .join(declared.Role, declared.Role.id == RolePermission.role_id)
        .join(UserRole, UserRole.role_id == declared.Role.id)
        .where(UserRole.user_id == user.id)
    )


class _Rights(NamedTuple):
    """The names of the permissions that an account has, and of others that it would have again."""

    held: set[str]
    dormant: set[str]


def _key_of(user: UserColumns) -> tuple[Any, ...]:
    """Return the primary key of a user, also of an object whose attributes are expired."""
    return tuple(inspect(user).identity or (user.id,))


def _is_the_same(now: object, before: object) -> bool:
    """Return whether two values of `loaded_of` for a relationship have the same objects, without comparing these."""
    if isinstance(now, list) and isinstance(before, list):
        return len(now) == len(before) and all(one is other for one, other in zip(now, before, strict=True))
    return now is before


@contextmanager
def _nothing_unloaded(session: AsyncSession) -> Generator[None]:
    """
    Give the objects of `session` back what they had loaded before the block and have no longer after it.

    For the privilege escalation guard. A rule of the application may go by any row that the options reach, and a
    statement may have written one past the session, so the guard reads each of them again on purpose, where `get` and
    `update` read only their own row. That unloads the relationships that the options do not name, also of the objects
    in those that they name, and whoever has called the write goes on with these objects. The rule is asked inside of
    the block, where they are unloaded.
    """
    loaded = [(held, loaded_of(held)) for held in session.identity_map.values()]
    try:
        yield
    finally:
        for held, values in loaded:
            for name in values.keys() & inspect(held).unloaded:
                set_committed_value(held, name, values[name])


async def _put_back(session: AsyncSession, held: object, before: dict[str, Any] | None, *, sends: bool) -> None:
    """
    Take out of an object what it has read since `before`, or all when that is None: it was not in the session then.

    Columns are read again, and only expired when nothing may be sent. What was not loaded before is unloaded.
    """
    if before is None:
        session.expire(held)
        if sends:
            await session.refresh(held)
        return
    now, relationships = loaded_of(held), inspect(held).mapper.relationships
    # An equal value that is another object was read since, and a comparison of values may be anything.
    columns = [name for name in before if name not in relationships]
    if any(name not in now or now[name] is not before[name] for name in columns):
        session.expire(held, columns)
        if sends:
            await session.refresh(held, columns)
    if added := now.keys() - before.keys():
        session.expire(held, added)
    for name in before.keys() & relationships.keys():
        if name not in now or not _is_the_same(now[name], before[name]):
            set_committed_value(held, name, before[name])


@asynccontextmanager
async def _undone_in_objects(session: AsyncSession) -> AsyncGenerator[None]:
    """
    Run the block, which undoes in the database what it has written when it fails, and undo it in the objects then.

    A rollback expires only the objects whose changes the session has written. One that has read what the block had
    written in another way, or what a listener or a statement did, would go on saying so.
    """
    # What waits is no part of the block, and a flush may expire something.
    await session.flush()
    if not session.in_transaction():
        await session.begin()
    transaction = session.sync_session.get_transaction()
    loaded = {inspect(held): (held, loaded_of(held)) for held in session.identity_map.values()}
    try:
        yield
    except BaseException as error:
        # Where the block has ended the transaction itself, what it has committed stays.
        is_over = session.sync_session.get_transaction() is not transaction
        for held in () if is_over else list(session.identity_map.values()):
            _, before = loaded.get(inspect(held), (None, None))
            with suppress(InvalidRequestError):  # "Could not refresh instance": its row is gone
                # After a cancellation nothing is sent.
                await _put_back(session, held, before, sends=isinstance(error, Exception))
        raise


@dataclass(slots=True, eq=False)
class _GuardedWrite:
    """
    A call that writes a user and looks itself at what it gives. What its task runs inside of it needs no guard.

    Another task that it starts has one: that may still write when the call is over and has looked.
    """

    # Both None as soon as the call is over: a task that it has started keeps the context variable, and goes on.
    session: Session | None
    task: asyncio.Task[Any] | None
    key: tuple[Any, ...]
    created: list[object] = field(default_factory=list)


_guarded_writes: ContextVar[tuple[_GuardedWrite, ...]] = ContextVar("kwik_guarded_writes", default=())


# The methods that `_with_guard` has made. Not an attribute of them, which a `functools.wraps` around one would copy.
_WITH_GUARD: WeakSet[Callable[..., Any]] = WeakSet()


def _given(write: Callable[..., Any], name: str, args: tuple[Any, ...], given: Mapping[str, Any]) -> Any:  # noqa: ANN401
    """Return the argument `name` of a call of `write`, or None when it has none: then the call itself says so."""
    if name in given or not args:
        return given.get(name)
    try:
        return signature(write, annotation_format=Format.FORWARDREF).bind_partial(*args).arguments.get(name)
    except TypeError, ValueError:
        return None


def _with_guard(cls: type[CRUDUsers[Any]], name: str) -> Callable[..., Any] | None:
    """
    Return the method `name` of `cls` with the guard around it, or None when it has one, or is no method.

    One that comes from a class which is none of users, as a mixin, is called as Python finds it after `cls`.
    """
    found = getattr_static(cls, name)
    method = getattr(found, "__func__", found)
    if method in _WITH_GUARD or not callable(method):
        return None
    is_own, bind = name in vars(cls), getattr(type(found), "__get__", None)

    @wraps(method)
    async def guarded(self: CRUDUsers[Any], *args: Any, **given: Any) -> Any:  # noqa: ANN401
        if not is_own:
            write = getattr(super(cls, self), name)
        else:
            write = found if bind is None else bind(found, self, type(self))
        context = _given(write, "context", args, given)
        creates = name.startswith("create")
        entity_id = None if creates else _given(write, "entity_id", args, given)
        users = self._with_the_rule()
        if context is None or (entity_id is None and not creates) or not users._looks_at_rights(context):  # noqa: SLF001
            return await write(*args, **given)
        key = _NO_ACCOUNT if creates else tuple(self._key_values(entity_id))
        session = _session_itself(context.session).sync_session
        task = asyncio.current_task()
        for around in _guarded_writes.get():
            if around.session is session and around.task is task and around.key == key:
                # Inside of a call that looks at the result itself.
                result = await write(*args, **given)
                around.created.append(result)
                return result
        call = _GuardedWrite(session, task, key)
        token = _guarded_writes.set((*_guarded_writes.get(), call))
        try:
            async with users._rights_kept(key, context=context, created=call.created if creates else ()):  # noqa: SLF001
                result = await write(*args, **given)
                call.created.append(result)
                return result
        finally:
            call.session = call.task = None
            _guarded_writes.reset(token)

    if not isfunction(found):
        described = signature(method, annotation_format=Format.FORWARDREF)
        if isinstance(found, staticmethod) or bind is None:
            itself = Parameter("self", Parameter.POSITIONAL_ONLY)
            described = described.replace(parameters=[itself, *described.parameters.values()])
        guarded.__signature__ = described  # type: ignore[attr-defined]
    _WITH_GUARD.add(guarded)
    return guarded


def _guard_writes(cls: type[CRUDUsers[Any]]) -> None:
    """Put the guard around each method of `cls` that writes a user and has none yet."""
    for name in _WRITES:
        guarded = _with_guard(cls, name)
        if guarded is not None:
            setattr(cls, name, guarded)


@dataclass(frozen=True, slots=True)
class Invitation:
    """
    What `CRUDUsers.invite` gives: the token for a link with which somebody sets a first password.

    It works until ``expires_at``, a time in UTC. The token is not in the text of the object, since whoever has it can
    set the password.
    """

    token: str = field(repr=False)
    expires_at: datetime


class CRUDUsers[U: UserColumns = UserColumns](AutoCRUD[MaybeUserCtx, U, UserRegistration, UserProfileUpdate, int]):
    """
    CRUD operations for users with authentication and authorization support.

    An application derives a class from it to change what kwik does, ``class AppUsers(CRUDUsers[User])`` with its own
    class for users, and gives an instance of that to kwik beside its models:
    ``crud_users = use_crud_users(AppUsers())``. For another rule about what a user may do, it overrides
    `permission_names`, from which everything else follows.
    """

    # Expose only safe/public fields for list filtering/sorting
    list_allowed_fields: ClassVar[set[str]] = {"id", "name", "surname", "email", "is_active"}

    def __init_subclass__(cls, **further: Any) -> None:  # noqa: ANN401 - what a class statement may give
        """Look at what the methods of an application's class write too, and not only at what kwik's own do."""
        super().__init_subclass__(**further)
        _guard_writes(cls)

    def _filters_to_try(self, filters: dict[str, str]) -> list[dict[str, str]]:
        """Look for an email as it was given, and then as the schemas write it."""
        return by_each_spelling(filters, "email", email_spelling)

    async def _find_by_filters(self, filters: dict[str, str], context: MaybeUserCtx) -> U | None:
        """Look for the user as `create_if_not_exist` describes; `create` hashes the password after it."""
        async with _connection_given_back(context.session):
            return await super()._find_by_filters(filters, context)

    async def get_by_email(self, *, email: str, context: MaybeUserCtx) -> U | None:
        """
        Get user by email address, which is compared exactly with the one that is stored.

        The login, the link for a forgotten password and the reset read the user with it, and show nothing that the
        ``select_options`` load. So these do not apply, but for their criteria: a user whom these hide is not found.
        """
        stmt = select(self.model).where(self.model.email == email).options(*criteria_of(self._with_criteria(None)))
        return (await context.session.execute(stmt)).scalar_one_or_none()

    def _values_of_schema(self, obj_in: BaseModel, *, exclude_unset: bool) -> dict[str, Any]:
        """Take the columns that the schema declares, and nothing else that is in its dump."""
        return values_from(obj_in, self.model, exclude_unset=exclude_unset)

    async def create(self, *, obj_in: UserRegistration, context: MaybeUserCtx) -> U:
        """
        Create new user with hashed password, flush it, and return it reloaded with ``select_options``.

        It writes each column that the schema declares, and the hash in place of the password. For a value that the
        server decides, an override takes the fields that it means out of the schema, each by its name, and hands them
        on with that value to `create_from_values`, which hashes nothing.

        A schema of the application may let ``password`` be None. Nothing is hashed then, and the user has no password.

        Raises:
            DuplicatedEntityError: If a user with the email exists
            TypeError: If the schema declares a field for the key, the hash of the password or an audit column, or for
                a synonym or a hybrid property that would write a column

        """
        # Also where the class of the application has a column of this name, or another name for the hash.
        values = values_from(obj_in, self.model, exclude_unset=False, apart_from={"password"})
        password: str | None = obj_in.password
        hashed_password = None if password is None else await hash_password(password)
        db_obj = self.model(**values, hashed_password=hashed_password)
        async with refuse_duplicate(context.session, self.model):
            context.session.add(db_obj)
            await context.session.flush()

        return await self._reload(db_obj, context)

    async def update(self, *, entity_id: int, obj_in: UserProfileUpdate, context: MaybeUserCtx) -> U:
        """
        Update a user as `AutoCRUD.update` does, with the columns that the schema declares.

        Raises:
            EntityNotFoundError: If the user does not exist
            DuplicatedEntityError: If another user has the new email
            TypeError: As `create`

        """
        async with refuse_duplicate(context.session, self.model):
            return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

    async def create_from_values(self, *, values: Mapping[str, object], context: MaybeUserCtx) -> U:
        """
        Create a user as `AutoCRUD.create_from_values` does. It hashes nothing.

        Without a ``hashed_password`` among the values the user has no password.

        Raises:
            DuplicatedEntityError: If a user with the email exists
            TypeError: If the model does not have one of the names

        """
        async with refuse_duplicate(context.session, self.model):
            return await super().create_from_values(values=values, context=context)

    async def update_from_values(self, *, entity_id: int, values: Mapping[str, object], context: MaybeUserCtx) -> U:
        """
        Update a user as `AutoCRUD.update_from_values` does.

        Raises:
            EntityNotFoundError: If the user does not exist
            DuplicatedEntityError: If another user has the new email
            TypeError: If the model does not have one of the names; nothing is changed then

        """
        async with refuse_duplicate(context.session, self.model):
            return await super().update_from_values(entity_id=entity_id, values=values, context=context)

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> U:
        """
        Authenticate a user with email and password.

        An inactive account gets the wrong-password error, so the answer does not reveal
        whether the account exists or is deactivated. An unknown email spends the time of a
        password check too, so the response time does not reveal it either, and so does an
        account without a password.

        The password check takes long, and no database connection is held meanwhile when the session is in no
        transaction at the call, as in the login route. A transaction that the caller has begun may hold work that is
        not committed, so it stays open, and keeps its connection.

        Raises:
            AuthenticationFailedError: For each of these. Its ``reason`` and ``user_id`` tell the application, and not
                the client, which it was.

        """
        async with _connection_given_back(context.session):
            user = await self.get_by_email(email=email, context=context)

        if user is None:
            await burn_password_check_async(password)
            raise AuthenticationFailedError(reason="unknown")

        # Check the password is correct and the account is active
        stored = user.hashed_password
        if not await check_password(password, stored):
            raise AuthenticationFailedError(reason="no_password" if stored is None else "password", user_id=user.id)
        if not user.is_active:
            raise AuthenticationFailedError(reason="inactive", user_id=user.id)

        return user

    async def change_password(self, *, user_id: int, obj_in: UserPasswordChange, context: MaybeUserCtx) -> U:
        """
        Change user password after validating old password, and flush it.

        The old password has to be right also when the new one is written: of two changes at the same time, the second
        is refused.

        Raises:
            UserNotFoundError: If the user does not exist, or not any more
            AuthenticationFailedError: If the old password is wrong, or was replaced meanwhile, or if the user is
                inactive or has no password

        """
        async with _connection_given_back(context.session):
            # With the `select_options`: this object is what the method returns.
            user_db = await self.get(entity_id=user_id, context=context)

        if not user_db:
            raise UserNotFoundError

        # Raises AuthenticationFailedError when the old password is wrong
        await self.authenticate(email=user_db.email, password=obj_in.old_password, context=context)
        checked = user_db.hashed_password
        if checked is None:
            # A class that replaces `authenticate` may let in somebody without a password. A first one is no change.
            raise AuthenticationFailedError(reason="no_password", user_id=user_id)

        hashed_password = await hash_password(obj_in.new_password)
        # `add` also takes in what the relationships of the user have, so not for one that is there already.
        if user_db not in context.session:
            context.session.add(user_db)
        now = await _hold_account(user_db, context.session)
        if now.was_deactivated or now.hashed_password != checked:
            raise AuthenticationFailedError(reason="changed", user_id=user_id)

        return await self._write_password(user_db, hashed_password, context)

    async def reset_password(self, *, email: str, password: str, context: MaybeUserCtx) -> U:
        """
        Reset user password by email, and flush it.

        It replaces whatever password there is, also one that was set meanwhile. Only when
        `kwik.security.verify_password_reset_token` has checked a token for the user in the same session, it has to be
        the one that the token was made for. This holds until the session writes a password for the user, or checks
        another token.

        Raises:
            UserNotFoundError: If the user does not exist, or not any more
            InactiveUserError: If the user is inactive
            TokenValidationError: If the password was changed since the token was checked

        """
        async with _connection_given_back(context.session):
            user_db = await self.get_by_email(email=email, context=context)

        return await self._reset(user_db, password, context)

    async def admin_reset_password(self, *, user_id: int, password: str, context: MaybeUserCtx) -> U:
        """
        Reset user password by user ID (admin operation, no old password required), as `reset_password` does.

        Raises:
            UserNotFoundError: If the user does not exist, or not any more
            InactiveUserError: If the user is inactive
            TokenValidationError: If the password was changed since a reset token was checked in the same session

        """
        async with _connection_given_back(context.session):
            # With the `select_options`: `_reset` returns this object.
            user_db = await self.get(entity_id=user_id, context=context)

        return await self._reset(user_db, password, context)

    async def invite(self, *, user: U, settings: BaseKwikSettings | None = None) -> Invitation:
        """
        Make the token of a link with which a user who has no password sets a first one.

        ``POST /login/reset-password`` takes it, as it takes that of a forgotten password. It works for
        ``PASSWORD_RESET_TOKEN_EXPIRE_MINUTES``, as long as the account is active, has no password and has this email.
        It can be called again: each of the links works until somebody has set a password with one of them.

        Whoever has the token gets the account. So send it to the email of the account and nowhere else, and leave it
        out of answers and logs. Who may invite is for the caller to say.

        This goes by what `user` has, and sends and writes nothing: what counts is looked at when the link is used.
        ``settings`` have the key that signs the token. Without them it is that of the settings in use.

        Raises:
            InactiveUserError: If the user is inactive
            PasswordAlreadySetError: If the user has a password
            TypeError: If there are no settings
            ValueError: If the user has no id, since nothing has flushed them yet

        """
        if user.id is None:
            msg = "the user has no id, which the token needs: await session.flush() before the invitation"
            raise ValueError(msg)
        self.is_active(user)
        if user.hashed_password is not None:
            raise PasswordAlreadySetError
        in_use = _current_settings() if settings is None else settings
        if in_use is None:
            _require_settings("crud_users.invite", "crud_users.invite(user=user, settings=Settings())")
        token, expires_at = _make_invitation_token(
            user_id=user.id, email=user.email, settings=cast("BaseKwikSettings", in_use)
        )
        return Invitation(token, expires_at)

    async def set_first_password(self, *, user_id: int, email: str, password: str, context: MaybeUserCtx) -> U:
        """
        Give a user who was invited a first password, and flush it.

        ``user_id`` and ``email`` are what `kwik.security.verify_invitation_token` has given for the token. They prove
        nothing by themselves, so never take them from the client.

        The row is locked and looked at after the password was hashed. So of two calls at the same time one sets the
        password, and the other one is refused, as it is when an administrator has set one meanwhile.

        Raises:
            TokenValidationError: If there is no such user, if the user is inactive, also when only `is_active` of the
                application says so, or was deactivated meanwhile, if the user has another email, compared exactly, or
                has a password. The error does not say which it was, and nothing is changed
            PasswordTooLongError: If the password is too long for bcrypt

        """
        # Before anything is read, so that no connection is held, and every reason for a refusal takes as long.
        hashed_password = await hash_password(password)
        # With the `select_options`: this object is what the method returns.
        user_db = await self.get(entity_id=user_id, context=context)
        if user_db is None or not _passes_as_active(user_db, self):
            raise TokenValidationError
        # As in `change_password`.
        if user_db not in context.session:
            context.session.add(user_db)
        try:
            now = await _hold_account(user_db, context.session)
        except UserNotFoundError:
            raise TokenValidationError from None
        if now.was_deactivated or now.hashed_password is not None or now.email != email:
            raise TokenValidationError

        return await self._write_password(user_db, hashed_password, context)

    async def _reset(self, user_db: U | None, password: str, context: MaybeUserCtx) -> U:
        """Give the user a password without asking for the old one."""
        if user_db is None:
            raise UserNotFoundError

        self.is_active(user_db)

        hashed_password = await hash_password(password)
        context.session.add(user_db)
        now = await _hold_account(user_db, context.session)
        if now.was_deactivated:
            raise InactiveUserError
        user_id, expected = _session_itself(context.session).info.get(_CHECKED_RESET_KEY, (None, None))
        if user_id == user_db.id and expected != now.hashed_password:
            raise TokenValidationError

        return await self._write_password(user_db, hashed_password, context)

    @staticmethod
    async def _write_password(user_db: U, hashed_password: str, context: MaybeUserCtx) -> U:
        """Write the hash of the new password, after `_hold_account` and a look at what it has returned."""
        user_db.hashed_password = hashed_password
        await context.session.flush()
        _forget_reset_token(context.session, user_db)

        return user_db

    @staticmethod
    def is_active(user: U) -> U:
        """Check if user is active, raise exception if not."""
        if not user.is_active:
            raise InactiveUserError
        return user

    async def permission_names(self, *, user: U, context: MaybeUserCtx) -> frozenset[str]:
        """
        Return the names of the permissions that the user holds: here those that active roles grant.

        This is the one answer to what a user may do. `has_permissions`, `get_permissions`, the privilege escalation
        guard and the check of an impersonation all go by it, so an application whose rule is not in its roles overrides
        this method, and none of those. The names are as the schemas write them, in lower case and without spaces around
        them. Every request that needs a permission asks, so it should be quick.

        A deactivated role is held by no one, so its permissions do not count. One query over the association tables,
        through the context's session, whatever the user object has loaded and whichever session it belongs to.
        """
        return frozenset(await context.session.scalars(_grants(user).where(declared.Role.is_active.is_(True))))

    async def dormant_permission_names(self, *, user: U, context: MaybeUserCtx) -> frozenset[str]:
        """
        Return the names of the permissions that the user would hold again without being given them: of inactive roles.

        The privilege escalation guard lets them protect the account too, since somebody may activate the role. Unless
        this method is overridden, it lets everything do so that a role of the user grants, active or not: a class with
        another `permission_names` may have left it out. Where the roles no longer mean anything and the database still
        has rows of them, override this one as well, to return an empty set. Do not add to what `super()` returns here:
        the guard would read active and inactive roles one after the other, and miss one that is switched in between.
        """
        return frozenset(await context.session.scalars(_grants(user).where(declared.Role.is_active.is_(False))))

    def _is_kwiks_own(self, name: str) -> bool:
        """Return whether nobody has replaced the method `name`, in a class or on the instance."""
        return getattr(getattr(self, name), "__func__", None) is _KWIKS_OWN[name]

    def _goes_by_roles(self) -> bool:
        """Return whether the roles alone say what a user may do, so that a query can find everybody with a right."""
        return self._is_kwiks_own("permission_names") and self._is_kwiks_own("has_permissions")

    async def _names_that_protect(self, *, user: U, context: MaybeUserCtx) -> tuple[set[str], set[str]]:
        """
        Return the names of the permissions that the account of the user has, and others that it would have again.

        For the privilege escalation guard. A class that replaces `get_permissions` instead of `permission_names` can
        add to the first, and not take from them.

        No lock is taken, and another transaction may switch a role meanwhile. So one statement reads all roles, active
        or not, and it comes after a `permission_names` of the application, which may read the active ones: what a role
        grants is missing from neither. With a statement for each kind it could be missing from both.
        """
        held: set[str] | None = None
        if not self._is_kwiks_own("permission_names"):
            held = set(await self.permission_names(user=user, context=context))
        if self._is_kwiks_own("dormant_permission_names"):
            grants = (await context.session.execute(_grants(user))).all()
            granted = {name for name, _ in grants}
            held = {name for name, is_active in grants if is_active} if held is None else held
        else:
            held = set(await self.permission_names(user=user, context=context)) if held is None else held
            granted = set(await self.dormant_permission_names(user=user, context=context))
        if not self._is_kwiks_own("get_permissions"):
            held |= {permission.name for permission in await self.get_permissions(user=user, context=context)}
        return held, granted - held

    def _has_a_rule_of_its_own(self) -> bool:
        """Return whether a class has replaced what says what a user may do, so that a column may decide about it."""
        return not all(self._is_kwiks_own(name) for name in _RULES)

    def _with_the_rule(self) -> CRUDUsers[Any]:
        """
        Return the object whose rule says what a write of this one gives.

        That is the one in use, `crud_users`, if its class has a rule of its own: it answers every request, so it counts
        for whichever object writes, also for one whose class has another rule. Without such a rule in use this object
        goes by its own, as one does that a test or a script makes and gives to nobody.
        """
        in_use = _part.in_use()
        # A mock answers with another mock, which is true and says nothing.
        return self if in_use is None or in_use._has_a_rule_of_its_own() is not True else in_use  # noqa: SLF001

    def _looks_at_rights(self, context: MaybeUserCtx) -> bool:
        """
        Return whether a write in `context` has to be looked at for the rights that it gives.

        That is so when somebody makes it, and a class has a rule of its own: that of kwik goes by roles and
        permissions, which no write of a user changes. ``PRIVILEGE_ESCALATION_GUARD=False`` in the settings of what runs
        now switches it off. Where nobody knows these, as in a script, it is on.
        """
        if context.user is None or not self._has_a_rule_of_its_own():
            return False
        settings = _current_settings()
        return settings is None or settings.PRIVILEGE_ESCALATION_GUARD

    async def _rights_as_stored(self, key: tuple[Any, ...], user: U | None, context: MaybeUserCtx) -> _Rights:
        """
        Return the rights of the account with this key, or of `user` when no row has it. Without either there are none.

        The account is read as the next request will load it, since the objects of the session may not know of a write
        that went past them, and lack what the ``select_options`` load. They keep what else they have loaded. A row that
        the options leave out is read without them.
        """
        session = _session_itself(context.session)
        with _nothing_unloaded(session):
            if not any(is_out_of_range(value, self.model.id.type) for value in key):
                user = (
                    one_or_none(await self._all(self._reload_statement(key), context))
                    or await session.get(self.model, key, populate_existing=True)
                    or user
                )
            if user is None:
                return _Rights(set(), set())
            return _Rights(*await self._names_that_protect(user=user, context=context))

    @asynccontextmanager
    async def _rights_kept(
        self, key: tuple[Any, ...], *, context: MaybeUserCtx, created: Collection[object] = ()
    ) -> AsyncGenerator[None]:
        """
        Refuse what the block writes when it gives rights that the caller, the user of the context, lacks.

        `key` is that of the account that it writes, or ``()`` when only the caller is looked at, and `created` has
        those that it creates, at its end. The caller may
        hold nothing that they did not hold before, whoever's row was written: a column of one account may give rights
        to another. What the account holds after the block and did not hold before, the caller needs, also if it was
        dormant. What is only dormant now and was neither before, they need too, unless they administer access control.

        The block runs in a savepoint, so that what it has written is undone also for a caller that goes on, and nothing
        of it stays in the objects of the session, whatever the error is.

        Raises:
            AccessDeniedError: If the block gives more. A line in the log has the ids and the names

        """
        if not self._looks_at_rights(context):
            yield
            return
        caller = cast("U", context.user)
        async with _undone_in_objects(_session_itself(context.session)), savepoint(context.session):
            own_key = _key_of(caller)
            accounts: dict[tuple[Any, ...], U | None] = {own_key: caller}
            if key != _NO_ACCOUNT:
                accounts.setdefault(key, None)
            before = {each: await self._rights_as_stored(each, user, context) for each, user in accounts.items()}
            yield
            await context.session.flush()
            # An override may return something else, or an account that it has not written.
            new = {_key_of(user): user for user in created if isinstance(user, self.model) and inspect(user).identity}
            after = {each: await self._rights_as_stored(each, user, context) for each, user in (accounts | new).items()}
            await self._refuse_what_is_lacking(caller, before, after, context=context)

    async def _refuse_what_is_lacking(
        self,
        caller: U,
        before: dict[tuple[Any, ...], _Rights],
        after: dict[tuple[Any, ...], _Rights],
        *,
        context: MaybeUserCtx,
    ) -> None:
        """Raise the error of `_rights_kept` for the rights that its accounts had before the block and have after it."""
        own_key = _key_of(caller)
        own = before[own_key].held
        for key, (held, dormant) in after.items():
            was_held, was_dormant = before.get(key, _Rights(set(), set()))
            needed, asleep = held - was_held, dormant - was_dormant - was_held
            lacks = not await self._held(caller, needed | asleep, own, context)
            if lacks and asleep and await self._held(caller, needed, own, context):
                # They could give themselves what is asleep.
                lacks = not await self._held(caller, set(ACCESS_ADMINISTRATION), own, context)
            if lacks or (key == own_key and needed):
                logger.warning(
                    "The privilege escalation guard refused user {} an action on {}: missing permissions {}",
                    own_key[0],
                    f"user {key[0]}" if key in before else "a new user",
                    sorted(str(name) for name in (needed | asleep) - own),
                )
                raise AccessDeniedError(detail="The change gives permissions that you lack")

    async def _held(self, caller: U, names: set[str], own: set[str], context: MaybeUserCtx) -> bool:
        """
        Return whether the caller held the permissions with exactly these names before a write; `own` is what was read.

        A class with a `has_permissions` of its own, or with a `get_permissions`, which that does not go by, is asked as
        the other guards ask it. That is after the write, since only then the names are known.
        """
        if self._is_kwiks_own("has_permissions") and self._is_kwiks_own("get_permissions"):
            return names <= own
        return not names or await self.has_permissions(user=caller, permissions=exact_names(names), context=context)

    async def has_permissions(self, *, user: U, permissions: Sequence[str], context: MaybeUserCtx) -> bool:
        """
        Check if the user has all the permissions provided: they are among those that `permission_names` gives.

        No permissions asked: no query, and the answer is True.

        A name means the permission with exactly this name. When the database has none, it means the one with the name
        as the schemas write it, in lower case and without spaces around it: ``Docs:Read`` then asks for ``docs:read``.
        Only names that the schemas would write in another way need a second query for this.
        """
        if not permissions:
            return True

        required = await self._names_meant(set(permissions), context)
        # Any collection will do, though the type asks for a `frozenset`.
        return required.issubset(await self.permission_names(user=user, context=context))

    @staticmethod
    async def _names_meant(names: set[str], context: MaybeUserCtx) -> set[str]:
        """Return the names of the permissions that `names` mean, as `has_permissions` describes."""
        spellings = {name: schema_spelling(name) for name in names if not isinstance(name, ExactName)}
        others = {name for name, spelling in spellings.items() if spelling != name}
        if not others:
            return names
        exist = set(
            await context.session.scalars(select(declared.Permission.name).where(declared.Permission.name.in_(others)))
        )
        return {spellings[name] if name in others - exist else name for name in names}

    async def has_roles(self, *, user: U, roles: Sequence[str], context: MaybeUserCtx) -> bool:
        """Check if the user holds all the roles provided; inactive roles are held by no one."""
        if self._is_kwiks_own("get_roles"):
            # Without the `select_options`, which may leave a role out and load what only an answer needs.
            held = await roles_with_user_count(context.session, self._roles_of(user))
        else:
            held = await self.get_roles(user=user, context=context)
        user_role_names = {role.name for role in held}
        return all(role in user_role_names for role in roles)

    async def get_permissions(self, *, user: U, context: MaybeUserCtx) -> list[PermissionColumns]:
        """
        Get all permissions that the user holds, each once.

        One query: the permissions of each active role the user holds, role by role in assignment order. A class that
        overrides `permission_names` gets the rows with those names, in the order of the names; one that has no row is
        held all the same, and not listed. They come with the options of `crud_permissions` for lists, each of which
        may send another query.
        """
        if self._is_kwiks_own("permission_names"):
            stmt = (
                select(declared.Permission)
                .join(RolePermission, RolePermission.permission_id == declared.Permission.id)
                .join(UserRole, UserRole.role_id == RolePermission.role_id)
                .join(declared.Role, declared.Role.id == UserRole.role_id)
                .where(UserRole.user_id == user.id, declared.Role.is_active.is_(True))
                .order_by(UserRole.id, RolePermission.id)
            )
        else:
            names = await self.permission_names(user=user, context=context)
            stmt = (
                select(declared.Permission)
                .where(declared.Permission.name.in_(names))
                .order_by(declared.Permission.name)
            )
        stmt = stmt.options(*options_of("crud_permissions"))
        return list((await context.session.scalars(stmt)).unique().all())

    async def get_roles(self, *, user: U, context: MaybeUserCtx) -> list[RoleColumns]:
        """
        Get the roles the user holds: the active roles assigned to them, in assignment order.

        One query, which also loads each role's current ``user_count``, so the roles serialize as role profiles.
        A deactivated role is held by no one. ``user.roles`` stays the raw
        assignment list, for screens that manage assignments. The roles come with the options of
        `crud_roles` for lists, each of which may send another query.
        """
        return await roles_with_user_count(context.session, self._roles_of(user).options(*options_of("crud_roles")))

    @staticmethod
    def _roles_of(user: UserColumns) -> Select[RoleColumns]:
        """Return the select of the active roles of a user, in assignment order."""
        return (
            select(declared.Role)
            .join(UserRole, UserRole.role_id == declared.Role.id)
            .where(UserRole.user_id == user.id, declared.Role.is_active.is_(True))
            .order_by(UserRole.id)
        )


_guard_writes(CRUDUsers)

# As they are here: a function that somebody assigns to the class later is not kwik's own.
_KWIKS_OWN: Final = {
    name: vars(CRUDUsers)[name]
    for name in (
        "permission_names",
        "dormant_permission_names",
        "has_permissions",
        "get_permissions",
        "get_roles",
        "authenticate",
        "change_password",
    )
}

_part = Part[CRUDUsers]("crud_users", kind=CRUDUsers, make=CRUDUsers, check=partial(refuse_other_model, "users"))
PARTS[_part.name] = _part

crud_users = handle_of(_part)


def use_crud_users[C: CRUDUsers[Any]](own: C) -> C:
    """
    Let kwik use `own` wherever it reads or writes users, and return `crud_users` with the type of `own`.

    An application calls it once, beside its models and before anything uses `crud_users`. A test replaces the object
    for the length of a block with `kwik.testing.using`.

    Raises:
        TypeError: If `own` is no instance of `CRUDUsers`, or if its class is for another one than the application's
            ``User``
        ModelNotDeclaredError: If the application has no class for the table ``users``
        RuntimeError: If it was called already, or if kwik has used its own object

    """
    _part.use(own)
    return cast("C", crud_users)


__all__ = ["CRUDUsers", "Invitation", "crud_users", "use_crud_users"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, in_3_0={"_CRUDUsers": "kwik.crud.CRUDUsers"})
