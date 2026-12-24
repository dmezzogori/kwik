"""
The check at start that the tables of kwik have the unique indexes and constraints of 2.0.

The tests use the database of `concurrent_client`, which is dropped after each of them, and change its tables.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from kwik import Kwik, api_router
from tests.support import running

if TYPE_CHECKING:
    from kwik.settings import BaseKwikSettings
    from kwik.testing import KwikClient

WARNING = "The tables of kwik lack"
GUIDE = "migration-2.0/#tables"
INDEXES = ("ix_permissions_name", "ix_roles_name")
EMAIL_INDEX = "ix_users_email"
CONSTRAINTS = {
    "users_roles": "uq_users_roles_user_id_role_id",
    "roles_permissions": "uq_roles_permissions_role_id_permission_id",
}
# What the tables of 1.18 have: the indexes, which are not unique there, and no constraint.
TABLES_OF_1_18 = [
    *(f"DROP INDEX {name}" for name in INDEXES),
    "CREATE INDEX ix_permissions_name ON permissions (name)",
    "CREATE INDEX ix_roles_name ON roles (name)",
    *(f"ALTER TABLE {table} DROP CONSTRAINT {name}" for table, name in CONSTRAINTS.items()),
]


async def warnings_at_start(
    client: KwikClient, settings: BaseKwikSettings, messages: list[str], statements: list[str]
) -> list[str]:
    """Run `statements` on the database of `client`, start an application on it, and return the check's warnings."""
    sessions = client.app.state.SessionLocal
    async with sessions.begin() as session:
        for statement in statements:
            await session.execute(text(statement))
    url = sessions.kw["bind"].url.render_as_string(hide_password=False)
    own = settings.model_copy(update={"SQLALCHEMY_DATABASE_URI": url})
    messages.clear()
    async with running(Kwik(settings=own, api_router=api_router).app):
        return [message for message in messages if WARNING in message]


async def test_the_tables_of_1_18_are_reported(
    concurrent_client: KwikClient, settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """One warning names all that is missing and the guide, and the application starts."""
    [warning] = await warnings_at_start(concurrent_client, settings, loguru_messages, TABLES_OF_1_18)

    assert all(name in warning for name in [*INDEXES, *CONSTRAINTS.values()])
    assert GUIDE in warning
    assert "WARNING" in warning


async def test_only_what_is_missing_is_named(
    concurrent_client: KwikClient, settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """A migration that forgot one constraint is told which."""
    [(table, forgotten), (_, other)] = CONSTRAINTS.items()
    statements = [f"ALTER TABLE {table} DROP CONSTRAINT {forgotten}"]

    [warning] = await warnings_at_start(concurrent_client, settings, loguru_messages, statements)

    assert forgotten in warning
    assert not any(name in warning for name in [*INDEXES, EMAIL_INDEX, other])


async def test_a_unique_index_with_another_name_is_reported(
    concurrent_client: KwikClient, settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """It refuses a second user with an email, but kwik knows that refusal by the name of the index only."""
    statements = [f"ALTER INDEX {EMAIL_INDEX} RENAME TO users_email_key"]

    [warning] = await warnings_at_start(concurrent_client, settings, loguru_messages, statements)

    assert f"constraints {EMAIL_INDEX}. " in warning


@pytest.mark.parametrize(
    "statements",
    [
        [],
        ["DROP TABLE roles_permissions, users_roles, permissions, roles CASCADE"],
        # A unique index refuses the same rows under the same name
        [
            f"ALTER TABLE users_roles DROP CONSTRAINT {CONSTRAINTS['users_roles']}",
            f"CREATE UNIQUE INDEX {CONSTRAINTS['users_roles']} ON users_roles (user_id, role_id)",
        ],
        # An application without the tables of kwik may have tables or views of the same names
        [
            "DROP TABLE roles_permissions, users_roles, permissions, roles CASCADE",
            "CREATE TABLE roles (id serial PRIMARY KEY, name text)",
            "CREATE VIEW permissions AS SELECT name FROM roles",
        ],
    ],
    ids=["tables-of-2.0", "no-tables", "index-for-constraint", "tables-of-the-application"],
)
async def test_nothing_is_said_where_nothing_is_missing(
    concurrent_client: KwikClient, settings: BaseKwikSettings, loguru_messages: list[str], statements: list[str]
) -> None:
    """That holds for a new database too, whose tables come later."""
    assert await warnings_at_start(concurrent_client, settings, loguru_messages, statements) == []


async def test_tables_in_a_schema_of_the_search_path_are_found(
    concurrent_client: KwikClient, settings: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """The check looks at the tables that the statements of the application reach."""
    tables = ("roles", "users_roles", "permissions", "roles_permissions", "users")
    moved = ["CREATE SCHEMA own", *(f"ALTER TABLE {table} SET SCHEMA own" for table in tables)]
    async with concurrent_client.app.state.SessionLocal() as session:
        name = await session.scalar(text("SELECT current_database()"))
    statements = [*TABLES_OF_1_18, *moved, f'ALTER DATABASE "{name}" SET search_path TO own']

    [warning] = await warnings_at_start(concurrent_client, settings, loguru_messages, statements)

    assert all(missing in warning for missing in [*INDEXES, *CONSTRAINTS.values()])
