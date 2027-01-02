"""Authentication and login API endpoints."""

import json
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Body, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import OAuth2PasswordRequestForm  # noqa: TC002

from kwik._links import _check_link
from kwik._security_core import _decode_expired_refresh_token
from kwik._state import state_of
from kwik.api.endpoints._events import impersonator_of
from kwik.api.endpoints._password import limited_password
from kwik.auth import CheckedAccount, IssuedSession, LoginAttempt, refresh_session
from kwik.auth._cookies import _read_cookie, _refuse_other_sites
from kwik.auth._records import _new_record, _pair
from kwik.auth.checked import _is_still, _is_unchanged, _save_session
from kwik.auth.limiter import _address_of, _limiter_of
from kwik.auth.password_reset import _attempt_to_mail
from kwik.auth.service import _revoke, _revoke_user_sessions
from kwik.auth.sign_in_events import _emit_after_commit, emit_sign_in_event
from kwik.auth.token_cookie import _refresh_cookie_deletion, delete_refresh_cookie, send_refresh_cookie
from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.crud.users import _UserRow
from kwik.database import _holds_connection, _session_itself
from kwik.dependencies import (
    AuthSessions,
    NoUserContext,
    Session,
    Settings,
    UserContext,
    current_token,
    current_user,
    forbid_privilege_escalation,
    has_permission,
    signed_in_only,
)
from kwik.dependencies.permissions import _check_token
from kwik.dependencies.token import _BearerPayload  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.exceptions import AuthenticationFailedError, AuthSessionsNotConfiguredError, MissingBearerTokenError
from kwik.exceptions.auth import InvalidBearerTokenError, RefreshTokenReusedError, SessionRevokedError
from kwik.exceptions.base import AccessDeniedError, TokenValidationError
from kwik.schemas import NewPassword, RefreshRequest, Token, TokenPayload, UserProfile
from kwik.security import _assert_acting_account_active, create_token

if TYPE_CHECKING:
    from sqlalchemy import Row
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.auth import AuthSession, AuthSessionStore
    from kwik.models import UserColumns
    from kwik.settings import BaseKwikSettings

login_router = APIRouter(prefix="/login", tags=["login"])

# For the routes that go by the token alone: whoever is deactivated can still end a session or an impersonation.
_TOKEN_ONLY = Depends(_check_token)


def _expiry_of(token: TokenPayload) -> datetime | None:
    """Return the expiry of a decoded token, which a token derived from it must not outlive."""
    return None if token.exp is None else datetime.fromtimestamp(token.exp, tz=UTC)


def _cookie_of(request: Request | None, response: Response | None, settings: BaseKwikSettings) -> str | None:
    """
    Return the name of the refresh cookie when this call uses one, and refuse a page of another origin then.

    A route of an application that calls an endpoint function without the two, as it could before there was a cookie,
    gets the token in the body, and nothing else changes for it.
    """
    if request is None or response is None or settings.REFRESH_TOKEN_COOKIE is None:
        return None
    _refuse_other_sites(request, settings)
    return settings.REFRESH_TOKEN_COOKIE


def _whose(record: AuthSession) -> dict[str, Any]:
    """Return the fields of a sign-in event that say which session it is about, and whose that is."""
    return {"user_id": record.user_id, "by_user_id": record.impersonator_user_id, "session_id": record.id}


class _AccountChangedError(AuthenticationFailedError):
    """The account is not as it was when its password was checked. The password may be right all the same."""


async def _open_session_after_check(
    user: UserColumns, *, had_begun: bool, settings: BaseKwikSettings, session: AsyncSession, store: AuthSessionStore
) -> IssuedSession:
    """
    Open a session for `user`, whose password was checked, which takes long.

    The transaction of the first comparison is committed before the store saves the session, with what a replaced
    `authenticate` has set on the user. But a transaction that `had_begun` before the check goes on until the commit of
    the request, and so does one in which the method has sent something, since a setting or a lock may have to last.

    Raises:
        AuthenticationFailedError: If the account is no longer as `user` has it. It is an `_AccountChangedError` when
            the password can be checked once more.

    """
    goes_on = had_begun or _holds_connection(session)
    account = await CheckedAccount.of(user, session)
    row = _UserRow(account.user_id, session)
    if not await _is_unchanged(account, row=row, goes_on=goes_on, session=session):
        if user in session:
            # The next check reads it again.
            session.expire(user)
        raise _AccountChangedError(reason="changed", user_id=account.user_id)

    record = _new_record(user_id=account.user_id, settings=settings)
    # A refusal rolls back, which takes with it what the caller has begun: nothing goes on after that.
    kind = AuthenticationFailedError if had_begun else _AccountChangedError
    refusal = kind(reason="changed", user_id=account.user_id)
    may_open = partial(_is_still, account)
    await _save_session(record, row=row, may_open=may_open, refusal=refusal, session=session, store=store)
    return IssuedSession(record, _pair(record, settings))


