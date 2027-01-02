"""User management API endpoints."""

from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Request

from kwik._access import administrator_kept, refuse_own_deactivation
from kwik.api.endpoints._changes import changes_of_oneself, switched_to
from kwik.api.endpoints._events import acting_on
from kwik.api.endpoints._password import limited_password
from kwik.auth.limiter import _limiter_of
from kwik.auth.service import _revoke_user_sessions
from kwik.auth.sign_in_events import _emit_after_commit, emit_sign_in_event
from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.crud._values import values_from
from kwik.crud.users import _hold_account
from kwik.dependencies import (
    AuthSessions,
    ListQuery,
    Settings,
    UserContext,
    current_token,
    current_user,
    forbid_privilege_escalation,
    has_permission,
    signed_in_only,
)
from kwik.dependencies.token import get_token
from kwik.exceptions import AccessDeniedError, DuplicatedEntityError
from kwik.routers import AuthenticatedRouter
from kwik.schemas import (
    AdminPasswordReset,
    Page,
    Paginated,
    PermissionProfile,
    RoleProfile,
    TokenPayload,
    UserPasswordChange,
    UserProfile,
    UserProfileUpdate,
    UserRegistration,
    UserSelfUpdate,
)
from kwik.security import check_password

if TYPE_CHECKING:
    from kwik.models import PermissionColumns, RoleColumns, UserColumns

users_router = AuthenticatedRouter(prefix="/users")

_TokenIfGiven = Annotated[TokenPayload | None, Depends(get_token)]


async def _get_update_schema() -> type[UserProfileUpdate]:
    """Return the schema for the update of a user. `build_api_router` asks another function for that of its router."""
    return UserProfileUpdate


_UpdateSchema = Annotated[type[UserProfileUpdate], Depends(_get_update_schema)]

# The sign-in event for a wrong password of somebody who is signed in.
_REFUSED = "password_refused"

# The login limiter around a change of the password that asks for the old one.
_limited_change = partial(limited_password, methods=("change_password", "authenticate"), event=_REFUSED)


def _emit_password_changed(
    request: Request | None, context: UserContext, about: dict[str, Any], ended_session_ids: tuple[str, ...]
) -> None:
    """Tell the application of a new password: one's own is that of the account that one uses."""
    reason = "own" if about["user_id"] == context.user.id else "administrator"
    _emit_after_commit(
        context.session, request, "password_changed", **about, reason=reason, ended_session_ids=ended_session_ids
    )


@users_router.get(
    "/",
    response_model=Paginated[UserProfile],
    dependencies=(has_permission(Permissions.user_read),),
)
async def read_users(q: ListQuery, context: UserContext) -> Page[UserColumns]:
    """Retrieve users."""
    total, data = await crud_users.get_multi(context=context, **q)
    return {"total": total, "data": data}


@users_router.post(
    "/",
    response_model=UserProfile,
    dependencies=(has_permission(Permissions.user_create),),
)
async def create_user(user_in: UserRegistration, context: UserContext) -> UserColumns:
    """
    Create new user.

    Raises:
        DuplicatedEntityError: If another user has the email.

    """
    user = await crud_users.get_by_email(email=user_in.email, context=context)
    if user:
        raise DuplicatedEntityError

    return await crud_users.create(obj_in=user_in, context=context)


@users_router.get("/me", response_model=UserProfile, dependencies=(signed_in_only(),))
async def read_user_me(user: current_user) -> UserColumns:
    """Get current user."""
    return user


