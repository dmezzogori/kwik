"""Callbacks of `after_rollback` run when a transaction ends without a commit, never beside those of `after_commit`."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

import anyio
import pytest
from fastapi import APIRouter
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.pool import NullPool

from kwik import database
from kwik.applications import Kwik
from kwik.database import (
    after_commit,
    after_rollback,
    async_session_scope,
    create_async_engine,
    create_async_session,
    create_async_session_factory,
)
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import AccessDeniedError
from kwik.testing.client import KwikClient
from kwik.testing.fixtures.transactions import rolled_back_session
from tests.support import POLL_SECONDS, WAIT_LIMIT, running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

KEPT = "kept"
UNDONE = "undone"
OTHER = "of the savepoint"
FAILURE = "something else went wrong"
UNKNOWN_END = "nobody knows whether it took effect"
SILENT_ROLLBACK = "PostgreSQL has rolled back"
# What a commit does, and the statements that defer it to there.
SLEEP = "PERFORM pg_sleep(20)"
SHUTDOWN = "RAISE 'terminating connection due to administrator command' USING ERRCODE = '57P01'"
DEFERRED = """
    CREATE FUNCTION pg_temp.at_the_commit() RETURNS trigger LANGUAGE plpgsql AS
        $$ BEGIN {}; RETURN NULL; END $$
    --
    CREATE TEMPORARY TABLE deferred (id int)
    --
    CREATE CONSTRAINT TRIGGER deferred AFTER INSERT ON deferred DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION pg_temp.at_the_commit()
    --
    INSERT INTO deferred VALUES (1)
