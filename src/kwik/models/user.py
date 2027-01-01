"""
The columns of kwik's tables for users, roles and permissions, and the two associations between them.

An application declares a class for each of the three from `UserColumns`, `RoleColumns` and `PermissionColumns`, or
imports kwik's plain ones: ``from kwik.models.plain import Permission, Role, User``. `UserRole` and `RolePermission`
stay kwik's, and are mapped when the third of the classes is there, so that an application that uses none of these
tables has none of them in its metadata.

The relationships between users, roles and permissions are mapped with ``lazy="raise"``: one that was not loaded raises
``InvalidRequestError`` when it is read, instead of running a query of its own. Load what you read with the query, as in
``select(User).options(selectinload(User.roles).selectinload(Role.permissions))``, which also fills a user that the
session already holds. ``await session.refresh(user, ["roles"])`` loads the roles without their permissions, so
``user.permissions`` still raises after it. ``crud_users.get_permissions`` and ``crud_users.get_roles`` run a query and
need nothing loaded; they go by the active roles only, while ``user.roles`` has the inactive ones too.

An update through CRUD unloads the relationships of the updated object that its ``select_options`` do not name, and none
of another object: see ``AutoCRUD.update``.

The relationships are also ``viewonly``: a change to one of them is not saved. ``crud_roles`` assigns and removes.

The names of roles and permissions are unique, by the indexes ``ix_roles_name`` and ``ix_permissions_name``, and so is
the pair of each association, by ``uq_users_roles_user_id_role_id`` and ``uq_roles_permissions_role_id_permission_id``.
"""

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, ForeignKey, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, column_property, declared_attr, mapped_column, relationship

from kwik._removed_names import removed_names

from ._registry import noted, on_complete
from .base import Base, KwikTable
from .mixins import RecordInfoMixin


class UserColumns(KwikTable):
    """The columns of user accounts, with authentication and authorization, for a model with the table ``users``."""

    __kwik_table__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, index=True, nullable=False)
    surname: Mapped[str] = mapped_column(String, index=True, nullable=False)
    email: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    # None for an account without a password: its user signs in by another way, or has not set one yet.
    hashed_password: Mapped[str | None] = mapped_column(String)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Both joins, since the association has three foreign keys to `users`.
    @declared_attr
    def roles(cls) -> Mapped[list[RoleColumns]]:  # noqa: N805 - as SQLAlchemy calls it
        """Return the relationship to the roles that are assigned to the user, the inactive ones too."""
        return relationship(
            lambda: noted("roles"),
            secondary=lambda: UserRole.__table__,
            primaryjoin=lambda: noted("users").id == UserRole.user_id,
            secondaryjoin=lambda: UserRole.role_id == noted("roles").id,
            viewonly=True,
            lazy="raise",
        )

    # No `hybrid_property`: SQLAlchemy reads those of the class for a statement with a list of rows, and this one can be
    # read of a user only.
    @property
    def permissions(self) -> list[PermissionColumns]:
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


class RoleColumns(KwikTable, RecordInfoMixin):
    """The columns of roles, with record tracking, for a model with the table ``roles``."""

    __kwik_table__ = "roles"
    if TYPE_CHECKING:
        # `_map_associations` sets it, since it counts rows of `UserRole`.
        user_count: Mapped[int]

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    @declared_attr
    def users(cls) -> Mapped[list[UserColumns]]:  # noqa: N805 - as SQLAlchemy calls it
        """Return the relationship to the users who have the role."""
        return relationship(
            lambda: noted("users"),
            secondary=lambda: UserRole.__table__,
            primaryjoin=lambda: noted("roles").id == UserRole.role_id,
            secondaryjoin=lambda: UserRole.user_id == noted("users").id,
            viewonly=True,
            lazy="raise",
        )

    @declared_attr
    def permissions(cls) -> Mapped[list[PermissionColumns]]:  # noqa: N805 - as SQLAlchemy calls it
        """Return the relationship to the permissions that the role grants."""
        return relationship(
            lambda: noted("permissions"), secondary=lambda: RolePermission.__table__, viewonly=True, lazy="raise"
        )


class UserRole(Base, RecordInfoMixin):
    """Database model for user-role associations with record tracking."""

    __abstract__ = True  # until `_map_associations`
    __tablename__ = "users_roles"
    __table_args__ = (UniqueConstraint("user_id", "role_id", name="uq_users_roles_user_id_role_id"),)
    # Another transaction may remove the assignment first, and then the deletion finds no row, which is no mistake.
    __mapper_args__ = {"confirm_deleted_rows": False}  # noqa: RUF012 - as SQLAlchemy reads it

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False)


class PermissionColumns(KwikTable, RecordInfoMixin):
    """The columns of permissions, with record tracking, for a model with the table ``permissions``."""

    __kwik_table__ = "permissions"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)

    @declared_attr
    def roles(cls) -> Mapped[list[RoleColumns]]:  # noqa: N805 - as SQLAlchemy calls it
        """Return the relationship to the roles that grant the permission."""
        return relationship(
            lambda: noted("roles"), secondary=lambda: RolePermission.__table__, viewonly=True, lazy="raise"
        )


class RolePermission(Base, RecordInfoMixin):
    """Database model for role-permission associations with record tracking."""

    __abstract__ = True  # until `_map_associations`
    __tablename__ = "roles_permissions"
    __table_args__ = (UniqueConstraint("role_id", "permission_id", name="uq_roles_permissions_role_id_permission_id"),)
    # Another transaction may remove the assignment first, and then the deletion finds no row, which is no mistake.
    __mapper_args__ = {"confirm_deleted_rows": False}  # noqa: RUF012 - as SQLAlchemy reads it

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False)
    permission_id: Mapped[int] = mapped_column(ForeignKey("permissions.id"), nullable=False)


def _map_associations() -> None:
    """Map the two associations, and count the users of a role, when the classes that they need are there."""
    for association in (UserRole, RolePermission):
        del association.__abstract__
        Base.registry.map_declaratively(association)
    # ``deferred=True`` keeps the correlated count subquery out of every load of a role; what serializes ``user_count``
    # undefers it (see crud_roles).
    role = noted("roles")
    role.user_count = column_property(
        select(func.count(UserRole.id)).where(UserRole.role_id == role.id).correlate_except(UserRole).scalar_subquery(),
        deferred=True,
    )


on_complete(_map_associations)

__all__ = ["PermissionColumns", "RoleColumns", "RolePermission", "UserColumns", "UserRole"]

if not TYPE_CHECKING:
    __getattr__ = removed_names(
        __name__, in_3_0={name: f"kwik.models.plain.{name}" for name in ("Permission", "Role", "User")}
    )
