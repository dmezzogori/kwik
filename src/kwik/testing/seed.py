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
from kwik.models._registry import ModelNotDeclaredError, declared, has_models, what_to_write
from kwik.schemas import UserRegistration
from kwik.seed import ADMIN_ROLE, add_admin_role, load_user, seed_admin_user

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.models import RoleColumns, UserColumns

__all__ = ["ADMIN_ROLE", "add_admin_role", "load_role", "load_user", "seed_admin_user", "seed_regular_user"]


def refuse_without_models(what: str) -> None:
    """
    Raise for `what`, which hands out users, in the tests of an application that has no class for kwik's tables.

    Raises:
        ModelNotDeclaredError: If there is none. The text is also for somebody who does without them on purpose.

    """
    if not has_models():
        msg = (
            f"{what} works with the users of kwik, and the application has no class for their table. The tests of an "
            "application without kwik's tables have `session`, `client` and the other fixtures that need no user. "
            "If yours has users of kwik, import the module with your models in the conftest.py. "
            f"{what_to_write('users', 'roles', 'permissions')}"
        )
        raise ModelNotDeclaredError(msg)


async def load_role(session: AsyncSession, role_id: int) -> RoleColumns:
    """Load the role with its permissions and its user count, replacing whatever the session holds for it."""
    statement = (
        select(declared.Role)
        .where(declared.Role.id == role_id)
        .options(selectinload(declared.Role.permissions), undefer(declared.Role.user_count))
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(statement)).one()


async def seed_regular_user(*, session: AsyncSession, email: str) -> UserColumns:
    """Create an active regular user without roles, with the email ``email``. Idempotent."""
    regular_user = await crud_users.create_if_not_exist(
        obj_in=UserRegistration(
            name="regular",
            surname="user",
            email=email,
            password="regularpassword123",  # noqa: S106 - a test user's password
            is_active=True,
        ),
        context=Context(session=session, user=None),
        filters={"email": email},
    )
    return await load_user(session, regular_user.id)
