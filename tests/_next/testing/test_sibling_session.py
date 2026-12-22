"""
What `sibling_session` allows, and what it refuses instead of losing work.

The sibling and the test's session share one connection, so their transactions are nested savepoints. While the sibling
is in a transaction, the test's session and the client are refused what would use the connection.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from itertools import product
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm.exc import DetachedInstanceError

from kwik._next.testing import IdentityAwareTestClient, KwikClient
from kwik._next.testing.fixtures.transactions import bind_app_sessions, joined_session, rolled_back_session
from kwik.models import Role
from kwik.runner import AsyncRunner
from tests._next.testing.role_app import ACT_PATH, CALLER_PATH, HEALTH_PATH, HEALTHY, ROLES_PATH, count_roles

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik._next.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.models import User

    type Sibling = AbstractAsyncContextManager[KwikAsyncSession]
    type Use = Callable[[KwikAsyncSession, Role], Awaitable[object]]

OLD = "kwik-test-sibling-old"
NEW = "kwik-test-sibling-new"
ADDED = "kwik-test-sibling-added"
IN_TRANSACTION = "sibling session is in a transaction"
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


async def add_in_bulk(session: KwikAsyncSession, role: Role) -> None:
    """Add a role without a flush, through the connection of the session's transaction."""
    await session.run_sync(lambda sync_session: sync_session.bulk_save_objects([another(role)]))


async def add_in_savepoint(session: KwikAsyncSession, role: Role) -> None:
    """Add a role in a nested transaction."""
    async with session.begin_nested():
        session.add(another(role))


async def rename(session: KwikAsyncSession, role: Role) -> None:
    """Rename the role with a statement."""
    await session.execute(update(Role).where(Role.id == role.id).values(name=NEW))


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

    async def test_a_first_statement_on_its_way_refuses_the_request(
        self, client: KwikClient, sibling_session: Sibling, session: KwikAsyncSession, role: Role
    ) -> None:
        """The savepoint of the sibling is the older one from then on, although the server has not answered yet."""
        async with sibling_session as sibling:
            reading = asyncio.create_task(read(sibling, role))
            await asyncio.sleep(0)
            for use in (client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW}), read(session, role)):
                with pytest.raises(pytest.fail.Exception, match=IN_TRANSACTION):
                    await use

            await reading
            await sibling.rollback()
            await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})

        assert await count_roles(session, NEW) == ONE_ROLE

    async def test_a_sibling_in_a_transaction_refuses_the_request_of_a_callback(
        self, client: KwikClient, sibling_session: Sibling, session: KwikAsyncSession, role: Role
    ) -> None:
        """What it commits would be discarded too; the unflushed changes of either session do not matter there."""
        async with sibling_session as sibling:

            async def callback(_session: AsyncSession) -> None:
                session.add(another(role))
                sibling.add(another(role))
                await client.get(HEALTH_PATH)
                await sibling.flush()
                with pytest.raises(pytest.fail.Exception, match=rf"{IN_TRANSACTION}.*commit or roll back"):
                    await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
                await sibling.rollback()
                await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})

            client.after_request(callback)
            await client.get(HEALTH_PATH)

        assert await count_roles(session, NEW) == ONE_ROLE
        assert await count_roles(session, ADDED) == ONE_ROLE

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

    async def test_a_sibling_that_sent_nothing_does_not_matter(
        self, client: KwikClient, sibling_session: Sibling, session: KwikAsyncSession, role: Role
    ) -> None:
        """Its savepoint begins with its first statement, after the request, and a rollback leaves the request alone."""
        async with sibling_session as sibling:
            transaction = await sibling.begin()
            await client.put(f"{ROLES_PATH}/{role.id}", params={"name": NEW})
            await add_and_flush(sibling, role)
            await transaction.rollback()

        assert await count_roles(session, NEW) == ONE_ROLE

    async def test_a_sibling_whose_block_ended_does_not_matter(
        self, client: KwikClient, sibling_session: Sibling, role: Role
    ) -> None:
        """Its transaction ended with the block."""
        async with sibling_session as sibling:
            await read(sibling, role)

        assert (await client.get(HEALTH_PATH)).json() == HEALTHY