@users_router.put("/me", response_model=UserProfile, dependencies=(signed_in_only(),))
async def update_myself(  # noqa: PLR0913, PLR0917
    user: current_user,
    user_in: UserSelfUpdate,
    context: UserContext,
    # With it the login limiter of the application counts, and may raise a `TooManyRequestsError`. Routes of an
    # application that call this function, or the two for a password, without it limit nothing, and give no event.
    request: Request = None,  # type: ignore[assignment]
    # For the event of a wrong password, which says in which session somebody has tried it.
    token: _TokenIfGiven = None,
    # What `crud_users.update` gets, with the fields that were sent. A route of an application that calls this function
    # with a schema of its own gives it the one for an update too, which has every field of the first.
    update_schema: _UpdateSchema = UserProfileUpdate,
) -> UserColumns:
    """
    Update details of the logged in user.

    Raises:
        AccessDeniedError: If the email changes and ``current_password`` is missing or wrong, or if the password was
            changed or the user deactivated while it was checked.
        DuplicatedEntityError: If another user has the email.

    """
    # The docstring is in the OpenAPI document, so this is not: the email that would be written decides, and a schema
    # with ``is_active``, or with a field that `update_schema` does not have, is a `TypeError`.
    changes, written = changes_of_oneself(user_in, update_schema, crud_users.model)
    if written.get("email", user.email) != user.email:
        checked = user.hashed_password
        refusal = AccessDeniedError(detail="Changing the email requires the current password")
        if user_in.current_password is None:
            raise refusal
        about = acting_on(user.id, account_id=user.id, token=token)
        async with limited_password(
            request,
            username=user.email,
            password=user_in.current_password,
            methods=(),
            event=_REFUSED,
            about={**about, "reason": "no_password" if checked is None else "password"},
            wrong=(AccessDeniedError,),
        ):
            if not await check_password(user_in.current_password, checked):
                raise refusal
        now = await _hold_account(user, context.session, changes_email=True)
        if now.was_deactivated or now.hashed_password != checked:
            await emit_sign_in_event(request, _REFUSED, **about, reason="changed")
            raise refusal
    return await crud_users.update(entity_id=user.id, obj_in=changes, context=context)


@users_router.get("/me/permissions", response_model=list[PermissionProfile], dependencies=(signed_in_only(),))
async def read_permissions_of_current_user(user: current_user, context: UserContext) -> list[PermissionColumns]:
    """Get all effective permissions of the current logged-in user."""
    return await crud_users.get_permissions(user=user, context=context)


@users_router.get("/me/roles", response_model=list[RoleProfile], dependencies=(signed_in_only(),))
async def read_roles_of_current_user(user: current_user, context: UserContext) -> list[RoleColumns]:
    """Get roles of the current logged-in user."""
    return await crud_users.get_roles(user=user, context=context)


@users_router.put("/me/password", response_model=UserProfile, dependencies=(signed_in_only(),))
async def update_my_password(  # noqa: PLR0913, PLR0917
    user: current_user,
    obj_in: UserPasswordChange,
    context: UserContext,
    token: current_token,
    store: AuthSessions,
    request: Request = None,  # type: ignore[assignment]
) -> UserColumns:
    """
    Update current user's password and revoke their other sessions.

    The session of the request goes on. Without an auth session store there is none, and the
    token of the request ends with the old password like every other token of the user: log in
    again with the new password.
    """
    about = acting_on(user.id, account_id=user.id, token=token)
    async with _limited_change(request, username=user.email, password=obj_in.old_password, about=about):
        updated = await crud_users.change_password(user_id=user.id, obj_in=obj_in, context=context)
    ended = await _revoke_user_sessions(user_id=updated.id, store=store, except_session_id=token.sid)
    _emit_password_changed(request, context, about, ended)
    return updated


@users_router.get(
    "/{user_id}",
    response_model=UserProfile,
    dependencies=(has_permission(Permissions.user_read),),
)
async def read_user_by_id(user_id: int, context: UserContext) -> UserColumns:
    """Get a specific user by id."""
    return await crud_users.get_if_exist(entity_id=user_id, context=context)


@users_router.put(
    "/{user_id}",
    response_model=UserProfile,
    dependencies=(has_permission(Permissions.user_update),),
)
async def update_user(  # noqa: PLR0913, PLR0917
    user_id: int,
    user_in: UserProfileUpdate,
    context: UserContext,
    settings: Settings,
    # A route of an application that calls this function without it, as it could before, revokes nothing.
    store: AuthSessions = None,
    # And without this one an impersonator can deactivate their own account.
    token: _TokenIfGiven = None,
    # Without it there is no sign-in event.
    request: Request = None,  # type: ignore[assignment]
) -> UserColumns:
    """
    Update a user, and revoke the user's sessions when the update deactivates the account.

    Raises:
        AccessDeniedError: If the user holds permissions the caller lacks, or if the update deactivates the account
            of the caller, or of who impersonates them.
        DuplicatedEntityError: If another user has the email.
        NoAdministratorLeftError: If the update deactivates the last user who can administer access control.

    """
    # With the `select_options`: the rights of this account are asked, and a rule of the application may read them.
    target = await crud_users.get_if_exist(entity_id=user_id, context=context)
    deactivates = switched_to(user_in, values_from(user_in, crud_users.model, exclude_unset=True)) is False
    was_active = target.is_active
    if deactivates:
        impersonator_id = None if token is None else token.kwik_impersonate
        refuse_own_deactivation(target, settings=settings, context=context, impersonator_id=impersonator_id)
    await forbid_privilege_escalation(actor=context.user, target=target, settings=settings, context=context)
    async with administrator_kept(user=target if deactivates else None, settings=settings, context=context):
        updated = await crud_users.update(entity_id=user_id, obj_in=user_in, context=context)
    if deactivates:
        # After the update, which has locked the row: a login at the same time waits for it, or is seen here.
        ended = await _revoke_user_sessions(user_id=user_id, store=store)
        if was_active:
            about = acting_on(user_id, account_id=context.user.id, token=token)
            _emit_after_commit(context.session, request, "account_deactivated", **about, ended_session_ids=ended)
    return updated


