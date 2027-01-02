"""
What kwik needs of SQLAlchemy and nothing public gives, each in one function, which says what it reads and why.

A release of SQLAlchemy can change these names, also one that kwik's requirement allows. A function that does not find
what it knows raises `RuntimeError`, which names the versions and says what to do. It never goes on with a guess.

`is_flushing` is for `kwik.bridge`, `where_a_flush_writes` and `connection_of_a_flush` for the login and the links to
external logins, `has_free_connection` for the login limiter and the cookie sessions, `has_begun_to_map` for the columns
of kwik's tables, `cuts_or_merges_rows` and `locks_rows` for the lists of the CRUD classes, `limited_class`,
`applies_to_select_of` and `condition_of` for their criteria, `narrowed_by` for their options, `unsaved_changes` and
`note_unsaved` for the reads of a row that the session holds, and the others are for the testing plugin.
"""

from contextlib import contextmanager
from functools import cache, wraps
from inspect import signature
from typing import TYPE_CHECKING, Any, NoReturn

import sqlalchemy
from sqlalchemy import ColumnElement, Transaction, event, inspect, null
from sqlalchemy.orm import (
    ClassManager,
    Load,
    Mapper,
    MapperProperty,
    RelationshipProperty,
    SessionTransaction,
    attributes,
    column_property,
    query_expression,
)
from sqlalchemy.pool import QueuePool
from sqlalchemy.sql.selectable import ForUpdateArg

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from sqlalchemy import Select
    from sqlalchemy.engine import Connection
    from sqlalchemy.orm import ColumnProperty, LoaderCriteriaOption, Session
    from sqlalchemy.pool import Pool
    from sqlalchemy.sql.base import ExecutableOption

# As `pyproject.toml` has it, which a test compares.
SUPPORTED_VERSIONS = ">=2.1.7,<2.2"

# The methods of a `SessionTransaction` with which it uses the connection: a flush or a nested transaction begins with
# the first, and a statement or `Session.connection` gets the connection from the second. Then those with which it ends.
_BEGIN = "_begin"
_CONNECT = "_connection_for_bind"
_ENDS = ("close", "commit", "rollback")
# The key of `session.info` under which `guard_transactions` keeps the `_GuardedCalls`.
_CALLS_KEY = "kwik_transaction_calls"


def _fail_changed(name: str) -> NoReturn:
    """Raise the error for a `name` of SQLAlchemy that is gone, or is not used as kwik knows it."""
    msg = (
        f"kwik relies on how SQLAlchemy uses {name}, which SQLAlchemy does not document, and SQLAlchemy "
        f"{sqlalchemy.__version__} has removed or changed it. This kwik is made for SQLAlchemy {SUPPORTED_VERSIONS}, "
        "but a new release in that range can still change such a name. Update kwik; if its newest version has the same "
        "error, install an older release of SQLAlchemy from that range, and report it at "
        "https://github.com/dmezzogori/kwik/issues"
    )
    raise RuntimeError(msg)


def is_flushing(session: Session) -> bool:
    """
    Return whether `session` is in a flush.

    Reads `Session._flushing`. SQLAlchemy has no public flag for this, and its events do not delimit a flush: a
    ``before_flush`` handler of the `Session` class runs before any listener of the session, and a flush that a handler
    stops, or that finds nothing to write, ends without an event. The flag is wrong in one case, for SQLAlchemy's own
    checks too: a legacy bulk method (`bulk_insert_mappings` and the like) called in a flush handler clears it for the
    rest of that flush.
    """
    flushing = getattr(session, "_flushing", None)
    if not isinstance(flushing, bool):
        _fail_changed("Session._flushing")
    return flushing


def has_free_connection(pool: Pool) -> bool:
    """
    Return whether a checkout from `pool` begins at once, with an idle connection or by opening one.

    Otherwise it waits until somebody gives one back. Reads `QueuePool._max_overflow`: the pool says how many
    connections it has opened, and not how many it may open. The pools of the other classes never wait.
    """
    if not isinstance(pool, QueuePool):
        return True
    limit = getattr(pool, "_max_overflow", None)
    if not isinstance(limit, int):
        _fail_changed("QueuePool._max_overflow")
    # A limit below zero is none.
    return pool.checkedin() > 0 or limit < 0 or pool.overflow() < limit


