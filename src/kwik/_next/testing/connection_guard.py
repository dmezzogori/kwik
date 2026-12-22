"""
The sessions and requests that share the connection of a test, and the rules that let them.

The transaction of each session on the connection is a savepoint, and savepoints nest: ending one ends those that began
after it. So they must end in the reverse order of their start, and only the innermost one may be used:

- A sibling's transaction can begin inside that of the test's session, which from then on must leave the connection
  alone until the sibling's ends.
- The application has sessions of its own. While a request runs, only the code of that request uses the connection.
- A request does not start inside the transaction of a sibling or of a task, which could discard what it commits.

`guard_connection` fails the test at once when a session does not keep to them, and `fail_inside_a_transaction` when a
request does not. The blocks of tasks may be inside each other, as in production, where each has its own connection;
`has_lost_commit` tells whether one of them discarded what another one wrote and committed.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING
from weakref import WeakSet

import pytest
from sqlalchemy import event
from sqlalchemy.orm.session import SessionTransactionState

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from sqlalchemy.engine import Connection, ExecutionContext
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session, SessionTransaction

# The keys of `session.info` under which a test's session keeps its open siblings and the requests that are running.
# The other sessions that are guarded have the same two lists.
_SIBLINGS_KEY = "kwik_siblings"
_REQUESTS_KEY = "kwik_requests"
# The key under which a test's session keeps the `_TaskBlocks` that `task_runner` puts on its connection.
_TASKS_KEY = "kwik_tasks"
# The methods with which a `SessionTransaction` uses the connection: a flush or a nested transaction begins with the
# first, and a statement or `Session.connection` gets the connection from the second. Then those with which it ends.
_USES = ("_begin", "_connection_for_bind")
_ENDS = ("commit", "rollback", "close")
# How the statements begin that write nothing: queries, and what the transactions themselves send.
_NO_WRITES = ("select", "savepoint", "release", "rollback")


@dataclass(eq=False)
class RunningRequest:
    """A request that is running, compared by identity."""

    description: str
    # Whether the application runs, and not the client, which uses the test's session: for a token, a callback or the
    # refresh.
    in_application: bool


# The session with which this task, or other code with a context of its own, used the connection of a test last.
_last_user: ContextVar[AsyncSession | None] = ContextVar("kwik_last_user", default=None)


@dataclass
class _TaskBlocks:
    """The blocks of the tasks of a test, whose transactions are savepoints inside each other."""

    sessions: WeakSet[AsyncSession] = field(default_factory=WeakSet)
    # The transactions that have reached the database and have not ended, the oldest first, each with those that wrote
    # inside it. Whichever writes, it does so inside the last one, whose commit puts that into the one before it.
    writers: dict[SessionTransaction, set[SessionTransaction]] = field(default_factory=dict)
    committed: set[SessionTransaction] = field(default_factory=set)
    # Those that wrote inside a transaction that was rolled back, be it their own or another block's.
    losers: set[SessionTransaction] = field(default_factory=set)

    @property
    def has_lost_commit(self) -> bool:
        """
        Whether a write was lost although its block committed, and before that each savepoint of the block around it.

        That is never so when the transaction that was rolled back is one of these.
        """
        return any(self.committed.issuperset(_with_parents(loser)) for loser in self.losers)

    def watch(self, task_session: AsyncSession) -> None:
        """Follow the transactions of `task_session`, the session of a new block."""
        self.sessions.add(task_session)

        def on_begin(_session: Session, transaction: SessionTransaction, _connection: object) -> None:
            self.writers[transaction] = set()

        def on_commit(session: Session) -> None:
            transaction = session.get_nested_transaction() or session.get_transaction()
            self.committed.add(transaction)
            written = self.writers.pop(transaction, set())
            if self.writers:
                self.writers[next(reversed(self.writers))] |= written

        def on_end(_session: Session, transaction: SessionTransaction) -> None:
            self.losers |= self.writers.pop(transaction, set())

        event.listen(task_session.sync_session, "after_begin", on_begin)
        event.listen(task_session.sync_session, "after_commit", on_commit)
        event.listen(task_session.sync_session, "after_transaction_end", on_end)

    def watch_statements(self, connection: Connection) -> None:
        """
        Record which transaction writes, for each statement on `connection`.

        After the statement, and not after the flush it is part of: another task can begin a transaction, and end it,
        between two statements of a flush.
        """

        def on_statement(
            _connection: Connection,
            _cursor: object,
            statement: str,
            _parameters: object,
            context: ExecutionContext,
            _executemany: object,
        ) -> None:
            user = _last_user.get()
            if not self.writers or user is None or not _writes(statement, context):
                return
            writer = user.sync_session.get_nested_transaction() or user.sync_session.get_transaction()
            if writer is not None:
                self.writers[next(reversed(self.writers))].add(writer)

        event.listen(connection, "after_cursor_execute", on_statement)


def _with_parents(transaction: SessionTransaction) -> list[SessionTransaction]:
    """Return `transaction` and those of its session that it is inside of, that of the block last."""
    found = [transaction]
    while found[-1].parent is not None:
        found.append(found[-1].parent)
    return found


def _writes(statement: str, context: ExecutionContext) -> bool:
    """Return whether `statement` may write, which every one may that is no query and is not about a savepoint."""
    is_query = context.invoked_statement is not None and context.invoked_statement.is_select
    return not is_query and not statement.lstrip()[: len("savepoint")].lower().startswith(_NO_WRITES)


# The request that this code runs in, also in the tasks it starts, which may outlast the request.
current_request: ContextVar[RunningRequest | None] = ContextVar("kwik_current_request", default=None)


def requests_of(session: AsyncSession) -> list[RunningRequest]:
    """Return the request that runs on the connection of `session` and those made inside it, the innermost last."""
    return session.info.setdefault(_REQUESTS_KEY, [])


def request_in_the_way(session: AsyncSession) -> RunningRequest | None:
    """Return the innermost request that runs on the connection of `session`, or None when this code runs in it."""
    running = requests_of(session)
    return running[-1] if running and running[-1] is not current_request.get() else None


def is_in_application() -> bool:
    """Return whether this code is the application's, in a request or in a task that one left behind."""
    request = current_request.get()
    return request is not None and request.in_application


