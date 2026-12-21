"""
CRUD operations for users database entities.

Every operation that touches the database is a coroutine; password hashing and checking run in a worker thread, so
the event loop stays free. The permission and role checks take a context and query through its session, so they work
whatever the user object has loaded, and on a user detached from any session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from sqlalchemy import distinct, func, select
from sqlalchemy.orm import undefer

from kwik._security_core import burn_password_check_async, check_password, hash_password
from kwik.exceptions import AuthenticationFailedError, InactiveUserError, UserNotFoundError
from kwik.models import Permission, Role, RolePermission, User, UserRole
from kwik.schemas import UserPasswordChange, UserProfileUpdate, UserRegistration

from .autocrud import AutoCRUD
from .context import MaybeUserCtx

if TYPE_CHECKING:
    from collections.abc import Sequence


class _CRUDUsers(AutoCRUD[MaybeUserCtx, User, UserRegistration, UserProfileUpdate, int]):
    """CRUD operations for users with authentication and authorization support."""

    # Expose only safe/public fields for list filtering/sorting
    list_allowed_fields: ClassVar[set[str]] = {"id", "name", "surname", "email", "is_active"}

    async def get_by_email(self, *, email: str, context: MaybeUserCtx) -> User | None:
        """Get user by email address."""
        stmt = select(User).where(User.email == email)
        return (await context.session.execute(stmt)).scalar_one_or_none()

    async def create(self, *, obj_in: UserRegistration, context: MaybeUserCtx) -> User:
        """
        Create new user with hashed password, flush it, and return it reloaded with ``select_options``.

        This method overrides the superclass to ensure that the user's password
        is securely hashed before being stored in the database. The base class
        does not handle password hashing, so this override is necessary for
        proper security.
        """
        db_obj = User(
            name=obj_in.name,
            surname=obj_in.surname,
            email=obj_in.email,
            is_active=obj_in.is_active,
            hashed_password=await hash_password(obj_in.password),
        )
        context.session.add(db_obj)
        await context.session.flush()

        return await self._reload(db_obj, context)

    async def create_if_not_exist(
        self,
        *,
        obj_in: UserRegistration,
        context: MaybeUserCtx,
        filters: dict[str, str],
        raise_on_error: bool = False,  # noqa: ARG002
    ) -> User:
        """Create user if it doesn't exist based on filters, otherwise return existing user."""
        stmt = select(User)
        for key, value in filters.items():
            stmt = stmt.where(getattr(User, key) == value)

        obj_db = (await context.session.execute(stmt)).scalar_one_or_none()
        if obj_db is None:
            obj_db = await self.create(obj_in=obj_in, context=context)
        return obj_db

    async def authenticate(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """
        Authenticate a user with email and password.

        An inactive account gets the wrong-password error, so the answer does not reveal
        whether the account exists or is deactivated. An unknown email spends the time of a
        password check too, so the response time does not reveal it either.
        """
        user = await self.get_by_email(email=email, context=context)

        if user is None:
            await burn_password_check_async(password)
            raise AuthenticationFailedError

        # Check the password is correct and the account is active
        if not await check_password(password, user.hashed_password) or not user.is_active:
            raise AuthenticationFailedError

        return user

    async def change_password(self, *, user_id: int, obj_in: UserPasswordChange, context: MaybeUserCtx) -> User:
        """Change user password after validating old password."""
        user_db = await self.get(entity_id=user_id, context=context)

        if not user_db:
            raise UserNotFoundError

        # Raises AuthenticationFailedError when the old password is wrong
        await self.authenticate(email=user_db.email, password=obj_in.old_password, context=context)

        user_db.hashed_password = await hash_password(obj_in.new_password)

        return user_db

    async def reset_password(self, *, email: str, password: str, context: MaybeUserCtx) -> User:
        """Reset user password by email."""
        user_db = await self.get_by_email(email=email, context=context)

        if user_db is None:
            raise UserNotFoundError

        self.is_active(user_db)

        user_db.hashed_password = await hash_password(password)
        context.session.add(user_db)
        await context.session.flush()

        return user_db

    async def admin_reset_password(self, *, user_id: int, password: str, context: MaybeUserCtx) -> User:
        """Reset user password by user ID (admin operation, no old password required)."""
        user_db = await self.get(entity_id=user_id, context=context)

        if user_db is None:
            raise UserNotFoundError

        self.is_active(user_db)

        user_db.hashed_password = await hash_password(password)
        context.session.add(user_db)
        await context.session.flush()

        return user_db

    @staticmethod
    def is_active(user: User) -> User:
        """Check if user is active, raise exception if not."""
        if not user.is_active:
            raise InactiveUserError
        return user

    async def has_permissions(self, *, user: User, permissions: Sequence[str], context: MaybeUserCtx) -> bool:
        """
        Check if the user has all the permissions provided, through active roles.

        A deactivated role is held by no one, so its permissions do not count. Runs a single aggregate query over the
        users_roles/roles_permissions association tables through the context's session, whatever the user object has
        loaded and whichever session, if any, it belongs to. No permissions asked: no query, and the answer is True.
        """
        if not permissions:
            return True

        required = set(permissions)
        stmt = (
            select(func.count(distinct(Permission.name)))
            .select_from(Permission)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(UserRole, UserRole.role_id == RolePermission.role_id)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.user_id == user.id, Role.is_active.is_(True), Permission.name.in_(required))
        )
        matched = (await context.session.execute(stmt)).scalar_one()
        return matched == len(required)

    async def has_roles(self, *, user: User, roles: Sequence[str], context: MaybeUserCtx) -> bool:
        """Check if the user holds all the roles provided; inactive roles are held by no one."""
        user_role_names = {role.name for role in await self.get_roles(user=user, context=context)}
        return all(role in user_role_names for role in roles)

    async def get_permissions(self, *, user: User, context: MaybeUserCtx) -> list[Permission]:
        """
        Get all permissions given to the user through active roles.

        One query: the permissions of each active role the user holds, role by role in assignment order, so a
        permission two roles grant appears once for each.
        """
        stmt = (
            select(Permission)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(UserRole, UserRole.role_id == RolePermission.role_id)
            .join(Role, Role.id == UserRole.role_id)
            .where(UserRole.user_id == user.id, Role.is_active.is_(True))
            .order_by(UserRole.id, RolePermission.id)
        )
        return list((await context.session.scalars(stmt)).all())

    async def get_roles(self, *, user: User, context: MaybeUserCtx) -> list[Role]:
        """
        Get the roles the user holds: the active roles assigned to them, in assignment order.

        One query, which also loads each role's deferred ``user_count``, so the roles serialize as role profiles.
        A deactivated role is held by no one. ``user.roles`` stays the raw
        assignment list, for screens that manage assignments.
        """
        stmt = (
            select(Role)
            .join(UserRole, UserRole.role_id == Role.id)
            .where(UserRole.user_id == user.id, Role.is_active.is_(True))
            .order_by(UserRole.id)
            .options(undefer(Role.user_count))
        )
        return list((await context.session.scalars(stmt)).all())


crud_users = _CRUDUsers()

__all__ = ["crud_users"]
