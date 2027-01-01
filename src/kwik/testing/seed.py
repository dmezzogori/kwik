"""
The seeds that the testing fixtures share: `seed_admin_user`, which is that of `kwik.seed`, and `seed_regular_user`.

Both are coroutines on an ``AsyncSession`` and are idempotent: a user that exists is returned, not created again. Users
are created through ``crud_users``, so their passwords are hashed in a worker thread. Each seed returns its user loaded
with its roles and the roles' permissions.

`add_admin_role`, of `kwik.seed` too, gives the role of every admin of the tests: the seeded one, and those of the
factories and scenarios.
"""

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import selectinload, undefer

from kwik.crud import Context, crud_users
from kwik.crud._values import with_columns
from kwik.models._registry import declared
from kwik.schemas import UserRegistration
from kwik.seed import ADMIN_ROLE, add_admin_role, load_user, seed_admin_user

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.models import RoleColumns, UserColumns

__all__ = ["ADMIN_ROLE", "add_admin_role", "load_role", "load_user", "seed_admin_user", "seed_regular_user"]


async def load_role(session: AsyncSession, role_id: int) -> RoleColumns:
    """Load the role with its permissions and its user count, replacing whatever the session holds for it."""
    statement = (
        select(declared.Role)
        .where(declared.Role.id == role_id)
        .options(selectinload(declared.Role.permissions), undefer(declared.Role.user_count))
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(statement)).one()


async def seed_regular_user(
    *, session: AsyncSession, email: str, columns: Mapping[str, object] | None = None
) -> UserColumns:
    """
    Create an active regular user without roles, with the email ``email``. Idempotent.

    `columns` has the values for columns of the application, as `seed_admin_user` takes them; a user that exists keeps
    what it has.

    Raises:
        TypeError: If `columns` names a column that kwik has or sets, or what is no column of the class

    """
    registration = UserRegistration(
        name="regular",
        surname="user",
        email=email,
        password="regularpassword123",  # noqa: S106 - a test user's password
        is_active=True,
    )
    # Before anything is sent, and also when the user is there: a wrong name is refused at once.
    registration = with_columns(registration, declared.User, columns)
    regular_user = await crud_users.create_if_not_exist(
        obj_in=registration, context=Context(session=session, user=None), filters={"email": email}
    )
    return await load_user(session, regular_user.id)
