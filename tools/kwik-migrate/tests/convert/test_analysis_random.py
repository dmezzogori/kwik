"""
Random projects, converted by the data of the analysis alone and then run.

What is run stands for kwik and SQLAlchemy: a coroutine that nothing awaits, an ``await`` on what is no coroutine, a
sync session where an async one is expected and the reverse all raise. A place that the analysis reports gives a neutral
value instead, as if it had been corrected by hand; a wrapper that is reported gets the ``async def`` one its finding
asks for. So a project that runs has no mistake that was not reported. Its annotations are checked as well.
"""

import asyncio
import inspect
import random
import re
import warnings
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Self, override

import libcst
import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.symbols import FunctionInfo

from .conftest import analyse_, analyse_backwards, check_invariants, project
from .rewriting import Rewrite, assert_nothing_left

HEADER = """
import asyncio
import inspect
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from celery import Celery
from fastapi import APIRouter, Depends
from kwik.crud import crud_users
from kwik.database import create_engine, create_session, session_scope
from kwik.database import async_session_scope, create_async_engine, create_async_session
from sqlalchemy import Engine, event
from sqlalchemy import create_engine as plain_engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session
from tenacity import retry
from vendor import Hook, clock, stop
"""
SEEDS = 40
SEEDS_AGAIN = 15
LATER = "later"
"""The module that is written after a project has been converted."""
CLASSES = ("Base", "Left", "Right")
BUDGET = 60
ROUTES = (
    "session: Session",
    "session: Session = Depends(get_db)",
    "session: Session = Depends(get_db), old: Session = Depends(get_archive)",
)
"""The last one has a session of either kind."""
MODULES = ("engines", "wrap", "two", "one", "three", "api", "script", "kept", "others", "jobs", "checks", LATER)
"""In an order in which they can be run."""
# Statements of a body: each adds a number to ``t``. {f} is a function, {c} a class, {s} a session in sight.
STATEMENTS = (
    "t += crud_users.get(entity_id=1, context=None)",
    "t += {s}.execute(1)",
    "t += {s}.execute(1)",
    "t += {f}({s})",
    "t += {f}({s})",
    "t += {f}({s})",
    "t += sum([{f}({s}) for _ in range(2)])",
    "t += sum({f}({s}) for _ in range(2))",
    "t += sum(n for n in [{f}({s})])",
    "t += (lambda: {f}({s}))()",
    "t += {c}({s}).run()",
    "t += {c}({s}).run()",
    "t += {c}({s}).size",
    "with create_session(engine) as s2:\n        t += {f}(s2) + s2.execute(1)",
    "with session_scope(session={s}) as s3:\n        t += s3.execute(1)",
    "s4 = new_session()\n    t += s4.execute(1)\n    t += {f}(s4)",
    "with Session(archive) as s5:\n        t += {f}(s5) + s5.execute(1)",
    "t += {c}(Session(archive)).run()",
    "with {s}.begin():\n        t += 1",
    "def inner(x):\n        return {f}({s}) + x\n    t += inner(1)",
    "with work() as s6:\n        t += s6.execute(1)",
    "t += pick({s}).run()",
    "h = Holder()\n    t += h.session.execute(1)",
    "t += sum(map({f}, [{s}]))",
    "t += TABLE[0]({s})",
    "t += asyncio.run(alone())",
    "s7 = raw_session()\n    t += s7.execute(1)\n    t += {f}(s7)",
    "with raw_session() as s8:\n        t += s8.execute(1)",
    "t += loose({s})",
    "t += chain({s})",
    "t += Loose({s}).run()",
    "t += check(engine)",
    "s9 = opened(engine)\n    t += s9.execute(1)",
    "s10 = Session(archive) if clock() else new_session()\n    t += s10.execute(1)",
    "t += copied(Session(archive), {s})",
    "t += copied({s}, {s})",
    "t += Dual({s}).run()",
    "t += Record({s}).session.execute(1)",
    "t += Record(Session(archive)).session.execute(1)",
    "for s11 in ({s}, {s}):\n        t += s11.execute(1)",
    "for s12 in [{s}, Session(archive)]:\n        t += s12.execute(1)",
    "t += several({s}, {s})",
    "t += several({s}, Session(archive))",
    "s13, n = pair()\n    t += s13.execute(n)",
    "with {s}.connection() as c1:\n        t += c1.execute(1)",
    "c2 = {s}.connection()\n    t += c2.execute(1)",
    "with engine.execution_options(x=1).connect() as c3:\n        t += c3.execute(1)",
    "with {s}.begin_nested() as n1:\n        t += n1.rollback()",
    "n2 = {s}.begin_nested()\n    t += n2.rollback()",
    "t += sum(map(loose, [{s}]))",
    "g1 = partial(loose, {s})\n    t += g1()",
    "with Session(engine) as s14:\n        t += s14.execute(1)",
    "t += held({s})()",
    "t += named({f}) * 0",
)
CALLS = (
    "t += {s}.execute(1)",
    "t += {f}({s})",
    "t += {f}({s})",
    "t += sum([{f}({s}) for _ in range(2)])",
    "t += sum({f}({s}) for _ in range(2))",
    "t += (lambda: {f}({s}))()",
    "t += {c}({s}).run()",
    "n1 = {f}({s})\n    t += n1",
    "n2 = aleaf({s})\n    t += asyncio.run(n2)",
    "t += asyncio.run(aleaf({s}))",
    "t += aleaf({s})",
)
"""Those of a function that is written after a conversion, which may call what is ``async def`` by then."""
DEFINITIONS = (("\ndef ", "("), ("\nasync def ", "("), ("\nclass ", ""), ("\n", " = ["), ("\n", " = _"))
IN_ASYNC = (
    "t += await asyncio.to_thread({f}, {s})",
    "t += await asyncio.to_thread(partial({f}, {s}))",
    "t += await aleaf({s})",
    "t += await given({s})()",
    "t += await given(Session(archive))()",
    "with Session(engine) as s15:\n        t += s15.execute(1)",
)
OTHERS = """
def new_session() -> Session:
    return create_session(engine)

@contextmanager
def work():
    with create_session(engine) as s:
        yield s

def raw_session():
    return create_session(engine)

def loose(db):
    return db.execute(1)

def chain(x):
    return loose(x)

class Loose:
    def __init__(self, db):
        self.db = db
    def run(self):
        with self.db as s:
            return s.execute(1)

def check(e: Engine):
    with e.connect() as c:
        return c.execute(1)

def opened(e: Engine) -> Session:
    return create_session(e)

class Holder:
    def __init__(self):
        self.session = create_session(engine)

def pick(session: Session) -> Base:
    return Left(session)

def copied(src: Session, dst: Session):
    return dst.execute(src.execute(1))

class Dual:
    def __init__(self, session: Session):
        self.session = session
        self.old = Session(archive)
    def run(self):
        return self.session.execute(self.old.execute(1))

@dataclass
class Record:
    session: Session

def several(*sessions: Session):
    t = 0
    for s in sessions:
        t += s.execute(1)
    return t

def pair() -> tuple[Session, int]:
    return create_session(engine), 1

def named(function):
    return len(function.__name__)

def held(session: Session):
    def read():
        return session.execute(1)
    return read

def given(session: Session):
    async def read():
        return session.execute(1)
    return read

def on_change(session: Session):
    return session.execute(1)

if not event.contains(Session, "x", on_change):
    event.listen(Session, "x", on_change)

async def aleaf(session: Session):
    return session.execute(1)

async def alone():
    with create_session(engine) as s:
        return s.execute(1)

TABLE = [{f}]
"""
WRAP = """
def handled(function):
    def wrapper(*args):
        clock()
        try:
            return function(*args)
        except KeyError:
            return None
    return wrapper

@handled
def get_db():
    s = create_session(engine)
    yield s
    s.close()

def get_archive():
    s = Session(archive)
    yield s
    s.close()

def audit(function):
    def wrapper(*args):
        return function(*args)
    return wrapper

def counted(function):
    def wrapper(*args):
        for _ in range(2):
            clock()
        if clock() > 1:
            raise KeyError
        return function(*args)
    return wrapper

def measure(name):
    def decorate(function):
        def wrapper(*args):
            result = function(*args)
            return result
        return wrapper
    return decorate

def register(function):
    function.tag = 1
    return function

def both(function):
    async def async_wrapper(*args):
        return 0 + await function(*args)
    def sync_wrapper(*args):
        return 0 + function(*args)
    if inspect.iscoroutinefunction(function):
        wrapper = async_wrapper
    else:
        wrapper = sync_wrapper
    return wrapper

def hidden(function):
    def wrapper(*args):
        return 0 + function(*args)
    return wrapper

def timed(function):
    def wrapper(*args):
        clock()
        try:
            return function(*args)
        finally:
            clock()
    return wrapper

def repeat(function):
    def wrapper(*args):
        for _ in range(2):
            try:
                return function(*args)
            except KeyError:
                continue
        return 0
    return wrapper

def committing(function):
    def wrapper(session, *args):
        result = function(session, *args)
        session.execute(2)
        return result
    return wrapper

def saving(function):
    def wrapper(self, *args):
        result = function(self, *args)
        self.session.execute(2)
        return result
    return wrapper

def checking(function):
    def wrapper(session: Session, *args):
        if session.execute(2) == 2:
            return 0
        return function(session, *args)
    return wrapper

def _guard(kind, names):
    def decorate(function):
        if inspect.iscoroutinefunction(function):
            async def async_wrapper(session: Session, *args):
                return session.execute(3) + await function(session, *args)
            return async_wrapper
        def sync_wrapper(session: Session, *args):
            return session.execute(3) + function(session, *args)
        return sync_wrapper
    return decorate

def guard(*names):
    return _guard("all", names)

guarded = _guard("any", "x")

def delegated(function):
    return audit(function)
"""
DECORATORS = ("audit", "counted", "measure('x')", "register", "both", "guard(1)", "guarded", "delegated", "retry")
CHANGED = ("hidden", "timed", "repeat", "committing", "checking")
"""Those whose wrapper has to await what it is around."""
NAMES = ("leaf", "Base", "Left", "Right", "new_session", "work", "Holder", "pick", "aleaf", "alone", "TABLE")
NAMES += (
    "check",
    "opened",
    "get_archive",
    "timed",
    "repeat",
    "committing",
    "checking",
    "guard",
    "guarded",
    "delegated",
)
NAMES += ("audit", "measure", "register", "both", "hidden", "raw_session", "get_db", "loose", "chain", "Loose")
NAMES += ("copied", "Dual", "Record", "several", "pair", "held", "given", "saving", "counted", "named")


