"""
What `sibling_session` allows, and what it refuses instead of losing work.

The sibling and the test's session share one connection, so their transactions are nested savepoints: what others write
while the sibling is in a transaction is inside it, and is discarded when that transaction is rolled back. A request
is refused there, and the end of the block fails when something was lost.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm.exc import DetachedInstanceError

from kwik._next.testing import IdentityAwareTestClient
from kwik._next.testing.fixtures.transactions import joined_session, rolled_back_session
from kwik.database import KwikAsyncSession
from kwik.models import Role
from tests._next.testing.role_app import CALLER_PATH, HEALTH_PATH, HEALTHY, ROLES_PATH, count_roles

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik._next.applications import Kwik
    from kwik._next.testing.client import KwikClient
    from kwik.models import User

    type Sibling = AbstractAsyncContextManager[KwikAsyncSession]
    type Write = Callable[[KwikAsyncSession, Role], Awaitable[None]]

OLD = "kwik-test-sibling-old"
NEW = "kwik-test-sibling-new"
ADDED = "kwik-test-sibling-added"
IN_TRANSACTION = "sibling session is in a transaction"
LOST = "inside the transaction of the sibling"
ONE_ROLE = 1


@pytest.fixture(scope="session")
def kwik_app(role_app: Kwik) -> Kwik:
    """Send the requests to the application with endpoints on roles."""
    return role_app


@pytest.fixture
async def role(session: KwikAsyncSession, admin_user: User) -> Role:
    """Return a role in the database that no session holds; the test's session is in no transaction."""
    role = Role(name=OLD, is_active=True, creator_user_id=admin_user.id)
    session.add(role)
    await session.commit()
    session.expunge(role)
    return role


async def read(session: KwikAsyncSession, role: Role) -> Role:
    """Load the role in `session`, whose transaction begins with it at the latest."""
    return (await session.scalars(select(Role).where(Role.id == role.id))).one()


def another(role: Role) -> Role:
    """Return a new role."""
    return Role(name=ADDED, is_active=True, creator_user_id=role.creator_user_id)


async def add_and_commit(session: KwikAsyncSession, role: Role) -> None:
    """Add a role and commit it."""
    session.add(another(role))
    await session.commit()


async def add_and_flush(session: KwikAsyncSession, role: Role) -> None:
    """Add a role without a commit."""
    session.add(another(role))
    await session.flush()


async def commit(session: KwikAsyncSession, _role: Role) -> None:
    """Commit what the session wrote before."""
    await session.commit()


async def rename_in_bulk(session: KwikAsyncSession, role: Role) -> None:
    """Rename the role with a statement, without a flush or a commit."""
    await session.execute(update(Role).where(Role.id == role.id).values(name=NEW))


async def rename_in_text(session: KwikAsyncSession, role: Role) -> None:
    """Rename the role with a statement in plain text."""
    await session.execute(text("UPDATE roles SET name = :name WHERE id = :id"), {"name": NEW, "id": role.id})


async def write_inside(sibling_session: Sibling, session: KwikAsyncSession, role: Role, write: Write) -> None:
    """Open the block, begin the sibling's transaction with a query, and let `session` write inside it."""
    async with sibling_session as sibling:
        await read(sibling, role)
        await write(session, role)


