"""`kwik.bridge`: sync callbacks of a library, called inside an async request, use the async API."""

from __future__ import annotations

import asyncio
import inspect
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import anyio
import anyio.lowlevel
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import async_scoped_session, async_session
from sqlalchemy.orm import Session

from kwik import bridge
from kwik.auth import AuthSession, InMemoryAuthSessionStore, open_session
from kwik.concurrency import run_blocking
from kwik.crud import Context, crud_users
from kwik.database import after_commit, create_async_session
from kwik.exceptions import InactiveUserError, KwikError
from kwik.models import Role, User
from kwik.security import decode_token
from tests.crud.models_for_tests import Child, Parent
from tests.shared import MARKER_PREFIX, marker_name

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

ANSWER = "the answer of the coroutine"
UNKNOWN_EMAIL = "nobody@example.com"
MISSING_USER_ID = -1
HOOK_ERROR = "the hook failed"
CHILD_NAME = "child"
REFUSED = {"error": "refused"}
BLOCK_SECONDS = 0.3
TICK_SECONDS = 0.01
MIN_TICKS_WHILE_BLOCKED = 5
MEETING_SECONDS = 5.0
OUTSIDE = "call_sync"
DURING_A_FLUSH = "flush"
SCRIPT_SECONDS = 30
# The function of the bridge creates a task on a loop that runs the first step of a task inside `create_task`.
EAGER_TASK_SCRIPT = """
import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from kwik import bridge


async def calling_wait():
    try:
        bridge.wait(asyncio.sleep(0))
    except RuntimeError as error:
        print(error)


async def main():
    loop = asyncio.get_running_loop()
    loop.set_task_factory(asyncio.eager_task_factory)
    async with AsyncSession() as session:
        await bridge.call_sync(session, lambda: bridge.wait(loop.create_task(calling_wait())))


asyncio.run(main())
"""


class _SqlStoreForTests(InMemoryAuthSessionStore):
    """A store that also writes a marker role for each auth session, and refuses inactive users."""

    def __init__(self, session: AsyncSession) -> None:
        """Write the marker roles through `session`."""
        super().__init__()
        self._session = session

    async def create(self, session: AuthSession) -> None:
        """Persist the record and its marker role, named by the auth session's id."""
        crud_users.is_active(await self._session.get_one(User, session.user_id))
        await super().create(session)
        role = Role(name=f"{MARKER_PREFIX}{session.id}", is_active=True, creator_user_id=session.user_id)
        self._session.add(role)
        await self._session.flush()


class _SignInHooks:
    """Hooks a library calls synchronously; they find the async session through the bridge."""

    def __init__(self, settings: BaseKwikSettings) -> None:
        """Mint tokens with `settings`."""
        self._settings = settings

    def check(self, email: str) -> bool:
        """Return whether a user has this email."""
        return self._user(email) is not None

    def issue(self, email: str) -> dict[str, str]:
        """Open an auth session for the user with this email and return its token, or an error."""
        user = self._user(email)
        assert user is not None
        store = _SqlStoreForTests(self._db())
        try:
            token = bridge.wait(open_session(user_id=user.id, settings=self._settings, store=store))
        except KwikError:
            return REFUSED
        return {"access_token": token.access_token}

    def _user(self, email: str) -> User | None:
        """Return the user with this email."""
        context = Context(session=self._db(), user=None)
        return bridge.wait(crud_users.get_by_email(email=email, context=context))

    def _db(self) -> AsyncSession:
        """Return the async session of the running request."""
        db = async_session(bridge.session())
        assert db is not None
        return db


async def _answer() -> str:
    """Give the loop a turn, then answer."""
    await anyio.lowlevel.checkpoint()
    return ANSWER


def _check_wait_raises(match: str) -> None:
    """Assert that `wait` raises here, and closes the coroutine so that Python does not warn about it."""
    coroutine = _answer()
    with pytest.raises(RuntimeError, match=match):
        bridge.wait(coroutine)
    assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED


def _marker_role(creator_user_id: int) -> Role:
    """Return a role of its own for a test to flush."""
    return Role(name=marker_name(), is_active=True, creator_user_id=creator_user_id)


async def test_a_hook_awaits_a_crud_method(session: KwikAsyncSession, settings: BaseKwikSettings) -> None:
    """A sync hook reads through an async CRUD method, on the session of the request."""
    hooks = _SignInHooks(settings)
    assert await bridge.call_sync(session, hooks.check, settings.FIRST_SUPERUSER) is True
    assert await bridge.call_sync(session, hooks.check, UNKNOWN_EMAIL) is False


