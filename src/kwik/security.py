"""
Security utilities for JWT tokens and password hashing.

The token and password helpers live in ``kwik._security_core``, which needs no database, and are re-exported here.
The functions defined here read users through ``crud_users`` and are coroutines.
"""

from typing import TYPE_CHECKING

from kwik._access import impersonation_may_go_on
from kwik._links import _check_invitation, _check_reset, _claims_of
from kwik._security_core import (
    ALGORITHM,
    SECONDS_PER_MINUTE,
    burn_password_check,
    burn_password_check_async,
    check_password,
    configure_password_policy,
    create_refresh_token,
    create_token,
    decode_token,
    generate_password_reset_token,
    get_password_hash,
    hash_api_key,
    hash_password,
    password_fingerprint,
    password_min_length,
    verify_password,
)
from kwik.auth import require_active_session
from kwik.crud import Context, crud_users
from kwik.crud.users import _refresh_accounts
from kwik.database import set_audit_user
from kwik.exceptions import AccessDeniedError
from kwik.exceptions.auth import InvalidBearerTokenError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik import schemas
    from kwik.auth import AuthSessionStore
    from kwik.crud import MaybeUserCtx
    from kwik.models import UserColumns
    from kwik.settings import BaseKwikSettings

__all__ = [
    "ALGORITHM",
    "SECONDS_PER_MINUTE",
    "authenticate_from_payload",
    "authenticate_from_token",
    "burn_password_check",
    "burn_password_check_async",
    "check_password",
    "configure_password_policy",
    "create_refresh_token",
    "create_token",
    "decode_token",
    "generate_password_reset_token",
    "get_password_hash",
    "hash_api_key",
    "hash_password",
    "password_fingerprint",
    "password_min_length",
    "verify_invitation_token",
    "verify_password",
    "verify_password_reset_token",
]


async def verify_password_reset_token(token: str, settings: BaseKwikSettings, context: MaybeUserCtx) -> str | None:
    """
    Verify a password reset token against the user's current password hash.

    Decodes the token, which has to be a reset token, looks up the user by the ``sub`` email
    claim, and returns the email only when the user exists, is active, and the ``pwd``
    fingerprint matches a freshly recomputed fingerprint of the current ``hashed_password``.
    Returns ``None`` on any JWT error, another kind of token, unknown/inactive user, or mismatch, and for
    an account without a password, whatever the token says.

    The database connection is given back when the session is in no transaction at the call, so none is held while
    ``crud_users.reset_password`` hashes the new password. A reset in the same session then replaces only the password
    that the token was made for, and raises ``TokenValidationError`` when it was changed meanwhile, until the session
    writes a password for the user or checks another token.
    """
    return await _check_reset(_claims_of(token, settings), context)


async def verify_invitation_token(
    token: str, settings: BaseKwikSettings, context: MaybeUserCtx
) -> tuple[int, str] | None:
    """
    Verify the token of `crud_users.invite` against the account as it is now, and return its id and its email.

    They are what ``crud_users.set_first_password`` needs. Returns ``None`` for a link that would not work: on any JWT
    error, for another kind of token, and when the user is unknown or inactive, has another email than the token says,
    or has a password already, as after the first use of a link.

    The database connection is given back when the session is in no transaction at the call, so none is held while the
    password is hashed. What changes until it is written, ``crud_users.set_first_password`` finds.
    """
    return await _check_invitation(_claims_of(token, settings), context)


