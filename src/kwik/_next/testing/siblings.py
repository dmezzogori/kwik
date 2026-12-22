"""
The sibling sessions of a test: which are open, and whether the end of one discards the work of others.

A sibling shares the connection of the test's session. The transaction of each session there is a savepoint, and
savepoints nest: whatever any session writes after the savepoint of the sibling began is inside it, and rolling it
back discards that, committed or not.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

from sqlalchemy import TextClause, event
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import ORMExecuteState, SessionTransaction

# How a query in plain text begins; any other text counts as a write.
_TEXT_QUERIES = ("SELECT", "WITH", "SHOW")
# The key of `session.info` under which a test's session keeps its open siblings.
_SIBLINGS_KEY = "kwik_siblings"


def siblings_of(session: AsyncSession) -> Sequence[AsyncSession]:
    """Return the sibling sessions of `session` whose blocks are open."""
    return tuple(session.info.get(_SIBLINGS_KEY, ()))


class SiblingWatch:
    """
    Whether the end of a sibling's transaction takes with it what other sessions on its connection did inside it.

    A write is a commit, a flush, or a statement of the session that writes. It is lost when the transaction is rolled
    back. A transaction that another session began inside, and that is still open, ends with
    the sibling's in either case.
    """

    def __init__(self, sibling: Session) -> None:
        """Watch nothing until the methods are registered as listeners."""
        self._sibling = sibling
        self._in_transaction = False
        self._committed = False
        self._open_inside: set[Session] = set()
        self.wrote_inside = False
        self.lost = False

    def is_open_inside(self, session: AsyncSession) -> bool:
        """Return whether `session` began the transaction it is in inside that of the sibling."""
        return session.sync_session in self._open_inside

    def after_begin(self, session: Session, transaction: SessionTransaction, _connection: object) -> None:
        """Start to watch when the sibling's savepoint exists, and note the transactions that begin inside it."""
        if transaction.parent is not None:
            return
        if session is self._sibling:
            self._in_transaction = True
        elif self._is_inside(session):
            self._open_inside.add(session)

    def after_commit(self, session: Session) -> None:
        """Remember the sibling's commit for the end of its transaction; that of another session is a write."""
        if session is self._sibling:
            self._committed = True
        else:
            self.wrote_inside |= self._is_inside(session)

    def after_flush(self, session: Session, _flush_context: object) -> None:
        """Note the flush of another session."""
        self.wrote_inside |= self._is_inside(session)

    def do_orm_execute(self, state: ORMExecuteState) -> None:
        """Note the writing statement of another session."""
        if _writes(state):
            self.wrote_inside |= self._is_inside(state.session)

    def after_transaction_end(self, session: Session, transaction: SessionTransaction) -> None:
        """Decide what became of the others' work when the outermost transaction of the sibling ends."""
        if session is not self._sibling:
            if transaction.parent is None:
                self._open_inside.discard(session)
            return
        committed, self._committed = self._committed, False
        if transaction.parent is not None:
            return
        self.lost |= bool(self._open_inside) or (self.wrote_inside and not committed)
        self._in_transaction = self.wrote_inside = False
        self._open_inside.clear()

    def _is_inside(self, session: Session) -> bool:
        """Return whether `session` is another one on the sibling's connection, during a transaction of the sibling."""
        return self._in_transaction and session is not self._sibling and session.bind is self._sibling.bind


def _writes(state: ORMExecuteState) -> bool:
    """Return whether the statement writes: an ``INSERT``, ``UPDATE`` or ``DELETE``, or text that is no query."""
    if isinstance(state.statement, TextClause):
        return not state.statement.text.lstrip().upper().startswith(_TEXT_QUERIES)
    return state.is_insert or state.is_update or state.is_delete


@contextmanager
def open_sibling(session: AsyncSession, sibling: AsyncSession) -> Generator[SiblingWatch, None, None]:
    """Keep `sibling` among the open siblings of `session` inside the block, and watch its transactions."""
    siblings: list[AsyncSession] = session.info.setdefault(_SIBLINGS_KEY, [])
    watch = SiblingWatch(sibling.sync_session)
    listeners = {
        name: getattr(watch, name)
        for name in ("after_begin", "after_commit", "after_flush", "do_orm_execute", "after_transaction_end")
    }
    siblings.append(sibling)
    # On the class: the sessions of the application are made while the block runs.
    for name, listener in listeners.items():
        event.listen(Session, name, listener)
    try:
        yield watch
    finally:
        for name, listener in listeners.items():
            event.remove(Session, name, listener)
        siblings.remove(sibling)


__all__ = ["SiblingWatch", "open_sibling", "siblings_of"]
