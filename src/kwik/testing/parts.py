"""Replaces the parts of kwik that an application gives, for the length of a block of a test."""

from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING

from kwik._parts import PARTS

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import Any

    from kwik.crud import CRUDApiKeys, CRUDPermissions, CRUDRoles, CRUDUsers


@contextmanager
def using(
    *,
    crud_users: CRUDUsers[Any] | None = None,
    crud_roles: CRUDRoles[Any] | None = None,
    crud_permissions: CRUDPermissions[Any] | None = None,
    crud_api_keys: CRUDApiKeys[Any] | None = None,
) -> Generator[None]:
    """
    Let kwik use other objects while the block runs, in place of its own or of those that the application has given.

    It counts for the whole process: for every thread, and for whoever has imported `crud_users` or has what
    `use_crud_users` returned. To patch a method in the block, patch the object that you give, and not `crud_users`:
    pytest takes a patch back after the block, when `crud_users` hands on to another object, and then fails or leaves
    a method of yours there.

    Example:
        with using(crud_users=AppUsers()):
            response = await client.get("/api/v1/users/me")

    Raises:
        TypeError: If an object is no instance of the class that kwik has for it; nothing is replaced then

    """
    given = {
        "crud_users": crud_users,
        "crud_roles": crud_roles,
        "crud_permissions": crud_permissions,
        "crud_api_keys": crud_api_keys,
    }
    with ExitStack() as blocks:
        for name, other in given.items():
            if other is not None:
                blocks.enter_context(PARTS[name].replaced(other))
        yield
