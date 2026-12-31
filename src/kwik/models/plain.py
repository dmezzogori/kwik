"""
kwik's own classes for its tables, without additions, for an application that has nothing to add.

Importing a name maps that class, and no other: ``from kwik.models.plain import Permission, Role`` leaves `User` to the
application. So a class is made when somebody asks for it, and is the same one from then on.
"""

from typing import TYPE_CHECKING

from .api_key import ApiKeyColumns
from .base import Base
from .user import PermissionColumns, RoleColumns, UserColumns

__all__ = ["ApiKey", "Permission", "Role", "User"]

if TYPE_CHECKING:

    class User(UserColumns, Base):
        """kwik's `UserColumns`, and nothing else."""

        __tablename__ = "users"

    class Role(RoleColumns, Base):
        """kwik's `RoleColumns`, and nothing else."""

        __tablename__ = "roles"

    class Permission(PermissionColumns, Base):
        """kwik's `PermissionColumns`, and nothing else."""

        __tablename__ = "permissions"

    class ApiKey(ApiKeyColumns, Base):
        """kwik's `ApiKeyColumns`, and nothing else."""

        __tablename__ = "api_keys"

else:
    from threading import RLock

    _COLUMNS = {"User": UserColumns, "Role": RoleColumns, "Permission": PermissionColumns, "ApiKey": ApiKeyColumns}
    # Two threads may ask for a class at the same time, and the second one that is made would be an error.
    _LOCK = RLock()

    def __getattr__(name: str) -> type[Base]:
        """Map the class of that name. Any other name is missing, and maps nothing: tools ask modules for many."""
        if name not in _COLUMNS:
            msg = f"module {__name__!r} has no attribute {name!r}"
            raise AttributeError(msg)
        with _LOCK:
            if name not in globals():
                columns = _COLUMNS[name]
                namespace = {
                    "__module__": __name__,
                    "__qualname__": name,
                    "__doc__": f"kwik's `{columns.__name__}`, and nothing else.",
                    "__tablename__": columns.__kwik_table__,
                }
                globals()[name] = type(name, (columns, Base), namespace)
            return globals()[name]
