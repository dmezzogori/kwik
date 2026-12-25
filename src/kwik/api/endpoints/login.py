"""Authentication and login API endpoints."""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Body, Depends
from fastapi.security import OAuth2PasswordRequestForm  # noqa: TC002
from sqlalchemy.exc import IntegrityError

from kwik.auth import refresh_session, revoke_session, revoke_user_sessions
from kwik.auth._records import _new_record, _pair
from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.crud.users import _CheckedAccount, _UserRow
from kwik.database import _commit_own_transaction, _holds_connection, _session_itself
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
from kwik.exceptions import AuthenticationFailedError, AuthSessionsNotConfiguredError
from kwik.exceptions.auth import InvalidBearerTokenError
from kwik.exceptions.base import AccessDeniedError, TokenValidationError
from kwik.logging import logger
from kwik.schemas import NewPassword, RefreshRequest, Token, UserProfile
from kwik.security import _assert_acting_account_active, create_token, verify_password_reset_token

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy import Row
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.auth import AuthSession, AuthSessionStore
    from kwik.exceptions.base import KwikError
    from kwik.models import User
    from kwik.schemas import TokenPayload
    from kwik.settings import BaseKwikSettings

login_router = APIRouter(prefix="/login", tags=["login"])


def _expiry_of(token: TokenPayload) -> datetime | None:
    """Return the expiry of a decoded token, which a token derived from it must not outlive."""
    return None if token.exp is None else datetime.fromtimestamp(token.exp, tz=UTC)


class _AccountChangedError(AuthenticationFailedError):
    """The account is not as it was when its password was checked. The password may be right all the same."""


async def _remove(record: AuthSession, *, session: AsyncSession, store: AuthSessionStore) -> None:
    """
    Undo what the store has saved for a request that is refused. Nobody has got the tokens of this session.

    The rollback removes a session that was saved in the transaction of the request, and releases the row of the user,
    which the store may lock. What is left then is revoked, in a transaction of its own.
    """
    await session.rollback()
    try:
        if await store.get(record.id) is not None:
            await revoke_session(session_id=record.id, store=store)
        if _session_itself(session).in_transaction():
            await _commit_own_transaction(session)
    except Exception as error:  # noqa: BLE001 - the request is refused for its own reason
        await session.rollback()
        logger.error(
            "The auth session {} of a request that was refused could not be revoked: {}. Nobody has got its tokens",
            record.id,
            type(error).__name__,
        )


async def _save_session(  # noqa: PLR0913
    record: AuthSession,
    *,
    row: _UserRow,
    may_open: Callable[[Row | None], Awaitable[bool]],
    refusal: KwikError,
    session: AsyncSession,
    store: AuthSessionStore,
) -> None:
    """
    Let the store save the session, and undo it and raise `refusal` when `may_open` says no to what `row` has then.

    `row` is the user whose password, or own session, lets the request open this one. Whoever changes that password
    revokes the sessions that there are, and does not see one that is opened meanwhile. So `may_open` is asked after the
    store has the session, with the row locked until the commit of the request: a change that was first is seen here,
    and one that comes later waits, and then finds the session and revokes it.

    Nothing is locked while the store saves the session, since it may lock the row on a connection of its own.
    """
    try:
        await store.create(record)
    except IntegrityError:
        # The session refers to a user who may have been deleted just now.
        await session.rollback()
        is_right = await may_open(await row.read())
        await session.rollback()
        if is_right:
            raise
        raise refusal from None
    try:
        is_right = await may_open(await row.lock())
    except Exception:
        await _remove(record, session=session, store=store)
        raise
    if not is_right:
        await _remove(record, session=session, store=store)
        raise refusal


