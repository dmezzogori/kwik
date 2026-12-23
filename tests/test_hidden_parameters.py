"""What the errors of the database say of the rows that caused them: nothing, unless a setting shows it."""

from __future__ import annotations

import traceback
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from kwik.database import create_async_engine, create_engine
from kwik.runner import AsyncRunner
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncConnection

EMAIL = "somebody@example.com"
PASSWORD_HASH = "a-hash-of-a-password"
ROW = {"email": EMAIL, "hash": PASSWORD_HASH, "name": "Some"}
WITHOUT_NAME = {**ROW, "name": None}
PEOPLE = text("CREATE TEMPORARY TABLE people (email text UNIQUE, hash text, name text NOT NULL) ON COMMIT DROP")
INSERT = text("INSERT INTO people (email, hash, name) VALUES (:email, :hash, :name)")
# The rows whose insertion fails at the last one, with what PostgreSQL says of the error.
DUPLICATE = ([ROW, ROW], "duplicate key value violates unique constraint")
MISSING_NAME = ([WITHOUT_NAME], 'null value in column "name"')
DEADLOCK_DETAIL = "Process 1 waits for ShareLock on transaction 2"
DEADLOCK = text(f"DO $$ BEGIN RAISE deadlock_detected USING DETAIL = '{DEADLOCK_DETAIL}'; END $$")


def told(error: BaseException) -> str:
    """Return what a log says of an error: its traceback with those of its causes, and the text of each."""
    return "".join(traceback.format_exception(error))


def with_parameters(settings: BaseKwikSettings, *, hidden: bool) -> BaseKwikSettings:
    """Return `settings` with the parameters hidden or shown."""
    return settings.model_copy(update={"POSTGRES_HIDE_PARAMETERS": hidden})


async def fail_on_async_engine(settings: BaseKwikSettings, rows: list[dict[str, str | None]]) -> None:
    """Insert the rows on a connection of an async engine."""

    async def insert(connection: AsyncConnection) -> None:
        await connection.execute(PEOPLE)
        for row in rows:
            await connection.execute(INSERT, row)

    engine = create_async_engine(settings)
    try:
        async with engine.begin() as connection:
            await insert(connection)
    finally:
        await engine.dispose()


async def fail_on_sync_engine(settings: BaseKwikSettings, rows: list[dict[str, str | None]]) -> None:
    """Insert the rows on a connection of a sync engine."""
    engine = create_engine(settings)
    try:
        with engine.begin() as connection:
            connection.execute(PEOPLE)
            for row in rows:
                connection.execute(INSERT, row)
    finally:
        engine.dispose()


type Fail = Callable[[BaseKwikSettings, list[dict[str, str | None]]], Awaitable[None]]


def test_the_parameters_are_hidden_by_default() -> None:
    """Also in development."""
    assert BaseKwikSettings(APP_ENV="development").POSTGRES_HIDE_PARAMETERS is True


@pytest.mark.parametrize("fail", [fail_on_async_engine, fail_on_sync_engine])
@pytest.mark.parametrize(("rows", "reason"), [DUPLICATE, MISSING_NAME])
async def test_an_error_does_not_quote_the_row(
    settings: BaseKwikSettings, fail: Fail, rows: list[dict[str, str | None]], reason: str
) -> None:
    """Neither the parameters of the statement nor the detail that PostgreSQL adds; the cause of the error stays."""
    with pytest.raises(IntegrityError) as caught:
        await fail(with_parameters(settings, hidden=True), rows)

    assert EMAIL not in told(caught.value)
    assert PASSWORD_HASH not in told(caught.value)
    assert reason in str(caught.value)
    assert reason in str(caught.value.orig)
    # For code that asks.
    assert EMAIL in caught.value.orig.diag.message_detail


@pytest.mark.parametrize("fail", [fail_on_async_engine, fail_on_sync_engine])
@pytest.mark.parametrize(("rows", "reason"), [DUPLICATE, MISSING_NAME])
async def test_the_setting_shows_the_parameters(
    settings: BaseKwikSettings, fail: Fail, rows: list[dict[str, str | None]], reason: str
) -> None:
    """The error then has the values, as SQLAlchemy and PostgreSQL give them."""
    with pytest.raises(IntegrityError, match=reason) as caught:
        await fail(with_parameters(settings, hidden=False), rows)

    assert PASSWORD_HASH in str(caught.value)
    assert EMAIL in str(caught.value.orig)


async def test_the_detail_of_a_deadlock_stays(settings: BaseKwikSettings) -> None:
    """It names processes and no values, and nothing else says who waited for whom."""
    engine = create_async_engine(with_parameters(settings, hidden=True))
    try:
        async with engine.connect() as connection:
            with pytest.raises(OperationalError, match=DEADLOCK_DETAIL):
                await connection.execute(DEADLOCK)
    finally:
        await engine.dispose()


def test_the_engine_of_a_runner_hides_them_too(settings: BaseKwikSettings) -> None:
    """A task has its errors in the log of a worker."""
    runner = AsyncRunner(lambda: with_parameters(settings, hidden=True))

    async def fail() -> None:
        async with runner.transaction() as session:
            await session.execute(PEOPLE)
            await session.execute(INSERT, WITHOUT_NAME)

    with pytest.raises(IntegrityError) as caught:
        runner.run(fail)

    assert EMAIL not in told(caught.value)
    assert PASSWORD_HASH not in told(caught.value)


def test_the_plugin_shows_them(settings: BaseKwikSettings) -> None:
    """The data of a test is no secret, and whoever reads its failure needs it."""
    assert settings.POSTGRES_HIDE_PARAMETERS is False