def _indented(text: str) -> str:
    return "".join(f"    {line}\n" for line in text.splitlines())


class _Writer:
    """Writes random functions that call each other."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.functions = [f"f{n}" for n in range(self.rng.randint(3, 7))]
        # Nothing follows a call through a table, so what it leads to may start no event loop.
        self.left_out = self.rng.choice(["TABLE", "asyncio.run"])

    def happens(self, share: float) -> bool:
        """Return True for that share of the times."""
        return self.rng.random() < share

    def function(
        self, name: str, signature: str = "session: Session", *, is_async: bool = False, of_test: bool = False
    ) -> str:
        """Return a function with a few random statements; without parameters, it makes its session."""
        lines = ["t = 0", "if stop():\n        return 0"]
        session = "self.session" if signature == "self" and not of_test else "session"
        if not signature or of_test:
            lines.append(self.rng.choice(["session = Session(archive)", "session = create_session(engine)"]))
        # A sync session that is passed on pins what gets it, so most functions have none.
        choices = [s for s in STATEMENTS if self.left_out not in s and ("archive" not in s or self.happens(0.15))]
        if name.startswith("test"):
            choices = [s for s in choices if "TABLE" not in s]
        if is_async:
            choices = [*(s for s in choices if "asyncio.run" not in s), *IN_ASYNC, *IN_ASYNC]
        for _ in range(self.rng.randint(1, 3)):
            names = {"f": self.rng.choice([*self.functions, "leaf"]), "c": self.rng.choice(CLASSES), "s": session}
            lines.append(self.rng.choice(choices).format(**names))
        if "old: " in signature:
            lines.append("t += old.execute(1)")
        body = "\n    ".join([*lines, "return t"])
        return f"{'async ' if is_async else ''}def {name}({signature}):\n    {body}\n"

    def task(self) -> str:
        """Return a task of Celery with functions in it."""
        inner = _indented(self.function("inner", "")) + _indented(self.function("started", "", is_async=True))
        body = "    return inner() + asyncio.run(started())\n"
        return f"@queue.task\ndef task0():\n{inner}{body}"

    def tests(self) -> str:
        """Return a test that stays sync, one with a session of its own, and one that may be converted."""
        fake = "class Fake(Left, Hook):\n    def run(self):\n        return 1\n" if self.happens(0.3) else ""
        case = (
            f"{fake}class TestCase0(unittest.TestCase):\n{_indented(self.function('test_case', 'self', of_test=True))}"
        )
        return f"import unittest\n{case}{self.function('test_own', '')}{self.function('test_given')}"

    def hierarchy(self) -> str:
        """Return a class with a method, which one or two subclasses override, and a property."""
        run, left, right = (
            _indented(("@saving\n" if self.happens(0.15) else "") + self.function("run", "self")) for _ in range(3)
        )
        size = _indented(self.function("size", "self"))
        right = right if self.happens(0.5) else "    ...\n"
        start = "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        return f"{start}{run}    @property\n{size}class Left(Base):\n{left}class Right(Base):\n{right}"


def random_project(seed: int) -> dict[str, str]:
    """Return the modules of a project with routes, code that stays sync, scripts, helpers and a small hierarchy."""
    writer = _Writer(seed)
    rng = writer.rng
    sources = dict.fromkeys(("one", "two", "three"), "")
    for name in writer.functions:
        count = rng.choice((1, 1, 2, 3)) if writer.happens(0.4) else 0
        decorator = "".join(f"@{rng.choice(DECORATORS + CHANGED)}\n" for _ in range(count))
        sources[rng.choice(sorted(sources))] += decorator + writer.function(name)
    sources["three"] += "".join(writer.function(f"already{n}", is_async=True) for n in range(rng.randint(0, 2)))
    sources["one"] += "def leaf(session: Session):\n    return session.execute(1)\n"
    sources["two"] += writer.hierarchy()
    sources["others"] = OTHERS.format(f=rng.choice(writer.functions))
    sources["wrap"] = WRAP
    sources["api"] = "router = APIRouter()\n" + "".join(
        f"@router.get('/{n}')\n{writer.function(f'route{n}', rng.choice(ROUTES))}" for n in range(rng.randint(1, 3))
    )
    sources["script"] = writer.function("script0", "") if writer.happens(0.5) else ""
    if writer.happens(0.2):
        methods = writer.function("check") + writer.function("_aid").replace("(session", "(self, session")
        aid = rng.choice(("self._aid(session)", "sum(map(self._aid, [session]))", "[self._aid][0](session)"))
        methods += f"def go(self, session: Session):\n    return {aid}\n"
        sources["script"] += f"class Own(Hook):\n{_indented(methods)}"
    sources["kept"] = writer.function("kept0", "") if writer.happens(0.3) else ""
    # A function in a task that is ``async def`` already could not start an event loop before.
    has_task = writer.left_out == "asyncio.run" and writer.happens(0.6)
    sources["jobs"] = "queue = Celery('x')\n" + writer.task() if has_task else ""
    sources["checks"] = writer.tests() if writer.happens(0.4) else ""
    files = {"src/app/engines.py": f"{HEADER}engine = create_engine(1)\narchive = plain_engine('x')\n"}
    for name, source in sources.items():
        imports = "".join(
            f"from app.{other} import {target}\n"
            for target in (*writer.functions, *NAMES)
            for other, given in sources.items()
            if other != name and any(f"{start}{target}{end}" in f"\n{given}" for start, end in DEFINITIONS)
        )
        path = "tests/test_checks.py" if name == "checks" else f"src/app/{name}.py"
        files[path] = f"{HEADER}from app.engines import engine, archive\n{imports}{source}"
    files["pyproject.toml"] = '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'
    return files


# -- the conversion --------------------------------------------------------------------------------------------


class Runnable(Rewrite):
    """Rewrites a module by the data of an analysis, and puts a neutral value in the place of what is reported."""

    def __init__(self, analysis: Analysis, module: str) -> None:
        """Rewrite ``module`` of the project."""
        super().__init__(analysis, module)
        # What a factory that is reported makes is sync for its users, but nothing works in a reported function.
        factories = analysis.facts.uses.factories
        self.neutral = {item.site for item in analysis.blocked if item.cause not in factories}
        # A reported wrapper gets the other one that its finding asks for.
        around = {name for others in analysis.facts.graph.wrappers.values() for name in others}
        self.left = {item.site for item in analysis.blocked if item.holder in around and item.code == "CV022"}
        # It keeps the plain one for functions that are none, which may still have an async session.
        self.neutral -= {item.site for item in analysis.blocked if item.site in self.left and item.cause is None}
        # The finding of code that shares an engine is at the first place where it does.
        shares = analysis.facts.shares
        holders = {item.holder for item in analysis.blocked if item.holder in shares}
        self.neutral |= {place.site for holder in holders for place in shares[holder] if place.name.endswith(".engine")}
        self.reported = {item.holder for item in analysis.blocked}

    def is_left(self, info: FunctionInfo) -> bool:
        """Tell whether a function may keep its annotations: it is reported, or both sides reach it."""
        is_kept = not info.is_async and info.name not in self.a.to_async and info.name in self.reported
        return is_kept or info.name in self.a.pinned

    @override
    def leave_FunctionDef(
        self, original_node: libcst.FunctionDef, updated_node: libcst.FunctionDef
    ) -> libcst.FunctionDef | libcst.FlattenSentinel[libcst.BaseStatement]:
        """Convert a function and its annotations; to run it, check what it is given, and correct a wrapper."""
        info = self.functions[original_node]
        updated_node = super().leave_FunctionDef(original_node, updated_node)  # type: ignore[assignment]
        given = [
            f"expect({param.name.value}, {param.annotation.annotation.value}, {self.is_left(info)})"
            for param in updated_node.params.params
            if param.annotation is not None and isinstance(param.annotation.annotation, libcst.Name)
        ]
        updated_node = _starting_with(updated_node, given)
        twin = _Twin(self, original_node)
        corrected = original_node.visit(twin) if twin.function else None
        if not isinstance(corrected, libcst.FunctionDef):
            return updated_node
        name = updated_node.name.value
        choice = libcst.parse_statement(f"{name} = corrected({twin.function}, {name}, {corrected.name.value})")
        return libcst.FlattenSentinel([updated_node, corrected, choice])

    @override
    def leave_Decorator(
        self, original_node: libcst.Decorator, updated_node: libcst.Decorator
    ) -> libcst.Decorator | libcst.RemovalSentinel:
        """Leave out a decorator of a library that is reported."""
        return libcst.RemoveFromParent() if self.at(original_node.decorator) in self.neutral else updated_node

    @override
    def leave_Arg(self, original_node: libcst.Arg, updated_node: libcst.Arg) -> libcst.Arg:
        """Leave out a function or an object that is passed on in a way that is reported."""
        is_left = self.at(original_node.value) in self.neutral
        return updated_node.with_changes(value=libcst.parse_expression("Neutral()")) if is_left else updated_node

    @override
    def leave_Call(self, original_node: libcst.Call, updated_node: libcst.Call) -> libcst.BaseExpression:
        """Leave out what is reported."""
        if self.at(original_node) in self.neutral:
            return libcst.parse_expression("Neutral()")
        return super().leave_Call(original_node, updated_node)

    @override
    def leave_WithItem(self, original_node: libcst.WithItem, updated_node: libcst.WithItem) -> libcst.WithItem:
        """Leave out an object that is entered in a way that is reported."""
        is_left = self.at(original_node.item) in self.neutral
        return updated_node.with_changes(item=libcst.parse_expression("Neutral()")) if is_left else updated_node

    @override
    def leave_Assign(self, original_node: libcst.Assign, updated_node: libcst.Assign) -> libcst.Assign:
        """Leave out an engine that is shared in a way that is reported."""
        is_left = self.at(original_node.value) in self.neutral
        return updated_node.with_changes(value=libcst.parse_expression("Neutral()")) if is_left else updated_node

    @override
    def leave_Element(self, original_node: libcst.Element, updated_node: libcst.Element) -> libcst.Element:
        """
        Leave out a function in a table that is not converted, or that is reported.

        Nothing follows a call through a table, so what the function does with an async session is not known.
        """
        name = self.symbols.resolve(original_node.value, self.symbols.module_scopes[self.module])
        if name not in self.symbols.functions:
            return updated_node
        is_left = name not in self.a.to_async or self.at(original_node.value) in self.neutral
        return updated_node.with_changes(value=libcst.parse_expression("Neutral()")) if is_left else updated_node


def _starting_with(node: libcst.FunctionDef, code: list[str]) -> libcst.FunctionDef:
    statements = [libcst.parse_statement(text) for text in code]
    return node.with_changes(body=node.body.with_changes(body=[*statements, *node.body.body]))


class _Twin(libcst.CSTTransformer):
    """Makes the ``async def`` counterpart of a reported wrapper, which awaits what is reported in it."""

    def __init__(self, rewrite: Runnable, wrapper: libcst.FunctionDef) -> None:
        super().__init__()
        self.rewrite, self.wrapper = rewrite, wrapper
        self.function = ""
        """The name that the wrapper has for what it is around."""
        code = _Sites(rewrite)
        wrapper.body.visit(code)
        if code.found:
            self.function = "function"

    @override
    def leave_Call(self, original_node: libcst.Call, updated_node: libcst.Call) -> libcst.BaseExpression:
        if self.rewrite.at(original_node) not in self.rewrite.left:
            return updated_node
        return libcst.Await(updated_node, lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])

    @override
    def leave_FunctionDef(
        self, original_node: libcst.FunctionDef, updated_node: libcst.FunctionDef
    ) -> libcst.FunctionDef:
        name = libcst.Name(f"{original_node.name.value}_twin")
        return updated_node.with_changes(name=name, asynchronous=libcst.Asynchronous())


class _Sites(libcst.CSTVisitor):
    def __init__(self, rewrite: Runnable) -> None:
        super().__init__()
        self.rewrite = rewrite
        self.found = False

    @override
    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        return False

    @override
    def visit_Call(self, node: libcst.Call) -> None:
        self.found = self.found or self.rewrite.at(node) in self.rewrite.left


# -- what it runs with -----------------------------------------------------------------------------------------


class Neutral(int):
    """Zero, a session, an engine or an object: whatever is expected, awaited or not."""

    session = property(lambda self: self)
    size = 0
    __name__ = "neutral"

    def execute(self, _: object) -> "Neutral":
        """Return zero."""
        return self

    close = run = begin = begin_nested = rollback = connect = connection = lambda self: self

    def execution_options(self, **_: object) -> "Neutral":
        """Return what stands for an engine."""
        return self

    def _same(self, _: object) -> "Neutral":
        return self

    __add__ = __radd__ = _same

    def __call__(self, *_: object) -> "Neutral":
        """Return zero."""
        return self

    def __await__(self) -> Iterator[None]:
        """Give zero."""
        yield from ()
        return self

    def __enter__(self) -> Self:
        """Give the session."""
        return self

    def __exit__(self, *_: object) -> None:
        """Do nothing."""

    async def __aenter__(self) -> Self:
        """Give the session."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Do nothing."""