@login_router.post("/access-token", response_model=Token)
async def login_access_token(  # noqa: PLR0913, PLR0917
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
    # With it the login limiter of the application counts, and may raise a `TooManyRequestsError`. A route of an
    # application that calls this function without it, as it could before, limits nothing, and gives no sign-in event.
    request: Request = None,  # type: ignore[assignment]
    # With both the refresh token goes into the cookie, where the settings name one.
    response: Response = None,  # type: ignore[assignment]
) -> Token:
    """
    OAuth2 compatible token login, get an access token for future requests.

    When the application configured an auth session store, the login opens a session and the
    response also carries a refresh token; otherwise it returns a plain access token.

    Raises:
        AuthenticationFailedError: If the provided credentials are incorrect, or, with a store, if the password was
            changed or the user deactivated or deleted while they were checked

    """
    cookie = _cookie_of(request, response, settings)
    session = context.session

    async def log_in() -> tuple[Token, dict[str, Any]]:
        had_begun = _session_itself(session).in_transaction()
        user = await crud_users.authenticate(email=form_data.username, password=form_data.password, context=context)
        if store is None:
            token = create_token(user_id=user.id, password_hash=user.hashed_password, settings=settings)
            return token, {"user_id": user.id}
        issued = await _open_session_after_check(
            user, had_begun=had_begun, settings=settings, session=session, store=store
        )
        return issued.token, {"user_id": issued.record.user_id, "session_id": issued.record.id}

    # A replaced `authenticate` may write a new hash of the same password at each login, so the password is checked once
    # more, and not a third time. A wrong one gets no second check: that error goes to the client.
    async with limited_password(
        request,
        username=form_data.username,
        password=form_data.password,
        methods=("authenticate",),
        event="sign_in_refused",
    ):
        try:
            token, about = await log_in()
        except _AccountChangedError:
            token, about = await log_in()
    _emit_after_commit(session, request, "signed_in", **about)
    return token if cookie is None else send_refresh_cookie(request, response, token, settings=settings)


@login_router.post("/refresh", response_model=Token)
async def refresh(  # noqa: PLR0913, PLR0917
    body: RefreshRequest | None = None,
    settings: Settings = None,  # type: ignore[assignment]
    store: AuthSessions = None,
    context: NoUserContext = None,  # type: ignore[assignment]
    # With both the token comes from the cookie, and goes into it, where the settings name one.
    request: Request = None,  # type: ignore[assignment]
    response: Response = None,  # type: ignore[assignment]
) -> Token:
    """
    Exchange a refresh token for a new access and refresh token pair (public route).

    When the application keeps the refresh token in a cookie, the request needs no body, and the new token is in the
    next cookie and not in the response. A token in the body counts when there is no cookie.

    Raises:
        RequestValidationError: If the body is missing and the application has no cookie.
        AuthSessionsNotConfiguredError: If the application configured no auth session store.
        MissingBearerTokenError: If there is neither a cookie nor a body.
        InvalidBearerTokenError: If the refresh token is invalid or expired.
        SessionRevokedError: If the token was reused, the user is inactive or gone, or its session is an impersonation
            that may not go on, because the parent session is dead, the impersonator may not impersonate any more, or
            the user has gained a permission that the impersonator lacks; the session is revoked.

    """
    cookie = _cookie_of(request, response, settings)
    if cookie is None and body is None:
        # What FastAPI says about a body that a route needs.
        missing = {"type": "missing", "loc": ("body",), "msg": "Field required", "input": None}
        raise RequestValidationError([missing])
    if store is None:
        raise AuthSessionsNotConfiguredError
    kept = None if cookie is None else _read_cookie(request, cookie, settings)
    if kept is not None:
        refresh_token = kept
    elif body is not None:
        refresh_token = body.refresh_token
    else:
        raise MissingBearerTokenError
    try:
        token = await refresh_session(refresh_token=refresh_token, settings=settings, store=store, context=context)
    except InvalidBearerTokenError as error:
        if isinstance(error, SessionRevokedError) and error.record is not None:
            _emit_after_commit(
                context.session,
                request,
                "token_reused" if isinstance(error, RefreshTokenReusedError) else "session_stopped",
                **_whose(error.record),
                ended_session_ids=error.ended_session_ids,
            )
        if cookie is not None and kept is not None:
            # On the error itself: kwik commits what the store has revoked for this one, and for no other.
            deletion = _refresh_cookie_deletion(request, cookie, settings)
            error.headers = {**(error.headers or {}), "Set-Cookie": deletion}
        raise
    return token if cookie is None else send_refresh_cookie(request, response, token, settings=settings)