def has_begun_to_map(cls: type) -> bool:
    """
    Return whether SQLAlchemy maps `cls` or has begun to, and not only reads it, as a mixin.

    Reads `attributes.opt_manager_of_class`. `sqlalchemy.inspect` knows a class when it is mapped, and not while its
    attributes are read, which is when kwik asks.
    """
    find = getattr(attributes, "opt_manager_of_class", None)
    if find is None:
        _fail_changed("attributes.opt_manager_of_class")
    manager = find(cls)
    if manager is not None and not isinstance(manager, ClassManager):
        _fail_changed("attributes.opt_manager_of_class")
    return manager is not None


@contextmanager
def where_a_flush_writes(session: Session) -> Generator[None]:
    """
    Let `session` send the statements of the block where a flush would send its own, without a flush.

    Sets `Session._flushing` meanwhile. A session that reads from a replica tells a flush by this flag in its
    `get_bind`, as the documentation of SQLAlchemy shows it. A real flush needs an object that has changed, and tells
    every ``before_flush`` listener of it. Nothing that is pending is flushed before a statement of the block.
    """
    if is_flushing(session):
        yield
        return
    session._flushing = True  # noqa: SLF001 - see above
    try:
        yield
    finally:
        session._flushing = False  # noqa: SLF001


def connection_of_a_flush(session: Session, **bind_arguments: object) -> Connection:
    """Return the connection to which a flush of `session` writes what `bind_arguments` name, without a flush."""
    with where_a_flush_writes(session):
        return session.connection(bind_arguments=bind_arguments)


def cuts_or_merges_rows(statement: Select[Any]) -> bool:
    """
    Return whether `statement` has a ``LIMIT``, an ``OFFSET``, a ``FETCH``, a ``DISTINCT`` or a ``DISTINCT ON``.

    Reads `Select._has_row_limiting_clause` and `Select._distinct`, which `postgresql.distinct_on` sets too. A
    statement has methods to add these, and nothing public that tells whether it has them.
    """
    flags = {name: getattr(statement, name, None) for name in ("_has_row_limiting_clause", "_distinct")}
    for name, flag in flags.items():
        if not isinstance(flag, bool):
            _fail_changed(f"Select.{name}")
    return any(flags.values())


def locks_rows(statement: Select[Any]) -> bool:
    """
    Return whether `statement` has a ``FOR UPDATE``, or another lock of `Select.with_for_update`.

    Reads `Select._for_update_arg`, None without a lock. Nothing public tells whether a statement has one.
    """
    name = "_for_update_arg"
    lock = getattr(statement, name, False)
    if lock is not None and not isinstance(lock, ForUpdateArg):
        _fail_changed(f"Select.{name}")
    return lock is not None


def limited_class(criteria: LoaderCriteriaOption) -> type | None:
    """
    Return the class whose rows `criteria`, a ``with_loader_criteria``, limit, or None if they are for an alias.

    Reads `LoaderCriteriaOption.entity`, which has the mapper of a mapped class or what an alias stands for, and
    `root_entity`, which has a class that is not mapped, as a mixin. SQLAlchemy documents neither.
    """
    entity, root = getattr(criteria, "entity", False), getattr(criteria, "root_entity", False)
    if entity is None and isinstance(root, type):
        return root
    if root is None:
        if isinstance(entity, Mapper):
            return entity.class_
        if getattr(entity, "is_aliased_class", False) is True:
            return None
    _fail_changed("LoaderCriteriaOption.entity")


def applies_to_select_of(criteria: LoaderCriteriaOption, model: type) -> bool:
    """
    Return whether SQLAlchemy applies `criteria`, as an option, to a select of `model`, a class that they limit.

    Reads `LoaderCriteriaOption.include_aliases` and `entity`. SQLAlchemy applies a criteria to a class of a statement
    if the first is set, or if the second is the mapper of that very class. So without ``include_aliases=True`` it
    leaves out one for a base class or a mixin, without a word. It documents neither attribute, nor this.
    """
    include_aliases, missing = getattr(criteria, "include_aliases", None), object()
    entity = getattr(criteria, "entity", missing)
    if not isinstance(include_aliases, bool) or entity is missing:
        _fail_changed("LoaderCriteriaOption.include_aliases")
    return include_aliases or entity is inspect(model)


