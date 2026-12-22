"""
The seeded users are the same two objects for every test of a worker, and each test finds them as they were seeded.

A test changes such an object when it assigns to it, and also when a session takes it in, which happens when an object
that refers to it is added: a request then reads it again, and a rollback expires it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import inspect

from kwik._next.testing.seed import load_user
from kwik._next.testing.shared_users import put_back
from kwik.database import create_async_session
from tests._next.testing.inner_run import LIMIT_SECONDS

if TYPE_CHECKING:
    import pytest
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.models import User

NEW = "kwik-test-shared"

# Each case finds the users as the first one did, and changes them for the next one.
CHANGES = """
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, update
from sqlalchemy.orm import Session

from kwik.models import ApiKey, User

left_open = []


def seen(user):
    state = inspect(user)
    roles = [
        (role.id, role.name, role.is_active, role.user_count, [permission.name for permission in role.permissions],
         inspect(role).unloaded, inspect(role).detached)
        for role in user.roles
    ]
    columns = (user.id, user.name, user.email, user.is_active, user.hashed_password)
    return columns, roles, state.detached, state.was_deleted, state.modified


@pytest.fixture(scope="module")
def before(admin_user, regular_user):
    return seen(admin_user), seen(regular_user)


async def assign(admin_user, regular_user, test):
    regular_user.is_active = False
    admin_user.roles[0].permissions[0].name = "other"
    admin_user.roles[0].name = "other"
    admin_user.roles.clear()


async def send_a_request(admin_user, regular_user, test):
    session = test.session
    key = ApiKey(user=regular_user, name="key", key_hash="hash", key_suffix="last")
    session.add_all([key, admin_user])
    await session.execute(update(User).values(is_active=False), execution_options={"synchronize_session": False})
    await session.flush()
    await test.client.get("/api/v1/openapi.json")
    assert not regular_user.is_active


async def roll_back(admin_user, regular_user, test):
    session = test.session
    session.add_all([admin_user, regular_user])
    regular_user.name = "other"
    await session.flush()
    await session.rollback()


async def delete(admin_user, regular_user, test):
    session = test.session
    await session.delete(regular_user)
    await session.commit()


async def load_more(admin_user, regular_user, test):
    session = test.session
    role = admin_user.roles[0]
    session.add_all([admin_user, role])
    await session.refresh(role, ["users"])
    assert role.users == [admin_user]


async def use_a_sync_session(admin_user, regular_user, test):
    test.sync_session.add(regular_user)
    regular_user.name = "other"
    test.sync_session.commit()


async def leave_a_session_open(admin_user, regular_user, test):
    left_open.append(Session())
    left_open[0].add_all([admin_user, regular_user])


async def do_nothing(admin_user, regular_user, test):
    pass


CASES = [assign, send_a_request, roll_back, delete, load_more, use_a_sync_session, leave_a_session_open, do_nothing]


@pytest.mark.parametrize("change", CASES, ids=lambda case: case.__name__)
async def test_the_users_are_as_before(before, admin_user, regular_user, change, client, session, sync_session):
    assert (seen(admin_user), seen(regular_user)) == before
    await change(admin_user, regular_user, SimpleNamespace(client=client, session=session, sync_session=sync_session))
"""


def test_each_test_finds_the_seeded_users_as_they_were(inner_project: pytest.Pytester) -> None:
    """Values, roles and permissions come back, whatever a test did with the two objects."""
    inner_project.makepyfile(CHANGES)

    result = inner_project.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=CHANGES.count("_user, test):"))


async def test_a_user_that_an_override_keeps_in_a_session_is_left_there(engine: AsyncEngine, admin_user: User) -> None:
    """Its session decides about its values; one that is no mapped object is left alone too."""
    async with create_async_session(engine) as session:
        user = await load_user(session, admin_user.id)
        with put_back([user, object()]):
            user.name = NEW

        assert user in session
        assert user.name == NEW
        assert inspect(user).modified
        await session.rollback()
