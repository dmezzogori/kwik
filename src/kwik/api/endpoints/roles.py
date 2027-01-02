"""Role management API endpoints."""

from typing import TYPE_CHECKING

from kwik._access import administers_access, administrator_kept, refuse_beyond, refuse_rights_to_come
from kwik.core.enum import Permissions
from kwik.crud import crud_permissions, crud_roles, crud_users
from kwik.crud._names import schema_spelling
from kwik.crud._values import values_from
from kwik.dependencies import ListQuery, Settings, UserContext, has_permission
from kwik.dependencies.settings import _SettingsIfGiven  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.exceptions import DuplicatedEntityError
from kwik.routers import AuthenticatedRouter
from kwik.schemas import (
    Page,
    Paginated,
    PermissionProfile,
    RoleDefinition,
    RolePermissionAssignment,
    RoleProfile,
    RoleUpdate,
    RoleUserAssignment,
    UserProfile,
)

from ._changes import options_to_compare, refuse_own_columns, switched_to, without_name, without_unchanged_columns

if TYPE_CHECKING:
    from kwik.models import PermissionColumns, RoleColumns, UserColumns

roles_router = AuthenticatedRouter(prefix="/roles")


def _options_to_ask() -> tuple[()] | None:
    """
    Return the ``options`` for the lookup of a role of which `get_permissions_assigned_to` is asked what it grants.

    The columns alone, unless an application has replaced the method. It may add a permission by something that the
    `select_options` load, and without them it would add nothing, without an error: then they count. The routes ask it
    themselves, or through `_forbid_granting`, `_forbid_changing` and `administrator_kept`. The assignment of a user to
    a role and the removal of one look the user up with them too, since the `select_options` of `crud_users` may load
    into the role what the method reads.
    """
    return () if crud_roles._is_kwiks_own("get_permissions_assigned_to") else None  # noqa: SLF001


async def _forbid_granting(role: RoleColumns, context: UserContext, settings: Settings) -> None:
    """
    Refuse to hand out `role` when it grants permissions the caller lacks.

    Raises:
        AccessDeniedError: If the caller lacks one of the permissions of the role.

    """
    await refuse_beyond(
        actor=context.user,
        permissions=await crud_roles._names_granted_by(role=role, context=context),  # noqa: SLF001
        settings=settings,
        context=context,
        subject=f"role {role.id}",
        detail="The role grants permissions that you lack",
    )


async def _forbid_changing(role: RoleColumns, context: UserContext, settings: Settings) -> None:
    """
    Refuse to rename `role`, to switch it off or to take away what it gives, when it grants what the caller lacks.

    They protect the accounts in the role from callers who hold less, and applications may check the role by its name.
    Whoever administers access control could give themselves the permissions, and is not refused.

    Raises:
        AccessDeniedError: If the caller lacks one of the permissions of the role.

    """
    if not await administers_access(context.user, context):
        await _forbid_granting(role, context, settings)


@roles_router.get(
    "/",
    response_model=Paginated[RoleProfile],
    dependencies=(has_permission(Permissions.role_read),),
)
async def read_roles(q: ListQuery, context: UserContext) -> Page[RoleColumns]:
    """Retrieve roles."""
    total, data = await crud_roles.get_multi(context=context, **q)
    return {"total": total, "data": data}


@roles_router.post(
    "/",
    response_model=RoleProfile,
    dependencies=(has_permission(Permissions.role_create),),
)
async def create_role(role_in: RoleDefinition, context: UserContext) -> RoleColumns:
    """Create new role."""
    # A column of the application needs more than the permission of the route.
    await refuse_own_columns(
        values_from(role_in, crud_roles.model, exclude_unset=True), model=crud_roles.model, context=context
    )
    role = await crud_roles.get_by_name(name=role_in.name, context=context)
    if role is not None:
        raise DuplicatedEntityError

    return await crud_roles.create(obj_in=role_in, context=context)


@roles_router.get(
    "/{role_id}",
    response_model=RoleProfile,
    dependencies=(has_permission(Permissions.role_read),),
)
async def read_role_by_id(role_id: int, context: UserContext) -> RoleColumns:
    """Get a specific role by id."""
    return await crud_roles.get_if_exist(entity_id=role_id, context=context)