async def test_a_hook_writes_and_catches_the_error_of_a_coroutine(
    session: KwikAsyncSession, settings: BaseKwikSettings, admin_user: User, inactive_user: User
) -> None:
    """A sync hook opens an auth session whose store writes to the request's session, and catches its refusal."""
    hooks = _SignInHooks(settings)
    issued = await bridge.call_sync(session, hooks.issue, admin_user.email)
    payload = decode_token(token=issued["access_token"], settings=settings)
    assert payload.sub == admin_user.id
    markers = select(func.count()).select_from(Role).where(Role.name.startswith(MARKER_PREFIX))
    assert await session.scalar(markers.where(Role.name == f"{MARKER_PREFIX}{payload.sid}")) == 1

    assert await bridge.call_sync(session, hooks.issue, inactive_user.email) == REFUSED
    assert await session.scalar(markers) == 1


async def test_arguments_and_result(session: KwikAsyncSession) -> None:
    """The function gets the arguments, whatever their names, and its result comes back."""

    def echo(*args: object, **kwargs: object) -> tuple[tuple[object, ...], dict[str, object]]:
        return args, kwargs

    expected = {"fn": "function", "session": "session"}
    assert await bridge.call_sync(session, echo, ANSWER, **expected) == ((ANSWER,), expected)


async def test_session_is_the_sync_view_of_the_session(session: KwikAsyncSession) -> None:
    """`session` gives the sync session while the function runs, and raises before and after."""
    with pytest.raises(RuntimeError, match=OUTSIDE):
        bridge.session()
    scoped = async_scoped_session(lambda: session, scopefunc=asyncio.current_task)
    for given in (session, scoped):
        assert await bridge.call_sync(given, bridge.session) is session.sync_session
    with pytest.raises(RuntimeError, match=OUTSIDE):
        bridge.session()


async def test_implicit_loads_work_in_the_bridge(session: KwikAsyncSession) -> None:
    """Code in the bridge reads what is not loaded yet; async code cannot."""
    parent = Parent(name="parent", children=[Child(name=CHILD_NAME)])
    session.add(parent)
    await session.flush()
    session.expire(parent)
    with pytest.raises(StatementError, match="MissingGreenlet"):
        _ = parent.children
    assert await bridge.call_sync(session, lambda: [child.name for child in parent.children]) == [CHILD_NAME]


async def test_wait_outside_the_bridge_is_refused(session: KwikAsyncSession) -> None:
    """Neither async code nor a plain `run_sync` block may call `wait`; a task it refuses runs on."""
    _check_wait_raises(OUTSIDE)
    await session.run_sync(lambda _sync_session: _check_wait_raises(OUTSIDE))
    task = asyncio.create_task(_answer())
    with pytest.raises(RuntimeError, match=OUTSIDE):
        bridge.wait(task)
    assert await task == ANSWER


async def test_wait_in_what_wait_runs_is_refused(session: KwikAsyncSession) -> None:
    """A coroutine and a worker thread that the function waits for cannot call `wait` themselves."""

    async def coroutine() -> None:
        _check_wait_raises(OUTSIDE)

    def function() -> str:
        bridge.wait(coroutine())
        bridge.wait(run_blocking(_check_wait_raises, OUTSIDE))
        return bridge.wait(_answer())

    assert await bridge.call_sync(session, function) == ANSWER


async def test_a_task_that_outlives_the_bridge_is_outside(session: KwikAsyncSession) -> None:
    """A task started from the bridge does not keep the session once the function returned."""
    returned = anyio.Event()
    sync_views: list[Session] = []

    async def outliving() -> None:
        sync_views.append(bridge.session())
        await returned.wait()
        with pytest.raises(RuntimeError, match=OUTSIDE):
            bridge.session()
        _check_wait_raises(OUTSIDE)

    async def start() -> None:
        group.start_soon(outliving)
        await anyio.lowlevel.checkpoint()

    async with anyio.create_task_group() as group:
        await bridge.call_sync(session, lambda: bridge.wait(start()))
        returned.set()
    assert sync_views == [session.sync_session]


def test_wait_in_a_task_started_eagerly_is_refused() -> None:
    """A task whose first step runs inside the function cannot call `wait`; a process of its own, as it could hang."""
    result = subprocess.run(  # noqa: S603 - the interpreter and the script are this test's own
        [sys.executable, "-c", EAGER_TASK_SCRIPT],
        capture_output=True,
        text=True,
        check=False,
        timeout=SCRIPT_SECONDS,
    )
    assert result.returncode == 0, result.stderr
    assert OUTSIDE in result.stdout


