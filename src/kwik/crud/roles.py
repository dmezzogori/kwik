"""
CRUD operations for roles database entities.

Every operation that touches the database is a coroutine, and nothing is loaded implicitly. The users and the
permissions of a role are read with `get_users_with` and `get_permissions_assigned_to`, which query through the
context's session. Every read that returns roles gives each its current ``user_count`` with the same statement, even
for a role the session already holds, without unloading what else it has loaded. An operation that adds or removes a
role's users or permissions returns the role reloaded, and loads again every collection of the role, users and
permissions involved that the session holds loaded, so none of them is left stale; a collection that is not loaded
stays unloaded.

Names are unique, and so are assignments. `create` and `update` raise ``DuplicatedEntityError`` for a name that another
role has, and an assignment that exists already is left as it is, also when another transaction makes it at the same
time. In both cases the transaction of the context can go on.

The schemas write a name in lower case and without spaces around it. `create_if_not_exist` and `get_by_name` look for a
name as it was given, and then as the schemas write it.
"""

from contextlib import suppress
from typing import TYPE_CHECKING, ClassVar, cast

from sqlalchemy import inspect, literal, select

from kwik._parts import PARTS, Part, handle_of
from kwik._removed_names import removed_names
from kwik.exceptions import DuplicatedEntityError
from kwik.models import RoleColumns, RolePermission, UserRole
from kwik.models._registry import declared
from kwik.schemas import RoleDefinition, RoleUpdate

from ._duplicates import refuse_duplicate
from ._loading import one_or_none, reload_loaded, roles_with_user_count
from ._names import by_each_spelling
from ._query import is_out_of_range
from .autocrud import AutoCRUD
from .context import UserCtx

if TYPE_CHECKING:
    from sqlalchemy import Select

    from kwik.models import PermissionColumns, UserColumns

# The collections of a role that an assignment or a removal can leave stale.
_ROLE_COLLECTIONS = ("users", "permissions")


