"""
What `task_runner` does with blocks of `AsyncRunner.transaction` that are open at the same time.

They share the connection of the test, where a block that begins later is inside the older one. The fixture fails the
test at its end, so the cases run in a pytest run of their own.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.testing.inner_run import LIMIT_SECONDS

if TYPE_CHECKING:
    import pytest

LOST = "*was rolled back with what another one had written while it was open*"

COMMON = """
import asyncio
from contextlib import suppress
from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, text

from kwik.models import Role
from kwik.runner import AsyncRunner

pytestmark = pytest.mark.usefixtures("task_runner")
runner = AsyncRunner(pytest.fail)
NAME = "kwik-test-task"


async def count(session):
    return await session.scalar(select(func.count()).select_from(Role).where(Role.name.startswith(NAME)))


@pytest.fixture
def values(admin_user):
    return {"name": NAME, "is_active": True, "creator_user_id": admin_user.id}


@pytest.fixture
def add_role(admin_user):
    async def add_role(**options):
        async with runner.transaction(**options) as session:
            session.add(Role(name=f"{NAME}-{uuid4()}", is_active=True, creator_user_id=admin_user.id))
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


async def test_what_an_older_block_writes_while_a_younger_one_is_open(session, values):
    older_is_open, younger_is_open, is_written, has_failed = (asyncio.Event() for _ in range(4))

    async def commit():
        async with runner.transaction() as older:
            await count(older)
            older_is_open.set()
            await younger_is_open.wait()
            older.add(Role(**values))
            await older.flush()
            is_written.set()
            await has_failed.wait()

    async def fail():
        await older_is_open.wait()
        try:
            async with runner.transaction() as younger:
                await count(younger)
                younger_is_open.set()
                await is_written.wait()
                raise ZeroDivisionError
        finally:
            has_failed.set()

    success, failure = await asyncio.gather(commit(), fail(), return_exceptions=True)
    assert success is None
    assert isinstance(failure, ZeroDivisionError)
    assert await count(session) == 0


async def test_a_flush_of_several_statements_during_which_a_younger_block_fails(session, values):
    is_open, is_flushed, has_ended = (asyncio.Event() for _ in range(3))
    # Every second row has a time of its own, so that none can share a statement with the one before.
    times = [{"creation_time": datetime(2026, 1, 1)} if number % 2 else {} for number in range(20)]
    rows = [values | {"name": f"{NAME}-{number}"} | time for number, time in enumerate(times)]

    async def commit():
        async with runner.transaction() as older:
            await count(older)
            is_open.set()
            older.add_all([Role(**row) for row in rows])
            await older.flush()
            is_flushed.set()
            await has_ended.wait()

    async def fail_repeatedly():
        await is_open.wait()
        while not is_flushed.is_set():
            with suppress(ZeroDivisionError):
                async with runner.transaction() as younger:
                    await count(younger)
                    raise ZeroDivisionError
        has_ended.set()

    await asyncio.gather(commit(), fail_repeatedly())
    assert await count(session) < len(rows)


async def test_what_the_outer_session_writes_inside_an_inner_block_that_fails(session, values):
    async with runner.transaction() as outer:
        await count(outer)
        with suppress(ZeroDivisionError):
            async with runner.transaction() as inner:
                await count(inner)
                outer.add(Role(**values))
                await outer.flush()
                raise ZeroDivisionError
    assert await count(session) == 0


async def test_a_statement_that_is_not_of_the_orm(values):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            async with runner.transaction() as inner:
                await inner.execute(insert(Role).values(values))
            raise ZeroDivisionError


async def test_a_statement_on_the_connection_of_the_session(values):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            async with runner.transaction() as inner:
                connection = await inner.connection()
                await connection.execute(insert(Role).values(values))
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


async def test_a_savepoint_of_the_block_itself(values):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            async with outer.begin_nested():
                await outer.execute(insert(Role).values(values))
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


async def test_an_inner_block_that_only_read():
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            async with runner.transaction() as inner:
                names = select(Role.name).cte()
                await inner.execute(select(names))
                await inner.execute(text("SELECT 1"))
                async with inner.begin_nested():
                    await (await inner.connection()).execute(select(Role))
            raise ZeroDivisionError


async def test_an_outer_block_that_only_read_inside_one_that_fails(session, add_role):
    async with runner.transaction() as outer:
        await count(outer)
        with suppress(ZeroDivisionError):
            async with runner.transaction() as inner:
                await count(inner)
                await count(outer)
                raise ZeroDivisionError
    await add_role()
    assert await count(session) == 1


async def test_a_write_that_the_outer_block_takes_back_itself(values):
    async with runner.transaction() as outer:
        await count(outer)
        with suppress(ZeroDivisionError):
            async with outer.begin_nested():
                await count(outer)
                with suppress(ZeroDivisionError):
                    async with runner.transaction() as inner:
                        await count(inner)
                        outer.add(Role(**values))
                        await outer.flush()
                        raise ZeroDivisionError
                raise ZeroDivisionError


async def test_a_query_that_writes_is_taken_for_one_that_reads(values):
    with pytest.raises(ZeroDivisionError):
        async with runner.transaction() as outer:
            await count(outer)
            async with runner.transaction() as inner:
                added = insert(Role).values(values).returning(Role.id).cte()
                await inner.execute(select(added.c.id))
            raise ZeroDivisionError
"""


def run(project: pytest.Pytester, tests: str) -> pytest.RunResult:
    """Run the tests in `project`."""
    project.makepyfile(COMMON + tests)
    return project.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)


def test_a_commit_that_another_block_discards_fails_the_test(inner_project: pytest.Pytester) -> None:
    """In production the commit stays, so each of these tests, which pass, is an error at its end, which says why."""
    result = run(inner_project, LOSING)

    cases = LOSING.count("async def test_")
    result.assert_outcomes(passed=cases, errors=cases)
    result.stdout.fnmatch_lines([LOST] * cases)


def test_a_commit_that_is_kept_passes(inner_project: pytest.Pytester) -> None:
    """Blocks inside each other are no error as long as no write that one of them committed is seen to be lost."""
    result = run(inner_project, KEEPING)

    result.assert_outcomes(passed=KEEPING.count("async def test_"))
