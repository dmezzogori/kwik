"""
What `task_runner` does with blocks of `AsyncRunner.transaction` that are open at the same time.

They share the connection of the test, where a block that begins later is inside the older one. The fixture fails the
test at its end, so the cases run in a pytest run of their own.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests._next.testing.inner_run import LIMIT_SECONDS

if TYPE_CHECKING:
    import pytest

LOST = "*was rolled back after another one had committed inside it*"

COMMON = """
import asyncio
from contextlib import suppress

import pytest
from sqlalchemy import func, select

from kwik.models import Role
from kwik.runner import AsyncRunner

pytestmark = pytest.mark.usefixtures("task_runner")
runner = AsyncRunner(pytest.fail)
NAME = "kwik-test-task"


async def count(session):
    return await session.scalar(select(func.count()).select_from(Role).where(Role.name == NAME))


@pytest.fixture
def add_role(admin_user):
    async def add_role(**options):
        async with runner.transaction(**options) as session:
            session.add(Role(name=NAME, is_active=True, creator_user_id=admin_user.id))
            await session.flush()

    return add_role
"""

LOSING = """
async def test_inside_a_block_that_fails(session, add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            await add_role()
            raise ZeroDivisionError
    assert await count(session) == 0


async def test_in_another_task(add_role):
    is_open, has_ended = asyncio.Event(), asyncio.Event()

    async def fail_late():
        async with runner.transaction() as outer:
            await count(outer)
            is_open.set()
            await has_ended.wait()
            raise ZeroDivisionError

    async def commit_in_time():
        await is_open.wait()
        await add_role()
        has_ended.set()

    failure, success = await asyncio.gather(fail_late(), commit_in_time(), return_exceptions=True)
    assert isinstance(failure, ZeroDivisionError)
    assert success is None


async def test_inside_a_block_that_does_not_commit(add_role):
    async with runner.transaction(commit=False) as outer:
        await count(outer)
        await add_role()


async def test_inside_a_savepoint_of_a_block(add_role):
    async with runner.transaction() as outer:
        with suppress(ZeroDivisionError):
            async with outer.begin_nested():
                await count(outer)
                await add_role()
                raise ZeroDivisionError


async def test_inside_a_released_savepoint_of_a_block_that_fails(add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            async with outer.begin_nested():
                await count(outer)
                await add_role()
            raise ZeroDivisionError


async def test_after_a_block_that_does_not_commit(add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            await add_role(commit=False)
            await add_role()
            raise ZeroDivisionError


async def test_two_blocks_deep(add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            async with runner.transaction() as middle:
                await count(middle)
                async with middle.begin_nested():
                    await count(middle)
                    await add_role()
            raise ZeroDivisionError
"""

KEEPING = """
async def test_inside_a_block_that_commits(session, add_role):
    async with runner.transaction() as outer:
        await count(outer)
        async with outer.begin_nested():
            await count(outer)
            await add_role()
    await add_role()
    assert await count(session) == 2


async def test_before_the_first_statement_of_a_block_that_fails(session, add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction():
            await add_role()
            raise ZeroDivisionError
    assert await count(session) == 1


async def test_a_savepoint_of_the_block_itself(add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            async with outer.begin_nested():
                await count(outer)
            raise ZeroDivisionError


async def test_blocks_that_are_both_rolled_back(add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            await add_role(commit=False)
            raise ZeroDivisionError


async def test_after_a_block_that_failed(session, add_role):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as failing:
            await count(failing)
            raise ZeroDivisionError
    await add_role()
    assert await count(session) == 1
"""


def run(project: pytest.Pytester, tests: str) -> pytest.RunResult:
    """Run the tests in `project`."""
    project.makepyfile(COMMON + tests)
    return project.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)


def test_a_commit_that_an_outer_block_discards_fails_the_test(inner_project: pytest.Pytester) -> None:
    """In production the commit stays, so each of these tests, which pass, is an error at its end, which says why."""
    result = run(inner_project, LOSING)

    cases = LOSING.count("async def test_")
    result.assert_outcomes(passed=cases, errors=cases)
    result.stdout.fnmatch_lines([LOST] * cases)


def test_a_commit_that_is_kept_passes(inner_project: pytest.Pytester) -> None:
    """Blocks inside each other are no error as long as nothing that one of them committed is lost."""
    result = run(inner_project, KEEPING)

    result.assert_outcomes(passed=KEEPING.count("async def test_"))
