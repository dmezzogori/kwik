"""
Tests for a plain ``with`` on a context manager that yields an async session, however it gets there.

``async with`` raises for one of ``@contextmanager``: only what it gives is async. In each way, ``HELD`` is what makes
the context manager, and ``s`` is what ``with`` gives.
"""

from pathlib import Path

import pytest

from .snippets import Project, convert_files

DB = """from contextlib import asynccontextmanager, contextmanager
from sqlalchemy.orm import Session
@contextmanager
def lent(session: Session):
    yield session
@asynccontextmanager
async def scope(session: Session):
    yield session
class Both:
    def __init__(self, session: Session):
        self.session = session
    def __enter__(self):
        return self.session
    def __exit__(self, *_): ...
    async def __aenter__(self):
        return self.session
    async def __aexit__(self, *_): ...
"""
IMPORTS = """import contextlib, copy, functools, vendor
from collections import deque
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import cache, cached_property, partial
from types import SimpleNamespace
from typing import Any, NamedTuple, cast
from sqlalchemy.orm import Session
from app.db import Both, lent, scope
"""


def in_function(*lines: str, before: str = "") -> str:
    """Return a function with a session, and what is before it in the module."""
    return f"{before}def run(session: Session):\n" + "".join(f"    {line}\n" for line in lines)


def with_(held: str, depth: int = 0) -> tuple[str, str]:
    """Return the lines of a ``with`` that uses what it gives."""
    return f"{'    ' * depth}with {held} as s:", f"{'    ' * depth}    s.scalar(1)"


def in_class(*lines: str, entered: str = "self.held", imports: str = "") -> str:
    """Return a class with a session, whose method enters what its other code gives."""
    code = "".join(f"    {line}\n" for line in (*lines, "def one(self):", *with_(entered, 1)))
    return f"{imports}class A:\n{code}def run(session: Session):\n    A(session).one()\n"