class TestRequestsInsideTheBlock:
    """A request inside the block needs a sibling that is in no transaction."""

    async def test_a_sibling_that_read_refuses_the_request(
        self, client: KwikClient, sibling_session: Sibling, role: Role
    ) -> None:
        """Its first statement began a transaction; after a commit the request is sent."""
        async with sibling_session as sibling:
            await read(sibling, role)
            with pytest.raises(pytest.fail.Exception, match=rf"(?s){IN_TRANSACTION}.*commit or roll back"):
                await client.post(ROLES_PATH, params={"name": ADDED, "creator_id": role.creator_user_id})

            await sibling.commit()
            await client.post(ROLES_PATH, params={"name": ADDED, "creator_id": role.creator_user_id})
            assert await count_roles(sibling, ADDED) == ONE_ROLE

        assert client.kwik_session is not None
        assert await count_roles(client.kwik_session, ADDED) == ONE_ROLE

    async def test_a_sibling_that_wrote_refuses_the_request(
        self, client: KwikClient, sibling_session: Sibling, role: Role
    ) -> None:
        """What it flushed is in its transaction; after a rollback the request is sent, and does not see it."""
        async with sibling_session as sibling:
            await add_and_flush(sibling, role)
            with pytest.raises(pytest.fail.Exception, match=IN_TRANSACTION):
                await client.get(HEALTH_PATH)

            await sibling.rollback()
            assert (await client.get(ROLES_PATH, params={"name": ADDED})).json() == {"count": 0}

    async def test_the_unflushed_changes_of_a_sibling_are_named(
        self, client: KwikClient, sibling_session: Sibling, role: Role
    ) -> None:
        """The failure lists them as it lists those of the test's session."""
        async with sibling_session as sibling:
            sibling.add(another(role))
            with pytest.raises(pytest.fail.Exception, match=r"(?s)sibling session.*added: Role"):
                await client.get(HEALTH_PATH)

    async def test_a_request_as_a_user_is_refused_before_its_token_is_made(
        self, client: KwikClient, sibling_session: Sibling, role: Role, regular_user: User
    ) -> None:
        """`token_for` may write through the test's session, which would be inside the sibling's transaction too."""
        async with sibling_session as sibling:
            await read(sibling, role)
            with pytest.raises(pytest.fail.Exception, match=IN_TRANSACTION):
                await IdentityAwareTestClient(client).get_as(regular_user, CALLER_PATH)

    async def test_the_objects_of_a_sibling_are_current_after_requests(
        self, client: KwikClient, sibling_session: Sibling, role: Role
    ) -> None:
        """They are read again as those of the test's session, and the sibling stays out of a transaction."""
        async with sibling_session as sibling:
            held = await read(sibling, role)
            await add_and_commit(sibling, role)

            await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
            assert held.name == NEW
            assert not sibling.in_transaction()

            await client.delete(f"{ROLES_PATH}/{role.id}")
            with pytest.raises(DetachedInstanceError):
                _ = held.name

    async def test_a_sibling_whose_block_ended_does_not_matter(
        self, client: KwikClient, sibling_session: Sibling, role: Role
    ) -> None:
        """Its transaction ended with the block."""
        async with sibling_session as sibling:
            await read(sibling, role)

        assert (await client.get(HEALTH_PATH)).json() == HEALTHY