@users_router.get(
    "/{user_id}/permissions",
    response_model=list[PermissionProfile],
    dependencies=(
        has_permission(Permissions.user_read),
        has_permission(Permissions.permission_read),
    ),
)
async def read_user_permissions(user_id: int, context: UserContext) -> list[PermissionColumns]:
    """Get all effective permissions for a specific user."""
    # With the `select_options`, here and in the route below: an application may replace `get_permissions` and
    # `get_roles` with a rule that reads the user.
    user = await crud_users.get_if_exist(entity_id=user_id, context=context)
    return await crud_users.get_permissions(user=user, context=context)


@users_router.get(
    "/{user_id}/roles",
    response_model=list[RoleProfile],
    dependencies=(
        has_permission(
            Permissions.user_read,
            Permissions.role_read,
        ),
    ),
)
async def read_user_roles(user_id: int, context: UserContext) -> list[RoleColumns]:
    """Get all roles assigned to a specific user."""
    user = await crud_users.get_if_exist(entity_id=user_id, context=context)
    return await crud_users.get_roles(user=user, context=context)


@users_router.put(
    "/{user_id}/password",
    response_model=UserProfile,
    dependencies=(has_permission(Permissions.user_update),),
)
async def update_password(  # noqa: PLR0913, PLR0917
    user_id: int,
    obj_in: UserPasswordChange,
    context: UserContext,
    token: current_token,
    store: AuthSessions,
    request: Request = None,  # type: ignore[assignment]
) -> UserColumns:
    """Update user's password (admin operation) and revoke the user's sessions."""
    about = acting_on(user_id, account_id=context.user.id, token=token)
    # Only the limiter needs to know whose password it is, and it counts none of a user who does not exist. It reads
    # with the `select_options`, so that it finds whom `change_password` finds.
    has_limiter = _limiter_of(request) is not None
    target = await crud_users.get(entity_id=user_id, context=context) if has_limiter else None
    username = "" if target is None else target.email
    async with (
        nullcontext()
        if has_limiter and target is None
        else _limited_change(request, username=username, password=obj_in.old_password, about=about)
    ):
        updated = await crud_users.change_password(user_id=user_id, obj_in=obj_in, context=context)
    ended = await _revoke_user_sessions(user_id=updated.id, store=store, except_session_id=token.sid)
    _emit_password_changed(request, context, about, ended)
    return updated


@users_router.put(
    "/{user_id}/reset-password",
    response_model=UserProfile,
    dependencies=(has_permission(Permissions.password_reset),),
)
async def admin_reset_password(  # noqa: PLR0913, PLR0917
    user_id: int,
    obj_in: AdminPasswordReset,
    context: UserContext,
    settings: Settings,
    token: current_token,
    store: AuthSessions,
    # Without it there is no sign-in event.
    request: Request = None,  # type: ignore[assignment]
) -> UserColumns:
    """
    Reset user's password (admin operation, no old password required) and revoke the user's sessions.

    Raises:
        AccessDeniedError: If the user holds permissions the caller lacks.

    """
    # With the `select_options`: the guard asks for the rights of this account.
    target = await crud_users.get_if_exist(entity_id=user_id, context=context)
    await forbid_privilege_escalation(actor=context.user, target=target, settings=settings, context=context)
    updated = await crud_users.admin_reset_password(user_id=user_id, password=obj_in.new_password, context=context)
    ended = await _revoke_user_sessions(user_id=updated.id, store=store, except_session_id=token.sid)
    about = acting_on(user_id, account_id=context.user.id, token=token)
    _emit_password_changed(request, context, about, ended)
    return updated


__all__ = ["users_router"]