class TestTheSessionOfTheTest:
    """While the sibling is in a transaction, the test's session leaves the connection alone."""

    @pytest.mark.parametrize(
        "use",
        [
            read,
            rename,
            add_and_flush,
            add_and_commit,
            add_in_bulk,
            add_in_savepoint,
            lambda session, _role: session.connection(),
        ],
    )
    async def test_it_cannot_use_the_connection(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role, use: Use
    ) -> None:
        """Whatever needs the connection fails at once; after a commit of the sibling the same works."""
        async with sibling_session as sibling:
            await add_and_flush(sibling, role)
            with pytest.raises(pytest.fail.Exception, match=rf"{IN_TRANSACTION}.*commit or roll back"):
                await use(session, role)
            assert await count_roles(sibling, ADDED) == ONE_ROLE

            session.expunge_all()
            await sibling.commit()
            await use(session, role)

        assert await count_roles(session, ADDED) >= ONE_ROLE

    @pytest.mark.parametrize(
        "end",
        [
            lambda session, _role: session.commit(),
            lambda session, _role: session.rollback(),
            lambda session, _role: session.close(),
            lambda session, _role: session.get_nested_transaction().rollback(),
        ],
    )
    async def test_it_cannot_end_an_older_transaction(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role, end: Use
    ) -> None:
        """The sibling's savepoint is inside its own and would end with it; both keep what they wrote."""
        await session.begin_nested()
        await add_and_flush(session, role)
        async with sibling_session as sibling:
            await rename(sibling, role)
            with pytest.raises(pytest.fail.Exception, match=IN_TRANSACTION):
                await end(session, role)
            await sibling.commit()

        assert await count_roles(session, ADDED) == ONE_ROLE
        assert await count_roles(session, NEW) == ONE_ROLE

    async def test_a_refused_commit_leaves_the_changes_unflushed(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role
    ) -> None:
        """They are flushed by the next commit after the sibling's transaction."""
        added = another(role)
        async with sibling_session as sibling:
            await read(sibling, role)
            session.add(added)
            with pytest.raises(pytest.fail.Exception, match=IN_TRANSACTION):
                await session.commit()
            assert added in session.new
            await sibling.rollback()
            await session.commit()

        assert await count_roles(session, ADDED) == ONE_ROLE

    async def test_a_sibling_with_unflushed_changes_is_in_no_savepoint(
        self, session: KwikAsyncSession, sibling_session: Sibling, role: Role
    ) -> None:
        """Both may have changes of the same row, and the one that flushes first ends first."""
        async with sibling_session as sibling:
            held, held_by_sibling = await read(session, role), await read(sibling, role)
            await sibling.commit()
            held.name, held_by_sibling.is_active = NEW, False
            await session.commit()
            await sibling.commit()

        await session.refresh(held)
        assert (held.name, held.is_active) == (NEW, False)


@pytest.mark.usefixtures("task_runner")
async def test_a_task_is_refused_while_the_sibling_is_in_a_transaction(
    session: KwikAsyncSession, sibling_session: Sibling, role: Role
) -> None:
    """What it commits would be discarded with the sibling's transaction; after that one it is kept."""
    runner = AsyncRunner(pytest.fail)

    async def add_a_role() -> None:
        async with runner.transaction() as task_session:
            task_session.add(another(role))

    async with sibling_session as sibling:
        await read(sibling, role)
        with pytest.raises(pytest.fail.Exception, match=IN_TRANSACTION):
            await add_a_role()

        await sibling.rollback()
        await add_a_role()

    assert await count_roles(session, ADDED) == ONE_ROLE


@pytest.mark.usefixtures("task_runner")
@pytest.mark.parametrize("in_endpoint", [False, True])
async def test_a_request_is_refused_while_the_block_of_a_task_is_open(
    client: KwikClient, session: KwikAsyncSession, role: Role, regular_user: User, *, in_endpoint: bool
) -> None:
    """What it commits would be discarded with a block that fails, whose own error comes out; after it all is well."""
    path, renamed = f"{ROLES_PATH}/{role.id}", {"name": NEW}

    async def fail_in_a_block(_background: object = None) -> None:
        async with AsyncRunner(pytest.fail).transaction() as task_session:
            await read(task_session, role)
            for send in (
                client.put(path, params=renamed),
                IdentityAwareTestClient(client).put_as(regular_user, path, params=renamed),
            ):
                with pytest.raises(pytest.fail.Exception, match=r"task_runner is open.*send the request after it"):
                    await send
            raise ZeroDivisionError

    client.app.state.act = fail_in_a_block
    with pytest.raises(ZeroDivisionError):
        await (client.post(ACT_PATH) if in_endpoint else fail_in_a_block())

    await client.put(path, params=renamed)
    await session.rollback()
    assert await count_roles(session, NEW) == ONE_ROLE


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


