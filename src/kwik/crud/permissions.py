"""
CRUD operations for permissions database entities.

Every operation that touches the database is a coroutine, and nothing is loaded implicitly: the roles of a permission
are read with `get_roles_assigned_to`, which queries through the context's session. The roles it returns, and those
`get_roles_assignable_to` returns, come with their current ``user_count`` loaded, so they serialize as role profiles.
`purge_all_roles` and `delete` load again the collections the session holds loaded on the permission and on the
roles it leaves, so none of them is left stale.

Names are unique. `create` and `update` raise ``DuplicatedEntityError`` for a name that another permission has, also
when another transaction creates it at the same time; the transaction of the context can go on.

The schemas write a name in lower case and without spaces around it. `create_if_not_exist` and `get_by_name` look for a
name as it was given, and then as the schemas write it.
"""

from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

from sqlalchemy import inspect, select

from kwik._parts import PARTS, Part, handle_of
from kwik._removed_names import removed_names
from kwik.models import PermissionColumns, RolePermission
from kwik.models._registry import declared, refuse_other_model
from kwik.schemas import PermissionDefinition, PermissionUpdate

from ._duplicates import refuse_duplicate
from ._loading import options_of, reload_loaded, roles_with_user_count
from ._names import by_each_spelling
from ._values import values_from
from .autocrud import READS_AND_DELETION, AutoCRUD
from .context import UserCtx

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from pydantic import BaseModel
    from sqlalchemy import Select
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.models import RoleColumns