def condition_of(criteria: LoaderCriteriaOption, model: type) -> ColumnElement[bool]:
    """
    Return the condition that `criteria` set on the rows of `model`, a class that they limit.

    Calls `LoaderCriteriaOption._resolve_where_criteria`, as SQLAlchemy does for a statement that selects from the
    class. It gives a lambda the class, and marks the condition as one of these criteria, which are then not applied to
    a subquery in it once more. Public is only the option, which a statement loses inside of another one.
    """
    name = "LoaderCriteriaOption._resolve_where_criteria"
    resolve: Any = getattr(criteria, "_resolve_where_criteria", None)
    mapper: Mapper[Any] = inspect(model)
    try:
        # Apart from the call, in which a lambda of the application runs, with errors of its own.
        signature(resolve).bind(mapper)
    except TypeError:
        _fail_changed(name)
    condition = resolve(mapper)
    if not isinstance(condition, ColumnElement):
        _fail_changed(name)
    return condition


def narrowed_by(option: ExecutableOption) -> set[RelationshipProperty[Any]]:
    """
    Return the relationship of which `option`, a loader option, leaves rows out with an ``and_()``, or an empty set.

    Only one of the class at which the option begins: one further on in the chain is about rows behind those.

    Reads `Load.context`, whose elements stand for the calls of the chain, or for the options in one ``options()``, and
    of each element `_extra_criteria`, which has the conditions of an ``and_()``, and `path`, which has the
    relationships that lead to it, and the column at its end if it is for one. The first has the expression of a
    `with_expression` too, which is for a column and leaves no row out. SQLAlchemy documents none of them, and has
    nothing public that tells what an option loads.
    """
    if not isinstance(option, Load):  # a criteria, or what is for every relationship, as ``raiseload("*")``
        return set()
    elements = getattr(option, "context", None)
    if not isinstance(elements, tuple):
        _fail_changed("Load.context")
    narrowed = set()
    for element in elements:
        conditions = getattr(element, "_extra_criteria", None)
        if not isinstance(conditions, tuple):
            _fail_changed("_LoadElement._extra_criteria")
        if not conditions:
            continue
        path = getattr(getattr(element, "path", None), "path", ())
        attributes_on_it = [each for each in path if isinstance(each, MapperProperty)]
        if not attributes_on_it:
            _fail_changed("_LoadElement.path")
        first, *further = attributes_on_it
        if not further and isinstance(first, RelationshipProperty):
            narrowed.add(first)
    return narrowed


class _GuardedCalls:
    """The checks of `guard_transactions`, and the names of the guarded methods that are running."""

    def __init__(self, before_use: Callable[[], None], before_end: Callable[[], None]) -> None:
        self.checks = {_BEGIN: before_use, _CONNECT: before_use} | dict.fromkeys(_ENDS, before_end)
        self.running: list[str] = []

    def checked[**P, T](self, name: str, method: Callable[P, T]) -> Callable[P, T]:
        """Return `method`, which has the `name`, with its check before it."""

        @wraps(method)
        def check_first(*args: P.args, **kwargs: P.kwargs) -> T:
            self.checks[name]()
            self.running.append(name)
            try:
                return method(*args, **kwargs)
            finally:
                self.running.remove(name)

        return check_first

    def expect(self, *names: str) -> None:
        """Fail unless one of the methods `names` is running, without which SQLAlchemy has gone past the checks."""
        if not any(name in self.running for name in names):
            _fail_changed(f"SessionTransaction.{names[0]}")

    def on_create(self, _session: Session, transaction: SessionTransaction) -> None:
        """Put the checks on a new transaction, which began with `_begin` when it is inside another one."""
        for name in self.checks:
            setattr(transaction, name, self.checked(name, getattr(transaction, name)))
        if transaction.parent is not None:
            self.expect(_BEGIN)

    def on_connection(self, _session: Session, _transaction: SessionTransaction, _connection: Connection) -> None:
        """Check where a transaction got its connection from."""
        self.expect(_CONNECT)

    def on_end(self, _session: Session, _transaction: SessionTransaction) -> None:
        """Check with what a transaction ended."""
        self.expect(*_ENDS)


def unsaved_changes(held: object) -> dict[str, Any]:
    """
    Return the attributes of `held` that were changed since the last flush, each with the value that it had before.

    Reads `InstanceState.committed_state`. `AttributeState.history`, which is public, does not say of every attribute
    what it had, and loses the order of a collection. Of a collection the value is the list of its items.
    """
    committed = getattr(inspect(held), "committed_state", None)
    if not isinstance(committed, dict):
        _fail_changed("InstanceState.committed_state")
    return dict(committed)


