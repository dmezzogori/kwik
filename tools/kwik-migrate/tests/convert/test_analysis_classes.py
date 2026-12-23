"""Tests for code that asks for the class of a session, an engine or the like, or that says it with ``cast``."""

from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis

from .snippets import ROUTE, converted_sources, names, source_analysis, text_at

IMPORTS = (
    "from typing import Any, cast\nfrom sqlalchemy import Connection, Engine\n"
    "from sqlalchemy.orm import sessionmaker\n"
    "engine = create_engine(1)\n"
)
GOES = "session.flush()\n    create_session(engine).flush()\n"


def body(analysis: Analysis) -> str:
    """Return the new source of the module ``app.m`` below the engine that it makes."""
    [source] = [text for path, text in converted_sources(analysis).items() if path.name == "m.py"]
    return source.partition("_engine(1)\n")[2]


def questions(analysis: Analysis) -> list[tuple[str, str]]:
    """Return the classes that are asked for of an object that is not known, each as it is written."""
    return [(text_at(analysis, site), cls.rpartition(".")[2]) for site, cls in analysis.class_questions.items()]


@pytest.mark.parametrize(
    ("code", "changed"),
    [
        ("print(isinstance(session, Session))", "print(isinstance(session, AsyncSession))"),
        ("print(isinstance(ctx.session, (int, Session)))", "print(isinstance(ctx.session, (int, AsyncSession)))"),
        ("print(isinstance(session, Session | None))", "print(isinstance(session, AsyncSession | None))"),
        ("print(not isinstance(engine, Engine))", "print(not isinstance(engine, AsyncEngine))"),
        ("print(type(session) is Session)", "print(type(session) is AsyncSession)"),
        ("print(type(session) in (Session, int))", "print(type(session) in (AsyncSession, int))"),
        ("x = cast(Session, session)", "x = cast(AsyncSession, session)"),
        ("x = cast('Session | None', ctx.state)", "x = cast('AsyncSession | None', ctx.state)"),
        ("x = cast(list[Session], [session])", "x = cast(list[AsyncSession], [session])"),
        (
            "match session:\n        case Session() as s:\n            s.commit()",
            "match session:\n        case AsyncSession() as s:\n            await s.commit()",
        ),
        (
            "match session:\n        case None | Session():\n            pass",
            "match session:\n        case None | AsyncSession():\n            pass",
        ),
    ],
)
def test_the_class_of_an_async_object(tmp_path: Path, code: str, changed: str) -> None:
    """It is the async one, so that the same code runs as before."""
    a = source_analysis(tmp_path, f"{IMPORTS}{ROUTE}{code}\n    {GOES}")
    assert changed in body(a)
    assert (questions(a), a.blocked) == ([], ())


@pytest.mark.parametrize(
    "code",
    [
        "old = Session(eng)\n    print(isinstance(old, Session), type(old) is Session, cast(Session, old))",
        "print(isinstance(eng, Engine))",
        "print(isinstance(session, (Session, Async)))",
        "match session:\n        case Session() | Async():\n            pass",
        "print(isinstance(session, Engine), isinstance(ctx, Session))",
        "print(issubclass(type(session), int), isinstance(session, int))",
        "KINDS = {Session: 1}\n    print(KINDS[Session])",
        "KINDS = (Session, Async)\n    print(isinstance(session, KINDS))",
        "KINDS = (Session, int)\n    print(isinstance(eng, KINDS))",
    ],
)
def test_a_class_that_stays(tmp_path: Path, code: str) -> None:
    """The object is sync for certain, or of another class, or the code asks for both."""
    more = "from sqlalchemy.ext.asyncio import AsyncSession as Async\n" if "Async" in code else ""
    a = source_analysis(tmp_path, f"{more}{IMPORTS}{ROUTE}{code}\n    {GOES}")
    assert code in body(a)
    assert questions(a) == []