class CRUDRoles(AutoCRUD[UserCtx, RoleColumns, RoleDefinition, RoleUpdate, int]):
    """CRUD operations for roles with user and permission management."""

    # Expose only safe/public fields for list filtering/sorting
    list_allowed_fields: ClassVar[set[str]] = {"id", "name", "is_active"}

    # Role reads serialize ``RoleProfile.user_count``, a column property deferred at the model level. Every select of
    # roles the class runs goes through `_all`, which selects the current count next to each role, so no
    # ``select_options`` are needed for it.

    async def _all(self, statement: Select[RoleColumns], context: UserCtx) -> list[RoleColumns]:
        """Run `statement`, a select of roles, and return each role once, with its current ``user_count`` loaded."""
        return await roles_with_user_count(context.session, statement)

    async def _get(self, entity_id: int, context: UserCtx) -> RoleColumns | None:
        """
        Read the role with ID `entity_id`, with its current ``user_count`` loaded, in one query.

        `get` reads through it. The role is selected even when the session holds it, so the count is current; what
        else it has loaded stays as it was. ``select_options`` apply to the select.
        """
        if is_out_of_range(entity_id, declared.Role.id.type):
            return None
        statement = (
            select(declared.Role)
            .where(declared.Role.id == literal(entity_id, declared.Role.id.type))
            .options(*self.select_options)
        )
        return one_or_none(await self._all(statement, context))

    def _filters_to_try(self, filters: dict[str, str]) -> list[dict[str, str]]:
        """Look for a name as it was given, and then as the schemas write it."""
        return by_each_spelling(filters)

    async def _reload_role(self, role: RoleColumns, context: UserCtx) -> RoleColumns:
        """
        Return `role` reloaded, and with the collections it had loaded loaded again.

        The reload refreshes the role's columns and its ``user_count``, and unloads its collections; the ones it had
        loaded are then refreshed, which leaves the users and permissions they hold as they were. The collections the
        role had not loaded stay unloaded.
        """
        loaded = [name for name in _ROLE_COLLECTIONS if name not in inspect(role).unloaded]
        reloaded = await self._reload(role, context)
        if loaded:
            await context.session.refresh(reloaded, loaded)
        return reloaded

    async def create(self, *, obj_in: RoleDefinition, context: UserCtx) -> RoleColumns:
        """
        Create a role as `AutoCRUD.create` does.

        Raises:
            DuplicatedEntityError: If a role of the name exists

        """
        async with refuse_duplicate(context.session, declared.Role):
            return await super().create(obj_in=obj_in, context=context)

    async def update(self, *, entity_id: int, obj_in: RoleUpdate, context: UserCtx) -> RoleColumns:
        """
        Update a role as `AutoCRUD.update` does.

        Raises:
            EntityNotFoundError: If the role does not exist
            DuplicatedEntityError: If another role has the new name

        """
        async with refuse_duplicate(context.session, declared.Role):
            return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

    async def get_by_name(self, *, name: str, context: UserCtx) -> RoleColumns | None:
        """Get role by name, written as in the database or as for `create`, with its current ``user_count`` loaded."""
        return await self._find_by_filters({"name": name}, context)

    async def get_users_with(self, *, role: RoleColumns, context: UserCtx) -> list[UserColumns]:
        """Get all users associated with a specific role, in assignment order, in one query."""
        stmt = (
            select(declared.User)
            .join(UserRole, UserRole.user_id == declared.User.id)
            .where(UserRole.role_id == role.id)
            .order_by(UserRole.id)
        )
        return list((await context.session.scalars(stmt)).all())

    async def get_users_without(self, *, role_id: int, context: UserCtx) -> list[UserColumns]:
        """
        Get all users not involved in the given role, each once, including users with no role.

        Nobody is involved in a role that does not exist, so then they are all users.
        """
        stmt = select(declared.User)
        if not is_out_of_range(role_id, UserRole.role_id.type):
            involved = select(UserRole.user_id).where(UserRole.role_id == role_id)
            stmt = stmt.where(declared.User.id.not_in(involved))
        return list((await context.session.scalars(stmt)).all())

    async def get_permissions_assigned_to(self, *, role: RoleColumns, context: UserCtx) -> list[PermissionColumns]:
        """Get all permissions assigned to a specific role, in assignment order, in one query."""
        stmt = (
            select(declared.Permission)
            .join(RolePermission, RolePermission.permission_id == declared.Permission.id)
            .where(RolePermission.role_id == role.id)
            .order_by(RolePermission.id)
        )
        return list((await context.session.scalars(stmt)).all())

    async def get_permissions_assignable_to(self, *, role: RoleColumns, context: UserCtx) -> list[PermissionColumns]:
        """Get all permissions not assigned to the specified role."""
        # Get all permissions that are NOT assigned to this specific role
        assigned_permission_ids = select(RolePermission.permission_id).where(RolePermission.role_id == role.id)
        stmt = select(declared.Permission).where(declared.Permission.id.not_in(assigned_permission_ids))
        return list((await context.session.scalars(stmt)).all())

    async def remove_all_users(self, *, role: RoleColumns, context: UserCtx) -> RoleColumns:
        """Remove all user associated with the role."""
        # Remove all user-role associations for this role
        stmt = select(UserRole).where(UserRole.role_id == role.id)
        user_role_associations = (await context.session.scalars(stmt)).all()
        removed_user_ids = {user_role_db.user_id for user_role_db in user_role_associations}
        for user_role_db in user_role_associations:
            await context.session.delete(user_role_db)
        await context.session.flush()
        for obj in list(context.session.identity_map.values()):
            if isinstance(obj, declared.User) and inspect(obj).identity[0] in removed_user_ids:
                await reload_loaded(context.session, obj, "roles")
        return await self._reload_role(role, context)

    async def assign_permission(
        self, *, role: RoleColumns, permission: PermissionColumns, context: UserCtx
    ) -> RoleColumns:
        """Assign a permission to a role. Idempotent operation."""
        # Check if association already exists
        stmt = select(RolePermission).where(
            RolePermission.role_id == role.id,
            RolePermission.permission_id == permission.id,
        )
        existing = (await context.session.scalars(stmt)).one_or_none()

        if existing is None:
            # Create new role-permission association, unless another transaction has made it since
            role_permission = RolePermission(
                role_id=role.id,
                permission_id=permission.id,
                creator_user_id=context.user.id,
            )
            with suppress(DuplicatedEntityError):
                async with refuse_duplicate(context.session, RolePermission):
                    context.session.add(role_permission)
            await reload_loaded(context.session, permission, "roles")

        return await self._reload_role(role, context)

    async def remove_permission(
        self, *, role: RoleColumns, permission: PermissionColumns, context: UserCtx
    ) -> RoleColumns:
        """Remove a permission from a role. Idempotent operation."""
        # Find and remove the association
        stmt = select(RolePermission).where(
            RolePermission.role_id == role.id,
            RolePermission.permission_id == permission.id,
        )
        association = (await context.session.scalars(stmt)).one_or_none()

        if association is not None:
            await context.session.delete(association)
            await context.session.flush()
            await reload_loaded(context.session, permission, "roles")

        return await self._reload_role(role, context)

    async def assign_user(self, *, role: RoleColumns, user: UserColumns, context: UserCtx) -> RoleColumns:
        """
        Assign a user to a role. Idempotent operation.

        When the user has its ``roles`` loaded they are loaded again, and gain the role as the session holds it: a role
        whose ``permissions`` are not loaded leaves ``user.permissions`` raising until they are.
        """
        # Check if association already exists
        stmt = select(UserRole).where(
            UserRole.role_id == role.id,
            UserRole.user_id == user.id,
        )
        existing = (await context.session.scalars(stmt)).one_or_none()

        if existing is None:
            # Create new user-role association, unless another transaction has made it since
            user_role = UserRole(
                role_id=role.id,
                user_id=user.id,
                creator_user_id=context.user.id,
            )
            with suppress(DuplicatedEntityError):
                async with refuse_duplicate(context.session, UserRole):
                    context.session.add(user_role)
            await reload_loaded(context.session, user, "roles")

        return await self._reload_role(role, context)

    async def remove_user(self, *, role: RoleColumns, user: UserColumns, context: UserCtx) -> RoleColumns:
        """Remove a user from a role. Idempotent operation."""
        # Find and remove the association
        stmt = select(UserRole).where(
            UserRole.role_id == role.id,
            UserRole.user_id == user.id,
        )
        association = (await context.session.scalars(stmt)).one_or_none()

        if association is not None:
            await context.session.delete(association)
            await context.session.flush()
            await reload_loaded(context.session, user, "roles")

        return await self._reload_role(role, context)

    async def remove_all_permissions(self, *, role: RoleColumns, context: UserCtx) -> RoleColumns:
        """Remove all permission associations from a role."""
        # Remove all role-permission associations for this role
        stmt = select(RolePermission).where(RolePermission.role_id == role.id)
        permission_associations = (await context.session.scalars(stmt)).all()
        removed_permission_ids = {role_permission.permission_id for role_permission in permission_associations}
        for role_permission in permission_associations:
            await context.session.delete(role_permission)
        await context.session.flush()
        for obj in list(context.session.identity_map.values()):
            if isinstance(obj, declared.Permission) and inspect(obj).identity[0] in removed_permission_ids:
                await reload_loaded(context.session, obj, "roles")
        return await self._reload_role(role, context)


_part = Part("crud_roles", kind=CRUDRoles, make=CRUDRoles)
PARTS[_part.name] = _part

crud_roles = handle_of(_part)


def use_crud_roles[C: CRUDRoles](own: C) -> C:
    """
    Let kwik use `own` for roles, and return `crud_roles` with the type of `own`.

    An application calls it once, beside its models, as `use_crud_users`.

    Raises:
        TypeError: If `own` is no instance of `CRUDRoles`
        RuntimeError: If it was called already, or if kwik has used its own object

    """
    _part.use(own)
    return cast("C", crud_roles)


__all__ = ["CRUDRoles", "crud_roles", "use_crud_roles"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, in_3_0={"CRUDRole": "kwik.crud.CRUDRoles"})