class CRUDPermissions[P: PermissionColumns = PermissionColumns](
    AutoCRUD[UserCtx, P, PermissionDefinition, PermissionUpdate, int]
):
    """CRUD operations for permissions with role association management."""

    # Expose only safe/public fields for list filtering/sorting
    list_allowed_fields: ClassVar[set[str]] = {"id", "name"}

    # The routes of kwik call `delete` with options, for a profile that shows a relationship.
    _takes_options: ClassVar[Mapping[str, str]] = READS_AND_DELETION

    def _filters_to_try(self, filters: dict[str, str]) -> list[dict[str, str]]:
        """Look for a name as it was given, and then as the schemas write it."""
        return by_each_spelling(filters)

    async def get_by_name(self, *, name: str, context: UserCtx) -> P | None:
        """Get a permission by name, written as in the database or as for `create`, if any."""
        return await self._find_by_filters({"name": name}, context)

    def _values_of_schema(self, obj_in: BaseModel, *, exclude_unset: bool) -> dict[str, Any]:
        """Take the columns that the schema declares, and nothing else that is in its dump."""
        return values_from(obj_in, self.model, exclude_unset=exclude_unset)

    async def create(self, *, obj_in: PermissionDefinition, context: UserCtx) -> P:
        """
        Create a permission as `AutoCRUD.create` does, with the columns that the schema declares.

        Raises:
            DuplicatedEntityError: If a permission of the name exists
            TypeError: If the schema declares a field for the key or an audit column, or for a synonym or a hybrid
                property that would write a column

        """
        async with refuse_duplicate(context.session, self.model):
            return await super().create(obj_in=obj_in, context=context)

    async def update(self, *, entity_id: int, obj_in: PermissionUpdate, context: UserCtx) -> P:
        """
        Update a permission as `AutoCRUD.update` does, with the columns that the schema declares.

        Raises:
            EntityNotFoundError: If the permission does not exist
            DuplicatedEntityError: If another permission has the new name
            TypeError: As `create`

        """
        async with refuse_duplicate(context.session, self.model):
            return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

    async def _get_role_associations(self, *, permission_id: int, context: UserCtx) -> list[RolePermission]:
        """Get all associations of a permission."""
        stmt = select(RolePermission).where(RolePermission.permission_id == permission_id)
        return list((await context.session.scalars(stmt)).all())

    async def purge_all_roles(self, *, permission_id: int, context: UserCtx) -> P:
        """
        Remove a permission from every role that has it, and return it; the permission itself stays.

        Raises:
            EntityNotFoundError: If the provided permission does not exist

        """
        # Retrieve the permission
        permission = await self.get_if_exist(entity_id=permission_id, context=context)

        # Retrieve all the roles associated with the permission
        associations = await self._get_role_associations(permission_id=permission.id, context=context)
        removed_role_ids = {role_permission_db.role_id for role_permission_db in associations}
        for role_permission_db in associations:
            # Remove the association between the permission and the role
            await context.session.delete(role_permission_db)

        await context.session.flush()
        await reload_loaded(context.session, permission, "roles")
        for obj in list(context.session.identity_map.values()):
            if isinstance(obj, declared.Role) and inspect(obj).identity[0] in removed_role_ids:
                await reload_loaded(context.session, obj, "permissions")
        return permission

    async def delete(self, *, entity_id: int, context: UserCtx, options: Sequence[ExecutableOption] = ()) -> P:
        """
        Delete a permission by id, and return it with what ``options`` load, as `AutoCRUD.delete` does.

        Remove all the associations between the permission and the roles associated with it.

        Raises:
            EntityNotFoundError: If the provided permission does not exist

        """
        await self.purge_all_roles(permission_id=entity_id, context=context)
        return await super().delete(entity_id=entity_id, context=context, options=options)

    @staticmethod
    def _roles_of(permission: PermissionColumns) -> Select[RoleColumns]:
        """Return the select of the roles that have a permission, in assignment order."""
        return (
            select(declared.Role)
            .join(RolePermission, RolePermission.role_id == declared.Role.id)
            .where(RolePermission.permission_id == permission.id)
            .order_by(RolePermission.id)
        )

    async def get_roles_assigned_to(self, *, permission: P, context: UserCtx) -> list[RoleColumns]:
        """
        Get all roles assigned to a specific permission, in assignment order, in one query.

        They come with the options of `crud_roles` for lists, each of which may send another one.
        """
        stmt = self._roles_of(permission).options(*options_of("crud_roles"))
        return await roles_with_user_count(context.session, stmt)

    async def _is_in_a_role(self, *, permission: P, context: UserCtx) -> bool:
        """
        Return whether a role has the permission, for what kwik decides by that.

        An override of `get_roles_assigned_to` counts, and so does every role that has the permission stored. The
        options of `crud_roles` may leave a role out of the answer, and so may an override, as one that passes over a
        relationship that is not loaded.
        """
        if await self.get_roles_assigned_to(permission=permission, context=context):
            return True
        replaced = getattr(self.get_roles_assigned_to, "__func__", None) is not _KWIKS_OWN
        if not (replaced or options_of("crud_roles")):
            return False
        return (await context.session.scalars(self._roles_of(permission))).first() is not None

    async def get_roles_assignable_to(self, *, permission: P, context: UserCtx) -> list[RoleColumns]:
        """Get all roles not assigned to the specified permission, with the options of `crud_roles` for lists."""
        # Get all roles that do not have a role-permission association with this permission
        assigned_role_ids_subq = select(RolePermission.role_id).where(RolePermission.permission_id == permission.id)
        stmt = (
            select(declared.Role)
            .where(declared.Role.id.notin_(assigned_role_ids_subq))
            .options(*options_of("crud_roles"))
        )
        return await roles_with_user_count(context.session, stmt)


# As it is here: a function that somebody assigns to the class later is not kwik's own.
_KWIKS_OWN: Final = vars(CRUDPermissions)["get_roles_assigned_to"]

_part = Part[CRUDPermissions](
    "crud_permissions", kind=CRUDPermissions, make=CRUDPermissions, check=partial(refuse_other_model, "permissions")
)
PARTS[_part.name] = _part

crud_permissions = handle_of(_part)


def use_crud_permissions[C: CRUDPermissions[Any]](own: C) -> C:
    """
    Let kwik use `own` for permissions, and return `crud_permissions` with the type of `own`.

    An application calls it once, beside its models, as `use_crud_users`.

    Raises:
        TypeError: If `own` is no instance of `CRUDPermissions`, or if its class is for another one than the
            application's ``Permission``
        ModelNotDeclaredError: If the application has no class for the table ``permissions``
        RuntimeError: If it was called already, or if kwik has used its own object

    """
    _part.use(own)
    return cast("C", crud_permissions)


__all__ = ["CRUDPermissions", "crud_permissions", "use_crud_permissions"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, in_3_0={"CRUDPermission": "kwik.crud.CRUDPermissions"})