class SyncSession:
    """A session that ``with`` enters and whose methods return."""

    is_async = False

    def __init__(self, bind: object = None) -> None:
        """Take an engine of the same kind."""
        assert isinstance(bind, Neutral) or getattr(bind, "is_async", False) is self.is_async

    def execute(self, _: object) -> int:
        """Return a number."""
        return 1

    def close(self) -> None:
        """Do nothing."""

    def begin(self) -> "SyncSession":
        """Return what ``with`` enters."""
        return self

    def rollback(self) -> int:
        """Return a number."""
        return 0

    begin_nested = connection = begin

    def __enter__(self) -> Self:
        """Give the session."""
        return self

    def __exit__(self, *_: object) -> None:
        """Do nothing."""


class AsyncSession:
    """A session that ``async with`` enters and whose methods are awaited."""

    is_async = True
    __init__ = SyncSession.__init__

    async def execute(self, _: object) -> int:
        """Return a number."""
        return 1

    async def close(self) -> None:
        """Do nothing."""

    def begin(self) -> "AsyncSession":
        """Return what ``async with`` enters."""
        return self

    def begin_nested(self) -> "AsyncTransaction":
        """Return what is awaited, or entered with ``async with``."""
        return AsyncTransaction()

    async def connection(self) -> "StartedConnection":
        """Return a connection that nothing enters."""
        return StartedConnection()

    async def __aenter__(self) -> Self:
        """Give the session."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Do nothing."""