"""
ASLEEP = text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event = 'PgSleep'")
DEADLINE_SECONDS = 0.05
BLOCKING_SECONDS = 0.2


@pytest.fixture
async def own_engine(settings: BaseKwikSettings) -> AsyncGenerator[AsyncEngine, None]:
    """Return an engine whose connections end with their sessions."""
    engine = create_async_engine(settings, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def kwik_session(own_engine: AsyncEngine) -> AsyncGenerator[KwikAsyncSession, None]:
    """Return a session with an engine of its own."""
    async with create_async_session(own_engine) as session:
        yield session


def note(session: AsyncSession | SyncSession, calls: list[str], name: str = "") -> None:
    """Register a callback for either end."""
    after_commit(session, calls.append, f"{KEPT} {name}".strip())
    after_rollback(session, calls.append, f"{UNDONE} {name}".strip())


def warnings(messages: list[str], text_of_it: str) -> list[str]:
    """Return the warnings of the log with this text."""
    return [message for message in messages if "WARNING" in message and text_of_it in message]


async def _roll_back(session: KwikAsyncSession) -> None:
    await session.rollback()


async def _close(session: KwikAsyncSession) -> None:
    await session.close()


async def _reset(session: KwikAsyncSession) -> None:
    await session.reset()


async def _invalidate(session: KwikAsyncSession) -> None:
    await session.invalidate()


async def _roll_back_in_run_sync(session: KwikAsyncSession) -> None:
    await session.run_sync(SyncSession.rollback)


async def _roll_back_the_transaction_and_close(session: KwikAsyncSession) -> None:
    transaction = session.get_transaction()
    assert transaction is not None
    await transaction.rollback()
    await session.close()


async def _fail_in_a_scope(session: KwikAsyncSession) -> None:
    with suppress(ValueError):
        async with async_session_scope(session=session, commit=True):
            raise ValueError(FAILURE)


async def _fail_to_flush_and_roll_back(session: KwikAsyncSession) -> None:
    with pytest.raises(DBAPIError):
        await session.execute(text("SELECT 1 / 0"))
    await session.rollback()


@pytest.mark.parametrize(
    "end",
    [
        _roll_back,
        _close,
        _reset,
        _invalidate,
        _roll_back_in_run_sync,
        _roll_back_the_transaction_and_close,
        _fail_in_a_scope,
        _fail_to_flush_and_roll_back,
    ],
)
@pytest.mark.parametrize("registered", ["in it", "before it"])
async def test_a_transaction_that_ends_without_a_commit(
    kwik_session: KwikAsyncSession, end: Callable[[KwikAsyncSession], Awaitable[None]], registered: str
) -> None:
    """Whether the callback was registered in the transaction, or before the first statement began one."""
    calls: list[str] = []
    if registered == "in it":
        await kwik_session.execute(text("SELECT 1"))
    note(kwik_session, calls)
    if registered == "before it":
        await kwik_session.execute(text("SELECT 1"))

    await end(kwik_session)

    assert calls == [UNDONE]
    await kwik_session.commit()
    await kwik_session.close()
    assert calls == [UNDONE]


@pytest.mark.parametrize("end", [_close, _reset, _invalidate, _fail_in_a_scope])
async def test_a_session_that_ends_before_its_first_statement(
    kwik_session: KwikAsyncSession, end: Callable[[KwikAsyncSession], Awaitable[None]]
) -> None:
    """A request can store a file and fail before it has sent anything."""
    calls: list[str] = []
    note(kwik_session, calls)

    await end(kwik_session)

    assert calls == [UNDONE]


async def test_a_rollback_without_a_transaction_does_nothing(kwik_session: KwikAsyncSession) -> None:
    """As in SQLAlchemy: what was registered waits for the next end, whichever that is."""
    calls: list[str] = []
    note(kwik_session, calls)

    await kwik_session.rollback()
    assert calls == []
    await kwik_session.commit()

    assert calls == [KEPT]


async def test_the_block_of_a_transaction(kwik_session: KwikAsyncSession) -> None:
    """An error in it rolls back, as `rollback()` of the transaction does, and a clean end commits."""
    calls: list[str] = []

    with suppress(ValueError):
        async with kwik_session.begin():
            note(kwik_session, calls, "1")
            raise ValueError(FAILURE)
    assert calls == [f"{UNDONE} 1"]
    transaction = await kwik_session.begin()
    note(kwik_session, calls, "2")
    await transaction.rollback()
    assert calls == [f"{UNDONE} 1", f"{UNDONE} 2"]
    async with kwik_session.begin():
        note(kwik_session, calls, "3")
    assert calls == [f"{UNDONE} 1", f"{UNDONE} 2", f"{KEPT} 3"]


@pytest.mark.parametrize("end", ["commit", "rollback"])
@pytest.mark.parametrize("savepoint_end", ["commit", "rollback"])
async def test_a_savepoint(kwik_session: KwikAsyncSession, end: str, savepoint_end: str) -> None:
    """What was registered in one that is rolled back is undone, whatever comes of the rest, and when that has ended."""
    calls: list[str] = []
    note(kwik_session, calls)
    savepoint = await kwik_session.begin_nested()
    async with kwik_session.begin_nested():
        note(kwik_session, calls, OTHER)
    await getattr(savepoint, savepoint_end)()
    note(kwik_session, calls, "after it")
    await kwik_session.run_sync(lambda session: session.execute(text("SELECT 1")))
    assert calls == []

    await getattr(kwik_session, end)()

    rest = KEPT if end == "commit" else UNDONE
    inner = f"{rest if savepoint_end == 'commit' else UNDONE} {OTHER}"
    assert sorted(calls) == sorted([rest, inner, f"{rest} after it"])


async def test_a_savepoint_that_a_failed_flush_ends(kwik_session: KwikAsyncSession) -> None:
    """The release fails before anything is known to be kept, and the transaction around it goes on."""
    calls: list[str] = []
    await kwik_session.execute(text("CREATE TEMPORARY TABLE shelves (id int PRIMARY KEY) ON COMMIT DROP"))

    with suppress(IntegrityError):
        async with kwik_session.begin_nested():
            note(kwik_session, calls, OTHER)
            await kwik_session.execute(text("INSERT INTO shelves VALUES (1), (1)"))
    note(kwik_session, calls)
    await kwik_session.commit()

    assert calls == [f"{UNDONE} {OTHER}", KEPT]


def _nothing_else(session: SyncSession) -> None:
    """Leave a transaction that commits."""
    session.execute(text("SELECT 1"))


def _violate_a_deferred_key(session: SyncSession) -> None:
    """Leave a transaction whose commit PostgreSQL refuses."""
    session.execute(text("CREATE TEMPORARY TABLE shelves (id int PRIMARY KEY) ON COMMIT DROP"))
    session.execute(
        text(
            "CREATE TEMPORARY TABLE books (shelf_id int REFERENCES shelves DEFERRABLE INITIALLY DEFERRED) "
            "ON COMMIT DROP"
        )
    )
    session.execute(text("INSERT INTO books VALUES (1)"))


def _lose_the_connection(session: SyncSession) -> None:
    """Leave a transaction whose connection the server has ended."""
    backend = session.scalar(text("SELECT pg_backend_pid()"))
    with session.get_bind().connect() as other:  # type: ignore[union-attr] - an engine
        other.execute(text("SELECT pg_terminate_backend(:backend, 5000)"), {"backend": backend})


def _ignore_an_error(session: SyncSession) -> None:
    """Leave a transaction that PostgreSQL will not commit, without a rollback."""
    with suppress(DBAPIError):
        session.execute(text("SELECT 1 / 0"))


def _defer(work: str) -> Work:
    """Return what leaves a transaction whose commit does the work."""

    def leave(session: SyncSession) -> None:
        for statement in DEFERRED.format(work).split("--"):
            session.execute(text(statement))

    return leave


type Work = Callable[[SyncSession], None]

DEFER_SOMETHING_SLOW = _defer(SLEEP)


async def _commit(session: KwikAsyncSession, work: Work) -> None:
    await session.run_sync(work)
    await session.commit()


async def _leave_the_block(session: KwikAsyncSession, work: Work) -> None:
    async with session.begin():
        await session.run_sync(work)


async def _commit_what_was_begun(session: KwikAsyncSession, work: Work) -> None:
    transaction = await session.begin()
    await session.run_sync(work)
    await transaction.commit()


async def _commit_the_transaction(session: KwikAsyncSession, work: Work) -> None:
    await session.run_sync(work)
    transaction = session.get_transaction()
    assert transaction is not None
    await transaction.commit()


async def _commit_in_run_sync(session: KwikAsyncSession, work: Work) -> None:
    def both(sync: SyncSession) -> None:
        work(sync)
        sync.commit()

    await session.run_sync(both)


async def _commit_the_transaction_in_run_sync(session: KwikAsyncSession, work: Work) -> None:
    def both(sync: SyncSession) -> None:
        work(sync)
        transaction = sync.get_transaction()
        assert transaction is not None
        transaction.commit()

    await session.run_sync(both)


async def _leave_the_block_in_run_sync(session: KwikAsyncSession, work: Work) -> None:
    def both(sync: SyncSession) -> None:
        with sync.begin():
            work(sync)

    await session.run_sync(both)


WAYS = [
    _commit,
    _leave_the_block,
    _commit_what_was_begun,
    _commit_the_transaction,
    _commit_in_run_sync,
    _commit_the_transaction_in_run_sync,
    _leave_the_block_in_run_sync,
]
# Where kwik does not see the error of the commit, and so cannot tell a refused one from a lost one.
UNSEEN = [_commit_the_transaction, _commit_the_transaction_in_run_sync, _leave_the_block_in_run_sync]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize(
    ("work", "ran", "warning"),
    [
        (_nothing_else, [KEPT], None),
        (_violate_a_deferred_key, [UNDONE], None),
        (_lose_the_connection, [], UNKNOWN_END),
        (_ignore_an_error, [UNDONE], SILENT_ROLLBACK),
        (DEFER_SOMETHING_SLOW, [], UNKNOWN_END),
    ],
)
async def test_how_a_commit_ends(  # noqa: PLR0913, PLR0917 - the fixtures and what differs
    kwik_session: KwikAsyncSession,
    own_engine: AsyncEngine,
    loguru_messages: list[str],
    way: Callable[[KwikAsyncSession, Work], Awaitable[None]],
    work: Work,
    ran: list[str],
    warning: str | None,
) -> None:
    """
    Kept, refused, lost, answered with a rollback, and cancelled: never the callback of the other end.

    When nobody can know the end, neither of the two runs, and the log says so.
    """
    calls: list[str] = []

    def register_and_work(session: SyncSession) -> None:
        note(session, calls)
        work(session)

    commit = asyncio.create_task(way(kwik_session, register_and_work))
    if work is DEFER_SOMETHING_SLOW:
        # The statement before the commit does not sleep, so the commit has begun.
        async with own_engine.connect() as other, asyncio.timeout(WAIT_LIMIT):
            while not await other.scalar(ASLEEP):
                await other.rollback()
                await asyncio.sleep(POLL_SECONDS)
        commit.cancel()
    with suppress(DBAPIError, asyncio.CancelledError):
        await commit
    await kwik_session.close()

    if way is _commit_the_transaction and work is _nothing_else:
        # As its docstring says: the callbacks wait for a commit that runs them, and the close drops them.
        ran = []
    if way in UNSEEN and work is _violate_a_deferred_key:
        ran, warning = [], UNKNOWN_END
    assert calls == ran
    for text_of_it in (UNKNOWN_END, SILENT_ROLLBACK):
        assert len(warnings(loguru_messages, text_of_it)) == (text_of_it == warning)


@pytest.mark.parametrize("end", [AsyncSession.commit, AsyncSession.rollback])
async def test_a_block_whose_transaction_has_ended_in_it(
    kwik_session: KwikAsyncSession, loguru_messages: list[str], end: Callable[[AsyncSession], Awaitable[None]]
) -> None:
    """Nothing is left to commit when the block ends, and the next transaction has an end of its own."""
    calls: list[str] = []
    async with kwik_session.begin():
        await kwik_session.execute(text("SELECT 1"))
        await end(kwik_session)

    note(kwik_session, calls)
    await kwik_session.execute(text("SELECT 1"))
    await kwik_session.rollback()

    assert calls == [UNDONE]
    assert warnings(loguru_messages, UNKNOWN_END) == []


@pytest.mark.parametrize(
    ("failing", "ran", "warning"),
    [([], [KEPT], None), (["second"], [], UNKNOWN_END), (["first", "second"], [UNDONE], SILENT_ROLLBACK)],
)
async def test_a_failed_statement_on_two_engines(  # noqa: PLR0913, PLR0917 - the fixtures and what differs
    settings: BaseKwikSettings,
    own_engine: AsyncEngine,
    loguru_messages: list[str],
    failing: list[str],
    ran: list[str],
    warning: str | None,
) -> None:
    """PostgreSQL keeps what is on the other connection, so neither callback is right when only one has failed."""
    calls: list[str] = []
    other = create_async_engine(settings, poolclass=NullPool)
    engines = {"first": own_engine, "second": other}
    try:
        async with create_async_session(own_engine) as session:
            note(session, calls)
            for name, engine in engines.items():
                bound = {"bind": engine.sync_engine}
                await session.execute(text("SELECT 1"), bind_arguments=bound)
                if name in failing:
                    with pytest.raises(DBAPIError):
                        await session.execute(text("SELECT 1 / 0"), bind_arguments=bound)
            await session.commit()
    finally:
        await other.dispose()

    assert calls == ran
    for text_of_it in (UNKNOWN_END, SILENT_ROLLBACK):
        assert len(warnings(loguru_messages, text_of_it)) == (text_of_it == warning)


async def test_a_cancellation_while_the_callbacks_run(
    kwik_session: KwikAsyncSession, loguru_messages: list[str]
) -> None:
    """One of asyncio ends them, unlike one of AnyIO, and the log says which have not run to their end."""
    calls: list[str] = []
    has_begun = asyncio.Event()

    async def wait() -> None:
        has_begun.set()
        await asyncio.Event().wait()

    class Removal:
        subject = "manuals/one"

        def __call__(self) -> None:
            calls.append(self.subject)

    async def work() -> None:
        after_rollback(kwik_session, calls.append, OTHER)
        after_rollback(kwik_session, wait)
        after_rollback(kwik_session, Removal())
        await kwik_session.execute(text("SELECT 1"))
        await kwik_session.rollback()

    task = asyncio.create_task(work())
    await has_begun.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls == [OTHER]
    [warning] = warnings(loguru_messages, "after-rollback callbacks")
    assert "2 of 3" in warning
    assert Removal.subject in warning


async def test_a_commit_that_fails_in_its_flush(kwik_session: KwikAsyncSession) -> None:
    """Nothing was sent to commit, so that is a rollback."""
    calls: list[str] = []

    def fail(*_: object) -> None:
        raise ValueError(FAILURE)

    database.event.listen(kwik_session.sync_session, "before_commit", fail)
    note(kwik_session, calls)
    with pytest.raises(ValueError, match=FAILURE):
        await kwik_session.commit()
    await kwik_session.rollback()

    assert calls == [UNDONE]


async def test_the_session_goes_on_after_each_end(kwik_session: KwikAsyncSession, loguru_messages: list[str]) -> None:
    """The end of one transaction says nothing about the next."""
    calls: list[str] = []
    for number, work in enumerate((_violate_a_deferred_key, _ignore_an_error, _lose_the_connection), start=1):
        note(kwik_session, calls, str(number))
        with suppress(DBAPIError):
            await _commit(kwik_session, work)
        await kwik_session.rollback()
    note(kwik_session, calls, "4")
    await kwik_session.rollback()
    await kwik_session.execute(text("SELECT 1"))
    await kwik_session.rollback()
    note(kwik_session, calls, "5")
    await kwik_session.commit()

    assert calls == [f"{UNDONE} 1", f"{UNDONE} 2", f"{UNDONE} 4", f"{KEPT} 5"]
    assert len(warnings(loguru_messages, UNKNOWN_END)) == 1


async def test_a_second_commit_says_nothing_of_the_first(
    kwik_session: KwikAsyncSession, loguru_messages: list[str]
) -> None:
    """The first has got no answer, and the error of the second is one of SQLAlchemy."""
    calls: list[str] = []
    note(kwik_session, calls)
    with suppress(DBAPIError):
        await _commit(kwik_session, _lose_the_connection)
    with pytest.raises(InvalidRequestError):
        await kwik_session.commit()
    await kwik_session.rollback()

    assert calls == []
    assert len(warnings(loguru_messages, UNKNOWN_END)) == 1


async def test_two_transactions_in_run_sync(kwik_session: KwikAsyncSession, loguru_messages: list[str]) -> None:
    """The second commit is refused, which tells nothing of the first, whose end nobody knows."""
    calls: list[str] = []

    def work(session: SyncSession) -> None:
        for name, fail in (("1", _lose_the_connection), ("2", _violate_a_deferred_key)):
            note(session, calls, name)
            fail(session)
            with suppress(DBAPIError):
                session.commit()
            session.rollback()

    await kwik_session.run_sync(work)

    assert calls == [f"{UNDONE} 2"]
    assert len(warnings(loguru_messages, UNKNOWN_END)) == 1


@pytest.mark.parametrize("way", [_commit, _leave_the_block, _commit_what_was_begun])
async def test_a_lost_commit_with_an_open_savepoint(
    kwik_session: KwikAsyncSession,
    loguru_messages: list[str],
    way: Callable[[KwikAsyncSession, Work], Awaitable[None]],
) -> None:
    """The commit releases the savepoint first, and fails there."""
    calls: list[str] = []

    def leave_a_savepoint(session: SyncSession) -> None:
        note(session, calls)
        session.begin_nested()
        note(session, calls, OTHER)
        _lose_the_connection(session)

    with suppress(DBAPIError):
        await way(kwik_session, leave_a_savepoint)
    await kwik_session.close()

    # The savepoint was not released, so nothing was committed. Only `commit()` of the session, which releases it before
    # it begins with the transaction, can know that of the rest too.
    knows = way is _commit
    assert sorted(calls) == [UNDONE, f"{UNDONE} {OTHER}"][0 if knows else 1 :]
    assert len(warnings(loguru_messages, UNKNOWN_END)) == (not knows)


async def test_the_block_of_a_commit_that_is_refused(kwik_session: KwikAsyncSession) -> None:
    """The transaction has ended with the block, so nothing waits for the close."""
    calls: list[str] = []

    with suppress(IntegrityError):
        await _leave_the_block(kwik_session, lambda session: (note(session, calls), _violate_a_deferred_key(session)))

    assert calls == [UNDONE]


async def test_a_server_that_goes_during_the_commit(kwik_session: KwikAsyncSession, loguru_messages: list[str]) -> None:
    """A pooler in between can report that and keep the connection open."""
    calls: list[str] = []
    note(kwik_session, calls)
    with pytest.raises(DBAPIError) as caught:
        await _commit(kwik_session, _defer(SHUTDOWN))
    await kwik_session.close()

    assert not caught.value.connection_invalidated
    assert calls == []
    assert len(warnings(loguru_messages, UNKNOWN_END)) == 1


async def test_nothing_is_said_of_a_silent_rollback_without_callbacks(
    kwik_session: KwikAsyncSession, loguru_messages: list[str]
) -> None:
    """A route may answer a refused statement itself, and lose nothing by the rollback."""
    await _commit(kwik_session, _ignore_an_error)

    assert not warnings(loguru_messages, SILENT_ROLLBACK)


async def test_the_callbacks(kwik_session: KwikAsyncSession, loguru_messages: list[str]) -> None:
    """In their order, sync ones in a thread and async ones awaited; one that fails is logged and stops no other."""
    calls: list[str] = []

    async def record(name: str) -> None:
        await asyncio.sleep(0)
        calls.append(name)

    def fail() -> None:
        raise ValueError(FAILURE)

    async def register_again() -> None:
        after_rollback(kwik_session, calls.append, "later")

    after_rollback(kwik_session, calls.append, "first")
    after_rollback(kwik_session, fail)
    after_rollback(kwik_session, record, "second")
    after_rollback(kwik_session, lambda: record("third"))
    after_rollback(kwik_session, register_again)
    await kwik_session.execute(text("SELECT 1"))
    await kwik_session.rollback()
    assert calls == ["first", "second", "third"]
    assert [message for message in loguru_messages if "after-rollback callback" in message and FAILURE in message]

    await kwik_session.execute(text("SELECT 1"))
    await kwik_session.rollback()
    assert calls[-1] == "later"


async def test_the_callbacks_run_past_the_deadline_of_the_caller(own_engine: AsyncEngine) -> None:
    """The rollback has happened."""
    calls: list[str] = []

    async def slow() -> None:
        await anyio.sleep(BLOCKING_SECONDS)
        calls.append("slow")

    with anyio.move_on_after(DEADLINE_SECONDS):
        async with async_session_scope(session=create_async_session(own_engine), commit=True) as session:
            after_rollback(session, slow)
            await anyio.sleep(BLOCKING_SECONDS)

    assert calls == ["slow"]


async def test_a_scoped_session(own_engine: AsyncEngine) -> None:
    """Its registry has the session that counts."""
    calls: list[str] = []
    scoped = async_scoped_session(create_async_session_factory(own_engine), scopefunc=asyncio.current_task)

    after_rollback(scoped, calls.append, UNDONE)  # type: ignore[arg-type] - it has the methods of a session
    await scoped.remove()

    assert calls == [UNDONE]


async def test_what_cannot_be_registered(own_engine: AsyncEngine, kwik_session: KwikAsyncSession) -> None:
    """Nothing would run the callback of a session that is not kwik's."""
    async with AsyncSession(own_engine) as other:
        with pytest.raises(TypeError, match="after_rollback needs a KwikAsyncSession"):
            after_rollback(other, print)
    with pytest.raises(TypeError, match="after_rollback needs a callable"):
        after_rollback(kwik_session, "print")  # type: ignore[arg-type] - the mistake