async def _refresh_token_if_given(request: Request) -> RefreshRequest | None:
    """
    Return the refresh token in the body of a logout, or None for any other body.

    The logout looked at no body once, so a client may send whatever it sends with each request.
    """
    try:
        return RefreshRequest.model_validate(json.loads(await request.body()))
    except ValueError, RecursionError:
        return None


def _session_named_by(refresh_token: str, settings: BaseKwikSettings) -> str | None:
    """Return the id of the session of a refresh token, also of one that has expired, or None for a broken one."""
    try:
        return _decode_expired_refresh_token(token=refresh_token, settings=settings).sid
    except TokenValidationError, UnicodeEncodeError:
        return None


def _settings_of(request: Request | None) -> BaseKwikSettings:
    """Return the settings for a route of an application that calls the logout without them, as it could once."""
    if request is None:
        msg = "logout needs the settings, or the request, to read a refresh token"
        raise TypeError(msg)
    return state_of(request).settings


async def _sign_out(session_id: str, *, with_impersonator: bool, store: AuthSessionStore) -> dict[str, Any] | None:
    """
    End a session, and for an impersonation that of the impersonator where asked. What has ended keeps its time.

    Return the fields of the sign-in event, or None when nothing has ended now.
    """
    record = await store.get(session_id)
    if record is None:
        return None
    about = _whose(record)
    has_ended = False
    ended: tuple[str, ...] = ()
    if with_impersonator and record.parent_session_id is not None:
        parent = await _sign_out(record.parent_session_id, with_impersonator=False, store=store)
        if parent is not None:
            has_ended, ended = True, parent["ended_session_ids"]
        # The store has ended this one with it, unless the other had ended before.
        record = await store.get(session_id)
    if record is not None and record.revoked_at is None:
        ids = await _revoke(session_id, store)
        # A store that does not say has ended the session if it went on, as far as anybody knows.
        has_ended = has_ended or bool(ids) or (ids is None and record.is_active(now=datetime.now(UTC)))
        ended = (*ended, *(ids or ()))
    return {**about, "ended_session_ids": ended} if has_ended else None


async def _sign_out_with(
    token: TokenPayload, *, with_impersonator: bool, store: AuthSessionStore
) -> dict[str, Any] | None:
    """
    End the session of an access token that works, and return what `_sign_out` does.

    Raises:
        InvalidBearerTokenError: If the token carries no session id.

    """
    if token.sid is None:
        raise InvalidBearerTokenError
    if with_impersonator:
        return await _sign_out(token.sid, with_impersonator=True, store=store)
    ids = await _revoke(token.sid, store)
    if ids == ():
        # The session went on a moment ago, so another logout has ended it.
        return None
    about = {"user_id": token.sub, "by_user_id": impersonator_of(token), "session_id": token.sid}
    return {**about, "ended_session_ids": ids or ()}


async def _tell_signed_out(about: dict[str, Any] | None, request: Request | None, session: AsyncSession | None) -> None:
    """Tell the application of a logout, if a session has ended."""
    if about is None:
        return
    if session is None:
        # A route of an application that calls the logout as it could before. The event goes out in any case then.
        await emit_sign_in_event(request, "signed_out", **about)
    else:
        _emit_after_commit(session, request, "signed_out", **about)


# In the OpenAPI document only: the logout reads the body itself, and refuses none.
_LOGOUT_BODY = {
    "type": "object",
    "properties": {"refresh_token": {"type": "string", "title": "Refresh Token"}},
    "required": ["refresh_token"],
}