class StartedConnection:
    """A connection that is started already."""

    async def execute(self, _: object) -> int:
        """Return a number."""
        return 1


class AsyncTransaction:
    """A transaction that begins when it is awaited or entered."""

    is_begun = False

    async def __aenter__(self) -> Self:
        """Begin."""
        self.is_begun = True
        return self

    async def __aexit__(self, *_: object) -> None:
        """Do nothing."""

    def __await__(self) -> Iterator[None]:
        """Begin."""
        return self.__aenter__().__await__()

    async def rollback(self) -> int:
        """Return a number."""
        assert self.is_begun
        return 0


class Event:
    """Calls a handler at once, with a sync session."""

    @staticmethod
    def contains(*_: object) -> bool:
        """Return that there is no handler yet."""
        return False

    @staticmethod
    def listen(_: object, __: str, handler: Callable[[object], object]) -> None:
        """Call the handler."""
        assert handler(SyncSession(SyncEngine())) == 1


def record(cls: type, *, is_left: bool) -> Callable[[object], object]:
    """Return a class that takes a session of the kind in its annotation, or of any when it is given both."""
    kind = cls.__annotations__["session"]

    def make(session: object) -> object:
        if not is_left:
            expect(session, kind, is_left)
        return SimpleNamespace(session=session)

    return make