async def test_a_close_that_is_refused_undoes_nothing(own_engine: AsyncEngine) -> None:
    """SQLAlchemy closes no session that is still getting its connection for another task."""
    calls: list[str] = []
    session = create_async_session(own_engine)
    note(session, calls)
    reading = asyncio.create_task(session.execute(text("SELECT 1")))
    await asyncio.sleep(0)

    with pytest.raises(database.IllegalStateChangeError):
        await session.close()
    assert calls == []
    await reading
    await session.commit()
    await session.close()

    assert calls == [KEPT]


async def test_requests(settings: BaseKwikSettings) -> None:
    """One that fails undoes what it did, and one that succeeds does not."""
    calls: list[str] = []
    router = APIRouter()

    @router.post("/{end}")
    async def work(end: str, session: Session) -> None:
        note(session, calls, end)
        if end == "early":
            raise AccessDeniedError
        await session.execute(text("SELECT 1"))
        if end == "refused":
            raise AccessDeniedError
        if end == "ignored":
            await session.run_sync(_ignore_an_error)

    app = Kwik(settings=settings.model_copy(update={"API_V1_STR": ""}), api_router=router).app
    async with running(app), KwikClient(app) as client:
        for end in ("good", "early", "refused", "ignored"):
            await client.post(f"/{end}")

    assert calls == [f"{KEPT} good", f"{UNDONE} early", f"{UNDONE} refused", f"{UNDONE} ignored"]


async def test_the_session_of_a_test(engine: AsyncEngine) -> None:
    """What a test commits is kept until its end, and what it leaves is undone there."""
    calls: list[str] = []

    async with rolled_back_session(engine) as session:
        note(session, calls, "1")
        await session.execute(text("SELECT 1"))
        await session.commit()
        note(session, calls, "2")
        await session.execute(text("SELECT 1"))

    assert calls == [f"{KEPT} 1", f"{UNDONE} 2"]


async def test_a_commit_of_kwik_itself_leaves_the_callbacks(kwik_session: KwikAsyncSession) -> None:
    """It ends a transaction that the caller has not begun."""
    calls: list[str] = []
    note(kwik_session, calls)
    await kwik_session.execute(text("SELECT 1"))

    await database._commit_own_transaction(kwik_session)
    assert calls == []
    await kwik_session.close()

    assert calls == [UNDONE]
