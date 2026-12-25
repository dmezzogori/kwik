"""
The auth session record and the helpers that open, rotate and mint tokens for it.

The auth service and the store both need them, so they live in a module of their own.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from kwik._security_core import create_refresh_token, create_token

if TYPE_CHECKING:
    from kwik.schemas import Token
    from kwik.settings import BaseKwikSettings

ID_BYTES: Final[int] = 24


@dataclass
class AuthSession:
    """
    One signed-in session; the application persists it (kwik adds no table).

    Every datetime is tz-aware UTC. ``expires_at`` is the refresh expiry in whole seconds and
    moves forward on every rotation; ``refresh_token_id`` is the ``jti`` of the current refresh
    token and ``previous_refresh_token_id`` the one it replaced. An impersonation session names
    the impersonator and, in ``parent_session_id``, the impersonator's own session.
    """

    id: str
    user_id: int
    created_at: datetime
    expires_at: datetime
    refresh_token_id: str
    impersonator_user_id: int | None = None
    parent_session_id: str | None = None
    previous_refresh_token_id: str | None = None
    rotated_at: datetime | None = None
    revoked_at: datetime | None = None

    def is_active(self, *, now: datetime) -> bool:
        """Return whether the session is unrevoked and has not reached its expiry at ``now``."""
        return self.revoked_at is None and self.expires_at > now


def _new_id() -> str:
    """Return a random URL-safe id for a session or a refresh token."""
    return secrets.token_urlsafe(ID_BYTES)


def _whole_seconds(moment: datetime) -> datetime:
    """
    Drop the microseconds of ``moment``.

    ``expires_at`` becomes the refresh token's ``exp`` claim, which PyJWT encodes in whole
    seconds, so the record stores exactly what the token says and a re-mint is identical.
    """
    return moment.replace(microsecond=0)


def _refresh_expiry(now: datetime, settings: BaseKwikSettings) -> datetime:
    """Return the refresh expiry for a session opened or rotated at ``now``."""
    return _whole_seconds(now + timedelta(minutes=settings.REFRESH_TOKEN_EXPIRE_MINUTES))


def _new_record(  # noqa: PLR0913
    *,
    user_id: int,
    settings: BaseKwikSettings,
    impersonator_user_id: int | None = None,
    parent_session_id: str | None = None,
    continues: AuthSession | None = None,
    now: datetime | None = None,
) -> AuthSession:
    """
    Return the record of a new session, which no store has yet. `kwik.auth.open_session` describes the arguments.

    Raises:
        ValueError: If ``impersonator_user_id`` is given without ``parent_session_id``.

    """
    if impersonator_user_id is not None and parent_session_id is None:
        msg = "An impersonation session needs the impersonator's parent_session_id"
        raise ValueError(msg)
    now = now or datetime.now(UTC)
    expires_at = _refresh_expiry(now, settings)
    return AuthSession(
        id=_new_id(),
        user_id=user_id,
        created_at=now if continues is None else continues.created_at,
        expires_at=expires_at if continues is None else min(expires_at, _whole_seconds(continues.expires_at)),
        refresh_token_id=_new_id(),
        impersonator_user_id=impersonator_user_id,
        parent_session_id=parent_session_id,
    )


def _pair(record: AuthSession, settings: BaseKwikSettings) -> Token:
    """
    Mint the access and refresh tokens for the current generation of ``record``.

    Every claim comes from the record, never from a presented token, so the refresh token is
    the same string each time it is minted for the same generation.
    """
    token = create_token(
        user_id=record.user_id,
        impersonator_user_id=record.impersonator_user_id,
        session_id=record.id,
        settings=settings,
    )
    token.refresh_token = create_refresh_token(
        user_id=record.user_id,
        session_id=record.id,
        token_id=record.refresh_token_id,
        expires_at=record.expires_at,
        settings=settings,
    )
    return token
