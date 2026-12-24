"""
Database models for user management and permissions.

The relationships between users, roles and permissions are mapped with ``lazy="raise"``: one that was not loaded raises
``InvalidRequestError`` when it is read, instead of running a query of its own. Load what you read with the query, as in
``select(User).options(selectinload(User.roles).selectinload(Role.permissions))``, which also fills a user that the
session already holds. ``await session.refresh(user, ["roles"])`` loads the roles without their permissions, so
``user.permissions`` still raises after it. ``crud_users.get_permissions`` and ``crud_users.get_roles`` run a query and
need nothing loaded; they go by the active roles only, while ``user.roles`` has the inactive ones too.

An update through CRUD unloads the relationships that its ``select_options`` do not name: see ``AutoCRUD.update``.

The relationships are also ``viewonly``: a change to one of them is not saved. ``crud_roles`` assigns and removes.

The names of roles and permissions are unique, by the indexes ``ix_roles_name`` and ``ix_permissions_name``, and so is
the pair of each association, by ``uq_users_roles_user_id_role_id`` and ``uq_roles_permissions_role_id_permission_id``.
"""

from __future__ import annotations

from sqlalchemy import Boolean, ForeignKey, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from .base import Base
from .mixins import RecordInfoMixin


class User(Base):
    """Database model for user accounts with authentication and authorization."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, index=True, nullable=False)
    surname: Mapped[str] = mapped_column(String, index=True, nullable=False)
    email: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    roles: Mapped[list[Role]] = relationship(
        "Role",
        secondary="users_roles",
        primaryjoin="User.id==UserRole.user_id",
        secondaryjoin="UserRole.role_id==Role.id",
        viewonly=True,
        lazy="raise",
    )

    # No `hybrid_property`: SQLAlchemy reads those of the class for a statement with a list of rows, and this one can be
    # read of a user only.
    @property
    def permissions(self) -> list[Permission]:
        """
        Get all permissions for this user through their *active* roles.

        A deactivated role is held by no one, so it grants nothing. ``roles`` itself
        stays the raw assignment list, inactive roles included.

        It reads ``roles`` and the ``permissions`` of each active role, and raises when one of them is not loaded.
        """
        permissions = []
        for role in self.roles:
            if role.is_active:
                permissions.extend(role.permissions)
        return permissions


class Role(Base, RecordInfoMixin):
    """Database model for user roles with record tracking."""

    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    users: Mapped[list[User]] = relationship(
        "User",
        secondary="users_roles",
        primaryjoin="Role.id==UserRole.role_id",
        secondaryjoin="UserRole.user_id==User.id",
        viewonly=True,
        lazy="raise",
    )

    permissions: Mapped[list[Permission]] = relationship(
        "Permission",
        secondary="roles_permissions",
        viewonly=True,
        lazy="raise",
    )


class UserRole(Base, RecordInfoMixin):
    """Database model for user-role associations with record tracking."""

    __tablename__ = "users_roles"
    __table_args__ = (UniqueConstraint("user_id", "role_id", name="uq_users_roles_user_id_role_id"),)
    # Another transaction may remove the assignment first, and then the deletion finds no row, which is no mistake.
    __mapper_args__ = {"confirm_deleted_rows": False}  # noqa: RUF012 - as SQLAlchemy reads it

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False)


# Deferred column_property: must be defined after UserRole to avoid forward reference.
# ``deferred=True`` keeps the correlated count subquery out of every Role load;
# role reads that serialize ``user_count`` undefer it explicitly (see crud_roles).
Role.user_count = column_property(
    select(func.count(UserRole.id)).where(UserRole.role_id == Role.id).correlate_except(UserRole).scalar_subquery(),
    deferred=True,
)


class Permission(Base, RecordInfoMixin):
    """Database model for system permissions with record tracking."""

    __tablename__ = "permissions"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)

    roles: Mapped[list[Role]] = relationship(
        "Role",
        secondary="roles_permissions",
        viewonly=True,
        lazy="raise",
    )


class RolePermission(Base, RecordInfoMixin):
    """Database model for role-permission associations with record tracking."""

    __tablename__ = "roles_permissions"
    __table_args__ = (UniqueConstraint("role_id", "permission_id", name="uq_roles_permissions_role_id_permission_id"),)
    # Another transaction may remove the assignment first, and then the deletion finds no row, which is no mistake.
    __mapper_args__ = {"confirm_deleted_rows": False}  # noqa: RUF012 - as SQLAlchemy reads it

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False)
    permission_id: Mapped[int] = mapped_column(ForeignKey("permissions.id"), nullable=False)


__all__ = ["Permission", "Role", "RolePermission", "User", "UserRole"]