@login_router.post(
    "/logout", openapi_extra={"requestBody": {"content": {"application/json": {"schema": _LOGOUT_BODY}}}}
)
async def logout(  # noqa: PLR0913, PLR0917
    # An access token that works, the error of one that does not, or None.
    token: _BearerPayload = None,
    store: AuthSessions = None,
    body: Annotated[RefreshRequest | None, Depends(_refresh_token_if_given)] = None,
    settings: Settings = None,  # type: ignore[assignment]
    # With both the refresh token comes from the cookie too, and the cookie goes. With the first the settings are known.
    request: Request = None,  # type: ignore[assignment]
    response: Response = None,  # type: ignore[assignment]
    # With it a logout whose commit fails gives no sign-in event.
    session: Session = None,  # type: ignore[assignment]
) -> dict:
    """
    Revoke the sessions that the request names, which invalidates their access and refresh tokens.

    That is the session of the access token, and that of a refresh token in the body or in the cookie. The refresh token
    is enough, also when it has expired or a later one has replaced it. One that names no session ends none, and is no
    error. When the application keeps the refresh token in a cookie, the answer deletes it, whatever the request has.

    Raises:
        AuthSessionsNotConfiguredError: If the application configured no auth session store.
        MissingBearerTokenError: If there is no token, and the application has no cookie.
        InvalidBearerTokenError: If the access token does not work, there is no refresh token, and the application has
            no cookie; or if the access token carries no session id.

    """
    if settings is None and (request is not None or body is not None):
        settings = _settings_of(request)
    refresh_tokens = [] if body is None else [body.refresh_token]
    cookie = _cookie_of(request, response, settings)
    if cookie is not None:
        delete_refresh_cookie(request, response, settings=settings)
        kept = _read_cookie(request, cookie, settings)
        refresh_tokens += [] if kept is None else [kept]
    elif not refresh_tokens and not isinstance(token, TokenPayload):
        raise MissingBearerTokenError if token is None else token
    if store is None:
        raise AuthSessionsNotConfiguredError

    if isinstance(token, TokenPayload):
        about = await _sign_out_with(token, with_impersonator=cookie is not None, store=store)
        await _tell_signed_out(about, request, session)
    for refresh_token in refresh_tokens:
        session_id = _session_named_by(refresh_token, settings)
        if session_id is not None:
            # Nobody holds the refresh token of the impersonator any more when the one of the impersonation has taken
            # its place in the cookie.
            about = await _sign_out(session_id, with_impersonator=cookie is not None, store=store)
            await _tell_signed_out(about, request, session)
    return {"msg": "Session revoked"}


@login_router.post("/test-token", response_model=UserProfile, dependencies=(signed_in_only(),))
async def test_token(user: current_user) -> UserColumns:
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
    # With both the refresh token goes into the cookie, in the place of the caller's own.
    request: Request = None,  # type: ignore[assignment]
    response: Response = None,  # type: ignore[assignment]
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
    cookie = _cookie_of(request, response, settings)
    if token.kwik_impersonate != "":
        raise AccessDeniedError(detail="Already impersonating")
    # With the `select_options`: the guard asks for the rights of this account.
    user_to_impersonate = await crud_users.get_if_exist(entity_id=user_id, context=context)
    await forbid_privilege_escalation(actor=user, target=user_to_impersonate, settings=settings, context=context)
    if store is None:
        _emit_after_commit(
            context.session, request, "impersonation_began", user_id=user_to_impersonate.id, by_user_id=user.id
        )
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
    _emit_after_commit(context.session, request, "impersonation_began", **_whose(record))
    pair = _pair(record, settings)
    return pair if cookie is None else send_refresh_cookie(request, response, pair, settings=settings)


@login_router.post("/is_impersonating", response_model=bool, dependencies=(_TOKEN_ONLY,))
async def is_impersonating(token: current_token) -> bool:
    return token.kwik_impersonate != ""