def siblings_of(session: AsyncSession) -> Sequence[AsyncSession]:
    """Return the sibling sessions of `session` whose blocks are open."""
    return tuple(session.info.get(_SIBLINGS_KEY, ()))


@contextmanager
def open_sibling(session: AsyncSession, sibling: AsyncSession) -> Generator[None, None, None]:
    """Guard `sibling`, and keep it among the open siblings of `session` inside the block."""
    guard_joined(session, sibling)
    siblings: list[AsyncSession] = session.info[_SIBLINGS_KEY]
    siblings.append(sibling)
    try:
        yield
    finally:
        siblings.remove(sibling)


def guard_joined(session: AsyncSession, joined: AsyncSession) -> None:
    """Guard `joined`, a session on the connection of the test's `session`, by the siblings and requests of that."""
    for key in (_SIBLINGS_KEY, _REQUESTS_KEY):
        joined.info[key] = session.info.setdefault(key, [])
    guard_connection(joined)


def guard_task(session: AsyncSession, task_session: AsyncSession) -> None:
    """Guard `task_session`, that of a task's block, and refuse requests while it is in a transaction."""
    guard_joined(session, task_session)
    blocks: _TaskBlocks | None = session.info.get(_TASKS_KEY)
    if blocks is None:
        blocks = session.info[_TASKS_KEY] = _TaskBlocks()
        blocks.watch_statements(session.bind.sync_connection)
    blocks.watch(task_session)


def has_lost_commit(session: AsyncSession) -> bool:
    """Return whether a task's block on the connection of `session` was rolled back with writes of a committed one."""
    blocks: _TaskBlocks | None = session.info.get(_TASKS_KEY)
    return blocks is not None and blocks.has_lost_commit


