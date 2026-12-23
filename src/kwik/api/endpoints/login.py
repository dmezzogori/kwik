"""Authentication and login API endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Body, Depends
from fastapi.security import OAuth2PasswordRequestForm  # noqa: TC002

from kwik.auth import open_session, refresh_session, revoke_session, revoke_user_sessions
from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.dependencies import (
    AuthSessions,
    NoUserContext,
    Settings,
    UserContext,
    current_token,
    current_user,
    forbid_privilege_escalation,
    has_permission,
)
from kwik.exceptions import AuthSessionsNotConfiguredError
from kwik.exceptions.auth import InvalidBearerTokenError
from kwik.exceptions.base import AccessDeniedError, TokenValidationError
from kwik.schemas import NewPassword, RefreshRequest, Token, UserProfile
from kwik.security import _assert_acting_account_active, create_token, verify_password_reset_token

if TYPE_CHECKING:
    from kwik.models import User
    from kwik.schemas import TokenPayload

login_router = APIRouter(prefix="/login", tags=["login"])


def _expiry_of(token: TokenPayload) -> datetime | None:
    """Return the expiry of a decoded token, which a token derived from it must not outlive."""
    return None if token.exp is None else datetime.fromtimestamp(token.exp, tz=UTC)


@login_router.post("/access-token", response_model=Token)
async def login_access_token(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
) -> Token:
    """
    OAuth2 compatible token login, get an access token for future requests.

    When the application configured an auth session store, the login opens a session and the
    response also carries a refresh token; otherwise it returns a plain access token.

    Raises:
        AuthenticationFailedError: If the provided credentials are incorrect

    """
    user = await crud_users.authenticate(email=form_data.username, password=form_data.password, context=context)
    if store is None:
        return create_token(user_id=user.id, password_hash=user.hashed_password, settings=settings)
    return await open_session(user_id=user.id, settings=settings, store=store)


@login_router.post("/refresh", response_model=Token)
async def refresh(body: RefreshRequest, settings: Settings, store: AuthSessions, context: NoUserContext) -> Token:
    """
    Exchange a refresh token for a new access and refresh token pair (public route).

    Raises:
        AuthSessionsNotConfiguredError: If the application configured no auth session store.
        InvalidBearerTokenError: If the refresh token is invalid or expired.
        SessionRevokedError: If the token was reused, or its session is an impersonation that may not go on, because
            the parent session is dead, the impersonator may not impersonate any more, or the user has gained a
            permission that the impersonator lacks; the session is revoked.

    """
    if store is None:
        raise AuthSessionsNotConfiguredError
    return await refresh_session(refresh_token=body.refresh_token, settings=settings, store=store, context=context)


@login_router.post("/logout")
async def logout(token: current_token, store: AuthSessions) -> dict:
    """
    Revoke the current session, which invalidates its access and refresh tokens.

    Raises:
        AuthSessionsNotConfiguredError: If the application configured no auth session store.
        InvalidBearerTokenError: If the token carries no session id.

    """
    if store is None:
        raise AuthSessionsNotConfiguredError
    if token.sid is None:
        raise InvalidBearerTokenError
    await revoke_session(session_id=token.sid, store=store)
    return {"msg": "Session revoked"}


@login_router.post("/test-token", response_model=UserProfile)
async def test_token(user: current_user) -> User:
    """Test access token."""
    return user


@login_router.post(
    "/impersonate",
    response_model=Token,
    dependencies=(has_permission(Permissions.impersonification),),
)
async def impersonate(  # noqa: PLR0913, PLR0917
    user_id: int,
    user: current_user,
    token: current_token,
    settings: Settings,
    context: UserContext,
    store: AuthSessions,
) -> Token:
    """
    Impersonate a user.

    When the application configured an auth session store, impersonation opens a child session
    of the caller's session, with its own refresh token; revoking the caller's session revokes
    it too. Otherwise it returns a plain impersonation access token, which expires when the
    caller's own token does.

    Raises:
        AccessDeniedError: If the caller is already impersonating (no chains), or the user to
            impersonate holds permissions the caller lacks.

    """
    if token.kwik_impersonate != "":
        raise AccessDeniedError(detail="Already impersonating")
    user_to_impersonate = await crud_users.get_if_exist(entity_id=user_id, context=context)
    await forbid_privilege_escalation(actor=user, target=user_to_impersonate, settings=settings, context=context)
    if store is None:
        return create_token(
            user_id=user_to_impersonate.id,
            impersonator_user_id=user.id,
            expires_at=_expiry_of(token),
            password_hash=user.hashed_password,
            settings=settings,
        )
    return await open_session(
        user_id=user_to_impersonate.id,
        impersonator_user_id=user.id,
        parent_session_id=token.sid,
        settings=settings,
        store=store,
    )


@login_router.post("/is_impersonating", response_model=bool)
async def is_impersonating(token: current_token) -> bool:
    return token.kwik_impersonate != ""


@login_router.post("/stop_impersonating", response_model=Token)
async def stop_impersonating(
    token: current_token,
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
) -> Token:
    """
    Stop impersonating and return a token for the impersonator.

    With an auth session store, this revokes the impersonation session and opens a fresh session
    for the impersonator, which is as old as the impersonator's own session and expires no later;
    that one, which may be in use elsewhere, is left alone. Otherwise it returns a plain access
    token for the impersonator, which expires when the impersonation token would have. Either way,
    impersonating and stopping does not renew a token. An impersonator who no longer holds the
    permission to impersonate can stop all the same.

    Raises:
        TokenValidationError: If the token is not an impersonation token.
        InvalidBearerTokenError: If the impersonator is missing or inactive or changed their
            password, or the impersonation session or the impersonator's session is no longer active.

    """
    if token.kwik_impersonate == "":
        raise TokenValidationError(detail="Not impersonating")
    impersonator_user_id = int(token.kwik_impersonate)
    impersonator = await crud_users.get(entity_id=impersonator_user_id, context=context)
    if impersonator is None:
        raise InvalidBearerTokenError
    # Whoever lost the permission to impersonate may still go back, so the impersonator is checked as their own user.
    own = token.model_copy(update={"kwik_impersonate": ""})
    await _assert_acting_account_active(user=impersonator, payload=own, session=context.session)
    if store is None:
        return create_token(
            user_id=impersonator.id,
            expires_at=_expiry_of(token),
            password_hash=impersonator.hashed_password,
            settings=settings,
        )
    now = datetime.now(UTC)
    child = await store.get(token.sid) if token.sid is not None else None
    parent = await store.get(child.parent_session_id) if child is not None and child.parent_session_id else None
    if child is None or parent is None or not parent.is_active(now=now):
        raise InvalidBearerTokenError
    await revoke_session(session_id=child.id, store=store, now=now)
    return await open_session(user_id=impersonator_user_id, settings=settings, store=store, continues=parent, now=now)


@login_router.post("/reset-password")
async def reset_password(
    token: Annotated[str, Body()],
    password: Annotated[NewPassword, Body()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
) -> dict:
    """
    Reset password using a self-service reset token (no authentication required).

    Every session the user was signed in to is revoked.
    """
    email = await verify_password_reset_token(token=token, settings=settings, context=context)
    if not email:
        raise TokenValidationError

    user = await crud_users.reset_password(email=email, password=password, context=context)
    await revoke_user_sessions(user_id=user.id, store=store)
    return {"msg": "Password updated successfully"}


__all__ = ["login_router"]
