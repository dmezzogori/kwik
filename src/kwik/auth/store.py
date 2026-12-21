"""The auth session record and the store protocol an application implements to persist it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

# The record lives in a module shared with the 2.0 store; it stays importable from here.
from ._records import AuthSession  # noqa: TC001 - re-exported at run time, not only for annotations

if TYPE_CHECKING:
    from datetime import datetime


class AuthSessionStore(Protocol):
    """
    What an application persists for auth sessions.

    Every datetime is tz-aware UTC. ``get`` runs on every authenticated request, so it should
    be a primary-key lookup.

    A store should also implement the optional method
    ``revoke_user(user_id, *, at, except_session_id=None)``: revoke every session the user
    signed in to (``user_id`` matches and ``impersonator_user_id`` is null) and the impersonation
    sessions opened from them, except ``except_session_id``. kwik calls it when a password is
    changed or reset; a store without it keeps those sessions alive and kwik logs a warning.
    It is not part of the protocol so that stores written for kwik 1.14 keep type-checking.
    """

    def create(self, session: AuthSession) -> None:
        """Persist a new session record."""

    def get(self, session_id: str) -> AuthSession | None:
        """Return the session record with ``session_id``, or None when there is none."""

    def update(self, session: AuthSession) -> None:
        """
        Replace the stored record with ``session``.

        For application use (hard caps, revoke-on-deactivation); ``refresh_session`` never calls it.
        """

    def rotate(
        self,
        session_id: str,
        *,
        expected_token_id: str,
        new_token_id: str,
        expires_at: datetime,
        rotated_at: datetime,
    ) -> AuthSession | None:
        """
        Install a new refresh token id as one compare-and-set, returning the updated record.

        Only when the record's ``refresh_token_id`` equals ``expected_token_id``, set
        ``previous_refresh_token_id=expected_token_id``, ``refresh_token_id=new_token_id``,
        ``expires_at`` and ``rotated_at``, and return the new record. Return None when another
        rotation won or the session does not exist. In SQL this is one
        ``UPDATE ... WHERE id = :id AND refresh_token_id = :expected RETURNING *``.
        """

    def revoke(self, session_id: str, *, at: datetime) -> None:
        """Set ``revoked_at`` on the session and on every session whose ``parent_session_id`` is it."""