class TestTheEndOfTheBlock:
    """The rollback of the sibling's transaction must not discard what others wrote inside it."""

    @pytest.mark.parametrize("write", [add_and_commit, add_and_flush, rename_in_bulk, rename_in_text])
    async def test_it_fails_when_the_test_wrote_inside(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role, write: Write
    ) -> None:
        """Committed, flushed or sent as a statement: the write is gone, and the session can still be used."""
        with pytest.raises(pytest.fail.Exception, match=LOST):
            await write_inside(sibling_session, session, role, write)

        assert await count_roles(session, OLD) == ONE_ROLE

    @pytest.mark.parametrize("write", [add_and_flush, rename_in_bulk])
    async def test_it_fails_when_the_test_wrote_in_an_older_transaction(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role, write: Write
    ) -> None:
        """The transaction of the test's session goes on, without what it wrote inside the sibling's."""
        await add_and_flush(session, role)

        with pytest.raises(pytest.fail.Exception, match=LOST):
            await write_inside(sibling_session, session, role, write)

        assert await count_roles(session, ADDED) == ONE_ROLE

    @pytest.mark.filterwarnings("ignore:nested transaction already deassociated")
    async def test_it_fails_when_the_test_committed_an_older_transaction(
        self, engine: AsyncEngine, admin_user: User
    ) -> None:
        """That commit ends the savepoint of the sibling with its own; the failure says so, not the database."""
        async with rolled_back_session(engine) as session:
            role = Role(name=OLD, is_active=True, creator_user_id=admin_user.id)
            session.add(role)
            await session.flush()

            with pytest.raises(pytest.fail.Exception, match=LOST):
                await write_inside(joined_session(session), session, role, commit)

    async def test_it_fails_when_the_application_committed_inside(
        self, client: KwikClient, sibling_session: Sibling, role: Role
    ) -> None:
        """A session of the application that the test opens itself is no request, and is caught here."""
        async with client.app.state.SessionLocal() as app_session:
            with pytest.raises(pytest.fail.Exception, match=LOST):
                await write_inside(sibling_session, app_session, role, add_and_commit)

    async def test_it_fails_when_a_rollback_discarded_the_write_before(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role
    ) -> None:
        """The sibling's own rollback discards it as the end of the block does."""

        async def write_and_roll_back() -> None:
            async with sibling_session as sibling:
                await read(sibling, role)
                await add_and_commit(session, role)
                await sibling.rollback()

        with pytest.raises(pytest.fail.Exception, match=LOST):
            await write_and_roll_back()

    @pytest.mark.usefixtures("kwik_schema")
    async def test_it_fails_when_an_open_transaction_ended_with_the_sibling(self, engine: AsyncEngine) -> None:
        """A commit of the sibling ends a transaction that began inside its own, and nothing can continue that."""

        async def commit_around(session: KwikAsyncSession) -> None:
            async with joined_session(session) as sibling:
                await count_roles(sibling, OLD)
                await count_roles(session, OLD)
                await sibling.commit()

        async with engine.connect() as connection:
            await connection.begin()
            session = KwikAsyncSession(bind=connection, join_transaction_mode="create_savepoint")
            session.info["kwik_connection"] = connection
            with pytest.warns(match="nested transaction already"), pytest.raises(pytest.fail.Exception, match=LOST):
                await commit_around(session)

    async def test_nothing_is_lost_when_the_sibling_commits(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role
    ) -> None:
        """Its commit keeps what is inside its transaction, and what is written after it is not inside."""
        async with sibling_session as sibling:
            await read(sibling, role)
            await add_and_commit(session, role)
            await sibling.commit()
            await rename_in_bulk(session, role)

        assert await count_roles(session, ADDED) == ONE_ROLE
        assert await count_roles(session, NEW) == ONE_ROLE

    async def test_reading_inside_is_no_loss(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role
    ) -> None:
        """The test's session may read while the sibling is in a transaction, also when it was in none before."""
        assert not session.in_transaction()
        async with sibling_session as sibling:
            await add_and_flush(sibling, role)
            held = await read(session, role)
            assert await count_roles(session, ADDED) == ONE_ROLE
            assert await session.scalar(text("SELECT 1")) == 1

        assert held.name == OLD
        await add_and_commit(session, role)
        assert await count_roles(session, ADDED) == ONE_ROLE

    async def test_an_error_of_the_block_comes_out(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role
    ) -> None:
        """The failure does not take the place of what made the block end."""

        async def write_and_raise(on: KwikAsyncSession, role: Role) -> None:
            await add_and_commit(on, role)
            raise ZeroDivisionError

        with pytest.raises(ZeroDivisionError):
            await write_inside(sibling_session, session, role, write_and_raise)


async def test_a_second_entry_states_the_rule(sibling_session: Sibling) -> None:
    """The block can be entered once per test; the error says so, also while the first is open."""
    async with sibling_session:
        with pytest.raises(RuntimeError, match="once"):
            await sibling_session.__aenter__()

    with pytest.raises(RuntimeError, match="once"):
        await sibling_session.__aenter__()


async def test_a_session_without_a_test_connection_has_no_sibling(session: KwikAsyncSession) -> None:
    """The error names the helper that makes a session with one."""
    plain = type(session)()
    with pytest.raises(ValueError, match="rolled_back_session"):
        async with joined_session(plain):
            pytest.fail("the block must not run")
