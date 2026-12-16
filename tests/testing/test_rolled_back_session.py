"""Tests for the rolled-back session used by the ``session`` fixture."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from kwik.models import Permission
from kwik.testing.fixtures.transactions import rolled_back_session

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from kwik.models import User


def _unique_name() -> str:
    return f"rolled-back-{uuid4()}"


def _permission(admin_user: User, name: str | None = None) -> Permission:
    """Build a permission with a unique name and the audit column the table requires."""
    return Permission(name=name or _unique_name(), creator_user_id=admin_user.id)


def _exists(session: Session, name: str) -> bool:
    return session.scalar(select(Permission.id).where(Permission.name == name)) is not None


def _exists_outside(engine: Engine, name: str) -> bool:
    """Check ``name`` through a fresh connection, which only sees committed data."""
    with engine.connect() as connection:
        return connection.execute(select(Permission.id).where(Permission.name == name)).first() is not None


class TestRolledBackSession:
    """The session behaves like a normal one but never persists anything."""

    def test_commit_then_rollback_keeps_committed_part(self, engine: Engine, admin_user: User) -> None:
        """A rollback only discards work done since the last commit."""
        kept, discarded = _unique_name(), _unique_name()
        with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, kept))
            session.commit()
            session.add(_permission(admin_user, discarded))
            session.flush()
            session.rollback()

            assert _exists(session, kept)
            assert not _exists(session, discarded)

    def test_rollback_then_commit_persists_nothing(self, engine: Engine, admin_user: User) -> None:
        """A commit after a rollback must not leak anything past the block."""
        first, second = _unique_name(), _unique_name()
        with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, first))
            session.flush()
            session.rollback()
            session.add(_permission(admin_user, second))
            session.commit()

        assert not _exists_outside(engine, first)
        assert not _exists_outside(engine, second)

    def test_integrity_error_rollback_then_commit_persists_nothing(self, engine: Engine, admin_user: User) -> None:
        """Recovering from an IntegrityError with rollback keeps the session isolated."""
        first, second = _unique_name(), _unique_name()
        with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, first))
            session.commit()

            # Permission names are not unique, so violate the NOT NULL constraint on the name instead.
            session.add(Permission(creator_user_id=admin_user.id))
            with pytest.raises(IntegrityError):
                session.flush()
            session.rollback()

            session.add(_permission(admin_user, second))
            session.commit()

            assert _exists(session, first)
            assert _exists(session, second)

        assert not _exists_outside(engine, first)
        assert not _exists_outside(engine, second)

    def test_teardown_leaves_database_unchanged(self, engine: Engine, admin_user: User) -> None:
        """Everything committed inside the block is gone once it exits."""
        first, second = _unique_name(), _unique_name()
        with rolled_back_session(engine) as session:
            session.add_all([_permission(admin_user, first), _permission(admin_user, second)])
            session.commit()

            assert _exists(session, first)
            assert _exists(session, second)

        assert not _exists_outside(engine, first)
        assert not _exists_outside(engine, second)

    def test_app_begin_nested_rollback_keeps_outer_work(self, engine: Engine, admin_user: User) -> None:
        """Application code using begin_nested() only rolls back its own savepoint."""
        kept, pending, discarded = _unique_name(), _unique_name(), _unique_name()
        with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, kept))
            session.commit()
            session.add(_permission(admin_user, pending))
            session.flush()

            with session.begin_nested() as nested:
                session.add(_permission(admin_user, discarded))
                session.flush()
                nested.rollback()

            assert _exists(session, kept)
            assert _exists(session, pending)
            assert not _exists(session, discarded)
