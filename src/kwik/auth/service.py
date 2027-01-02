"""
Open, refresh and revoke auth sessions, and check them on authenticated requests.

A session pairs a short-lived access token with a rotating refresh token. Each refresh
installs a new refresh token id through the store's compare-and-set; presenting the previous
refresh token again within ``REFRESH_REUSE_GRACE_SECONDS`` returns the same successor (two
tabs refreshing at once), and any other reuse revokes the whole session. Every function here
is a coroutine that awaits the store.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from kwik._access import impersonation_may_go_on
from kwik._security_core import decode_token

# The record helpers live in a module of their own; they stay importable from here.
from kwik.auth._records import (  # noqa: F401
    ID_BYTES,
    AuthSession,
    _new_id,
    _new_record,
    _pair,
    _refresh_expiry,
    _whole_seconds,
)
from kwik.auth.store import _ids_of
from kwik.crud import crud_users
from kwik.exceptions.auth import InvalidBearerTokenError, RefreshTokenReusedError, SessionRevokedError
from kwik.exceptions.base import TokenValidationError
from kwik.schemas import Token  # noqa: TC001 - a dataclass keeps its annotations

if TYPE_CHECKING:
    from kwik.crud import MaybeUserCtx
    from kwik.schemas import TokenPayload
    from kwik.settings import BaseKwikSettings

    from .store import AuthSessionStore

__all__ = [
    "IssuedSession",
    "issue_session",
    "open_session",
    "refresh_session",
    "require_active_session",
    "revoke_session",
    "revoke_user_sessions",
    "rotate_session",
]


@dataclass(frozen=True)
class IssuedSession:
    """
    An auth session that was just opened or refreshed, and the tokens for the client.

    The record is for the application: its ``id`` for a row that belongs to the session, its ``expires_at``, the expiry
    of the refresh token, for the age of a cookie.
    """

    record: AuthSession
    token: Token


async def issue_session(  # noqa: PLR0913
    *,
    user_id: int,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    impersonator_user_id: int | None = None,
    parent_session_id: str | None = None,
    continues: AuthSession | None = None,
    now: datetime | None = None,
) -> IssuedSession:
    """
    Do what ``open_session`` does, and return the record of the session with its tokens.

    Raises:
        ValueError: If ``impersonator_user_id`` is given without ``parent_session_id``.

    """
    record = _new_record(
        user_id=user_id,
        settings=settings,
        impersonator_user_id=impersonator_user_id,
        parent_session_id=parent_session_id,
        continues=continues,
        now=now,
    )
    await store.create(record)
    return IssuedSession(record, _pair(record, settings))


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

    It does not look at the account. A login, which has checked a password before, calls ``open_checked_session``.

    ``continues`` is a session of the user that this one goes on from, instead of a login: it
    takes over the ``created_at``, by which a store limits the age of a session, and expires no
    later than that one does now. The other session stays as it is.

    Raises:
        ValueError: If ``impersonator_user_id`` is given without ``parent_session_id``.

    """
    issued = await issue_session(
        user_id=user_id,
        settings=settings,
        store=store,
        impersonator_user_id=impersonator_user_id,
        parent_session_id=parent_session_id,
        continues=continues,
        now=now,
    )
    return issued.token


async def _parent_goes_on(record: AuthSession, *, store: AuthSessionStore, now: datetime) -> bool:
    """Return whether the impersonator's own session is active, or whether ``record`` is no impersonation."""
    if record.parent_session_id is None:
        return True
    parent = await store.get(record.parent_session_id)
    return parent is not None and parent.is_active(now=now)


async def _may_not_go_on(
    record: AuthSession,
    *,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    context: MaybeUserCtx,
    now: datetime,
) -> bool:
    """
    Return whether what allowed the session of ``record`` has ended.

    A session needs an account that is there and active. That of an impersonation is the impersonator's, since they may
    look at an inactive user; it cannot outlive the impersonator's own session either, nor the rights that allowed it.
    """
    if not await _parent_goes_on(record, store=store, now=now):
        return True
    # With the `select_options`, both accounts: the rights of an impersonation are asked again.
    user = await crud_users.get(entity_id=record.user_id, context=context)
    if user is None:
        return True
    if record.impersonator_user_id is None:
        return not user.is_active
    impersonator = await crud_users.get(entity_id=record.impersonator_user_id, context=context)
    if impersonator is None:
        return True
    return not await impersonation_may_go_on(impersonator=impersonator, target=user, settings=settings, context=context)


