"""
The contract of the 2.0 test plugin and of the lazy-raise emulation the 2.0 suite runs under.

Every coroutine test and every async fixture runs on one event loop per test session; a project that does not set
`asyncio_mode = "auto"` and `asyncio_default_fixture_loop_scope = "session"` gets a usage error; a coroutine that is
never awaited fails its test.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import ForeignKey, create_engine, event, select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, selectinload, sessionmaker

from tests._next.support import lazy_raise_listener
from tests._next.testing.inner_run import LIMIT_SECONDS

if TYPE_CHECKING:
    from collections.abc import Generator

PLUGIN = "kwik._next.testing.plugin"
MODE_SETTING = "asyncio_mode"
LOOP_SCOPE_SETTING = "asyncio_default_fixture_loop_scope"
SETTINGS = f"[pytest]\n{MODE_SETTING} = auto\n{LOOP_SCOPE_SETTING} = session\n"
FORGOTTEN_AWAIT = "async def f(): pass\ndef test_x():\n    f()\n"
CHILD_COUNT = 2


class _Base(DeclarativeBase):
    """Declarative base of the local models; their tables live only in an in-memory SQLite database."""


class Parent(_Base):
    """A parent row with children."""

    __tablename__ = "lazy_raise_parent"

    id: Mapped[int] = mapped_column(primary_key=True)
    children: Mapped[list[Child]] = relationship(back_populates="parent")


class Child(_Base):
    """A child row of a parent."""

    __tablename__ = "lazy_raise_child"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey(Parent.id))
    parent: Mapped[Parent] = relationship(back_populates="children")


class LazyRaiseSession(Session):
    """A session class that carries the lazy-raise listener."""


@pytest.fixture
def sqlite_sessions() -> Generator[sessionmaker[Session], None, None]:
    """Sessions on an in-memory SQLite database holding one parent with two children, without the listener."""
    engine = create_engine("sqlite://")
    _Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory.begin() as session:
        session.add(Parent(children=[Child() for _ in range(CHILD_COUNT)]))
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def lazy_raise_sessions(sqlite_sessions: sessionmaker[Session]) -> Generator[sessionmaker[Session], None, None]:
    """Return the same sessions, of a local session class that carries `lazy_raise_listener`."""
    event.listen(LazyRaiseSession, "do_orm_execute", lazy_raise_listener)
    try:
        yield sessionmaker(sqlite_sessions.kw["bind"], class_=LazyRaiseSession)
    finally:
        event.remove(LazyRaiseSession, "do_orm_execute", lazy_raise_listener)


@pytest.fixture(scope="session")
async def session_loop() -> asyncio.AbstractEventLoop:
    """Return the event loop that session-scoped async fixtures run on."""
    return asyncio.get_running_loop()


async def test_unmarked_test_runs_on_session_loop(session_loop: asyncio.AbstractEventLoop) -> None:
    """A coroutine test without a marker runs on the loop of the session fixtures."""
    assert asyncio.get_running_loop() is session_loop


@pytest.mark.asyncio
async def test_bare_marked_test_runs_on_session_loop(session_loop: asyncio.AbstractEventLoop) -> None:
    """A coroutine test with a bare `asyncio` marker runs on the loop of the session fixtures."""
    assert asyncio.get_running_loop() is session_loop


@pytest.mark.asyncio(loop_scope="function")
async def test_marker_loop_scope_is_kept(session_loop: asyncio.AbstractEventLoop) -> None:
    """A coroutine test whose `asyncio` marker names a loop scope keeps it."""
    assert asyncio.get_running_loop() is not session_loop


def test_real_bcrypt_marker_registered(pytestconfig: pytest.Config) -> None:
    """The `real_bcrypt` marker is registered, so `--strict-markers` accepts it."""
    assert any(line.startswith("real_bcrypt") for line in pytestconfig.getini("markers"))


def test_missing_loop_scope_setting_is_a_usage_error(pytester: pytest.Pytester) -> None:
    """A project without `asyncio_default_fixture_loop_scope = "session"` stops with a usage error naming it."""
    pytester.makeini("[pytest]\nasyncio_mode = auto\n")

    # pytest-asyncio warns about the unset setting in the inner run, which shares this process.
    with pytest.warns(pytest.PytestDeprecationWarning, match=LOOP_SCOPE_SETTING):
        result = pytester.runpytest("-p", PLUGIN)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f'*{LOOP_SCOPE_SETTING} = "session"*'])


@pytest.mark.parametrize(("ini", "options"), [("", ()), ("asyncio_mode = auto\n", ("--asyncio-mode=strict",))])
def test_the_strict_mode_is_a_usage_error(pytester: pytest.Pytester, ini: str, options: tuple[str, ...]) -> None:
    """In the strict mode of pytest-asyncio, its default, no async fixture works; the error names both settings."""
    pytester.makeini(f"[pytest]\n{LOOP_SCOPE_SETTING} = session\n{ini}")

    result = pytester.runpytest("-p", PLUGIN, *options)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f'*{MODE_SETTING} = "auto"*{LOOP_SCOPE_SETTING} = "session"*'])


@pytest.mark.parametrize("blocked", ["warnings", "unraisableexception"])
def test_a_run_that_cannot_see_a_missing_await_is_a_usage_error(pytester: pytest.Pytester, blocked: str) -> None:
    """Without one of pytest's plugins that report the warning, a forgotten `await` would pass."""
    pytester.makeini(SETTINGS)
    pytester.makepyfile(FORGOTTEN_AWAIT)

    result = pytester.runpytest_subprocess("-p", PLUGIN, "-p", f"no:{blocked}", timeout=LIMIT_SECONDS)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"*-p no:{blocked}*--disable-warnings*"])


def test_the_summary_of_warnings_can_be_hidden(pytester: pytest.Pytester) -> None:
    """`--disable-warnings`, which the error names, leaves the check alone."""
    pytester.makeini(SETTINGS)
    pytester.makepyfile(FORGOTTEN_AWAIT)

    pytester.runpytest_subprocess("-p", PLUGIN, "--disable-warnings", timeout=LIMIT_SECONDS).assert_outcomes(failed=1)


def test_never_awaited_coroutine_fails(pytester: pytest.Pytester) -> None:
    """A test that creates a coroutine and never awaits it fails."""
    pytester.makeini(SETTINGS)
    pytester.makepyfile(FORGOTTEN_AWAIT)

    pytester.runpytest("-p", PLUGIN).assert_outcomes(failed=1)


def test_lazy_raise_listener_on_local_models(lazy_raise_sessions: sessionmaker[Session]) -> None:
    """Under the listener a relationship not loaded by the query raises; loaded by an eager option it reads."""
    with lazy_raise_sessions() as session:
        parent = session.scalars(select(Parent)).one()
        with pytest.raises(InvalidRequestError, match="lazy='raise'"):
            _ = parent.children

    with lazy_raise_sessions() as session:
        parent = session.scalars(select(Parent).options(selectinload(Parent.children))).one()
        assert len(parent.children) == CHILD_COUNT


def test_lazy_raise_is_inert_outside_test_databases(sqlite_sessions: sessionmaker[Session]) -> None:
    """The autouse emulation acts only on the test databases; a session on another database lazy-loads."""
    with sqlite_sessions() as session:
        parent = session.scalars(select(Parent)).one()
        assert len(parent.children) == CHILD_COUNT