INIT = ("def __init__(self, session: Session):", "    self.session = session")
MAKE = "def make(session: Session):\n    return HELD\n"
PAIR = "def make(session: Session):\n    return HELD, 1\n"
DELEGATED = f"{MAKE.replace('return', 'yield')}def both(session: Session):\n    yield from make(session)\n"
WRAPS = "def managed(function):\n    {}\n    return inner\n@managed\n"
CALLS = "@functools.wraps(function)\n    def inner(*args, **kwargs):\n        {}"
RUNS = WRAPS.format(CALLS.format("return function(*args, **kwargs)"))
"""A decorator that only calls the function, above the next one."""
WAYS = {
    "itself": in_function(*with_("HELD")),
    "a variable": in_function("held = HELD", *with_("held")),
    "an attribute": in_class("def __init__(self, session: Session):", "    self.held = HELD"),
    "an attribute that other code sets": in_function(
        "a = A()", "a.held = HELD", *with_("a.held"), before="class A: ...\n"
    ),
    "a property": in_class(*INIT, "@property", "def held(self):", "    session = self.session", "    return HELD"),
    "a cached property": in_class(
        *INIT, "@cached_property", "def held(self):", "    session = self.session", "    return HELD"
    ),
    "a method": in_class(
        *INIT, "def held(self):", "    session = self.session", "    return HELD", entered="self.held()"
    ),
    "a conditional": in_function(*with_("HELD if session else nullcontext(session)")),
    "a conditional in a variable": in_function("held = nullcontext(session) if session else HELD", *with_("held")),
    "or": in_function("held = None", *with_("held or HELD")),
    "a lambda": in_function("make = lambda: HELD", *with_("make()")),
    "a lambda with a parameter": in_function("make = lambda session: HELD", *with_("make(session)")),
    ":=": in_function(*with_("(held := HELD)")),
    "a table": in_function("table = {'a': HELD}", *with_("table['a']")),
    "a method of a table": in_function("table = {'a': HELD}", *with_("table.get('a')")),
    "a table that is filled": in_function("table = {}", "table['a'] = HELD", *with_("table['a']")),
    "a default of a table": in_function("table = {}", *with_("table.setdefault('a', HELD)")),
    "a table of lambdas": in_function("table = {'a': lambda: HELD}", *with_("table['a']()")),
    "the values of a table": in_function("for held in {'a': HELD}.values():", *with_("held", 1)),
    "the items of a table": in_function("for _, held in {'a': HELD}.items():", *with_("held", 1)),
    "a loop": in_function("for held in [HELD]:", *with_("held", 1)),
    "a loop over pairs": in_function("for _, held in [(1, HELD)]:", *with_("held", 1)),
    "enumerate": in_function("for _, held in enumerate([HELD]):", *with_("held", 1)),
    "a list": in_function("held = []", "held.append(HELD)", *with_("held.pop()")),
    "a queue": in_function("held = deque()", "held.append(HELD)", *with_("held.popleft()")),
    "a tuple": in_function("held, *_ = HELD, 1", *with_("held")),
    "a tuple of a function": in_function("held, _ = make(session)", *with_("held"), before=PAIR),
    "an item of a tuple": in_function(*with_("make(session)[0]"), before=PAIR),
    "a comprehension": in_function("held = [HELD for _ in range(1)]", *with_("held[0]")),
    "next": in_function("held = next(iter([HELD]))", *with_("held")),
    "a copy": in_function("held = copy.copy([HELD])[0]", *with_("held")),
    "cast": in_function("held = cast(Any, HELD)", *with_("held")),
    "a dataclass": in_function("a = A(HELD)", *with_("a.held"), before="@dataclass\nclass A:\n    held: Any\n"),
    "a dataclass with an annotation": in_function(
        "a = A(HELD)", *with_("a.held"), before="@dataclass\nclass A:\n    held: AbstractContextManager\n"
    ),
    "a namespace": in_function("a = SimpleNamespace(held=HELD)", *with_("a.held")),
    "a function in a namespace": in_function("a = SimpleNamespace(make=lambda: HELD)", *with_("a.make()")),
    "a helper": in_function(*with_("make(session)"), before=MAKE),
    "a cached helper": in_function(*with_("make(session)"), before=f"@cache\n{MAKE}"),
    "a helper in a table": in_function(*with_("MAKERS['a'](session)"), before=f"{MAKE}MAKERS = {{'a': make}}\n"),
    "a helper that calls itself": in_function(
        *with_("make(session)"),
        before="def make(session: Session, n=2):\n    return make(session, n - 1) if n else HELD\n",
    ),
    "a helper under a decorator that calls it": in_function(*with_("make(session)"), before=RUNS + MAKE),
    "a function that gives it back": in_function(*with_("same(HELD)"), before="def same(held):\n    return held\n"),
    "a method that a subclass replaces": (
        "class A:\n    def make(self, session: Session):\n        return nullcontext(session)\n"
        "    def run(self, session: Session):\n        with self.make(session) as s:\n            s.scalar(1)\n"
        "class B(A):\n    def make(self, session: Session):\n        return HELD\n"
    ),
    "a list of the module": in_function(
        "keep(session)", *with_("KEPT.pop()"), before="KEPT = []\ndef keep(session: Session):\n    KEPT.append(HELD)\n"
    ),
    "a generator": in_function("for held in make(session):", *with_("held", 1), before=MAKE.replace("return", "yield")),
    "next of a generator": in_function(*with_("next(make(session))"), before=MAKE.replace("return", "yield")),
    "yield from": in_function("for held in both(session):", *with_("held", 1), before=DELEGATED),
    "next of yield from": in_function(*with_("next(both(session))"), before=DELEGATED),
    "another context manager": in_function(
        "with outer(session) as held:",
        *with_("held", 1),
        before="@contextmanager\ndef outer(session: Session):\n    yield HELD\n",
    ),
    "another context manager in a variable": in_function(
        "first = outer(session)",
        "with first as held:",
        *with_("held", 1),
        before="@contextmanager\ndef outer(session: Session):\n    yield HELD\n",
    ),
    "nullcontext": in_function("with nullcontext(HELD) as held:", *with_("held", 1)),
    "an object that gives it": in_function(
        "with A(session) as held:",
        *with_("held", 1),
        before=(
            "class A:\n    def __init__(self, session: Session):\n        self.session = session\n"
            "    def __enter__(self):\n        session = self.session\n        return HELD\n"
            "    def __exit__(self, *_): ...\n"
        ),
    ),
    "a part of what another one gives": in_function(
        "with outer(session) as (held, _):",
        *with_("held", 1),
        before="@contextmanager\ndef outer(session: Session):\n    yield HELD, 1\n",
    ),
}
"""Ways from a context manager to the ``with`` that enters it, in an application."""


def entered(source: str) -> list[str]:
    """Return the lines of a source that enter something."""
    return [line.strip() for line in source.splitlines() if line.strip().startswith(("with ", "async with "))]


def convert_ways(tmp_path: Path, **sources: str) -> Project:
    """Convert a module of an application for each source, all of them async."""
    roots = ", ".join(f'"app.{name}"' for name in sources)
    files = {f"src/app/{name}.py": f"{IMPORTS}{source}" for name, source in sources.items()}
    settings = {"pyproject.toml": f"[tool.kwik-migrate]\nasync_roots = [{roots}]\n"}
    return convert_files(tmp_path, settings | {"src/app/db.py": DB} | files)


@pytest.mark.parametrize("way", WAYS)
def test_a_plain_context_manager_of_an_application(tmp_path: Path, way: str) -> None:
    """The ``with`` stays, for one of ``@contextmanager`` and for an object that both kinds of ``with`` enter."""
    source = WAYS[way]
    given = {"lending": source.replace("HELD", "lent(session)"), "both": source.replace("HELD", "Both(session)")}
    found = convert_ways(tmp_path, **given)
    assert {name: entered(found.files[f"src/app/{name}.py"]) for name in given} == {
        name: entered(text) for name, text in given.items()
    }


@pytest.mark.parametrize("way", WAYS)
def test_an_async_context_manager_of_an_application(tmp_path: Path, way: str) -> None:
    """A plain ``with`` becomes ``async with`` or has an entry, and one that is written so stays."""
    source = WAYS[way].replace("HELD", "scope(session)")
    done = source.replace("with ", "async with ") if source.count("with ") == 1 else ""
    found = convert_ways(tmp_path, plain=source, done=done.replace("def run", "async def run"))
    assert entered(found.files["src/app/done.py"]) == entered(done)
    [last] = [line for line in entered(found.files["src/app/plain.py"]) if line.endswith(" as s:")]
    asks = [entry for entry in found.entries if entry.path.name == "plain.py" and entry.code in {"CV022", "CV032"}]
    assert last.startswith("async with ") or asks