@login_router.post("/stop_impersonating", response_model=Token, dependencies=(_TOKEN_ONLY,))
async def stop_impersonating(  # noqa: PLR0913, PLR0917
    token: current_token,
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
    # With both the refresh token goes into the cookie, and the impersonator's own session ends, where there is one.
    request: Request = None,  # type: ignore[assignment]
    response: Response = None,  # type: ignore[assignment]
) -> Token:
    """
    Stop impersonating and return a token for the impersonator.

    With an auth session store, this revokes the impersonation session and opens a fresh session
    for the impersonator, which is as old as the impersonator's own session and expires no later;
    that one, which may be in use elsewhere, is left alone, unless the application keeps the
    refresh token in a cookie, where the browser has lost the one of that session. Otherwise it returns a plain access
    token for the impersonator, which expires when the impersonation token would have. Either way,
    impersonating and stopping does not renew a token. An impersonator who may not go on
    impersonating can stop all the same.

    Raises:
        TokenValidationError: If the token is not an impersonation token.
        InvalidBearerTokenError: If the impersonator is missing or inactive or changed their
            password, or the impersonation session or the impersonator's session is no longer active.

    """
    cookie = _cookie_of(request, response, settings)
    if token.kwik_impersonate == "":
        raise TokenValidationError(detail="Not impersonating")
    impersonator_user_id = int(token.kwik_impersonate)
    # With the `select_options`: this account is signed in again, and a rule of the application may read them.
    impersonator = await crud_users.get(entity_id=impersonator_user_id, context=context)
    if impersonator is None:
        raise InvalidBearerTokenError
    # Whoever may not go on impersonating may still go back, so the impersonator is checked as their own user.
    own = token.model_copy(update={"kwik_impersonate": ""})
    await _assert_acting_account_active(user=impersonator, payload=own, session=context.session, settings=settings)
    about = {"user_id": token.sub, "by_user_id": impersonator_user_id, "session_id": token.sid}
    if store is None:
        _emit_after_commit(context.session, request, "impersonation_ended", **about)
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
    account = await CheckedAccount.of(impersonator, context.session)

    record = _new_record(user_id=account.user_id, settings=settings, continues=parent, now=now)
    await _save_session(
        record,
        row=_UserRow(account.user_id, context.session),
        may_open=partial(_is_still, account),
        refusal=InvalidBearerTokenError(),
        session=context.session,
        store=store,
    )
    if not record.is_active(now=now):
        # By a limit of the store on the age of the session, which has passed: the tokens would work for nothing.
        raise InvalidBearerTokenError
    # Last, since a change of the password locks the user before the sessions too. The other way round, the two could
    # wait for each other, and PostgreSQL would end one of them with an error.
    # With a cookie, the impersonation has taken the place of the impersonator's, so nobody holds the refresh token of
    # that session any more: it ends, and the store revokes the impersonation with it.
    ending = child if cookie is None else parent
    ended = await _revoke(ending.id, store, now)
    if ended != ():
        # Otherwise another request with the token has ended it a moment ago.
        _emit_after_commit(context.session, request, "impersonation_ended", **about, ended_session_ids=ended or ())
    if cookie is None:
        return _pair(record, settings)
    return send_refresh_cookie(request, response, _pair(record, settings), settings=settings)


async def _clear_counts(request: Request, *, email: str, user_id: int | None) -> None:
    """Let somebody whose link is right log in at once, and ask for another one, as this one ends the others."""
    if (limiter := _limiter_of(request)) is not None:
        await limiter.succeeded(LoginAttempt(username=email, address=_address_of(request), request=request))
    limiters = getattr(state_of(request), "password_reset_limiters", None)
    if limiters is not None and user_id is not None:
        await limiters.account.succeeded(_attempt_to_mail(user_id, request))


@login_router.post("/reset-password")
async def reset_password(  # noqa: PLR0913, PLR0917
    token: Annotated[str, Body()],
    password: Annotated[NewPassword, Body()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
    # Without it, as at the login, the counts of the limiters stay as they are, and there is no sign-in event.
    request: Request = None,  # type: ignore[assignment]
) -> dict:
    """
    Reset password using a self-service reset token (no authentication required).

    Every session the user was signed in to is revoked.
    """
    # It takes the token of an invitation too, with which somebody sets a first password.
    link = await _check_link(token, settings, context)
    if link is None:
        raise TokenValidationError
    if request is not None:
        # Before the reset takes a connection, since a limiter may need one too.
        await _clear_counts(request, email=link.email, user_id=link.user_id)

    if link.is_invitation:
        reason = "invitation"
        user = await crud_users.set_first_password(
            user_id=link.user_id, email=link.email, password=password, context=context
        )
    else:
        reason = "link"
        user = await crud_users.reset_password(email=link.email, password=password, context=context)
    ended = await _revoke_user_sessions(user_id=user.id, store=store)
    _emit_after_commit(
        context.session, request, "password_changed", user_id=user.id, reason=reason, ended_session_ids=ended
    )
    return {"msg": "Password updated successfully"}


__all__ = ["login_router"]