def note_unsaved(held: object, name: str, before: object) -> None:
    """
    Let the attribute `name` of `held`, which has a value, count as changed from `before`, as `unsaved_changes` says it.

    Writes `InstanceState.committed_state`. Setting the attribute would do it too, and run the validators and the
    listeners of the application once more: a prefix is written twice then, and an object is in the collection on the
    other side of a relationship twice. Only the listeners for the event ``modified`` of the attribute are called.
    """
    attributes.flag_modified(held, name)
    committed = getattr(inspect(held), "committed_state", None)
    if not isinstance(committed, dict) or name not in committed:
        _fail_changed("InstanceState.committed_state")
    committed[name] = before


def guard_transactions(session: Session, *, before_use: Callable[[], None], before_end: Callable[[], None]) -> None:
    """
    Call `before_use` before each use of the connection by `session`, and `before_end` before each end of a transaction.

    What they raise stops the call before it has sent or changed anything.

    Every use and every end is a call of a method of a `SessionTransaction`: of `_begin`, `_connection_for_bind`, or the
    public `commit`, `rollback` and `close`. Each transaction gets functions in their place that check first. The events
    of a session come too late for that: by then a flush has begun its transaction, or the savepoint has been sent.

    But they show whether SQLAlchemy still calls these methods: a transaction that begins, gets its connection or ends
    without one of them raises an error, since the checks would be left out without a sign.
    """
    calls = session.info[_CALLS_KEY] = _GuardedCalls(before_use, before_end)
    for name in calls.checks:
        if not callable(getattr(SessionTransaction, name, None)):
            _fail_changed(f"SessionTransaction.{name}")
    event.listen(session, "after_transaction_create", calls.on_create)
    event.listen(session, "after_begin", calls.on_connection)
    event.listen(session, "after_transaction_end", calls.on_end)


def is_connecting(session: Session) -> bool:
    """
    Return whether a transaction of `session`, which `guard_transactions` guards, is getting its connection.

    Its savepoint can be on its way to the database then. The public `SessionTransaction.connections` has the connection
    only afterwards, and `is_active` is false then, but also in other states.
    """
    return _CONNECT in session.info[_CALLS_KEY].running


def release_connections(transaction: SessionTransaction) -> None:
    """
    Commit what `transaction` has begun on its connections, and let it go on as if it had sent nothing yet.

    Reads and empties `SessionTransaction._connections`. The public `connections` leaves out what was begun on them,
    a savepoint in a test, and nothing public takes a connection from a transaction that goes on: a commit of the
    session would end it, and with it the `begin()` or `begin_nested()` block that the test is in.
    """
    name = "SessionTransaction._connections"
    held = getattr(transaction, "_connections", None)
    try:
        begun = {connection: inner for connection, inner, *_ in held.values()}
    except AttributeError, TypeError, ValueError:
        _fail_changed(name)
    if begun.keys() != transaction.connections or not all(isinstance(inner, Transaction) for inner in begun.values()):
        _fail_changed(name)
    for inner in begun.values():
        inner.commit()
    held.clear()
    if transaction.connections:
        _fail_changed(name)


def is_query_expression(attribute: ColumnProperty[object]) -> bool:
    """
    Return whether a mapped attribute was made with `query_expression()`.

    Compares its `strategy_key` with that of a new one. The name has no underscore, but SQLAlchemy documents neither it
    nor what it holds, and a mapper has nothing else that tells such an attribute from a `column_property()`.
    """
    return _strategy_key(attribute) == _query_expression_key()


def _strategy_key(attribute: ColumnProperty[object]) -> tuple[object, ...]:
    """Return what SQLAlchemy chooses the loader of `attribute` by."""
    key = getattr(attribute, "strategy_key", None)
    if not isinstance(key, tuple):
        _fail_changed("ColumnProperty.strategy_key")
    return key


@cache
def _query_expression_key() -> tuple[object, ...]:
    """Return the strategy key that `query_expression()` gives, and `column_property()` does not."""
    key = _strategy_key(query_expression())
    if key == _strategy_key(column_property(null())):
        _fail_changed("ColumnProperty.strategy_key")
    return key
