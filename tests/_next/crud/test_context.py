"""The CRUD context holds an async session."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy.orm import Session

from kwik._next.crud import Context

if TYPE_CHECKING:
    from kwik.database import KwikAsyncSession


def test_context_refuses_a_sync_session() -> None:
    """A context over a sync session, as scripts and tasks of 1.x make it, is refused before any CRUD call."""
    with pytest.raises(TypeError, match=r"^Context needs an AsyncSession, not Session.*create_async_session"):
        Context(session=Session(), user=None)  # type: ignore[arg-type]


async def test_context_takes_a_session_of_kwik(session: KwikAsyncSession) -> None:
    """The session the context was given is the one it holds."""
    assert Context(session=session, user=None).session is session