@pytest.mark.parametrize(
    ("source", "asked"),
    [
        (f"def go(x):\n    return isinstance(x, Session)\n{ROUTE}go(session)\n    {GOES}", [("Session", "Session")]),
        (
            f"def go(x: Any):\n    return type(x) is Session\n{ROUTE}go(session)\n    {GOES}",
            [("Session", "Session")],
        ),
        (
            (
                f"def go(x: object):\n    match x:\n        case Session() | sessionmaker():\n            return 1\n"
                f"{ROUTE}go(session)\n    {GOES}"
            ),
            [("Session", "Session"), ("sessionmaker", "sessionmaker")],
        ),
        (
            (
                "def go(x: Session):\n    return isinstance(x, Session)\ndef script():\n    go(Session(eng))\n"
                f"{ROUTE}go(session)\n    {GOES}"
            ),
            [("Session", "Session")],
        ),
        # Nothing in sight calls ``start``, but the engine of the module is async for it too.
        (
            f"def go(e):\n    return type(e) is Engine\ndef start():\n    go(engine)\n{ROUTE}{GOES}",
            [("Engine", "Engine")],
        ),
        (f"{ROUTE}made(lambda session: isinstance(session, Session))\n    {GOES}", [("Session", "Session")]),
        # What the function awaits is reported, and has to be written by hand.
        (
            f"def go(x):\n    return x.scalar(1) if isinstance(x, Session) else x\n{ROUTE}go(session)\n    {GOES}",
            [("Session", "Session")],
        ),
        # The variable may be used for other objects too.
        (f"KINDS = (Session, Engine)\n{ROUTE}print(isinstance(session, KINDS))\n    {GOES}", [("KINDS", "Session")]),
        (
            f"{ROUTE}kinds = Session | None\n    print(isinstance(session, (int, kinds)))\n    {GOES}",
            [("kinds", "Session")],
        ),
        (
            f"{ROUTE}x = session if ctx else Session(eng)\n    print(isinstance(x, Session))\n    {GOES}",
            [("Session", "Session")],
        ),
    ],
)
def test_the_class_of_an_object_that_is_not_known(tmp_path: Path, source: str, asked: list[tuple[str, str]]) -> None:
    """Nothing changes, and the table says where a person has to look."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert "route" in names(a)
    assert questions(a) == asked


@pytest.mark.parametrize(
    "source",
    [
        f"def go(x):\n    return isinstance(x, Session)\n{ROUTE}return 1\n",
        f"def go(x):\n    return isinstance(x, Session)\ndef script():\n    go(Session(eng))\n{ROUTE}{GOES}",
        "def go(x: Session):\n    return isinstance(x, Session)\ndef script():\n    go(Session(eng))\n",
    ],
)
def test_a_question_in_code_that_stays_sync(tmp_path: Path, source: str) -> None:
    """Nothing async gets there."""
    a = source_analysis(tmp_path, f"{IMPORTS}{source}")
    assert a.class_questions == {}
    assert a.retyped_elsewhere == ()


DISPATCHED = "@functools.singledispatch\ndef save(x): ...\n"
SAVES = "def save_session({}):\n    session.commit()\n"
SAVED = f"{DISPATCHED}@save.register({{}})\n{SAVES}{ROUTE}session.flush()\n    save(session)\n    {{}}\n"


def test_a_function_for_the_class_of_an_async_object(tmp_path: Path) -> None:
    """The class that is written on it is the async one too, or ``singledispatch`` runs the general function."""
    a = source_analysis(tmp_path, f"{IMPORTS}{SAVED.format('Session', 'session: Session', 'save_session(session)')}")
    assert "@save.register(AsyncSession)\nasync def save_session(session: AsyncSession):" in body(a)
    assert questions(a) == []


def test_a_function_for_a_class_without_a_type(tmp_path: Path) -> None:
    """What it gets is not known: its class is to be looked at, in a project that has something async."""
    a = source_analysis(tmp_path / "a", f"{IMPORTS}{SAVED.format('Session', 'session', '')}")
    assert questions(a) == [("Session", "Session")]
    source = f"{IMPORTS.partition('engine =')[0]}{DISPATCHED}@save.register(Session)\n{SAVES.format('session')}"
    assert questions(source_analysis(tmp_path / "b", source)) == []
    other = SAVED.format("Session", "session", "").replace("@functools.singledispatch", "@wrap")
    assert questions(source_analysis(tmp_path / "c", f"{IMPORTS}{other}")) == []
