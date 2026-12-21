"""
CRUD operations for roles database entities.

Every operation that touches the database is a coroutine, and nothing is loaded implicitly. The users and the
permissions of a role are read with `get_users_with` and `get_permissions_assigned_to`, which query through the
context's session. An operation that adds or removes a role's users or permissions returns the role reloaded with
``select_options``, so its ``user_count`` is current, and loads again every collection of the role, users and
permissions involved that the session holds loaded, so none of them is left stale; a collection that is not loaded
stays unloaded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from sqlalchemy import inspect, or_, select
from sqlalchemy.orm import undefer

from kwik.models import Permission, Role, RolePermission, User, UserRole
from kwik.schemas import RoleDefinition, RoleUpdate

from .autocrud import AutoCRUD
from .context import UserCtx

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.models.base import Base

# The collections of a role that an assignment or a removal can leave stale.
_ROLE_COLLECTIONS = ("users", "permissions")


async def _reload_loaded(session: AsyncSession, instance: Base, attribute: str) -> None:
    """Load `attribute` of `instance` again when the session holds the instance with the attribute loaded."""
    if instance in session and attribute not in inspect(instance).unloaded:
        await session.refresh(instance, [attribute])


class CRUDRole(AutoCRUD[UserCtx, Role, RoleDefinition, RoleUpdate, int]):
    """CRUD operations for roles with user and permission management."""

    # Expose only safe/public fields for list filtering/sorting
    list_allowed_fields: ClassVar[set[str]] = {"id", "name", "is_active"}

    # Role reads serialize ``RoleProfile.user_count``; the column property is
    # deferred at the model level, so undefer it on the CRUD read paths.
    select_options: ClassVar[tuple[ExecutableOption, ...]] = (undefer(Role.user_count),)

    async def _reload_role(self, role: Role, context: UserCtx) -> Role:
        """
        Return `role` reloaded with ``select_options``, and with the collections it had loaded loaded again.

        The reload refreshes the role's columns, ``user_count`` included, and unloads its collections; the ones it had
        loaded are then refreshed, which leaves the users and permissions they hold as they were. The collections the
        role had not loaded stay unloaded.
        """
        loaded = [name for name in _ROLE_COLLECTIONS if name not in inspect(role).unloaded]
        reloaded = await self._reload(role, context)
        if loaded:
            await context.session.refresh(reloaded, loaded)
        return reloaded

    async def get_by_name(self, *, name: str, context: UserCtx) -> Role | None:
        """Get role by name, with ``select_options`` loaded."""
        stmt = select(Role).where(Role.name == name).options(*self.select_options)
        return (await context.session.scalars(stmt)).unique().one_or_none()

    async def get_users_with(self, *, role: Role, context: UserCtx) -> list[User]:
        """Get all users associated with a specific role, in assignment order, in one query."""
        stmt = (
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .where(UserRole.role_id == role.id)
            .order_by(UserRole.id)
        )
        return list((await context.session.scalars(stmt)).all())

    async def get_users_without(self, *, role_id: int, context: UserCtx) -> list[User]:
        """Get all users not involved in the given role, including users with no role."""
        stmt = (
            select(User)
            .outerjoin(UserRole, User.id == UserRole.user_id)
            .where(or_(UserRole.role_id.is_(None), UserRole.role_id != role_id))
        )
        return list((await context.session.scalars(stmt)).all())

    async def get_permissions_assigned_to(self, *, role: Role, context: UserCtx) -> list[Permission]:
        """Get all permissions assigned to a specific role, in assignment order, in one query."""
        stmt = (
            select(Permission)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id == role.id)
            .order_by(RolePermission.id)
        )
        return list((await context.session.scalars(stmt)).all())

    async def get_permissions_assignable_to(self, *, role: Role, context: UserCtx) -> list[Permission]:
        """Get all permissions not assigned to the specified role."""
        # Get all permissions that are NOT assigned to this specific role
        assigned_permission_ids = select(RolePermission.permission_id).where(RolePermission.role_id == role.id)
        stmt = select(Permission).where(Permission.id.not_in(assigned_permission_ids))
        return list((await context.session.scalars(stmt)).all())

    async def remove_all_users(self, *, role: Role, context: UserCtx) -> Role:
        """Remove all user associated with the role."""
        # Remove all user-role associations for this role
        stmt = select(UserRole).where(UserRole.role_id == role.id)
        user_role_associations = (await context.session.scalars(stmt)).all()
        removed_user_ids = {user_role_db.user_id for user_role_db in user_role_associations}
        for user_role_db in user_role_associations:
            await context.session.delete(user_role_db)
        await context.session.flush()
        for obj in list(context.session.identity_map.values()):
            if isinstance(obj, User) and inspect(obj).identity[0] in removed_user_ids:
                await _reload_loaded(context.session, obj, "roles")
        return await self._reload_role(role, context)

    async def assign_permission(self, *, role: Role, permission: Permission, context: UserCtx) -> Role:
        """Assign a permission to a role. Idempotent operation."""
        # Check if association already exists
        stmt = select(RolePermission).where(
            RolePermission.role_id == role.id,
            RolePermission.permission_id == permission.id,
        )
        existing = (await context.session.scalars(stmt)).one_or_none()

        if existing is None:
            # Create new role-permission association
            role_permission = RolePermission(
                role_id=role.id,
                permission_id=permission.id,
                creator_user_id=context.user.id,
            )
            context.session.add(role_permission)
            await context.session.flush()
            await _reload_loaded(context.session, permission, "roles")

        return await self._reload_role(role, context)

    async def remove_permission(self, *, role: Role, permission: Permission, context: UserCtx) -> Role:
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
            await _reload_loaded(context.session, permission, "roles")

        return await self._reload_role(role, context)

    async def assign_user(self, *, role: Role, user: User, context: UserCtx) -> Role:
        """Assign a user to a role. Idempotent operation."""
        # Check if association already exists
        stmt = select(UserRole).where(
            UserRole.role_id == role.id,
            UserRole.user_id == user.id,
        )
        existing = (await context.session.scalars(stmt)).one_or_none()

        if existing is None:
            # Create new user-role association
            user_role = UserRole(
                role_id=role.id,
                user_id=user.id,
                creator_user_id=context.user.id,
            )
            context.session.add(user_role)
            await context.session.flush()
            await _reload_loaded(context.session, user, "roles")

        return await self._reload_role(role, context)

    async def remove_user(self, *, role: Role, user: User, context: UserCtx) -> Role:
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
            await _reload_loaded(context.session, user, "roles")

        return await self._reload_role(role, context)

    async def remove_all_permissions(self, *, role: Role, context: UserCtx) -> Role:
        """Remove all permission associations from a role."""
        # Remove all role-permission associations for this role
        stmt = select(RolePermission).where(RolePermission.role_id == role.id)
        permission_associations = (await context.session.scalars(stmt)).all()
        removed_permission_ids = {role_permission.permission_id for role_permission in permission_associations}
        for role_permission in permission_associations:
            await context.session.delete(role_permission)
        await context.session.flush()
        for obj in list(context.session.identity_map.values()):
            if isinstance(obj, Permission) and inspect(obj).identity[0] in removed_permission_ids:
                await _reload_loaded(context.session, obj, "roles")
        return await self._reload_role(role, context)


crud_roles = CRUDRole()

__all__ = ["crud_roles"]