async def _end_refused(record: AuthSession, *, store: AuthSessionStore, now: datetime) -> tuple[str, ...]:
    """
    Revoke a session whose refresh is refused, and return the ids of what has ended.

    Raises:
        InvalidBearerTokenError: If another request has ended the session a moment ago. This one has ended nothing.

    """
    ended = await _revoke(record.id, store, now)
    if ended == ():
        raise InvalidBearerTokenError
    return ended or ()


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

    ``context`` is the CRUD context (``NoUserContext`` in an endpoint) with which the account is
    checked again, as each request with an access token does: the user is still there and active.
    Under impersonation that goes for the impersonator, who still holds the permission to
    impersonate, and whom the privilege escalation guard, when it is on, still lets act on the user.

    Raises:
        SessionRevokedError: After revoking the session, if the token was reused (a
            ``RefreshTokenReusedError``), if the user is inactive or gone, or if it is an
            impersonation session that may not go on or whose parent session is unknown, revoked or
            expired. Under a ``Kwik`` app the request's database session is committed before it
            propagates, so a revocation the store wrote through that session is kept.
        InvalidBearerTokenError: If the token is invalid, expired or not a refresh token, or if
            the session is unknown, revoked or expired; nothing is revoked.

    """
    issued = await rotate_session(refresh_token=refresh_token, settings=settings, store=store, context=context, now=now)
    return issued.token


async def rotate_session(
    *,
    refresh_token: str,
    settings: BaseKwikSettings,
    store: AuthSessionStore,
    context: MaybeUserCtx,
    now: datetime | None = None,
) -> IssuedSession:
    """
    Do what ``refresh_session`` does, and return the record of the session with its new tokens.

    Raises:
        SessionRevokedError: As ``refresh_session`` does; a ``RefreshTokenReusedError`` if the token was reused. Its
            ``record`` is the record of the session that was revoked, and its ``ended_session_ids`` say what has ended.
        InvalidBearerTokenError: As ``refresh_session`` does; nothing is revoked.

    """
    now = now or datetime.now(UTC)
    try:
        payload = decode_token(token=refresh_token, settings=settings, token_type="refresh")  # noqa: S106
    except TokenValidationError:
        raise InvalidBearerTokenError from None
    record = await store.get(payload.sid) if payload.sid else None
    if record is None or not record.is_active(now=now):
        raise InvalidBearerTokenError
    if await _may_not_go_on(record, settings=settings, store=store, context=context, now=now):
        # The session does not go on when the conditions hold again: it is revoked for good.
        raise SessionRevokedError(record=record, ended_session_ids=await _end_refused(record, store=store, now=now))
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
            if not rotated.is_active(now=now):
                # By a limit of the store, which has passed: tokens of this session would work for nothing.
                raise InvalidBearerTokenError
            return IssuedSession(rotated, _pair(rotated, settings))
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
        return IssuedSession(record, _pair(record, settings))
    raise RefreshTokenReusedError(record=record, ended_session_ids=await _end_refused(record, store=store, now=now))


async def _revoke(session_id: str, store: AuthSessionStore, now: datetime | None = None) -> tuple[str, ...] | None:
    """Do what `revoke_session` does, and return None when the store does not say what has ended."""
    return _ids_of(await store.revoke(session_id, at=now or datetime.now(UTC)), store)


async def revoke_session(*, session_id: str, store: AuthSessionStore, now: datetime | None = None) -> tuple[str, ...]:
    """
    Revoke the session and every impersonation session opened from it.

    Returns:
        The ids of the sessions that this has ended: none when they had ended before, or when the store does not say.

    """
    return await _revoke(session_id, store, now) or ()


async def _revoke_user_sessions(
    *,
    user_id: int,
    store: AuthSessionStore | None,
    except_session_id: str | None = None,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """Do what `revoke_user_sessions` does, and return the ids of what has ended, as `revoke_session` does."""
    if store is None:
        return ()
    ended = await store.revoke_user(user_id, at=now or datetime.now(UTC), except_session_id=except_session_id)
    return _ids_of(ended, store) or ()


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
    change was made from. Call it too when an account is deactivated, as ``PUT /users/{user_id}`` does.

    Returns:
        True when the store revoked the sessions; False when there is no store.

    """
    await _revoke_user_sessions(user_id=user_id, store=store, except_session_id=except_session_id, now=now)
    return store is not None


async def require_active_session(
    *,
    payload: TokenPayload,
    store: AuthSessionStore | None,
    now: datetime | None = None,
) -> AuthSession | None:
    """
    Check that an access token's session is active and return its record.

    Without a store there are no sessions to check and this returns None.

    The session of an impersonation needs that of the impersonator too. A store revokes both together, but it does not
    see an impersonation that begins at the same moment.

    Raises:
        InvalidBearerTokenError: If the token carries no session id, is not an access token,
            or its session, or that of the impersonator, is unknown, revoked or expired.

    """
    if store is None:
        return None
    if payload.sid is None or payload.typ != "access":
        raise InvalidBearerTokenError
    now = now or datetime.now(UTC)
    record = await store.get(payload.sid)
    if record is None or not record.is_active(now=now) or not await _parent_goes_on(record, store=store, now=now):
        raise InvalidBearerTokenError
    return record
