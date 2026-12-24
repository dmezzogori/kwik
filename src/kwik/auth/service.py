"""
Open, refresh and revoke auth sessions, and check them on authenticated requests.

A session pairs a short-lived access token with a rotating refresh token. Each refresh
installs a new refresh token id through the store's compare-and-set; presenting the previous
refresh token again within ``REFRESH_REUSE_GRACE_SECONDS`` returns the same successor (two
tabs refreshing at once), and any other reuse revokes the whole session. Every function here
is a coroutine that awaits the store.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from kwik._access import impersonation_may_go_on
from kwik._security_core import decode_token

# The record helpers live in a module of their own; they stay importable from here.
from kwik.auth._records import (  # noqa: F401
    ID_BYTES,
    AuthSession,
    _new_id,
    _pair,
    _refresh_expiry,
    _whole_seconds,
)
from kwik.crud import crud_users
from kwik.exceptions.auth import InvalidBearerTokenError, SessionRevokedError
from kwik.exceptions.base import TokenValidationError

if TYPE_CHECKING:
    from kwik.crud import MaybeUserCtx
    from kwik.schemas import Token, TokenPayload
    from kwik.settings import BaseKwikSettings

    from .store import AuthSessionStore

__all__ = [
    "open_session",
    "refresh_session",
    "require_active_session",
    "revoke_session",
    "revoke_user_sessions",
]


async def open_session(  # noqa: PLR0913
    *,
    user_id: int,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    impersonator_user_id: int | None = None,
    parent_session_id: str | None = None,
    continues: AuthSession | None = None,
    now: datetime | None = None,
) -> Token:
    """
    Create and persist a session for ``user_id`` and return its access and refresh tokens.

    An impersonation session passes the impersonator and the impersonator's own session, so
    revoking that session also revokes this one. The impersonator has to hold the permission
    ``impersonification`` and, with the privilege escalation guard on, those that the user holds,
    whichever route opens the session: kwik refuses each request with a token of the session
    otherwise.

    ``continues`` is a session of the user that this one goes on from, instead of a login: it
    takes over the ``created_at``, by which a store limits the age of a session, and expires no
    later than that one does now. The other session stays as it is.

    Raises:
        ValueError: If ``impersonator_user_id`` is given without ``parent_session_id``.

    """
    if impersonator_user_id is not None and parent_session_id is None:
        msg = "An impersonation session needs the impersonator's parent_session_id"
        raise ValueError(msg)
    now = now or datetime.now(UTC)
    expires_at = _refresh_expiry(now, settings)
    record = AuthSession(
        id=_new_id(),
        user_id=user_id,
        created_at=now if continues is None else continues.created_at,
        expires_at=expires_at if continues is None else min(expires_at, _whole_seconds(continues.expires_at)),
        refresh_token_id=_new_id(),
        impersonator_user_id=impersonator_user_id,
        parent_session_id=parent_session_id,
    )
    await store.create(record)
    return _pair(record, settings)


async def _impersonation_ended(
    record: AuthSession,
    *,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    context: MaybeUserCtx,
    now: datetime,
) -> bool:
    """
    Return whether ``record`` is an impersonation session that may not go on.

    It cannot outlive the impersonator's own session, nor the rights that allowed it.
    """
    if record.parent_session_id is not None:
        parent = await store.get(record.parent_session_id)
        if parent is None or not parent.is_active(now=now):
            return True
    if record.impersonator_user_id is None:
        return False
    impersonator = await crud_users.get(entity_id=record.impersonator_user_id, context=context)
    target = await crud_users.get(entity_id=record.user_id, context=context)
    if impersonator is None or target is None:
        return True
    return not await impersonation_may_go_on(
        impersonator=impersonator, target=target, settings=settings, context=context
    )


async def refresh_session(
    *,
    refresh_token: str,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    context: MaybeUserCtx,
    now: datetime | None = None,
) -> Token:
    """
    Exchange a refresh token for a new access and refresh token pair.

    The current refresh token rotates. The previous one, presented again within
    ``REFRESH_REUSE_GRACE_SECONDS`` of the rotation, returns the same successor. Any other
    token for the session is reuse and revokes the session and its impersonation children.

    ``context`` is the CRUD context (``NoUserContext`` in an endpoint) with which an impersonation
    session is checked again, as each request with its access token is: the impersonator still
    holds the permission to impersonate, and the privilege escalation guard, when it is on, still
    lets them act on the user. For any other session nothing is read with it.

    Raises:
        SessionRevokedError: After revoking the session, if the token was reused, or if it is an
            impersonation session that may not go on or whose parent session is unknown, revoked
            or expired. Under a ``Kwik`` app the request's database session is committed before it
            propagates, so a revocation the store wrote through that session is kept.
        InvalidBearerTokenError: If the token is invalid, expired or not a refresh token, or if
            the session is unknown, revoked or expired; nothing is revoked.

    """
    now = now or datetime.now(UTC)
    try:
        payload = decode_token(token=refresh_token, settings=settings, token_type="refresh")  # noqa: S106
    except TokenValidationError:
        raise InvalidBearerTokenError from None
    record = await store.get(payload.sid) if payload.sid else None
    if record is None or not record.is_active(now=now):
        raise InvalidBearerTokenError
    if await _impersonation_ended(record, settings=settings, store=store, context=context, now=now):
        # An impersonation that ended does not go on when its conditions hold again: the session is revoked for good.
        await store.revoke(record.id, at=now)
        raise SessionRevokedError
    if payload.jti == record.refresh_token_id:
        # Current generation: rotate through the store's compare-and-set.
        rotated = await store.rotate(
            record.id,
            expected_token_id=payload.jti,
            new_token_id=_new_id(),
            expires_at=_refresh_expiry(now, settings),
            rotated_at=now,
        )
        if rotated is not None:
            return _pair(rotated, settings)
        # Another request rotated first: re-read and fall through to the grace check.
        record = await store.get(record.id)
        if record is None or not record.is_active(now=now):
            raise InvalidBearerTokenError
    grace = timedelta(seconds=settings.REFRESH_REUSE_GRACE_SECONDS)
    if (
        payload.jti == record.previous_refresh_token_id
        and record.rotated_at is not None
        and now - record.rotated_at <= grace
    ):
        # Same successor: the claims are re-minted from the record, so the string is identical.
        return _pair(record, settings)
    await store.revoke(record.id, at=now)
    raise SessionRevokedError(detail="Refresh token reused; session revoked")


async def revoke_session(*, session_id: str, store: AuthSessionStore, now: datetime | None = None) -> None:
    """Revoke the session and every impersonation session opened from it."""
    await store.revoke(session_id, at=now or datetime.now(UTC))


async def revoke_user_sessions(
    *,
    user_id: int,
    store: AuthSessionStore | None,
    except_session_id: str | None = None,
    now: datetime | None = None,
) -> bool:
    """
    Revoke every session ``user_id`` signed in to, except ``except_session_id``.

    Call it when a credential changes: kwik's password endpoints do, keeping the session the
    change was made from.

    Returns:
        True when the store revoked the sessions; False when there is no store.

    """
    if store is None:
        return False
    await store.revoke_user(user_id, at=now or datetime.now(UTC), except_session_id=except_session_id)
    return True


async def require_active_session(
    *,
    payload: TokenPayload,
    store: AuthSessionStore | None,
    now: datetime | None = None,
) -> AuthSession | None:
    """
    Check that an access token's session is active and return its record.

    Without a store there are no sessions to check and this returns None.

    Raises:
        InvalidBearerTokenError: If the token carries no session id, is not an access token,
            or its session is unknown, revoked or expired.

    """
    if store is None:
        return None
    if payload.sid is None or payload.typ != "access":
        raise InvalidBearerTokenError
    record = await store.get(payload.sid)
    if record is None or not record.is_active(now=now or datetime.now(UTC)):
        raise InvalidBearerTokenError
    return record