class Engine:
    """An engine of either kind."""

    def __init__(self, *, is_async: bool) -> None:
        """Tell which kind it is."""
        self.is_async = is_async

    def execution_options(self, **_: object) -> Self:
        """Return the engine itself."""
        return self

    def connect(self) -> object:
        """Return a connection, which has what a session has here."""
        return (AsyncSession if self.is_async else SyncSession)(self)


class SyncEngine(Engine):
    """An engine for sync sessions."""

    def __init__(self) -> None:
        """Make one."""
        super().__init__(is_async=False)


class AsyncEngine(Engine):
    """An engine for async sessions."""

    def __init__(self) -> None:
        """Make one."""
        super().__init__(is_async=True)


class Router:
    """Gives back what it registers."""

    def get(self, _: str) -> Callable[[object], object]:
        """Return a decorator that changes nothing."""
        return lambda function: function


class Users:
    """The object of kwik that has coroutines."""

    async def get(self, **_: object) -> int:
        """Return a number."""
        return 1


def _scope(kind: type) -> Callable[..., object]:
    def scope(*, session: object) -> object:
        assert isinstance(session, kind | Neutral)
        return session

    return scope


class _Asyncio:
    to_thread = staticmethod(asyncio.to_thread)

    @staticmethod
    def run(coroutine: object) -> object:
        return coroutine if isinstance(coroutine, Neutral) else asyncio.run(coroutine)