def test_context_managers_of_both_kinds(tmp_path: Path) -> None:
    """Each ``with`` of a class that makes both is what its own context manager needs."""
    source = (
        "class A:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "        self.plain, self.later = lent(session), scope(session)\n"
        "    @contextmanager\n    def lend(self):\n        yield self.session\n"
        "    @contextlib.asynccontextmanager\n    async def open(self):\n        yield self.session\n"
        "    async def run(self):\n"
        "        with self.lend() as s:\n            s.scalar(1)\n"
        "        with self.plain as s:\n            s.scalar(1)\n"
        "        async with self.open() as s:\n            await s.scalar(1)\n"
        "        async with self.later as s:\n            await s.scalar(1)\n"
        "        with self.open() as s:\n            s.scalar(1)\n"
    )
    found = convert_ways(tmp_path, m=source)
    expected = source.replace("    s.scalar", "    await s.scalar").replace("with self.open", "async with self.open")
    assert found.files["src/app/m.py"].endswith(expected.replace("async async", "async"))
    assert found.codes == []


# -- managers of which nothing is known ------------------------------------------------------------------------

OPENED = "def opened(session: Session):\n    return session\n"
UNKNOWN = {
    "a decorator of a library": in_function(*with_("opened(session)"), before=f"@vendor.as_manager\n{OPENED}"),
    "one with arguments": in_function(*with_("opened(session)"), before=f"@vendor.managed(1)\n{OPENED}"),
    "one of a method": in_class(*INIT, "@vendor.as_manager", "def held(self):", "    return self.session").replace(
        "with self.held ", "with self.held() "
    ),
    "one of a property": in_class(*INIT, "@vendor.reify", "def held(self):", "    return self.session"),
    "a name that is bound again": in_function(
        *with_("opened(session)"), before=f"{OPENED}opened = vendor.as_manager(opened)\n"
    ),
    "a decorator that makes one": in_function(
        "held = opened(session)",
        *with_("held"),
        before=WRAPS.format("@contextmanager\n    def inner(*args):\n        yield function(*args)") + OPENED,
    ),
    "a decorator with nullcontext": in_function(
        *with_("opened(session)"),
        before=WRAPS.format("def inner(*args):\n        return nullcontext(function(*args))") + OPENED,
    ),
    "a decorator that lends in a variable": in_function(
        *with_("opened(session)"),
        before=WRAPS.format(
            CALLS.format("found = function(*args, **kwargs)\n        found = lent(found)\n        return found")
        )
        + OPENED,
    ),
    "a decorator that passes something else": in_function(
        *with_("opened(session)"),
        before=WRAPS.format(CALLS.format("return function(*map(lent, args))")) + OPENED,
    ),
    "a decorator that binds what it gets again": in_function(
        *with_("opened(session)"),
        before=WRAPS.format(CALLS.format("args = [lent(args[0])]\n        return function(*args, **kwargs)")) + OPENED,
    ),
    "a decorator that changes what it gets by name": in_function(
        *with_("opened(session=session)"),
        before=WRAPS.format(
            CALLS.format("kwargs['session'] = lent(kwargs['session'])\n        return function(*args, **kwargs)")
        )
        + OPENED,
    ),
    "a decorator that updates what it gets by name": in_function(
        *with_("opened(session=session)"),
        before=WRAPS.format(
            CALLS.format("kwargs.update(session=lent(session))\n        return function(*args, **kwargs)").replace(
                "*args", "session, *args"
            )
        )
        + OPENED,
    ),
    "a decorator that gives it under another name": in_function(
        *with_("opened(session, lent(session))"),
        before=WRAPS.format("def inner(session, held):\n        return function(held=session, session=held)")
        + OPENED.replace("session: Session", "session, held"),
    ),
    "a wrapper under a decorator that is not known": in_function(
        *with_("opened(session)"),
        before=WRAPS.format(f"@vendor.as_manager\n    {CALLS.format('return function(*args, **kwargs)')}") + OPENED,
    ),
    "a decorator of the project above one of a library": in_function(
        *with_("opened(session)"), before=f"{RUNS}@vendor.as_manager\n{OPENED}"
    ),
    "a context manager or a session": in_function(*with_("lent(session) if session else session")),
    "a variable that has either": in_function("held = session", "held = lent(held)", *with_("held")),
}
"""Ways in which ``with`` may enter a session itself, or a context manager that has one."""


@pytest.mark.parametrize("way", UNKNOWN)
def test_a_context_manager_of_which_nothing_is_known(tmp_path: Path, way: str) -> None:
    """It is never rewritten, and has an entry to look at: ``with`` cannot enter an async session."""
    found = convert_ways(tmp_path, m=UNKNOWN[way])
    assert entered(found.files["src/app/m.py"]) == entered(UNKNOWN[way])
    [entry] = found.entries
    assert (entry.code, entry.severity) == ("CV022", "review")
    assert "has a plain `with`, and what it enters is an async session itself or a context manager" in entry.message
    line = found.files["src/app/m.py"].splitlines()[entry.line - 1]
    assert line.strip() == entered(UNKNOWN[way])[-1]


