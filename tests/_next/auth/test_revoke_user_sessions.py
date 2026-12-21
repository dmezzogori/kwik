"""Tests for how `revoke_user_sessions` treats the store's optional `revoke_user` method."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from kwik._next.auth import AuthSession, InMemoryAuthSessionStore, revoke_user_sessions

NOW = datetime(2026, 1, 1, tzinfo=UTC)
USER_ID = 7


class _SyncRevokeUserStore(InMemoryAuthSessionStore):
    """An in-memory store whose `revoke_user` is still a plain function, as a 1.x store's is."""

    def revoke_user(  # type: ignore[override]
        self, user_id: int, *, at: datetime, except_session_id: str | None = None
    ) -> None:
        """Record that it ran; a store that runs it has revoked the sessions before anything awaits the result."""
        self.called = (user_id, at, except_session_id)


async def test_a_plain_function_revoke_user_is_refused_before_it_runs() -> None:
    """A store whose `revoke_user` is not a coroutine function gets a TypeError naming it, and revokes nothing."""
    store = _SyncRevokeUserStore()
    await store.create(AuthSession(id="s-1", user_id=USER_ID, created_at=NOW, expires_at=NOW, refresh_token_id="jti"))

    with pytest.raises(TypeError, match=r"_SyncRevokeUserStore\.revoke_user"):
        await revoke_user_sessions(user_id=USER_ID, store=store, now=NOW)

    assert not hasattr(store, "called")
    record = await store.get("s-1")
    assert record is not None
    assert record.revoked_at is None