def expect(value: object, cls: type, is_left: bool) -> None:  # noqa: FBT001
    """Fail when an annotation names the class of the other kind; nothing proves that an engine is async."""
    if cls in {SyncEngine, SyncSession} and (is_left or cls is SyncEngine):
        return
    assert isinstance(value, cls | Neutral), (value, cls)


def _gives_coroutine(function: object) -> bool:
    """Tell whether a function is a coroutine function, or a plain wrapper around one."""
    while not inspect.iscoroutinefunction(function):
        names = getattr(getattr(function, "__code__", None), "co_freevars", ())
        if "function" not in names:
            return False
        function = function.__closure__[names.index("function")].cell_contents
    return True


def corrected(function: object, wrapper: object, twin: object) -> object:
    """Return the ``async def`` wrapper that a finding asks for, around what gives a coroutine."""
    return twin if _gives_coroutine(function) else wrapper


def retry(function: Callable[..., object]) -> Callable[..., object]:
    """Return a wrapper of the kind of the function, as the libraries do: the sync one cannot use a coroutine."""

    async def async_wrapper(*args: object) -> object:
        return await function(*args)

    def wrapper(*args: object) -> object:
        result = function(*args)
        assert not inspect.iscoroutine(result)
        return result

    return async_wrapper if inspect.iscoroutinefunction(function) else wrapper