def test_a_context_manager_of_which_nothing_is_known_where_nothing_can_await(tmp_path: Path) -> None:
    """The session that it gives cannot be used there in any case, and the entry says what to do about that."""
    source = (
        f"@vendor.as_manager\n{OPENED}class A:\n    def __init__(self, session: Session):\n"
        "        with opened(session) as s:\n            self.x = s.scalar(1)\n"
        "def run(session: Session):\n    A(session)\n    session.flush()\n"
    )
    found = convert_ways(tmp_path, m=source)
    assert entered(found.files["src/app/m.py"]) == entered(source)
    [entry] = found.entries
    assert (entry.code, entry.severity) == ("CV030", "edit")
    assert entry.fix == "await it before, and give the object what it needs"


SESSIONS = {
    "itself": in_function(*with_("session")),
    "a helper": in_function(*with_("make(session)"), before=MAKE),
    "a cached helper": in_function(*with_("make(session)"), before=f"@cache\n{MAKE}"),
    "a decorator that calls it": in_function(*with_("make(session)"), before=RUNS + MAKE),
    "a decorator that keeps what it gives": in_function(
        *with_("make(session)"),
        before=WRAPS.format(CALLS.format("found = function(*args, **kwargs)\n        print(1)\n        return found"))
        + MAKE,
    ),
    "a decorator that gives it by its own name": in_function(
        *with_("make(session)"),
        before=WRAPS.format("def inner(session, *, other=1):\n        return function(session=session, other=other)")
        + MAKE.replace("session: Session", "session: Session, other"),
    ),
    "a decorator that takes an option for itself": in_function(
        *with_("make(session)"),
        before=WRAPS.format(CALLS.format("kwargs.pop('debug', None)\n        return function(*args, **kwargs)")) + MAKE,
    ),
    "a decorator that registers it": in_function(
        *with_("make(session)"),
        before=f"KNOWN = []\ndef known(function):\n    KNOWN.append(function)\n    return function\n@known\n{MAKE}",
    ),
    "a decorator with arguments": in_function(
        *with_("make(session)"),
        before=(
            "KNOWN = {}\ndef known(name):\n    def add(function):\n        KNOWN[name] = function\n"
            f"        return function\n    return add\n@known('a')\n{MAKE}"
        ),
    ),
    "two decorators": in_function(*with_("make(session)"), before=f"{RUNS}{RUNS.replace('managed', 'other')}{MAKE}"),
    "a tuple": in_function(*with_("make(session)[0]"), before=PAIR),
    "a loop": in_function("for held in [session]:", *with_("held", 1)),
    "next of a generator": in_function(*with_("next(make(session))"), before=MAKE.replace("return", "yield")),
    "a generator": in_function("for held in make(session):", *with_("held", 1), before=MAKE.replace("return", "yield")),
    "yield from": in_function("for held in both(session):", *with_("held", 1), before=DELEGATED),
    "next of yield from": in_function(*with_("next(both(session))"), before=DELEGATED),
    "yield from a generator that does the same": in_function(
        *with_("next(all_of(session))"),
        before=f"{DELEGATED}def all_of(session: Session):\n    yield from both(session)\n",
    ),
    "yield from an iterator with an annotation": in_function(
        *with_("next(each(make(session)))"),
        before=(
            f"from collections.abc import Iterator\n{MAKE.replace('return', 'yield')}"
            "def each(several: Iterator[Session]):\n    yield from several\n"
        ),
    ),
    "what a context manager gives": in_function("with lent(session) as held:", *with_("held", 1)),
    "what one in a variable gives": in_function("first = lent(session)", "with first as held:", *with_("held", 1)),
    "what nullcontext gives": in_function("with nullcontext(session) as held:", *with_("held", 1)),
    "a session or nullcontext": in_function(*with_("nullcontext(session) if session else session")),
    "an attribute of any type": in_function(
        "a = A(session)", *with_("a.held"), before="@dataclass\nclass A:\n    held: Any\n"
    ),
}
"""Ways to a session itself, which only ``async with`` enters."""


@pytest.mark.parametrize("way", SESSIONS)
def test_a_session_that_a_with_enters(tmp_path: Path, way: str) -> None:
    """It gets ``async with``, however it gets there."""
    source = SESSIONS[way].replace("HELD", "session")
    found = convert_ways(tmp_path, m=source)
    *others, last = entered(source)
    assert entered(found.files["src/app/m.py"]) == [*others, f"async {last}"]
    assert found.codes == []


# -- what an annotation says -----------------------------------------------------------------------------------


def given(annotation: str, *calls: str, before: str = "") -> str:
    """Return a function that enters what it is given, with an annotation, and the calls of it in async code."""
    use = f"def use(held: {annotation}):\n    with held as s:\n        s.scalar(1)\n"
    return in_function(*(calls or ("use(lent(session))",)), before=f"{before}{use}")


