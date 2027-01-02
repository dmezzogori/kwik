"""
CRUD operations for roles database entities.

Every operation that touches the database is a coroutine, and nothing is loaded implicitly. The users and the
permissions of a role are read with `get_users_with` and `get_permissions_assigned_to`, which query through the
context's session. Every read that returns roles gives each its current ``user_count`` with the same statement, even
for a role the session already holds, without unloading what else it has loaded. An operation that adds or removes a
role's users or permissions returns the role reloaded, and loads again every collection of the role, users and
permissions involved that the session holds loaded, so none of them is left stale; a collection that is not loaded
stays unloaded. `update` unloads the collections of its role that ``select_options`` do not name, and leaves the users
and permissions in them as they are.

Names are unique, and so are assignments. `create` and `update` raise ``DuplicatedEntityError`` for a name that another
role has, and an assignment that exists already is left as it is, also when another transaction makes it at the same
time. In both cases the transaction of the context can go on.

The schemas write a name in lower case and without spaces around it. `create_if_not_exist` and `get_by_name` look for a
name as it was given, and then as the schemas write it.
"""

from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

from sqlalchemy import inspect, literal, select

from kwik._parts import PARTS, Part, handle_of
from kwik._removed_names import removed_names
from kwik.exceptions import DuplicatedEntityError
from kwik.models import RoleColumns, RolePermission, UserRole
from kwik.models._registry import declared, refuse_other_model
from kwik.schemas import RoleDefinition, RoleUpdate

from ._duplicates import refuse_duplicate
from ._loading import (
    criteria_count_in_relationships,
    criteria_of,
    one_or_none,
    options_of,
    reload_loaded,
    roles_with_user_count,
)
from ._names import by_each_spelling
from ._query import is_out_of_range
from ._values import values_from
from .autocrud import READS_AND_DELETION, AutoCRUD
from .context import UserCtx

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from pydantic import BaseModel
    from sqlalchemy import Select
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.models import PermissionColumns, UserColumns

# The collections of a role that an assignment or a removal can leave stale.
_ROLE_COLLECTIONS = ("users", "permissions")