async def _open_session_after_check(
    user: User, *, had_begun: bool, settings: BaseKwikSettings, session: AsyncSession, store: AuthSessionStore
) -> Token:
    """
    Open a session for `user`, whose password was checked, which takes long.

    The first comparison is there to open none for what has changed meanwhile. Its transaction is committed before the
    store saves the session, with what a replaced `authenticate` has set on the user: so the store has no lock and no
    held connection in front of it. But a transaction that `had_begun` before the check goes on until the commit of the
    request, and so does one in which the method has sent something, since a setting or a lock may have to last.

    Raises:
        AuthenticationFailedError: If the account is no longer as `user` has it. It is an `_AccountChangedError` when
            the password can be checked once more.

    """
    goes_on = had_begun or _holds_connection(session)
    account = await _CheckedAccount.of(user, session)
    row = _UserRow(account.id, session)
    # What a replaced `authenticate` has set on the user is no change by somebody else.
    await session.flush()
    now = await row.read()
    if not goes_on:
        await _commit_own_transaction(session)
    if not await account.is_still(now):
        if user in session:
            # The next check reads it again.
            session.expire(user)
        raise _AccountChangedError

    record = _new_record(user_id=account.id, settings=settings)
    # A refusal rolls back, which takes with it what the caller has begun: nothing goes on after that.
    refusal = AuthenticationFailedError() if had_begun else _AccountChangedError()
    await _save_session(record, row=row, may_open=account.is_still, refusal=refusal, session=session, store=store)
    return _pair(record, settings)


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
        AuthenticationFailedError: If the provided credentials are incorrect, or, with a store, if the password was
            changed or the user deactivated or deleted while they were checked

    """
    session = context.session

    async def log_in() -> Token:
        had_begun = _session_itself(session).in_transaction()
        user = await crud_users.authenticate(email=form_data.username, password=form_data.password, context=context)
        if store is None:
            return create_token(user_id=user.id, password_hash=user.hashed_password, settings=settings)
        return await _open_session_after_check(
            user, had_begun=had_begun, settings=settings, session=session, store=store
        )

    # A replaced `authenticate` may write a new hash of the same password at each login, so the password is checked once
    # more, and not a third time. A wrong one gets no second check: that error goes to the client.
    with suppress(_AccountChangedError):
        return await log_in()
    return await log_in()


@login_router.post("/refresh", response_model=Token)
async def refresh(body: RefreshRequest, settings: Settings, store: AuthSessions, context: NoUserContext) -> Token:
    """
    Exchange a refresh token for a new access and refresh token pair (public route).

    Raises:
        AuthSessionsNotConfiguredError: If the application configured no auth session store.
        InvalidBearerTokenError: If the refresh token is invalid or expired.
        SessionRevokedError: If the token was reused, the user is inactive or gone, or its session is an impersonation
            that may not go on, because the parent session is dead, the impersonator may not impersonate any more, or
            the user has gained a permission that the impersonator lacks; the session is revoked.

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
        InvalidBearerTokenError: If the caller's password was changed meanwhile, which has ended their own session.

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

    async def has_own_session(now: Row | None) -> bool:
        own = await store.get(token.sid)
        return now is not None and own is not None and own.is_active(now=datetime.now(UTC))

    record = _new_record(
        user_id=user_to_impersonate.id, impersonator_user_id=user.id, parent_session_id=token.sid, settings=settings
    )
    await _save_session(
        record,
        row=_UserRow(user.id, context.session),
        may_open=has_own_session,
        refusal=InvalidBearerTokenError(),
        session=context.session,
        store=store,
    )
    return _pair(record, settings)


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
    impersonating and stopping does not renew a token. An impersonator who may not go on
    impersonating can stop all the same.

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
    # Whoever may not go on impersonating may still go back, so the impersonator is checked as their own user.
    own = token.model_copy(update={"kwik_impersonate": ""})
    await _assert_acting_account_active(user=impersonator, payload=own, session=context.session, settings=settings)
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
    account = await _CheckedAccount.of(impersonator, context.session)

    record = _new_record(user_id=account.id, settings=settings, continues=parent, now=now)
    await _save_session(
        record,
        row=_UserRow(account.id, context.session),
        may_open=account.is_still,
        refusal=InvalidBearerTokenError(),
        session=context.session,
        store=store,
    )
    # Last, since a change of the password locks the user before the sessions too. The other way round, the two could
    # wait for each other, and PostgreSQL would end one of them with an error.
    await revoke_session(session_id=child.id, store=store, now=now)
    return _pair(record, settings)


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