@roles_router.put(
    "/{role_id}",
    response_model=RoleProfile,
    dependencies=(has_permission(Permissions.role_update),),
)
async def update_role(role_id: int, role_in: RoleUpdate, context: UserContext, settings: Settings) -> RoleColumns:
    """
    Update a role.

    A name that differs from the stored one only in case is the name as this API shows it: it stays as it is.

    Raises:
        AccessDeniedError: If the update activates, deactivates or renames a role that grants permissions the
            caller lacks. For the last two `role_update` with `permission_update` is enough.
        DuplicatedEntityError: If another role has the new name.
        NoAdministratorLeftError: If the update deactivates the role and nobody is left who can administer access
            control.

    """
    sent = values_from(role_in, crud_roles.model, exclude_unset=True)
    options = options_to_compare(sent, crud_roles.model)
    if options is not None:
        options = _options_to_ask()
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=options)
    if sent.get("name") == schema_spelling(role.name):
        role_in = without_name(role_in)
    role_in = await without_unchanged_columns(role_in, role, model=crud_roles.model, context=context)
    written = values_from(role_in, crud_roles.model, exclude_unset=True)
    is_active = switched_to(role_in, written)
    if is_active and not role.is_active:
        await _forbid_granting(role, context, settings)
        await refuse_rights_to_come(role, settings=settings, context=context, action="activate")
    if "name" in written or (is_active is False and role.is_active):
        await _forbid_changing(role, context, settings)
    switched_off = role if is_active is False else None
    async with (
        administrator_kept(role=switched_off, settings=settings, context=context),
        # A rule of the application may read more of a role than its permissions, also its name. The same below.
        crud_users._rights_kept((), context=context),  # noqa: SLF001
    ):
        return await crud_roles.update(entity_id=role_id, obj_in=role_in, context=context)


@roles_router.delete(
    "/{role_id}",
    response_model=RoleProfile,
    dependencies=(has_permission(Permissions.role_delete),),
)
async def delete_role(role_id: int, context: UserContext) -> RoleColumns:
    """Delete a role."""
    # With the `select_options`: this is the row of the answer. `delete` reads it again, but leaves what the session has
    # of a role as it is, so a `with_expression` with a `default_expr` would stay at its default.
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context)
    return await crud_roles.delete(entity_id=role.id, context=context, options=crud_roles.select_options)


@roles_router.get(
    "/{role_id}/permissions",
    response_model=list[PermissionProfile],
    dependencies=(
        has_permission(
            Permissions.role_read,
            Permissions.permission_read,
        ),
    ),
)
async def read_permissions_by_role(role_id: int, context: UserContext) -> list[PermissionColumns]:
    """Get permissions associated to a role."""
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=_options_to_ask())
    return await crud_roles.get_permissions_assigned_to(role=role, context=context)


@roles_router.get(
    "/{role_id}/available-permissions",
    response_model=list[PermissionProfile],
    dependencies=(
        has_permission(
            Permissions.role_read,
            Permissions.permission_read,
        ),
    ),
)
async def read_available_permissions_for_role(role_id: int, context: UserContext) -> list[PermissionColumns]:
    """Get all permissions available to assign to the given role."""
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=())
    return await crud_roles.get_permissions_assignable_to(role=role, context=context)


@roles_router.get(
    "/{role_id}/users",
    response_model=list[UserProfile],
    dependencies=(
        has_permission(
            Permissions.user_read,
            Permissions.role_read,
        ),
    ),
)
async def users_with_role(role_id: int, context: UserContext) -> list[UserColumns]:
    """Get users associated to a role."""
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=())
    return await crud_roles.get_users_with(role=role, context=context)


@roles_router.get(
    "/{role_id}/available-users",
    response_model=list[UserProfile],
    dependencies=(
        has_permission(
            Permissions.user_read,
            Permissions.role_read,
        ),
    ),
)
async def available_users_for_role(role_id: int, context: UserContext) -> list[UserColumns]:
    """Get users available to assign to a role."""
    return await crud_roles.get_users_without(role_id=role_id, context=context)


@roles_router.post(
    "/{role_id}/permissions",
    response_model=RoleProfile,
    dependencies=(
        has_permission(
            Permissions.role_update,
            Permissions.permission_update,
        ),
    ),
)
async def assign_permission_to_role(
    role_id: int, assignment: RolePermissionAssignment, context: UserContext
) -> RoleColumns:
    """
    Assign a permission to a role.

    Not covered by the privilege escalation guard: someone has to be able to grant a newly
    created permission, which nobody holds yet. `role_update` together with `permission_update`
    is therefore the right to administer access control; grant the pair to administrators only.

    Raises:
        EntityNotFoundError: If the provided role or permission does not exist

    Permissions required:
        * `role_update`
        * `permission_update`

    """
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=())
    permission = await crud_permissions.get_if_exist(entity_id=assignment.permission_id, context=context, options=())
    return await crud_roles.assign_permission(role=role, permission=permission, context=context)


