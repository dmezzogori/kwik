"""Permission management API endpoints."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kwik._access import ACCESS_ADMINISTRATION, administers_access, refuse_beyond
from kwik.core.enum import Permissions
from kwik.crud import crud_permissions
from kwik.dependencies import ListQuery, Settings, UserContext, has_permission
from kwik.exceptions import DuplicatedEntityError
from kwik.routers import AuthenticatedRouter
from kwik.schemas import Paginated, PermissionDefinition, PermissionProfile, PermissionUpdate, RoleProfile

from ._names import shown_name, without_name

if TYPE_CHECKING:
    from kwik.models import Permission, Role

permissions_router = AuthenticatedRouter(prefix="/permissions")


async def _forbid_taking(permission_id: int, context: UserContext, settings: Settings) -> None:
    """
    Refuse to take a permission that the caller lacks away from the roles that have it.

    It protects the accounts that hold it from callers who do not. A permission that no role has protects nobody, and
    whoever administers access control could give themselves any.

    Raises:
        EntityNotFoundError: If the permission does not exist
        AccessDeniedError: If a role has the permission and the caller lacks it

    """
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context)
    if await administers_access(context.user, context):
        return
    if await crud_permissions.get_roles_assigned_to(permission=permission, context=context):
        await refuse_beyond(
            actor=context.user,
            permissions=(permission.name,),
            settings=settings,
            context=context,
            subject=f"permission {permission.id}",
            detail="Roles have the permission, and you lack it",
        )


@permissions_router.get(
    "/",
    response_model=Paginated[PermissionProfile],
    dependencies=(has_permission(Permissions.permission_read),),
)
async def read_permissions(q: ListQuery, context: UserContext) -> Paginated[PermissionProfile]:
    """Retrieve permissions."""
    total, data = await crud_permissions.get_multi(context=context, **q)
    return {"total": total, "data": data}


@permissions_router.post(
    "/",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_create),),
)
async def create_permission(permission_in: PermissionDefinition, context: UserContext) -> Permission:
    """Create new permission."""
    permission = await crud_permissions.get_by_name(name=permission_in.name, context=context)
    if permission is not None:
        raise DuplicatedEntityError

    return await crud_permissions.create(obj_in=permission_in, context=context)


@permissions_router.get(
    "/{permission_id}",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_read),),
)
async def read_permission_by_id(permission_id: int, context: UserContext) -> Permission:
    """Get a specific permission by id."""
    return await crud_permissions.get_if_exist(entity_id=permission_id, context=context)


@permissions_router.put(
    "/{permission_id}",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_update),),
)
async def update_permission(
    permission_id: int, permission_in: PermissionUpdate, context: UserContext, settings: Settings
) -> Permission:
    """
    Update a permission.

    Permissions are checked by name, so a new name changes what the roles with the permission grant. That takes the
    right to administer access control, `role_update` together with `permission_update`. A name that differs from the
    stored one only in case is the name as this API shows it: it stays as it is.

    Raises:
        EntityNotFoundError: If the provided permission does not exist
        AccessDeniedError: If the name changes and the caller lacks `role_update`
        DuplicatedEntityError: If another permission has the name

    Permissions required:
        * `permission_update`
        * `role_update`, to change the name

    """
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context)
    if permission_in.name == shown_name(permission.name):
        permission_in = without_name(permission_in)
    else:
        await refuse_beyond(
            actor=context.user,
            permissions=ACCESS_ADMINISTRATION,
            settings=settings,
            context=context,
            subject=f"the name of permission {permission.id}",
            detail="A new name for a permission needs role_update as well as permission_update",
        )
        if await crud_permissions.get_by_name(name=permission_in.name, context=context) is not None:
            raise DuplicatedEntityError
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
async def read_roles_by_permission(permission_id: int, context: UserContext) -> list[Role]:
    """Get roles associated to a permission."""
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context)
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
async def read_available_roles_for_permission(permission_id: int, context: UserContext) -> list[Role]:
    """Get all roles available to assign to the given permission."""
    permission = await crud_permissions.get_if_exist(entity_id=permission_id, context=context)
    return await crud_permissions.get_roles_assignable_to(permission=permission, context=context)


@permissions_router.delete(
    "/{permission_id}/roles",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_delete),),
)
async def purge_all_roles(permission_id: int, context: UserContext, settings: Settings) -> Permission:
    """
    Remove all existing associations of a permission to any role.

    Does not delete the permission itself.

    Raises:
        EntityNotFoundError: If the provided permission does not exist
        AccessDeniedError: If a role has the permission and the caller lacks it

    Permissions required:
        * `permission_delete`

    """
    await _forbid_taking(permission_id, context, settings)
    return await crud_permissions.purge_all_roles(permission_id=permission_id, context=context)


@permissions_router.delete(
    "/{permission_id}",
    response_model=PermissionProfile,
    dependencies=(has_permission(Permissions.permission_delete),),
)
async def delete_permission(permission_id: int, context: UserContext, settings: Settings) -> Permission:
    """
    Delete a permission and remove all existing associations of it to any role.

    Raises:
        EntityNotFoundError: If the provided permission does not exist
        AccessDeniedError: If a role has the permission and the caller lacks it

    Permissions required:
        * `permission_delete`

    """
    await _forbid_taking(permission_id, context, settings)
    return await crud_permissions.delete(entity_id=permission_id, context=context)


__all__ = ["permissions_router"]
