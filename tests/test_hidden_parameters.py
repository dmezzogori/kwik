"""What the errors of the database say of the rows that caused them: nothing, unless a setting shows it."""

from __future__ import annotations

import traceback
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from kwik.crud import Context, crud_users
from kwik.database import create_async_engine, create_async_session, create_engine
from kwik.exceptions import DuplicatedEntityError
from kwik.models import User
from kwik.runner import AsyncRunner
from kwik.schemas import UserRegistration
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncConnection

EMAIL = "somebody@example.com"
PASSWORD_HASH = "a-hash-of-a-password"
BCRYPT_HASH = "$2b$"  # what each begins with
ROW = {"email": EMAIL, "hash": PASSWORD_HASH, "name": "Some"}
WITHOUT_NAME = {**ROW, "name": None}
PEOPLE = text("CREATE TEMPORARY TABLE people (email text UNIQUE, hash text, name text NOT NULL) ON COMMIT DROP")
INSERT = text("INSERT INTO people (email, hash, name) VALUES (:email, :hash, :name)")
# The rows whose insertion fails at the last one, with what PostgreSQL says of the error.
DUPLICATE = ([ROW, ROW], "duplicate key value violates unique constraint")
MISSING_NAME = ([WITHOUT_NAME], 'null value in column "name"')
QUOTED_DETAIL = f"Key (email)=({EMAIL})"
# They put the value together, since the text of the statement stays in the error.
RAISE = """
DO $$ BEGIN RAISE 'no' USING ERRCODE = '{code}', DETAIL = concat('Key (email)=(somebody', '@example.com)'); END $$
"""
UPDATE = """
DO $$ BEGIN EXECUTE concat('UPDATE users SET email = ''somebody', '@example.com'' WHERE id = {id}'); END $$
"""
RAISE_ITS_ARGUMENT = """
CREATE FUNCTION pg_temp.refuse(email text, hash text) RETURNS void LANGUAGE plpgsql
AS $$ BEGIN RAISE 'no' USING DETAIL = email; END $$
"""
CALL_WITH_VALUES = """
DO $$ BEGIN
EXECUTE format('SELECT pg_temp.refuse(%L, %L)', concat('somebody', '@example.com'), concat('a-hash-of', '-a-password'));
END $$
"""
SHORT_LOCK_TIMEOUT = "SET lock_timeout = '10ms'"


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


async def error_of(settings: BaseKwikSettings, *statements: str) -> DBAPIError:
    """Return the error of the last statement, with the parameters hidden."""
    engine = create_async_engine(with_parameters(settings, hidden=True))
    *first, last = statements
    try:
        async with engine.connect() as connection:
            for statement in first:
                await connection.execute(text(statement))
            with pytest.raises(DBAPIError) as caught:
                await connection.execute(text(last))
    finally:
        await engine.dispose()
    return caught.value


@pytest.mark.parametrize("code", ["0A000", "2BP01", "40001", "40P01", "42501", "42804", "42P01", "53200", "55P03"])
async def test_a_detail_that_names_objects_stays(settings: BaseKwikSettings, code: str) -> None:
    """Tables, types, processes and sizes are no values, and nothing else says what they are."""
    error = await error_of(settings, RAISE.format(code=code))

    assert QUOTED_DETAIL in str(error)
    assert QUOTED_DETAIL in str(error.orig)


# Of the view that is refreshed, of a syntax, of a duplicate, of a function in Python, of a check of a view, of a
# function, of PostgreSQL itself and of an application.
@pytest.mark.parametrize("code", ["21000", "42601", "23505", "38000", "44000", "P0001", "P0003", "XX000", "AB001"])
async def test_a_detail_that_can_quote_a_row_is_hidden(settings: BaseKwikSettings, code: str) -> None:
    """So is one of an error that kwik does not know."""
    error = await error_of(settings, RAISE.format(code=code))

    assert QUOTED_DETAIL not in told(error)
    # Where the error was raised is no value.
    assert "PL/pgSQL function inline_code_block line 1 at RAISE" in str(error)
    assert error.orig.diag.message_detail == QUOTED_DETAIL


async def test_a_detail_that_is_part_of_the_context(settings: BaseKwikSettings) -> None:
    """As when a function gives its argument as the detail, and another one has sent the call."""
    error = await error_of(settings, RAISE_ITS_ARGUMENT, CALL_WITH_VALUES)

    assert EMAIL not in told(error)
    assert PASSWORD_HASH not in told(error)
    assert "PL/pgSQL function inline_code_block line 2 at EXECUTE" in str(error)
    assert PASSWORD_HASH in error.orig.diag.context


async def test_what_depends_on_a_table_is_named(settings: BaseKwikSettings) -> None:
    """A migration that drops it needs that."""
    error = await error_of(
        settings,
        "CREATE TEMPORARY TABLE parents (id int PRIMARY KEY)",
        "CREATE TEMPORARY TABLE children (parent_id int CONSTRAINT children_parent_fkey REFERENCES parents)",
        "DROP TABLE parents",
    )

    assert "children_parent_fkey" in str(error)


async def test_the_context_says_where_and_not_what(settings: BaseKwikSettings, admin_user: User) -> None:
    """The row that is waited for, by its place, and the line of a function stay; the statement may hold values."""
    engine = create_async_engine(settings)
    try:
        async with engine.connect() as holder:
            await holder.execute(select(User.id).where(User.id == admin_user.id).with_for_update())
            error = await error_of(settings, SHORT_LOCK_TIMEOUT, UPDATE.format(id=admin_user.id))
    finally:
        await engine.dispose()

    assert 'in relation "users"' in str(error)
    assert "PL/pgSQL function inline_code_block line 1 at EXECUTE" in str(error)
    assert EMAIL not in told(error)
    assert EMAIL in error.orig.diag.context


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


@pytest.mark.usefixtures("kwik_schema")
async def test_a_refused_duplicate_names_the_constraint_and_not_the_row(settings: BaseKwikSettings) -> None:
    """The error that kwik raises in place of that of the database has it as its cause, so a log has both."""
    somebody = UserRegistration(name="Some", surname="Body", email=EMAIL, password="password1234")
    engine = create_async_engine(with_parameters(settings, hidden=True))
    try:
        async with create_async_session(engine) as session:
            context = Context(session=session, user=None)
            await crud_users.create(obj_in=somebody, context=context)
            with pytest.raises(DuplicatedEntityError) as caught:
                await crud_users.create(obj_in=somebody, context=context)
    finally:
        await engine.dispose()

    assert "User: ix_users_email" in told(caught.value)
    assert EMAIL not in told(caught.value)
    assert BCRYPT_HASH not in told(caught.value)


def test_the_plugin_shows_them(settings: BaseKwikSettings) -> None:
    """The data of a test is no secret, and whoever reads its failure needs it."""
    assert settings.POSTGRES_HIDE_PARAMETERS is False