class CRUDRoles[R: RoleColumns = RoleColumns](AutoCRUD[UserCtx, R, RoleDefinition, RoleUpdate, int]):
    """CRUD operations for roles with user and permission management."""

    # Expose only safe/public fields for list filtering/sorting
    list_allowed_fields: ClassVar[set[str]] = {"id", "name", "is_active"}

    # The routes of kwik call `delete` with options, for a profile that shows a relationship.
    _takes_options: ClassVar[Mapping[str, str]] = READS_AND_DELETION

    # Role reads serialize ``RoleProfile.user_count``, a column property deferred at the model level. Every select of
    # roles the class runs goes through `_all`, which selects the current count next to each role, so no
    # ``select_options`` are needed for it.

    async def _all(self, statement: Select[R], context: UserCtx) -> list[R]:
        """Run `statement`, a select of roles, and return each role once, with its current ``user_count`` loaded."""
        return await roles_with_user_count(context.session, statement)

    async def _get(
        self, entity_id: int, context: UserCtx, options: Sequence[ExecutableOption] | None = None
    ) -> R | None:
        """
        Read the role with ID `entity_id`, with its current ``user_count`` loaded, in one query.

        `get` reads through it. The role is selected even when the session holds it, so the count is current; what
        else it has loaded stays as it was. ``options`` apply to the select, or else ``select_options``.
        """
        if is_out_of_range(entity_id, self.model.id.type):
            return None
        statement = (
            select(self.model)
            .where(self.model.id == literal(entity_id, self.model.id.type))
            .options(*self._with_criteria(options))
        )
        return one_or_none(await self._all(statement, context))

    def _filters_to_try(self, filters: dict[str, str]) -> list[dict[str, str]]:
        """Look for a name as it was given, and then as the schemas write it."""
        return by_each_spelling(filters)

    async def _reload_role(self, role: R, context: UserCtx) -> R:
        """
        Return `role` reloaded, and with the collections it had loaded loaded again.

        The reload reads the role's columns and its ``user_count`` again, and unloads the collections that
        ``select_options`` do not name; the ones it had loaded are then refreshed. Both leave the users and permissions
        they hold as they were. A collection that the role had not loaded stays unloaded, unless the options name it.
        """
        loaded = [name for name in _ROLE_COLLECTIONS if name not in inspect(role).unloaded]
        reloaded = await self._reload(role, context)
        if loaded:
            with criteria_count_in_relationships(context.session, criteria_of(self.select_options)):
                await context.session.refresh(reloaded, loaded)
        return reloaded

    def _values_of_schema(self, obj_in: BaseModel, *, exclude_unset: bool) -> dict[str, Any]:
        """Take the columns that the schema declares, and nothing else that is in its dump."""
        return values_from(obj_in, self.model, exclude_unset=exclude_unset)

    async def create(self, *, obj_in: RoleDefinition, context: UserCtx) -> R:
        """
        Create a role as `AutoCRUD.create` does, with the columns that the schema declares.

        Raises:
            DuplicatedEntityError: If a role of the name exists
            TypeError: If the schema declares a field for the key or an audit column, or for a synonym or a hybrid
                property that would write a column

        """
        async with refuse_duplicate(context.session, self.model):
            return await super().create(obj_in=obj_in, context=context)

    async def update(self, *, entity_id: int, obj_in: RoleUpdate, context: UserCtx) -> R:
        """
        Update a role as `AutoCRUD.update` does, with the columns that the schema declares.

        Raises:
            EntityNotFoundError: If the role does not exist
            DuplicatedEntityError: If another role has the new name
            TypeError: As `create`

        """
        async with refuse_duplicate(context.session, self.model):
            return await super().update(entity_id=entity_id, obj_in=obj_in, context=context)

    async def get_by_name(self, *, name: str, context: UserCtx) -> R | None:
        """Get role by name, written as in the database or as for `create`, with its current ``user_count`` loaded."""
        return await self._find_by_filters({"name": name}, context)

    async def get_users_with(self, *, role: R, context: UserCtx) -> list[UserColumns]:
        """
        Get all users associated with a specific role, in assignment order, in one query.

        They come with the options of `crud_users` for lists, each of which may send another one.
        """
        stmt = (
            select(declared.User)
            .join(UserRole, UserRole.user_id == declared.User.id)
            .where(UserRole.role_id == role.id)
            .order_by(UserRole.id)
            .options(*options_of("crud_users"))
        )
        return list((await context.session.scalars(stmt)).unique().all())

    async def get_users_without(self, *, role_id: int, context: UserCtx) -> list[UserColumns]:
        """
        Get all users not involved in the given role, each once, including users with no role.

        Nobody is involved in a role that does not exist, so then they are all users. They come with the
        options of `crud_users` for lists.
        """
        stmt = select(declared.User).options(*options_of("crud_users"))
        if not is_out_of_range(role_id, UserRole.role_id.type):
            involved = select(UserRole.user_id).where(UserRole.role_id == role_id)
            stmt = stmt.where(declared.User.id.not_in(involved))
        return list((await context.session.scalars(stmt)).unique().all())

    @staticmethod
    def _permissions_of(role: RoleColumns) -> Select[PermissionColumns]:
        """Return the select of the permissions of a role, in assignment order."""
        return (
            select(declared.Permission)
            .join(RolePermission, RolePermission.permission_id == declared.Permission.id)
            .where(RolePermission.role_id == role.id)
            .order_by(RolePermission.id)
        )

    async def get_permissions_assigned_to(self, *, role: R, context: UserCtx) -> list[PermissionColumns]:
        """
        Get all permissions assigned to a specific role, in assignment order, in one query.

        They come with the options of `crud_permissions` for lists, each of which may send another one.
        """
        stmt = self._permissions_of(role).options(*options_of("crud_permissions"))
        return list((await context.session.scalars(stmt)).unique().all())

    def _has_a_rule_of_its_own(self) -> bool:
        """
        Return whether an application has replaced `get_permissions_assigned_to`.

        Such a method may give a permission that no row says, by something of the role. So the routes that ask it look
        the role up with the `select_options`.
        """
        return getattr(self.get_permissions_assigned_to, "__func__", None) is not _KWIKS_OWN

    async def _names_granted_by(self, *, role: R, context: UserCtx) -> set[str]:
        """
        Return the names of the permissions that the role grants, for what kwik decides by them.

        An override of `get_permissions_assigned_to` counts, and so does every permission that the role has stored.
        The options of `crud_permissions` may leave rows out of the answer, as a ``with_loader_criteria`` or an inner
        join does, and so may an override, as one that passes over a relationship that is not loaded. The role grants
        these all the same.
        """
        granted = list(await self.get_permissions_assigned_to(role=role, context=context))
        if self._has_a_rule_of_its_own() or options_of("crud_permissions"):
            granted.extend((await context.session.scalars(self._permissions_of(role))).unique().all())
        return {permission.name for permission in granted}

    async def get_permissions_assignable_to(self, *, role: R, context: UserCtx) -> list[PermissionColumns]:
        """Get all permissions not assigned to the specified role, with the options of `crud_permissions` for lists."""
        # Get all permissions that are NOT assigned to this specific role
        assigned_permission_ids = select(RolePermission.permission_id).where(RolePermission.role_id == role.id)
        stmt = (
            select(declared.Permission)
            .where(declared.Permission.id.not_in(assigned_permission_ids))
            .options(*options_of("crud_permissions"))
        )
        return list((await context.session.scalars(stmt)).unique().all())

    async def remove_all_users(self, *, role: R, context: UserCtx) -> R:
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

    async def assign_permission(self, *, role: R, permission: PermissionColumns, context: UserCtx) -> R:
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

    async def remove_permission(self, *, role: R, permission: PermissionColumns, context: UserCtx) -> R:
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

    async def assign_user(self, *, role: R, user: UserColumns, context: UserCtx) -> R:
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

    async def remove_user(self, *, role: R, user: UserColumns, context: UserCtx) -> R:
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

    async def remove_all_permissions(self, *, role: R, context: UserCtx) -> R:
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


# As it is here: a function that somebody assigns to the class later is not kwik's own.
_KWIKS_OWN: Final = vars(CRUDRoles)["get_permissions_assigned_to"]

_part = Part[CRUDRoles]("crud_roles", kind=CRUDRoles, make=CRUDRoles, check=partial(refuse_other_model, "roles"))
PARTS[_part.name] = _part

crud_roles = handle_of(_part)


def use_crud_roles[C: CRUDRoles[Any]](own: C) -> C:
    """
    Let kwik use `own` for roles, and return `crud_roles` with the type of `own`.

    An application calls it once, beside its models, as `use_crud_users`.

    Raises:
        TypeError: If `own` is no instance of `CRUDRoles`, or if its class is for another one than the application's
            ``Role``
        ModelNotDeclaredError: If the application has no class for the table ``roles``
        RuntimeError: If it was called already, or if kwik has used its own object

    """
    _part.use(own)
    return cast("C", crud_roles)


__all__ = ["CRUDRoles", "crud_roles", "use_crud_roles"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(__name__, in_3_0={"CRUDRole": "kwik.crud.CRUDRoles"})