def _maker(kind: type) -> Callable[[object], object]:
    # A session of an engine that is reported is as good as corrected too.
    return lambda engine: engine if isinstance(engine, Neutral) else kind(engine)


def namespace() -> dict[str, object]:
    """Return what the modules of a project import."""
    calls = iter(range(BUDGET))
    return {
        "asyncio": _Asyncio,
        "Celery": lambda _: SimpleNamespace(task=lambda function: function),
        "Depends": lambda function: function,
        "contextmanager": contextmanager,
        "dataclass": partial(record, is_left=False),
        "event": Event,
        "inspect": inspect,
        "partial": partial,
        "APIRouter": Router,
        "crud_users": Users(),
        "Hook": object,
        "Neutral": Neutral,
        "Session": SyncSession,
        "AsyncSession": AsyncSession,
        "Engine": SyncEngine,
        "AsyncEngine": AsyncEngine,
        "expect": expect,
        "corrected": corrected,
        "retry": retry,
        "clock": random.Random(0).random,
        "create_engine": lambda _: SyncEngine(),
        "plain_engine": lambda _: SyncEngine(),
        "create_async_engine": lambda _: AsyncEngine(),
        "create_session": _maker(SyncSession),
        "create_async_session": _maker(AsyncSession),
        "session_scope": _scope(SyncSession),
        "async_session_scope": _scope(AsyncSession),
        "unittest": SimpleNamespace(TestCase=object),
        "stop": lambda: next(calls, None) is None,
        "__name__": "app",
    }


def _path(name: str) -> str:
    return "tests.test_checks" if name == "checks" else f"app.{name}"


def rewritten(analysis: Analysis) -> dict[str, str]:
    """Return the sources of a converted project, by module."""
    modules = analysis.facts.symbols.index.modules
    rewrites = {name: Runnable(analysis, _path(name)) for name in MODULES if _path(name) in modules}
    return {name: modules[_path(name)].wrapper.module.visit(rewrite).code for name, rewrite in rewrites.items()}


async def _last(items: AsyncIterator[object]) -> int:
    return len([item async for item in items])


def _has_records_of_both_kinds(analysis: Analysis) -> bool:
    """Tell whether some code makes a record with a sync session, so that no annotation is right for all."""
    calls = [site for site in analysis.facts.graph.code.calls if getattr(site.node.func, "value", "") == "Record"]
    origins = analysis.facts.symbols.origins
    return any(
        site.caller not in analysis.in_event_loop or origins.holds_sync(site.node.args[0].value, site.scope)
        for site in calls
    )


def run(analysis: Analysis, module: str | None = None) -> None:
    """Convert a project and run every function, of one module, or of each that is not only there for the others."""
    symbols = analysis.facts.symbols
    sources = [
        "\n".join(line for line in code.splitlines() if not line.startswith(("from ", "import ")))
        for code in rewritten(analysis).values()
    ]
    for name, info in symbols.functions.items():
        is_case = info.node.name.value == "test_case"
        is_helper = info.module in {"app.others", "app.wrap"} and not name.endswith(".get_db")
        # A test of code that stays sync is reported as a whole.
        is_reported = any(item.site.line == info.span.line and item.holder == name for item in analysis.blocked)
        # What runs in the event loop does so from a route, a test or a coroutine that is run here too.
        is_reached = name in analysis.in_event_loop and name not in analysis.facts.roots.async_roots
        if (
            is_helper
            or is_reported
            or is_reached
            or module not in {None, info.module}
            or (info.class_name is not None and not is_case)
            or "<locals>" in name
        ):
            continue
        given = namespace()
        if name not in analysis.in_event_loop or info.module.startswith("tests") or "TABLE[0](" in "".join(sources):
            given["expect"] = lambda *_: None  # its session may be one that no annotation is chosen for
        given["dataclass"] = partial(record, is_left=_has_records_of_both_kinds(analysis))
        for source in sources:
            exec(compile(source, "app", "exec"), given)  # noqa: S102
        # What nothing is known to call in the event loop keeps the sync session it had.
        is_async = name in analysis.in_event_loop
        own = AsyncSession(AsyncEngine()) if is_async else SyncSession(SyncEngine())
        values = {"session": own, "old": SyncSession(SyncEngine())}
        args = [values[parameter.name] for parameter in info.parameters if parameter.name in values]
        result = (given["TestCase0"]().test_case if is_case else given[info.node.name.value])(*args)
        if info.is_generator:
            result = _last(result) if name in analysis.to_async else len(list(result))
        # A wrapper that is reported gives a number, and no coroutine.
        result = asyncio.run(result) if inspect.iscoroutine(result) else result
        assert isinstance(result, int), name


