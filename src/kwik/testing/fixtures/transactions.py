"""Transaction helpers that keep test database work isolated and discarded."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from collections.abc import Generator

    from sqlalchemy.engine import Engine


@contextmanager
def rolled_back_session(engine: Engine) -> Generator[Session, None, None]:
    """
    Yield a session whose work is always rolled back when the block exits.

    The session joins an outer transaction in ``create_savepoint`` mode: every
    ``commit()`` only releases a SAVEPOINT, and ``rollback()`` only rolls back to
    one, so neither can end the outer transaction. Whatever the test commits or
    rolls back, the outer transaction is rolled back at exit and nothing persists.
    """
    connection = engine.connect()
    try:
        transaction = connection.begin()
        try:
            session = Session(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
            try:
                yield session
            finally:
                session.close()
        finally:
            transaction.rollback()
    finally:
        connection.close()
