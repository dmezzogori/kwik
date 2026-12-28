"""An in-memory auth session store for tests and single-process applications."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime

    from .store import AuthSession


class InMemoryAuthSessionStore:
    """
    A dict-backed :class:`~kwik.auth.AuthSessionStore`, keyed by session id.

    State lives in one process and is lost on restart, so it suits tests and single-process
    applications only. Records are copied in and out, so callers cannot change stored state
    except through the store's methods, and every method runs under one lock and never awaits
    while holding it, which makes :meth:`rotate` a true compare-and-set across tasks and threads.
    """

    def __init__(self) -> None:
        """Create an empty store."""
        self._sessions: dict[str, AuthSession] = {}
        self._lock = threading.Lock()

    async def create(self, session: AuthSession) -> None:
        """Store a copy of ``session`` under its id."""
        with self._lock:
            self._sessions[session.id] = replace(session)

    async def get(self, session_id: str) -> AuthSession | None:
        """Return a copy of the record with ``session_id``, or None."""
        with self._lock:
            record = self._sessions.get(session_id)
            return None if record is None else replace(record)

    async def update(self, session: AuthSession) -> None:
        """Replace the stored record with a copy of ``session``."""
        with self._lock:
            self._sessions[session.id] = replace(session)

    async def rotate(
        self,
        session_id: str,
        *,
        expected_token_id: str,
        new_token_id: str,
        expires_at: datetime,
        rotated_at: datetime,
    ) -> AuthSession | None:
        """Install ``new_token_id`` only if the current refresh token id is ``expected_token_id``."""
        with self._lock:
            record = self._sessions.get(session_id)
            if record is None or record.refresh_token_id != expected_token_id:
                return None
            rotated = replace(
                record,
                previous_refresh_token_id=expected_token_id,
                refresh_token_id=new_token_id,
                expires_at=expires_at,
                rotated_at=rotated_at,
            )
            self._sessions[session_id] = rotated
            return replace(rotated)

    def _end(self, session_ids: Collection[str], at: datetime) -> list[str]:
        """Revoke the sessions and those opened from them, and return the ids of what went on. The lock is held."""
        revoked = [
            key
            for key, record in self._sessions.items()
            if record.revoked_at is None and (key in session_ids or record.parent_session_id in session_ids)
        ]
        for key in revoked:
            self._sessions[key] = replace(self._sessions[key], revoked_at=at)
        return [key for key in revoked if self._sessions[key].expires_at > at]

    async def revoke(self, session_id: str, *, at: datetime) -> Sequence[str] | None:
        """
        Set ``revoked_at`` on the session and on each session whose parent it is, and return their ids.

        A record that is already revoked keeps its original ``revoked_at``.
        """
        with self._lock:
            return self._end({session_id}, at)

    async def revoke_user(
        self, user_id: int, *, at: datetime, except_session_id: str | None = None
    ) -> Sequence[str] | None:
        """
        Revoke the sessions ``user_id`` signed in to, and the impersonation sessions opened from them.

        Sessions in which someone else impersonates the user are left alone, and so is
        ``except_session_id``. The ids of those that have ended are returned.
        """
        with self._lock:
            own = {
                key
                for key, record in self._sessions.items()
                if record.user_id == user_id and record.impersonator_user_id is None and key != except_session_id
            }
            return self._end(own, at)