def check_wrappers(analysis: Analysis, files: dict[str, str]) -> None:
    """Assert that each wrapper which does more than passing a coroutine on has one finding, and no other wrapper."""
    source = "".join(files.values())
    decorators = {
        name: [line.removeprefix("@").partition("(")[0] for line in lines.split()]
        for lines, name in re.findall(r"((?:@\S+\n)+)def (f\d)\(", source)
    }
    converted = {name.rpartition(".")[2] for name in analysis.to_async}
    expected = {name for function in converted & decorators.keys() for name in decorators[function] if name in CHANGED}
    entries = [entry.message for entry in analysis.entries if entry.code == "CV022"]
    for name in (*CHANGED, "audit", "counted", "handled", "measure"):
        found = [message for message in entries if message.startswith(f"`app.wrap.{name}.<locals>.")]
        assert len(found) == (name in expected), (name, found)


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_project(tmp_path: Path, seed: int) -> None:
    """Whatever is not reported works once converted, and there is nothing left to convert."""
    files = random_project(seed)
    analysis = analyse_(tmp_path, project(tmp_path, files))
    check_invariants(analysis)
    check_wrappers(analysis, files)
    assert analysis == analyse_backwards(tmp_path)
    with warnings.catch_warnings(record=True) as unawaited:
        warnings.simplefilter("always")
        run(analysis)
    assert [str(warning.message) for warning in unawaited] == []
    assert_nothing_left(analysis)


@pytest.mark.parametrize("seed", range(SEEDS_AGAIN))
def test_a_random_project_that_goes_on_after_its_conversion(tmp_path: Path, seed: int) -> None:
    """A function that is written then, as those before it were, awaits what has become a coroutine."""
    first = analyse_(tmp_path / "one", project(tmp_path / "one", random_project(seed)))
    # What a function expected of its session then is no matter now.
    sources = {name: re.sub(r"(?m)^ *expect\(.*\n", "", source) for name, source in rewritten(first).items()}
    functions = first.facts.symbols.functions
    # Of a function under a decorator that has been corrected, it may not be proven what a call gives.
    plain = [name for name in functions if re.fullmatch(r"app\.(one|two|three)\.(f\d|leaf)", name)]
    called = {name.rpartition(".")[2]: name for name in plain if not functions[name].decorators}
    found = {cls: first.facts.symbols.find_method(f"app.two.{cls}", "run") or "" for cls in CLASSES}
    classes = [cls for cls, method in found.items() if not functions[method].decorators]
    calls = [call for call in CALLS if classes or "{c}" not in call]
    rng = random.Random(seed)
    lines = [
        rng.choice(calls).format(f=rng.choice(sorted(called)), c=rng.choice(classes or [""]), s="session")
        for _ in CALLS
    ]
    body = "\n    ".join(["t = 0", "t += session.execute(1)", *lines, "return t"])
    imports = "from app.others import aleaf\nfrom app.two import Base, Left, Right\n"
    imports += "".join(f"from {name.rpartition('.')[0]} import {short}\n" for short, name in called.items())
    route = f"router = APIRouter()\n@router.get('/')\ndef later(session: Session):\n    {body}\n"
    files = {"pyproject.toml": "", f"src/{_path(LATER).replace('.', '/')}.py": f"{HEADER}{imports}{route}"}
    for name, source in sources.items():
        files[f"{'' if name == 'checks' else 'src/'}{_path(name).replace('.', '/')}.py"] = source
    again = analyse_(tmp_path / "two", project(tmp_path / "two", files))
    check_invariants(again)
    assert f"app.{LATER}.later" in again.to_async
    with warnings.catch_warnings(record=True) as unawaited:
        warnings.simplefilter("always")
        run(again, f"app.{LATER}")
    assert [str(warning.message) for warning in unawaited] == []
