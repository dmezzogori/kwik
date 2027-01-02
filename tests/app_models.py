"""
The classes for kwik's tables that the suite runs with, from which every test imports them.

They are kwik's plain ones, or with `KWIK_TEST_MODELS=own` those of an application: under names of their own, each with
a column more, the user with a relationship, and the user, the role and the permission with a `query_expression`, the
role with a second one that has a default. So whatever holds for the one has to hold for the other. A test run that a
test starts in a process of its own has `kwik.models.plain`, unless it imports this module.
"""

import os
from typing import TYPE_CHECKING, Final

# Whether the suite runs with the classes of an application.
OWN_MODELS: Final = os.environ.get("KWIK_TEST_MODELS") == "own"

if TYPE_CHECKING or not OWN_MODELS:
    from kwik.models.plain import ApiKey, Permission, Role, User
else:
    from sqlalchemy import ForeignKey, false
    from sqlalchemy.orm import Mapped, mapped_column, query_expression, relationship

    from kwik.models import ApiKeyColumns, Base, PermissionColumns, RoleColumns, UserColumns

    class Department(Base):
        """A department of the application, to which its users belong."""

        __tablename__ = "kwik_test_department"

        id: Mapped[int] = mapped_column(primary_key=True)
        name: Mapped[str]

    class Account(UserColumns, Base):
        """The application's user."""

        __tablename__ = "users"

        company: Mapped[str] = mapped_column(server_default="none")
        works_in_id: Mapped[int | None] = mapped_column(ForeignKey(Department.id))
        department: Mapped[Department | None] = relationship(lazy="raise")
        suspended: Mapped[bool | None] = query_expression()

    class Group(RoleColumns, Base):
        """The application's role."""

        __tablename__ = "roles"

        label: Mapped[str] = mapped_column(server_default="none")
        suspended: Mapped[bool | None] = query_expression()
        flagged: Mapped[bool | None] = query_expression(default_expr=false())

    class Right(PermissionColumns, Base):
        """The application's permission."""

        __tablename__ = "permissions"

        label: Mapped[str] = mapped_column(server_default="none")
        suspended: Mapped[bool | None] = query_expression()

    class Key(ApiKeyColumns, Base):
        """The application's API key."""

        __tablename__ = "api_keys"

        note: Mapped[str] = mapped_column(server_default="none")

    User, Role, Permission, ApiKey = Account, Group, Right, Key

__all__ = ["OWN_MODELS", "ApiKey", "Permission", "Role", "User"]