def guard_connection(session: AsyncSession) -> None:
    """
    Fail the test when `session` uses the connection, or ends its transaction, while it is not its turn.

    That is while a request runs, for code outside of it, and while a sibling is in a transaction. Every use and every
    end is a call of a method of the session's transaction, so those methods are made to check first. When the check
    fails, nothing was sent, and changes that are not flushed stay as they are. Only `close()`, `reset()` and
    `invalidate()` of the session have let go of its objects by then.
    """

    def checked[**P, T](method: Callable[P, T]) -> Callable[P, T]:
        @wraps(method)
        def check_first(*args: P.args, **kwargs: P.kwargs) -> T:
            # The end of a transaction that has not reached the database does nothing to the connection, and nothing
            # can be lost once the test's outer transaction is over.
            if (method.__name__ in _USES or has_savepoint(session)) and session.bind.in_transaction():
                _fail_out_of_turn(session)
            if method.__name__ in _USES:
                _last_user.set(session)
            return method(*args, **kwargs)

        return check_first

    def guard_transaction(_session: Session, transaction: SessionTransaction) -> None:
        for name in _USES + _ENDS:
            setattr(transaction, name, checked(getattr(transaction, name)))

    event.listen(session.sync_session, "after_transaction_create", guard_transaction)


def _fail_out_of_turn(session: AsyncSession) -> None:
    """Fail the test when a request that this code is not part of runs, or a sibling is in a transaction."""
    request = request_in_the_way(session)
    if request is not None:
        pytest.fail(
            f"{request.description} is still running, and only its own code can use the connection of the test: "
            "await the request first, then use the test's session, its sibling or a task of task_runner; what the "
            "application starts has to end before its request"
        )
    fail_in_transaction_of_sibling(session)


def fail_in_transaction_of_sibling(session: AsyncSession) -> None:
    """Fail the test when a sibling, other than `session` itself, is in a transaction on the connection."""
    if any(has_savepoint(sibling) for sibling in siblings_of(session) if sibling is not session):
        pytest.fail(
            "the sibling session is in a transaction, and what else is done on the connection of the test would be "
            "discarded with it: commit or roll back the sibling first"
        )


def fail_inside_a_transaction(session: AsyncSession) -> None:
    """Fail the test when a request would be inside the transaction of a sibling or of a task of `session`."""
    fail_in_transaction_of_sibling(session)
    blocks: _TaskBlocks | None = session.info.get(_TASKS_KEY)
    if blocks is not None and any(task_session.in_transaction() for task_session in blocks.sessions):
        pytest.fail(
            "a transaction block of task_runner is open, and what the application commits would be discarded with it "
            "if it failed: commit in the block first, or send the request after it"
        )


def has_savepoint(session: AsyncSession) -> bool:
    """
    Return whether the transaction of `session` has reached the database; unflushed changes alone begin one too.

    It has as soon as its first statement is on its way: what is sent from then on is inside its savepoint.
    """
    transaction = session.sync_session.get_transaction()
    return transaction is not None and (
        bool(transaction._connections)  # noqa: SLF001 - `connections` is new in 2.1.7
        or transaction._state is SessionTransactionState.PROVISIONING_CONNECTION  # noqa: SLF001
    )


def release_savepoints(session: Session) -> None:
    """Release the savepoints of the transactions of `session`, which go on as if they had sent nothing yet."""
    transaction = session.get_nested_transaction() or session.get_transaction()
    while transaction is not None:
        for _, savepoint, _, _ in set(transaction._connections.values()):  # noqa: SLF001 - the public one has no savepoints
            savepoint.commit()
        transaction._connections.clear()  # noqa: SLF001
        transaction = transaction.parent


__all__ = [
    "RunningRequest",
    "current_request",
    "fail_inside_a_transaction",
    "guard_connection",
    "guard_task",
    "has_lost_commit",
    "has_savepoint",
    "is_in_application",
    "open_sibling",
    "release_savepoints",
    "request_in_the_way",
    "requests_of",
    "siblings_of",
]
