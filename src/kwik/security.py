"""Security utilities for JWT tokens and password hashing."""

from __future__ import annotations

from typing import TYPE_CHECKING

import jwt

# Re-exported: the token and password helpers live in a module shared with the 2.0 security module, and
# applications import them, and the password policy functions, from kwik.security.
from kwik._security_core import (  # noqa: F401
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
    hash_password,
    password_fingerprint,
    password_min_length,
    verify_password,
)
from kwik.exceptions.auth import InvalidBearerTokenError

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from kwik import schemas
    from kwik.auth import AuthSessionStore
    from kwik.crud.context import Context
    from kwik.models import User
    from kwik.settings import BaseKwikSettings


def verify_password_reset_token(token: str, settings: BaseKwikSettings, context: Context) -> str | None:
    """
    Verify a password reset token against the user's current password hash.

    Decodes the token, looks up the user by the ``sub`` email claim, and returns
    the email only when the user exists, is active, and the ``pwd`` fingerprint
    matches a freshly recomputed fingerprint of the current ``hashed_password``.
    Returns ``None`` on any JWT error, unknown/inactive user, or mismatch.
    """
    # Local imports to avoid circular dependency: crud.users imports security for hashing
    from kwik.crud import crud_users  # noqa: PLC0415

    try:
        decoded_token = jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return None

    email = decoded_token.get("sub")
    fingerprint = decoded_token.get("pwd")
    if email is None or fingerprint is None:
        return None

    user = crud_users.get_by_email(email=email, context=context)
    if user is None or not user.is_active:
        return None

    if password_fingerprint(user.hashed_password) != fingerprint:
        return None

    return email


def _assert_acting_account_active(*, user: User, payload: schemas.TokenPayload, session: Session) -> None:
    """
    Refuse a bearer token whose acting account is inactive or has changed its password.

    Under impersonation the acting account is the impersonator, which must exist and be
    active; the impersonated ``user`` may be inactive, so an administrator can inspect a
    deactivated account. Otherwise ``user`` must be active. The bearer dependencies in
    :mod:`kwik.dependencies.users` share this rule; it lives here because those modules
    import :mod:`kwik.security` through :mod:`kwik.crud`.

    A token that carries a ``pwd`` claim (every token kwik's endpoints issue without an auth
    session) is also refused once the acting account's password no longer matches it.

    Raises:
        InvalidBearerTokenError: If the acting account is missing or inactive, or its password
            changed after the token was issued.

    """
    if payload.kwik_impersonate:
        # Local imports to avoid circular dependency: crud.users imports security for hashing
        from kwik.crud import crud_users  # noqa: PLC0415
        from kwik.crud.context import Context  # noqa: PLC0415

        acting = crud_users.get(entity_id=int(payload.kwik_impersonate), context=Context(session=session, user=None))
    else:
        acting = user
    if acting is None or not acting.is_active:
        raise InvalidBearerTokenError(detail="Inactive user")
    if payload.pwd is not None and payload.pwd != password_fingerprint(acting.hashed_password):
        raise InvalidBearerTokenError


def authenticate_from_token(
    *,
    token: str,
    settings: BaseKwikSettings,
    session: Session,
    store: AuthSessionStore | None = None,
) -> User:
    """
    Validate a JWT token and return the corresponding user.

    Convenience function for authenticating outside FastAPI's dependency injection
    (e.g., SSE endpoints, Celery tasks, CLI scripts).

    Args:
        token: Raw JWT string.
        settings: Application settings (provides SECRET_KEY and ALGORITHM).
        session: SQLAlchemy session for user lookup.
        store: The application's auth session store; when given, the token's session
            must be active.

    Returns:
        The authenticated User ORM object.

    Raises:
        TokenValidationError: If the token is invalid or expired.
        InvalidBearerTokenError: If ``store`` is given and the token's session is not active,
            or if the acting account (the impersonator under impersonation) is missing or inactive.
        AccessDeniedError: If the user does not exist.

    """
    # Local imports to avoid circular dependencies: crud.users and kwik.auth import security
    from kwik.auth import require_active_session  # noqa: PLC0415
    from kwik.crud import crud_users  # noqa: PLC0415
    from kwik.crud.context import Context  # noqa: PLC0415
    from kwik.exceptions import AccessDeniedError  # noqa: PLC0415

    payload = decode_token(token=token, settings=settings)
    require_active_session(payload=payload, store=store)
    if payload.sub is None:
        raise AccessDeniedError
    context = Context(session=session, user=None)
    user = crud_users.get(entity_id=int(payload.sub), context=context)
    if user is None:
        raise AccessDeniedError
    _assert_acting_account_active(user=user, payload=payload, session=session)
    return user
