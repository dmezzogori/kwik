"""Permission management API endpoints."""

from typing import TYPE_CHECKING

from kwik._access import administers_access, administrator_kept, refuse_beyond
from kwik.core.enum import Permissions
from kwik.crud import crud_permissions
from kwik.crud._names import schema_spelling
from kwik.crud._values import values_from
from kwik.dependencies import ListQuery, Settings, UserContext, has_permission
from kwik.dependencies.settings import _SettingsIfGiven  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.exceptions import AccessDeniedError, DuplicatedEntityError
from kwik.routers import AuthenticatedRouter
from kwik.schemas import Page, Paginated, PermissionDefinition, PermissionProfile, PermissionUpdate, RoleProfile

from ._changes import options_to_compare, refuse_own_columns, without_name, without_unchanged_columns
from ._lookups import options_to_look_up

if TYPE_CHECKING:
    from kwik.models import PermissionColumns, RoleColumns

permissions_router = AuthenticatedRouter(prefix="/permissions")


async def _forbid_taking(permission_id: int, context: UserContext, settings: Settings) -> PermissionColumns:
    """
    Return a permission, or refuse to take it away from the roles that have it when the caller lacks it.

    It protects the accounts that hold it from callers who do not. A permission that no role has protects nobody, and
    whoever administers access control could give themselves any.

    Raises:
        EntityNotFoundError: If the permission does not exist
        AccessDeniedError: If a role has the permission and the caller lacks it

    """
    # With the `select_options`: the guard decides by this row, and `get_roles_assigned_to` of an application gets it.
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context)
    if await administers_access(context.user, context):
        return permission
    if await crud_permissions._is_in_a_role(permission=permission, context=context):  # noqa: SLF001
        await refuse_beyond(
            actor=context.user,
            permissions=(permission.name,),
            settings=settings,
            context=context,
            subject=f"permission {permission.id}",
            detail="Roles have the permission, and you lack it",
        )
    return permission


@permissions_router.get(
    "/",
    response_model=Paginated[PermissionProfile],
    dependencies=(has_permission(Permissions.permission_read),),
)
async def read_permissions(q: ListQuery, context: UserContext) -> Page[PermissionColumns]:
    """Retrieve permissions."""
    total, data = await crud_permissions.get_multi(context=context, **q)
    return {"total": total, "data": data}


@permissions_router.post(
    "/",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_create),),
)
async def create_permission(permission_in: PermissionDefinition, context: UserContext) -> PermissionColumns:
    """Create new permission."""
    # A column of the application needs more than the permission of the route.
    await refuse_own_columns(
        values_from(permission_in, crud_permissions.model, exclude_unset=True),
        model=crud_permissions.model,
        context=context,
    )
    permission = await crud_permissions.get_by_name(name=permission_in.name, context=context)
    if permission is not None:
        raise DuplicatedEntityError

    return await crud_permissions.create(obj_in=permission_in, context=context)


@permissions_router.get(
    "/{permission_id}",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_read),),
)
async def read_permission_by_id(permission_id: int, context: UserContext) -> PermissionColumns:
    """Get a specific permission by id."""
    return await crud_permissions.get_if_exist(entity_id=permission_id, context=context)


@permissions_router.put(
    "/{permission_id}",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_update),),
)
async def update_permission(
    permission_id: int,
    permission_in: PermissionUpdate,
    context: UserContext,
    # An application that calls this function without it, as it could before, can take the last administrator.
    settings: _SettingsIfGiven = None,
) -> PermissionColumns:
    """
    Update a permission.

    Permissions are checked by name, so a new name changes what the roles with the permission grant. That takes the
    right to administer access control, `role_update` together with `permission_update`, whether the privilege
    escalation guard is on or off. A name that differs from the stored one only in case is the name as this API shows
    it: it stays as it is.

    Raises:
        EntityNotFoundError: If the provided permission does not exist
        AccessDeniedError: If the name changes and the caller lacks `role_update`
        DuplicatedEntityError: If another permission has the name
        NoAdministratorLeftError: If nobody is left who can administer access control

    Permissions required:
        * `permission_update`
        * `role_update`, to change the name

    """
    sent = values_from(permission_in, crud_permissions.model, exclude_unset=True)
    options = options_to_compare(sent, crud_permissions.model)
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context, options=options)
    if sent.get("name") == schema_spelling(permission.name):
        permission_in = without_name(permission_in)
    permission_in = await without_unchanged_columns(
        permission_in, permission, model=crud_permissions.model, context=context
    )
    gets_new_name = "name" in values_from(permission_in, crud_permissions.model, exclude_unset=True)
    if gets_new_name and not await administers_access(context.user, context):
        raise AccessDeniedError(detail="A new name for a permission needs role_update as well as permission_update")
    async with administrator_kept(permission=permission if gets_new_name else None, settings=settings, context=context):
        return await crud_permissions.update(entity_id=permission_id, obj_in=permission_in, context=context)


@permissions_router.get(
    "/{permission_id}/roles",
    response_model=list[RoleProfile],
    dependencies=(
        has_permission(
            Permissions.permission_read,
            Permissions.role_read,
        ),
    ),
)
async def read_roles_by_permission(permission_id: int, context: UserContext) -> list[RoleColumns]:
    """Get roles associated to a permission."""
    options = options_to_look_up()
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context, options=options)
    return await crud_permissions.get_roles_assigned_to(permission=permission, context=context)


@permissions_router.get(
    "/{permission_id}/available-roles",
    response_model=list[RoleProfile],
    dependencies=(
        has_permission(
            Permissions.permission_read,
            Permissions.role_read,
        ),
    ),
)
async def read_available_roles_for_permission(permission_id: int, context: UserContext) -> list[RoleColumns]:
    """Get all roles available to assign to the given permission."""
    options = options_to_look_up()
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context, options=options)
    return await crud_permissions.get_roles_assignable_to(permission=permission, context=context)


@permissions_router.delete(
    "/{permission_id}/roles",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_delete),),
)
async def purge_all_roles(permission_id: int, context: UserContext, settings: Settings) -> PermissionColumns:
    """
    Remove all existing associations of a permission to any role.

    Does not delete the permission itself.

    Raises:
        EntityNotFoundError: If the provided permission does not exist
        AccessDeniedError: If a role has the permission and the caller lacks it
        NoAdministratorLeftError: If nobody is left who can administer access control

    Permissions required:
        * `permission_delete`

    """
    permission = await _forbid_taking(permission_id, context, settings)
    async with administrator_kept(permission=permission, settings=settings, context=context):
        return await crud_permissions.purge_all_roles(permission_id=permission_id, context=context)


@permissions_router.delete(
    "/{permission_id}",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_delete),),
)
async def delete_permission(permission_id: int, context: UserContext, settings: Settings) -> PermissionColumns:
    """
    Delete a permission and remove all existing associations of it to any role.

    Raises:
        EntityNotFoundError: If the provided permission does not exist
        AccessDeniedError: If a role has the permission and the caller lacks it
        NoAdministratorLeftError: If nobody is left who can administer access control

    Permissions required:
        * `permission_delete`

    """
    permission = await _forbid_taking(permission_id, context, settings)
    async with administrator_kept(permission=permission, settings=settings, context=context):
        return await crud_permissions.delete(
            entity_id=permission_id, context=context, options=crud_permissions.select_options
        )


__all__ = ["permissions_router"]
