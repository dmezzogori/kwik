"""
Explicit-loading helpers the CRUD classes share.

`roles_with_user_count` reads roles with their current ``user_count``. The count is a deferred column property, and a
select that undefers it does not overwrite the value a role the session already holds has loaded; with
``populate_existing`` it would, but that also unloads the collections the role has loaded. So the count is selected
next to each role, in the same statement, and set on the role as loaded.

`reload_loaded` loads a relationship again after a change to the rows behind it, only when it is loaded.

`options_of` gives the ``select_options`` of the class for the rows that another one reads: `crud_roles` lists users,
and `crud_users` roles. They are asked for at each read, since a test may replace the object.
"""

from typing import TYPE_CHECKING

from sqlalchemy import inspect
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.orm.attributes import set_committed_value

from kwik._parts import PARTS
from kwik.models._registry import declared

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.models import RoleColumns
    from kwik.models.base import Base

__all__ = ["one_or_none", "options_of", "reload_loaded", "roles_with_user_count"]

_USER_COUNT = "user_count"


def one_or_none[T](objects: Sequence[T]) -> T | None:
    """
    Return the only object of `objects`, or None when there is none.

    Raises:
        MultipleResultsFound: If there is more than one, as ``Result.one_or_none`` does.

    """
    if len(objects) > 1:
        msg = "Multiple rows were found when one or none was required"
        raise MultipleResultsFound(msg)
    return objects[0] if objects else None


def options_of(part: str) -> tuple[ExecutableOption, ...]:
    """Return the ``select_options`` of the object that is in use as `part`, as ``"crud_roles"``."""
    return PARTS[part].current().select_options


async def roles_with_user_count[R: RoleColumns](session: AsyncSession, statement: Select[R]) -> list[R]:
    """
    Run `statement`, a select of roles, and return each role once, with its current ``user_count`` loaded.

    One statement: the count is selected next to each role. A role the session already holds gets the current count,
    and keeps everything else it has loaded as it was.
    """
    rows = (await session.execute(statement.add_columns(declared.Role.user_count))).unique().all()
    for role, user_count in rows:
        set_committed_value(role, _USER_COUNT, user_count)
    return [role for role, _ in rows]


async def reload_loaded(session: AsyncSession, instance: Base, attribute: str) -> None:
    """Load `attribute` of `instance` again when the session holds the instance with the attribute loaded."""
    if instance in session and attribute not in inspect(instance).unloaded:
        await session.refresh(instance, [attribute])
