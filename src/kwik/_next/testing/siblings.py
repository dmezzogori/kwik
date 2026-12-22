"""
The sibling sessions of a test, and the rule that lets them share its connection.

The transaction of each session on the connection is a savepoint, and savepoints nest: ending one ends those that began
after it. So they must end in the reverse order of their start, and only the innermost one may be used. A sibling's can
begin inside that of the test's session, which from then on must leave the connection alone until the sibling's ends.
`guard_connection` fails the test at once when it does not.
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session, SessionTransaction

# The key of `session.info` under which a test's session keeps its open siblings.
_SIBLINGS_KEY = "kwik_siblings"
# The methods with which a `SessionTransaction` uses the connection: a flush or a nested transaction begins with the
# first, and a statement or `Session.connection` gets the connection from the second. Then those with which it ends.
_USES = ("_begin", "_connection_for_bind")
_ENDS = ("commit", "rollback", "close")


def siblings_of(session: AsyncSession) -> Sequence[AsyncSession]:
    """Return the sibling sessions of `session` whose blocks are open."""
    return tuple(session.info.get(_SIBLINGS_KEY, ()))


@contextmanager
def open_sibling(session: AsyncSession, sibling: AsyncSession) -> Generator[None, None, None]:
    """Keep `sibling` among the open siblings of `session` inside the block."""
    siblings: list[AsyncSession] = session.info.setdefault(_SIBLINGS_KEY, [])
    siblings.append(sibling)
    try:
        yield
    finally:
        siblings.remove(sibling)


def guard_connection(session: AsyncSession) -> None:
    """
    Fail the test when `session` uses its connection, or ends its transaction, while a sibling is in a transaction.

    Every use and every end is a call of a method of the session's transaction, so those methods are made to check
    first. Nothing has happened yet when the check fails: changes that are not flushed stay as they are.
    """

    def checked[**P, T](method: Callable[P, T]) -> Callable[P, T]:
        @wraps(method)
        def check_first(*args: P.args, **kwargs: P.kwargs) -> T:
            # The end of a transaction that has not reached the database does nothing to the connection.
            if (method.__name__ in _USES or _has_savepoint(session)) and any(map(_has_savepoint, siblings_of(session))):
                pytest.fail(
                    "the sibling session is in a transaction, and the test's session shares its connection: "
                    "commit or roll back the sibling first"
                )
            return method(*args, **kwargs)

        return check_first

    def guard_transaction(_session: Session, transaction: SessionTransaction) -> None:
        for name in _USES + _ENDS:
            setattr(transaction, name, checked(getattr(transaction, name)))

    event.listen(session.sync_session, "after_transaction_create", guard_transaction)


def _has_savepoint(session: AsyncSession) -> bool:
    """Return whether the transaction of `session` has reached the database; unflushed changes alone begin one too."""
    transaction = session.sync_session.get_transaction()
    return transaction is not None and bool(transaction._connections)  # noqa: SLF001 - `connections` is new in 2.1.7


__all__ = ["guard_connection", "open_sibling", "siblings_of"]