AS_ATTRIBUTE = "class A:\n    def __init__(self, held: {}):\n        self.held = held\n"
ENTERS_ATTRIBUTE = "    def one(self):\n        with self.held as s:\n            s.scalar(1)\n"
MANAGERS = {
    "of contextlib": given("AbstractContextManager[Session]"),
    "with its module": given("contextlib.AbstractContextManager[Session]"),
    "of typing": given("ContextManager[Session]", before="from typing import ContextManager\n"),
    "in quotes": given('"AbstractContextManager[Session]"'),
    "or None": given("AbstractContextManager[Session] | None"),
    "with what its exit gives": given("AbstractContextManager[Session, bool | None]"),
    "an alias": given("Lent", before="Lent = AbstractContextManager[Session]\n"),
    "of the async class": given(
        "AbstractContextManager[AsyncSession]", before="from sqlalchemy.ext.asyncio import AsyncSession\n"
    ),
    "of an attribute": in_function(
        "A(lent(session)).one()",
        before=AS_ATTRIBUTE.format("AbstractContextManager[Session]") + ENTERS_ATTRIBUTE,
    ),
    "of a field": in_function(
        "A(lent(session)).one()",
        before=f"@dataclass\nclass A:\n    held: AbstractContextManager[Session]\n{ENTERS_ATTRIBUTE}",
    ),
    "in a list": in_function(
        "use([lent(session)])",
        before=(
            "def use(several: list[AbstractContextManager[Session]]):\n"
            "    for held in several:\n        with held as s:\n            s.scalar(1)\n"
        ),
    ),
    "of what nothing in sight calls": given("AbstractContextManager[Session]", "session.scalar(1)"),
}
"""Annotations that say what ``with`` gives for an object."""


@pytest.mark.parametrize("way", MANAGERS)
def test_a_parameter_that_is_annotated_as_a_context_manager(tmp_path: Path, way: str) -> None:
    """The ``with`` stays, and what is done with the session that it gives is awaited."""
    found = convert_ways(tmp_path, m=MANAGERS[way])
    assert entered(found.files["src/app/m.py"]) == entered(MANAGERS[way])
    assert "    await s.scalar(1)\n" in found.files["src/app/m.py"]
    assert found.codes == []


ENTERS_EACH = "    for held in several:\n        with held as s:\n            s.scalar(1)\n"
CONTRADICTED = {
    "a call": given("Session"),
    "a call by name": given("Session", "use(held=lent(session))"),
    "a variable": given("Session", "one = lent(session)", "use(one)"),
    "one of two calls": given("Session", "use(session)", "use(lent(session))"),
    "a conditional": given("Session", "use(lent(session) if session else session)"),
    "an object of the project": given(
        "Session",
        "use(Plain(session))",
        before=(
            "class Plain:\n    def __init__(self, session: Session):\n        self.session = session\n"
            "    def __enter__(self):\n        return self.session\n    def __exit__(self, *_): ...\n"
        ),
    ),
    "a function in between": given("Session", "between(lent(session))", before="def between(one):\n    use(one)\n"),
    "one with the annotation in between": given(
        "Session", "between(lent(session))", before="def between(one: Session):\n    use(one)\n"
    ),
    "a function that something else calls": given("Session", "partial(use, lent(session))()"),
    "the async class": given("AsyncSession", before="from sqlalchemy.ext.asyncio import AsyncSession\n"),
    "an attribute": in_function("A(lent(session)).one()", before=AS_ATTRIBUTE.format("Session") + ENTERS_ATTRIBUTE),
    "a field": in_function(
        "A(lent(session)).one()", before=f"@dataclass\nclass A:\n    held: Session\n{ENTERS_ATTRIBUTE}"
    ),
    "a list": in_function("use([lent(session)])", before=f"def use(several: list[Session]):\n{ENTERS_EACH}"),
    "a session where the annotation says a context manager": given("AbstractContextManager[Session]", "use(session)"),
    "an async context manager where it says a plain one": in_function(
        "A(scope(session)).one()", before=AS_ATTRIBUTE.format("AbstractContextManager[Session]") + ENTERS_ATTRIBUTE
    ),
}
"""Calls that give something else than the annotation says."""


@pytest.mark.parametrize("way", CONTRADICTED)
def test_an_annotation_that_a_call_contradicts(tmp_path: Path, way: str) -> None:
    """The ``with`` is not rewritten, and has an entry to look at."""
    found = convert_ways(tmp_path, m=CONTRADICTED[way])
    assert entered(found.files["src/app/m.py"]) == entered(CONTRADICTED[way])
    [entry] = [entry for entry in found.entries if entry.severity == "review"]
    assert "has a plain `with`, and what it enters is an async session itself or a context manager" in entry.message
    assert f"{IMPORTS}{CONTRADICTED[way]}".splitlines()[entry.line - 1].strip() == entered(CONTRADICTED[way])[-1]