async def _assert_acting_account_active(
    *, user: UserColumns, payload: schemas.TokenPayload, session: AsyncSession, settings: BaseKwikSettings
) -> None:
    """
    Refuse a bearer token whose acting account is inactive, has changed its password or may not impersonate any more.

    Under impersonation the acting account is the impersonator, which must exist, be active and
    still hold the permission to impersonate, and with the privilege escalation guard on each
    permission that the impersonated ``user`` holds. That one may be inactive, so an
    administrator can inspect a deactivated account. Otherwise ``user`` must be active. The bearer
    dependencies in :mod:`kwik.dependencies.users` share this rule.

    A token that carries a ``pwd`` claim (every token kwik's endpoints issue without an auth
    session) is also refused once the acting account's password no longer matches it. So is one for an
    account without a password once it has one.

    Raises:
        InvalidBearerTokenError: If the acting account is missing or inactive, its password
            changed after the token was issued, or what allowed the impersonation no longer holds.

    """
    context = Context(session=session, user=None)
    impersonating = bool(payload.kwik_impersonate)
    # With the `select_options`: the rights of an impersonation are asked for both accounts.
    acting = await crud_users.get(entity_id=int(payload.kwik_impersonate), context=context) if impersonating else user
    if acting is None or not acting.is_active:
        raise InvalidBearerTokenError(detail="Inactive user")
    if payload.pwd is not None and payload.pwd != password_fingerprint(acting.hashed_password):
        raise InvalidBearerTokenError
    if impersonating and not await impersonation_may_go_on(
        impersonator=acting, target=user, settings=settings, context=context
    ):
        raise InvalidBearerTokenError(detail="Impersonation no longer allowed")


async def authenticate_from_token(
    *,
    token: str,
    settings: BaseKwikSettings,
    session: AsyncSession,
    store: AuthSessionStore | None = None,
) -> UserColumns:
    """
    Validate a JWT token and return the corresponding user.

    Convenience function for authenticating outside FastAPI's dependency injection
    (e.g., SSE endpoints, background tasks, CLI scripts). A caller outside a request gets the
    application's store from ``kwik.auth.store_for(app, session)``.

    Args:
        token: Raw JWT string.
        settings: Application settings (provides SECRET_KEY and ALGORITHM).
        session: Async session for the user lookup.
        store: The application's auth session store; when given, the token's session
            must be active.

    Returns:
        The authenticated User ORM object.

    Raises:
        TokenValidationError: If the token is invalid or expired.
        InvalidBearerTokenError: If ``store`` is given and the token's session is not active,
            or if the acting account (the impersonator under impersonation) is missing or inactive,
            changed its password since, or may not impersonate the user any more.
        AccessDeniedError: If the user does not exist.

    """
    payload = decode_token(token=token, settings=settings)
    return await authenticate_from_payload(payload=payload, settings=settings, session=session, store=store)


async def authenticate_from_payload(
    *,
    payload: schemas.TokenPayload,
    settings: BaseKwikSettings,
    session: AsyncSession,
    store: AuthSessionStore | None,
) -> UserColumns:
    """
    Check the payload of a token that was decoded before, against the accounts of now, and return its user.

    For a connection that stays open, such as a stream or a WebSocket: call it from time to time with the payload that
    the connection was opened with, and close the connection when it raises. It is `authenticate_from_token` without
    the token, and refuses for the same reasons but one: ``exp`` is not read, since the connection outlives its access
    token. How long it may last is for the caller to say.

    ``store`` is the application's auth session store, as `authenticate_from_token` takes it. It has no default: with
    None the session of the payload is not checked, which is right only for an application without sessions.

    A payload proves nothing by itself. It has to come from ``decode_token``, or from a place that only the application
    writes to, and never from the client.

    What the database has now counts, also for an account that `session` holds from an earlier call. A transaction that
    does not see what others commit, as with ``REPEATABLE READ``, has to end between two calls.

    Raises:
        InvalidBearerTokenError: If ``store`` is given and the payload names no active session of it, or if the acting
            account (the impersonator under impersonation) is missing or inactive, changed its password since, or may
            not impersonate the user any more.
        AccessDeniedError: If the user does not exist.

    """
    await require_active_session(payload=payload, store=store)
    if payload.sub is None:
        raise AccessDeniedError
    await _refresh_accounts(
        session, int(payload.sub), *([int(payload.kwik_impersonate)] if payload.kwik_impersonate else [])
    )
    # With the `select_options`: the caller gets this user, and asks for their rights.
    user = await crud_users.get(entity_id=int(payload.sub), context=Context(session=session, user=None))
    if user is None:
        raise AccessDeniedError
    await _assert_acting_account_active(user=user, payload=payload, session=session, settings=settings)
    if settings.RECORD_AUDIT_USER:
        set_audit_user(session, user.id)
    return user