SESSION, SIBLING, CLIENT = "the test's session", "the sibling", "the client"
OPERATIONS = [
    *product([SESSION], ["read", "change", "flush", "commit", "rollback"]),
    *product([SIBLING], ["read", "write", "commit", "rollback"]),
    (CLIENT, "request"),
]


@dataclass
class Reading:
    """What the operations do when read one by one: the names in the database, or that one is refused."""

    names: set[str]
    # What a rollback returns to, for each session in a transaction.
    before: dict[str, set[str]]
    unflushed: set[str] = field(default_factory=set)

    def refuses(self, actor: str, operation: str) -> bool:
        """Return whether the operation would lose work, its own or that of the sibling."""
        flushes, ends = bool(self.unflushed), SESSION in self.before
        needs_connection = {"read": True, "flush": flushes, "commit": flushes or ends, "rollback": ends}
        if actor == CLIENT:
            return flushes or SIBLING in self.before
        return actor == SESSION and SIBLING in self.before and needs_connection.get(operation, False)

    def apply(self, actor: str, operation: str, name: str) -> None:
        """Do the operation; what it writes is called `name`."""
        if operation == "request":
            self.names.add(name)
        elif operation == "change":
            self.unflushed.add(name)
        elif operation == "rollback":
            self.names = self.before.pop(actor, self.names)
            if actor == SESSION:
                self.unflushed = set()
        else:
            flushed = {name} if operation == "write" else self.unflushed if actor == SESSION else set()
            if flushed or operation == "read":
                self.before.setdefault(actor, set(self.names))
            self.names |= flushed
            self.unflushed -= flushed
            if operation == "commit":
                self.before.pop(actor, None)


async def perform(target: KwikAsyncSession | KwikClient, operation: str, role: Role) -> None:
    """Do the operation with a session or the client; what it writes is `role`."""
    if isinstance(target, KwikClient):
        await target.post(ROLES_PATH, params={"name": role.name, "creator_id": role.creator_user_id})
    elif operation == "read":
        await count_roles(target, role.name)
    elif operation in ("change", "write"):
        target.add(role)
    if operation in ("flush", "commit", "rollback", "write"):
        await getattr(target, "flush" if operation == "write" else operation)()


@pytest.mark.parametrize("in_transaction", [False, True])
async def test_every_sequence_does_what_it_says_or_is_refused(
    engine: AsyncEngine, client: KwikClient, admin_user: User, *, in_transaction: bool
) -> None:
    """After any two operations the database holds what the code says, and only what would lose work was refused."""
    for sequence in product(OPERATIONS, repeat=2):
        async with rolled_back_session(engine) as session, bind_app_sessions(client.app, session):
            targets = {SESSION: session, CLIENT: KwikClient(client.app)}
            targets[CLIENT]._bind(session)
            session.add(Role(name=OLD, is_active=True, creator_user_id=admin_user.id))
            await (session.flush() if in_transaction else session.commit())
            reading = Reading({OLD}, {SESSION: set()} if in_transaction else {})

            async with joined_session(session) as targets[SIBLING]:
                for step, (actor, operation) in enumerate(sequence):
                    role = Role(name=f"{ADDED}-{step}", is_active=True, creator_user_id=admin_user.id)
                    refused = False
                    try:
                        await perform(targets[actor], operation, role)
                    except pytest.fail.Exception:
                        refused = True
                    assert refused == reading.refuses(actor, operation), sequence
                    if not refused:
                        reading.apply(actor, operation, role.name)
            reading.apply(SIBLING, "rollback", "")
            await session.commit()
            reading.apply(SESSION, "commit", "")

            names = await session.scalars(select(Role.name).where(Role.name.startswith("kwik-test-sibling")))
            assert set(names) == reading.names, sequence