EITHER = "Session | AbstractContextManager[Session]"
SETTLES_NOTHING = {
    "no call": given(EITHER, "session.scalar(1)"),
    "in the other order": given("AbstractContextManager[Session] | Session | None", "session.scalar(1)"),
    "an alias": given(
        "Held", "session.scalar(1)", before=f"Own = Session\nHeld = Own | {EITHER.partition(' | ')[2]}\n"
    ),
    "of an attribute": in_function("session.scalar(1)", before=AS_ATTRIBUTE.format(EITHER) + ENTERS_ATTRIBUTE),
    "in a list": in_function("session.scalar(1)", before=f"def use(several: list[{EITHER}]):\n{ENTERS_EACH}"),
    "a call with what is not known": given(EITHER, "use(vendor.opened(session))"),
    "calls with a context manager and with what is not known": given(
        EITHER, "use(lent(session))", "use(vendor.opened(session))"
    ),
    "a session": given(EITHER, "use(session)"),
    "both": given(EITHER, "use(session)", "use(lent(session))"),
}
"""An annotation that allows a session and a context manager, with calls that do not show that it is the second."""


@pytest.mark.parametrize("way", SETTLES_NOTHING)
def test_an_annotation_that_allows_both(tmp_path: Path, way: str) -> None:
    """The ``with`` is not rewritten, and has an entry to look at."""
    found = convert_ways(tmp_path, m=SETTLES_NOTHING[way])
    assert entered(found.files["src/app/m.py"]) == entered(SETTLES_NOTHING[way])
    [entry] = [entry for entry in found.entries if entry.code == "CV022"]
    assert entry.severity == "review"
    assert entry.message.endswith("or a context manager that gives one, and nothing settles which")


SETTLED = {
    "a context manager": given(EITHER, "use(lent(session))"),
    "nullcontext as well": given(EITHER, "use(lent(session))", "use(nullcontext(session))"),
    "through another function": given(EITHER, "between(lent(session))", before="def between(one):\n    use(one)\n"),
    "in a function of the function": in_function(
        "use(lent(session))",
        before=(
            f"def use(held: {EITHER}):\n    def inner():\n        with held as s:\n            s.scalar(1)\n"
            "    inner()\n"
        ),
    ),
}


@pytest.mark.parametrize("way", SETTLED)
def test_an_annotation_that_allows_both_with_calls_that_settle_it(tmp_path: Path, way: str) -> None:
    """The plain ``with`` is right for all that the calls give."""
    found = convert_ways(tmp_path, m=SETTLED[way])
    assert entered(found.files["src/app/m.py"]) == entered(SETTLED[way])
    assert found.codes == []


CHOSEN = {
    "a conditional": "    held = lent(session) if own else session\n    with held as s:\n        count(s)\n",
    "the first that is there": "    with own or lent(session) as s:\n        count(s)\n",
    "a variable that is set again": (
        "    if own:\n        session = lent(session)\n    with session as s:\n        count(s)\n"
    ),
}
"""What a function without types enters: a session or a context manager."""


@pytest.mark.parametrize("way", CHOSEN)
def test_a_choice_without_an_annotation(tmp_path: Path, way: str) -> None:
    """No annotation allows both there, and no call settles which it is: the ``with`` keeps its entry."""
    before = f"def count(session: Session):\n    return session.scalar(1)\ndef use(session, own):\n{CHOSEN[way]}"
    source = in_function("use(session, session)", before=before)
    found = convert_ways(tmp_path, m=source)
    assert entered(found.files["src/app/m.py"]) == entered(source)
    assert [entry.code for entry in found.entries if entry.severity == "edit"] == ["CV022"]


NOT_CONTRADICTED = {
    "a session": given("Session", "use(session)"),
    "no call": given("Session", "session.scalar(1)"),
    "what both kinds of with enter": given("Session", "use(nullcontext(session))", "use(Both(session))"),
    "what is not known": given("Session", "use(vendor.opened(session))"),
    "what a decorator that is not known gives": given(
        "Session", "use(opened(session))", before=f"@vendor.as_manager\n{OPENED}"
    ),
}


@pytest.mark.parametrize("way", NOT_CONTRADICTED)
def test_an_annotation_that_no_call_contradicts(tmp_path: Path, way: str) -> None:
    """It says that ``with`` enters a session itself."""
    found = convert_ways(tmp_path, m=NOT_CONTRADICTED[way])
    assert entered(found.files["src/app/m.py"]) == ["async with held as s:"]
    assert [entry.code for entry in found.entries if "`with`" in entry.message] == []


def test_a_fake_of_a_test_says_nothing_of_an_application(tmp_path: Path) -> None:
    """What a test gives a function in the place of a session does not change what the application gives it."""
    source = given("Session", "use(session)")
    test = "from app.m import use\nfrom app.db import lent\ndef test_a(session):\n    use(lent(session))\n"
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'}
    files = {"src/app/db.py": DB, "src/app/m.py": f"{IMPORTS}{source}", "tests/test_m.py": test}
    found = convert_files(tmp_path, settings | files)
    assert entered(found.files["src/app/m.py"]) == ["async with held as s:"]


@pytest.mark.parametrize(
    ("what", "advice"),
    [
        ("lent(session)", "annotate what `with` enters, as in `held: AbstractContextManager[AsyncSession]`"),
        ("session", "annotate the object with its async class, as in `db: AsyncSession`"),
    ],
)
def test_what_to_write_for_a_parameter_without_an_annotation(tmp_path: Path, what: str, advice: str) -> None:
    """The advice names an annotation that the next run reads right."""
    source = in_function(f"use({what})", before="def use(held):\n    with held as s:\n        s.scalar(1)\n")
    found = convert_ways(tmp_path, m=source)
    assert entered(found.files["src/app/m.py"]) == ["with held as s:"]
    assert found.entries != []
    assert all((entry.fix or "").startswith(advice) for entry in found.entries)