@roles_router.delete(
    "/{role_id}/permissions/{permission_id}",
    response_model=RoleProfile,
    dependencies=(
        has_permission(
            Permissions.role_update,
            Permissions.permission_update,
        ),
    ),
)
async def remove_permission_from_role(
    role_id: int,
    permission_id: int,
    context: UserContext,
    # An application that calls this function without it, as it could before, can take the last administrator.
    settings: _SettingsIfGiven = None,
) -> RoleColumns:
    """
    Remove a permission from a role.

    Raises:
        EntityNotFoundError: If the provided role or permission does not exist
        NoAdministratorLeftError: If nobody is left who can administer access control

    Permissions required:
        * `role_update`
        * `permission_update`

    """
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=())
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context, options=())
    async with administrator_kept(permission=permission, settings=settings, context=context):
        return await crud_roles.remove_permission(role=role, permission=permission, context=context)


@roles_router.post(
    "/{role_id}/users",
    response_model=RoleProfile,
    dependencies=(
        has_permission(
            Permissions.role_update,
            Permissions.user_update,
        ),
    ),
)
async def assign_user_to_role(
    role_id: int,
    assignment: RoleUserAssignment,
    context: UserContext,
    settings: Settings,
) -> RoleColumns:
    """
    Assign a user to a role.

    Raises:
        EntityNotFoundError: If the provided role or user does not exist
        AccessDeniedError: If the role grants permissions the caller lacks

    Permissions required:
        * `role_update`
        * `user_update`

    """
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=_options_to_ask())
    user = await crud_users.get_if_exist(entity_id=assignment.user_id, context=context, options=_options_to_ask())
    await _forbid_granting(role, context, settings)
    await refuse_rights_to_come(role, settings=settings, context=context, action="assign")
    async with crud_users._rights_kept((user.id,), context=context):  # noqa: SLF001
        return await crud_roles.assign_user(role=role, user=user, context=context)


@roles_router.delete(
    "/{role_id}/users/{user_id}",
    response_model=RoleProfile,
    dependencies=(
        has_permission(
            Permissions.role_update,
            Permissions.user_update,
        ),
    ),
)
async def remove_user_from_role(role_id: int, user_id: int, context: UserContext, settings: Settings) -> RoleColumns:
    """
    Remove a user from a role.

    Raises:
        EntityNotFoundError: If the provided role or user does not exist
        AccessDeniedError: If the user is not the caller, and the role grants permissions the caller lacks
        NoAdministratorLeftError: If nobody is left who can administer access control

    Permissions required:
        * `role_update`
        * `user_update`

    """
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=_options_to_ask())
    user = await crud_users.get_if_exist(entity_id=user_id, context=context, options=_options_to_ask())
    if user.id != context.user.id:
        await _forbid_changing(role, context, settings)
    async with (
        administrator_kept(role=role, settings=settings, context=context),
        crud_users._rights_kept((user.id,), context=context),  # noqa: SLF001
    ):
        return await crud_roles.remove_user(role=role, user=user, context=context)


@roles_router.delete(
    "/{role_id}/permissions",
    response_model=RoleProfile,
    dependencies=(
        has_permission(
            Permissions.role_delete,
            Permissions.permission_delete,
        ),
    ),
)
async def remove_all_permissions_from_role(role_id: int, context: UserContext, settings: Settings) -> RoleColumns:
    """
    Remove all permission associations from a role.

    Does not delete the role itself.

    Raises:
        EntityNotFoundError: If the provided role does not exist
        AccessDeniedError: If the role grants permissions the caller lacks
        NoAdministratorLeftError: If nobody is left who can administer access control

    Permissions required:
        * `role_delete`
        * `permission_delete`

    """
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=_options_to_ask())
    await _forbid_changing(role, context, settings)
    async with administrator_kept(role=role, settings=settings, context=context):
        return await crud_roles.remove_all_permissions(role=role, context=context)


@roles_router.delete(
    "/{role_id}/users",
    response_model=RoleProfile,
    dependencies=(
        has_permission(
            Permissions.role_delete,
            Permissions.user_delete,
        ),
    ),
)
async def remove_all_users_from_role(role_id: int, context: UserContext, settings: Settings) -> RoleColumns:
    """
    Remove all user associations from a role.

    Does not delete the role itself.

    Raises:
        EntityNotFoundError: If the provided role does not exist
        AccessDeniedError: If the role grants permissions the caller lacks
        NoAdministratorLeftError: If nobody is left who can administer access control

    Permissions required:
        * `role_delete`
        * `user_delete`

    """
    role = await crud_roles.get_if_exist(entity_id=role_id, context=context, options=_options_to_ask())
    await _forbid_changing(role, context, settings)
    async with (
        administrator_kept(role=role, settings=settings, context=context),
        crud_users._rights_kept((), context=context),  # noqa: SLF001
    ):
        return await crud_roles.remove_all_users(role=role, context=context)


__all__ = ["roles_router"]