@pytest.mark.parametrize(
    ("target", "event_name"),
    [
        (Session, "before_flush"),
        (Role, "before_insert"),
        (Role, "after_insert"),
        (Session, "after_flush"),
        (Session, "after_flush_postexec"),
    ],
    ids=lambda value: value if isinstance(value, str) else value.__name__,
)
@pytest.mark.parametrize("flushed_by", ["function", "coroutine"])
async def test_wait_during_a_flush_is_refused(
    session: KwikAsyncSession, admin_user: User, target: type, event_name: str, flushed_by: str
) -> None:
    """`wait` raises in every event of a flush, also of one that a coroutine runs, and works again afterwards."""
    handled: list[str] = []

    def handler(*_arguments: object) -> None:
        _check_wait_raises(DURING_A_FLUSH)
        handled.append(event_name)

    def function() -> str:
        bridge.session().add(_marker_role(admin_user.id))
        if flushed_by == "function":
            bridge.session().flush()
        else:
            bridge.wait(session.flush())
        return bridge.wait(_answer())

    event.listen(target, event_name, handler)
    try:
        assert await bridge.call_sync(session, function) == ANSWER
    finally:
        event.remove(target, event_name, handler)
    assert handled == [event_name]


async def test_wait_is_refused_when_the_flag_of_a_flush_has_changed(
    session: KwikAsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without SQLAlchemy's flag nothing tells whether the session flushes; `wait` does not take that for a no."""
    monkeypatch.setattr(session.sync_session, "_flushing", None)

    await bridge.call_sync(session, _check_wait_raises, "SQLAlchemy")


async def test_wait_during_another_flush_of_a_coroutine_is_refused(
    session: KwikAsyncSession, engine: AsyncEngine, admin_user: User
) -> None:
    """A coroutine's flush of another session runs in a greenlet too, but it is not the function of the bridge."""
    handled: list[object] = []

    def handler(*arguments: object) -> None:
        _check_wait_raises(OUTSIDE)
        handled.append(arguments[-1])

    async def flush_another() -> Role:
        async with create_async_session(engine) as other:
            role = _marker_role(admin_user.id)
            other.add(role)
            await other.flush()
            return role

    event.listen(Role, "before_insert", handler)
    try:
        role = await bridge.call_sync(session, lambda: bridge.wait(flush_another()))
    finally:
        event.remove(Role, "before_insert", handler)
    assert handled == [role]


@pytest.mark.parametrize("flushed", ["other session", "outer session"])
async def test_wait_during_another_flush_of_the_function_works(
    session: KwikAsyncSession, engine: AsyncEngine, admin_user: User, flushed: str
) -> None:
    """Only a flush of the innermost session refuses `wait`: a function that flushes another one lets handlers wait."""
    answers: list[str] = []

    def handler(*_arguments: object) -> None:
        answers.append(bridge.wait(_answer()))

    def flush(sync_session: Session) -> None:
        sync_session.add(_marker_role(admin_user.id))
        sync_session.flush()

    event.listen(Role, "before_insert", handler)
    try:
        async with create_async_session(engine) as other:
            if flushed == "other session":
                await bridge.call_sync(session, flush, other.sync_session)
            else:
                nested = bridge.call_sync(other, flush, session.sync_session)
                await bridge.call_sync(session, lambda: bridge.wait(nested))
    finally:
        event.remove(Role, "before_insert", handler)
    assert answers == [ANSWER]


async def test_wait_works_after_a_failed_write(session: KwikAsyncSession) -> None:
    """A flush the database refuses is over: `wait` works before and after the rollback."""

    def function() -> tuple[str, str | None]:
        bridge.session().add(_marker_role(MISSING_USER_ID))
        with pytest.raises(IntegrityError):
            bridge.session().flush()
        answer = bridge.wait(_answer())
        bridge.session().rollback()
        return answer, bridge.wait(session.scalar(select(User.email).limit(1)))

    answer, email = await bridge.call_sync(session, function)
    assert answer == ANSWER
    assert email is not None


async def test_wait_works_after_a_handler_stopped_the_flush(session: KwikAsyncSession, admin_user: User) -> None:
    """A flush that a `before_flush` handler stops is over, also while its error is being handled."""

    def refuse(*_arguments: object) -> None:
        raise ValueError(HOOK_ERROR)

    def function() -> str:
        bridge.session().add(_marker_role(admin_user.id))
        try:
            bridge.session().flush()
        except ValueError:
            return bridge.wait(_answer())
        pytest.fail("the handler did not stop the flush")

    event.listen(session.sync_session, "before_flush", refuse)
    assert await bridge.call_sync(session, function) == ANSWER


async def test_wait_works_after_a_flush_with_nothing_to_write(session: KwikAsyncSession, admin_user: User) -> None:
    """A flush that finds nothing to write ends without the events that follow a write; it is over all the same."""

    def expunge(sync_session: Session, *_arguments: object) -> None:
        sync_session.expunge_all()

    def function() -> str:
        bridge.session().add(_marker_role(admin_user.id))
        bridge.session().flush()
        return bridge.wait(_answer())

    event.listen(session.sync_session, "before_flush", expunge)
    assert await bridge.call_sync(session, function) == ANSWER


async def test_a_commit_in_the_bridge_runs_the_after_commit_callbacks(
    session: KwikAsyncSession, admin_user: User
) -> None:
    """The callbacks of a sync commit have run when `call_sync` returns, as after any `run_sync` block."""
    calls: list[str] = []

    def function() -> list[str]:
        bridge.session().add(_marker_role(admin_user.id))
        after_commit(bridge.session(), calls.append, ANSWER)
        bridge.session().commit()
        return calls.copy()

    assert await bridge.call_sync(session, function) == []
    assert calls == [ANSWER]


async def test_nested_calls_restore_the_outer_one(session: KwikAsyncSession, engine: AsyncEngine) -> None:
    """A coroutine run by `wait` may use the bridge on another session; the outer session comes back, also on error."""

    def inner() -> Session:
        assert bridge.wait(_answer()) == ANSWER
        return bridge.session()

    def failing() -> None:
        raise InactiveUserError

    def outer(other: KwikAsyncSession) -> list[Session]:
        seen = [bridge.session(), bridge.wait(bridge.call_sync(other, inner)), bridge.session()]
        with pytest.raises(InactiveUserError):
            bridge.wait(bridge.call_sync(other, failing))
        assert bridge.wait(_answer()) == ANSWER
        return [*seen, bridge.session()]

    async with create_async_session(engine) as other:
        seen = await bridge.call_sync(session, outer, other)
        assert seen == [session.sync_session, other.sync_session, session.sync_session, session.sync_session]


async def test_the_exception_of_the_function_propagates(session: KwikAsyncSession) -> None:
    """What the function raises reaches the caller unchanged, and the bridge is closed."""
    error = RuntimeError(HOOK_ERROR)

    def function() -> None:
        bridge.wait(_answer())
        raise error

    with pytest.raises(RuntimeError) as raised:
        await bridge.call_sync(session, function)
    assert raised.value is error
    with pytest.raises(RuntimeError, match=OUTSIDE):
        bridge.session()


async def test_tasks_use_the_bridge_at_once(engine: AsyncEngine) -> None:
    """Two tasks in the bridge at the same time each see their own session."""
    arrived = (anyio.Event(), anyio.Event())
    seen: dict[int, bool] = {}

    async def meet(index: int) -> None:
        arrived[index].set()
        await arrived[1 - index].wait()

    def function(index: int) -> list[Session]:
        before = bridge.session()
        bridge.wait(meet(index))
        return [before, bridge.session()]

    async def use(index: int) -> None:
        async with create_async_session(engine) as own:
            views = await bridge.call_sync(own, function, index)
            seen[index] = all(view is own.sync_session for view in views)

    with anyio.fail_after(MEETING_SECONDS):
        async with anyio.create_task_group() as group:
            group.start_soon(use, 0)
            group.start_soon(use, 1)
    assert seen == {0: True, 1: True}


async def test_a_blocking_call_in_a_worker_thread_keeps_the_loop_running(session: KwikAsyncSession) -> None:
    """A ticker on the loop keeps ticking while the function waits for a blocking call."""
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await anyio.sleep(TICK_SECONDS)
            ticks += 1

    def function() -> int:
        before = ticks
        bridge.wait(run_blocking(time.sleep, BLOCK_SECONDS))
        return ticks - before

    async with anyio.create_task_group() as group:
        group.start_soon(ticker)
        ticks_during = await bridge.call_sync(session, function)
        group.cancel_scope.cancel()
    assert ticks_during >= MIN_TICKS_WHILE_BLOCKED