# -- in tests --------------------------------------------------------------------------------------------------

FIXTURE = "@pytest.fixture\n"
HOLDER = "class Holder:\n    def __init__(self, session):\n        self.session = session\n"
SCOPE = (
    "    def scope(self):\n        session = self.session\n        return HELD\n"
    f"{FIXTURE}def holder(session):\n    return Holder(session)\n"
)
IN_TESTS = {
    "a fixture": (f"{FIXTURE}def held(session):\n    return HELD\n", "held", "held"),
    "a fixture that yields it": (f"{FIXTURE}def held(session):\n    yield HELD\n", "held", "held"),
    "a fixture of a function": (
        f"{FIXTURE}def make(session):\n    def _make():\n        return HELD\n    return _make\n",
        "make",
        "make()",
    ),
    "a fixture of a lambda": (f"{FIXTURE}def make(session):\n    return lambda: HELD\n", "make", "make()"),
    "an item of a tuple": (f"{FIXTURE}def pair(session):\n    return HELD, 1\n", "pair", "pair[0]"),
    "a table": (f"{FIXTURE}def table(session):\n    return {{'a': HELD}}\n", "table", "table['a']"),
    "an attribute of an object": (
        f"{HOLDER}        self.held = HELD\n{FIXTURE}def holder(session):\n    return Holder(session)\n",
        "holder",
        "holder.held",
    ),
    "a property of an object": (
        f"{HOLDER}    @property\n{SCOPE}",
        "holder",
        "holder.scope",
    ),
    "a method of an object": (
        f"{HOLDER}{SCOPE}",
        "holder",
        "holder.scope()",
    ),
    "a namespace": (
        f"{FIXTURE}def holder(session):\n    return SimpleNamespace(held=HELD)\n",
        "holder",
        "holder.held",
    ),
}
"""Ways from a fixture to a test: the code of the conftest, what the test requests, and what it enters."""
IN_CONFTEST = f"{IMPORTS.replace('vendor', 'pytest')}pytest_plugins = ('kwik.testing.fixtures',)\n"


def convert_test(tmp_path: Path, test: str, conftest: str = "") -> Project:
    """Convert a test, with what makes context managers in its conftest and in the application."""
    files = {"tests/conftest.py": f"{IN_CONFTEST}{conftest}", "tests/test_m.py": f"{IN_CONFTEST}{test}"}
    return convert_files(tmp_path, {"src/app/db.py": DB} | files)


@pytest.mark.parametrize("held", ["lent(session)", "Both(session)", "scope(session)"])
@pytest.mark.parametrize("way", IN_TESTS)
def test_a_context_manager_from_a_fixture(tmp_path: Path, way: str, held: str) -> None:
    """The ``with`` of a test stays as well, unless only ``async with`` can enter what the fixture gives."""
    conftest, requested, name = IN_TESTS[way]
    test = f"def test_a({requested}):\n    with {name} as s:\n        assert s.scalar(1)\n"
    found = convert_test(tmp_path, test, conftest.replace("HELD", held))
    keyword = "async with" if held.startswith("scope") else "with"
    assert entered(found.files["tests/test_m.py"]) == [f"{keyword} {name} as s:"]
    if held == "lent(session)":
        assert "        assert await s.scalar(1)\n" in found.files["tests/test_m.py"]
        assert found.codes == []


@pytest.mark.parametrize(
    "test",
    [
        "def test_a(pair):\n    held, _ = pair\n    with held as s:\n        assert s.scalar(1)\n",
        "def test_a(several):\n    for held in several:\n        with held as s:\n            assert s.scalar(1)\n",
        (
            "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self, session):\n"
            "        self.held = lent(session)\n    def test_a(self):\n"
            "        with self.held as s:\n            assert s.scalar(1)\n"
        ),
        (
            "class TestA:\n    @pytest.fixture(autouse=True)\n    def setup(self, session):\n"
            "        self.held, self.other = lent(session), 1\n    def test_a(self):\n"
            "        with self.held as s:\n            assert s.scalar(1)\n"
        ),
    ],
)
def test_a_context_manager_that_a_test_takes_out(tmp_path: Path, test: str) -> None:
    """The same goes for what a test unpacks, and for an attribute that its class sets before."""
    pair = f"{FIXTURE}def pair(session):\n    return lent(session), 1\n"
    several = f"{FIXTURE}def several(session):\n    return [lent(session)]\n"
    found = convert_test(tmp_path, test, pair + several)
    assert entered(found.files["tests/test_m.py"]) == entered(test)
    assert "assert await s.scalar(1)\n" in found.files["tests/test_m.py"]
    assert found.codes == []


FACTORY = "from kwik.database import create_session_factory\n"
MADE = f"{FACTORY}def made(engine):\n    yield create_session_factory(engine)\n"
DELEGATING = {
    "a session": (
        f"def one(session):\n    yield session\n{FIXTURE}def own(session):\n    yield from one(session)\n",
        "def test_a(own):\n    with own as s:\n        assert s.scalar(1)\n",
    ),
    "a factory": (
        f"{MADE}{FIXTURE}def factory(engine):\n    yield from made(engine)\n",
        "def test_a(factory):\n    with factory() as s:\n        assert s.scalar(1)\n",
    ),
    "a table of factories": (
        (
            f"{MADE.replace('yield create_session_factory(engine)', 'yield {1: create_session_factory(engine)}')}"
            f"{FIXTURE}def factories(engine):\n    yield from made(engine)\n"
        ),
        "def test_a(factories):\n    with factories[1]() as s:\n        assert s.scalar(1)\n",
    ),
    "a factory of a context manager": (
        "",
        (
            f"{MADE}@contextmanager\ndef opened(engine):\n    yield from made(engine)\n"
            "def test_a(engine):\n    with opened(engine) as factory:\n"
            "        with factory() as s:\n            assert s.scalar(1)\n"
        ),
    ),
}
"""What ``yield from`` gives a fixture or a context manager: the code of the conftest, and the test."""


@pytest.mark.parametrize("way", DELEGATING)
def test_a_session_that_another_generator_yields(tmp_path: Path, way: str) -> None:
    """``yield from`` gives what the other generator yields, and not that generator."""
    conftest, test = DELEGATING[way]
    found = convert_test(tmp_path, test, conftest)
    *others, last = entered(test)
    assert entered(found.files["tests/test_m.py"]) == [*others, f"async {last}"]
    assert "assert await s.scalar(1)\n" in found.files["tests/test_m.py"]
    assert found.codes == []


@pytest.mark.parametrize("decorator", ["@contextmanager", "@contextlib.contextmanager"])
@pytest.mark.parametrize("given", ["held", "first"])
def test_a_fixture_that_is_a_context_manager(tmp_path: Path, decorator: str, given: str) -> None:
    """The fixture gives the context manager, not what that yields, also through another fixture."""
    fixture = f"{FIXTURE}{decorator}\ndef {given}(session):\n    yield session\n"
    fixture += f"{FIXTURE}def held(first):\n    return first\n" if given == "first" else ""
    test = "def test_a(held):\n    with held as s:\n        assert s.scalar(1)\n"
    found = convert_test(tmp_path, test, fixture)
    assert entered(found.files["tests/test_m.py"]) == entered(test)
    assert "assert await s.scalar(1)\n" in found.files["tests/test_m.py"]
    assert found.codes == []


def test_a_fixture_that_is_an_async_context_manager(tmp_path: Path) -> None:
    """Only ``async with`` enters it, as one that a test is written with already."""
    fixture = f"{FIXTURE}@contextlib.asynccontextmanager\nasync def held(session):\n    yield session\n"
    test = "def test_a(held):\n    with held as s:\n        assert s.scalar(1)\n"
    done = "async def test_b(held):\n    async with held as s:\n        assert await s.scalar(1)\n"
    found = convert_test(tmp_path, f"{test}{done}", fixture)
    assert entered(found.files["tests/test_m.py"]) == ["async with held as s:"] * 2
    assert found.codes == []


@pytest.mark.parametrize("returns", ["", " -> Iterator[Session]"])
def test_what_a_context_manager_of_a_fixture_gives(tmp_path: Path, returns: str) -> None:
    """A session that it gives is entered with ``async with``, and what enters the context manager stays."""
    fixture = (
        f"from collections.abc import Iterator\n{FIXTURE}@contextmanager\ndef first(session){returns}:\n"
        f"    yield session\n{FIXTURE}def given(first):\n    with first as s:\n        yield s\n"
    )
    test = "def test_a(first, given):\n    with first as own:\n        with own as s:\n            assert s.scalar(1)\n"
    found = convert_test(tmp_path, test, fixture)
    assert entered(found.files["tests/test_m.py"]) == ["with first as own:", "async with own as s:"]
    assert entered(found.files["tests/conftest.py"]) == ["with first as s:"]
    assert found.codes == []


AWAITS = {
    "after its yield": "    yield session\n    session.flush()\n",
    "before it": "    session.flush()\n    yield session\n",
    "of a session of its own": "    with lent(session) as own:\n        yield own\n        own.commit()\n",
}


@pytest.mark.parametrize("way", AWAITS)
def test_a_fixture_that_is_a_context_manager_and_would_await(tmp_path: Path, way: str) -> None:
    """``contextmanager`` cannot enter an async generator, so the fixture stays, with an entry that says what to do."""
    fixture = f"{FIXTURE}@contextmanager\ndef held(session):\n{AWAITS[way]}"
    test = "def test_a(held):\n    with held as s:\n        assert s.scalar(1)\n"
    found = convert_test(tmp_path, test, fixture)
    assert found.files["tests/conftest.py"].endswith(fixture)
    [entry] = found.entries
    assert (entry.code, entry.severity) == ("CV030", "edit")
    assert entry.message.endswith("and cannot await it: it is a fixture that gives a plain context manager")
    assert entry.fix == "make it an `@asynccontextmanager`, which `async with` enters"
