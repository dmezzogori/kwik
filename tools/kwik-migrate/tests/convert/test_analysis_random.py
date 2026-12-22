"""
Random projects, converted by the data of the analysis alone and then run.

What is run stands for kwik and SQLAlchemy: a coroutine that nothing awaits, an ``await`` on what is no coroutine, a
sync session where an async one is expected and the reverse all raise. A place that the analysis reports gives a neutral
value instead, as if it had been corrected by hand. So a project that runs has no mistake that was not reported.
"""

import asyncio
import inspect
import random
import warnings
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Self, override

import libcst
import pytest
from kwik_migrate.convert.analysis import Analysis, CallSite

from .conftest import analyse_, analyse_backwards, check_invariants, project

HEADER = """
import asyncio
import inspect
from contextlib import contextmanager
from functools import partial
from celery import Celery
from fastapi import APIRouter, Depends
from kwik.crud import crud_users
from kwik.database import create_engine, create_session, session_scope
from kwik.database import async_session_scope, create_async_engine, create_async_session
from sqlalchemy import create_engine as plain_engine
from sqlalchemy.orm import Session
from vendor import Hook, stop
"""
SEEDS = 40
CLASSES = ("Base", "Left", "Right")
BUDGET = 60
ROUTES = ("session: Session", "session: Session = Depends(get_db)")
MODULES = ("engines", "wrap", "two", "one", "three", "api", "script", "kept", "others", "jobs", "checks")
"""In an order in which they can be run."""
ASYNC_NAMES = {
    "create_engine": "create_async_engine",
    "create_session": "create_async_session",
    "session_scope": "async_session_scope",
}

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
)
DEFINITIONS = (("\ndef ", "("), ("\nasync def ", "("), ("\nclass ", ""), ("\n", " = ["))
IN_ASYNC = (
    "t += await asyncio.to_thread({f}, {s})",
    "t += await asyncio.to_thread(partial({f}, {s}))",
    "t += await aleaf({s})",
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

class Holder:
    def __init__(self):
        self.session = create_session(engine)

def pick(session: Session) -> Base:
    return Left(session)

async def aleaf(session: Session):
    return session.execute(1)

async def alone():
    with create_session(engine) as s:
        return s.execute(1)

TABLE = [{f}]
"""
WRAP = """
def get_db():
    s = create_session(engine)
    yield s
    s.close()

def audit(function):
    def wrapper(*args):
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
"""
DECORATORS = ("@audit\n", "@measure('x')\n", "@register\n", "@both\n", "@hidden\n")
NAMES = ("leaf", "Base", "Left", "Right", "new_session", "work", "Holder", "pick", "aleaf", "alone", "TABLE")
NAMES += ("audit", "measure", "register", "both", "hidden", "raw_session", "get_db", "loose", "chain", "Loose")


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
            choices = [s for s in choices if "map(" not in s and "TABLE" not in s]
        if is_async:
            choices = [*(s for s in choices if "asyncio.run" not in s), *IN_ASYNC, *IN_ASYNC]
        for _ in range(self.rng.randint(1, 3)):
            names = {"f": self.rng.choice([*self.functions, "leaf"]), "c": self.rng.choice(CLASSES), "s": session}
            lines.append(self.rng.choice(choices).format(**names))
        body = "\n    ".join([*lines, "return t"])
        return f"{'async ' if is_async else ''}def {name}({signature}):\n    {body}\n"

    def task(self) -> str:
        """Return a task of Celery with functions in it."""
        inner = _indented(self.function("inner", "")) + _indented(self.function("started", "", is_async=True))
        body = "    return inner() + asyncio.run(started())\n"
        return f"@queue.task\ndef task0():\n{inner}{body}"

    def tests(self) -> str:
        """Return a test that stays sync, one with a session of its own, and one that may be converted."""
        case = f"class TestCase0(unittest.TestCase):\n{_indented(self.function('test_case', 'self', of_test=True))}"
        return f"import unittest\n{case}{self.function('test_own', '')}{self.function('test_given')}"

    def hierarchy(self) -> str:
        """Return a class with a method, which one or two subclasses override, and a property."""
        run, size, left, right = (_indented(self.function(name, "self")) for name in ("run", "size", "run", "run"))
        right = right if self.happens(0.5) else "    ...\n"
        start = "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        return f"{start}{run}    @property\n{size}class Left(Base):\n{left}class Right(Base):\n{right}"


def random_project(seed: int) -> dict[str, str]:
    """Return the modules of a project with routes, code that stays sync, scripts, helpers and a small hierarchy."""
    writer = _Writer(seed)
    rng = writer.rng
    sources = dict.fromkeys(("one", "two", "three"), "")
    for name in writer.functions:
        decorator = rng.choice(DECORATORS) if writer.happens(0.2) else ""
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
        sources["script"] += f"class Own(Hook):\n{_indented(writer.function('check'))}"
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


class Rewrite(libcst.CSTTransformer):
    """Rewrites a module by the data of an analysis; to run it, a neutral value replaces what is reported."""

    def __init__(self, analysis: Analysis, module: str, *, to_run: bool) -> None:
        """Rewrite ``module`` of the project."""
        super().__init__()
        self.a, self.module = analysis, module
        self.symbols = analysis.facts.symbols
        self.converted = {info.node for info in self.symbols.function_of.values() if info.name in analysis.to_async}
        self.to_run = to_run
        # What a factory that is reported makes is sync for its users, but nothing works in a reported function.
        factories = analysis.facts.uses.factories
        self.neutral = {item.site for item in analysis.blocked if to_run and item.cause not in factories}

    def at(self, node: libcst.CSTNode) -> CallSite:
        """Return the place of a node."""
        span = self.symbols.span_of(self.module, node)
        return CallSite(self.module, span.line, span.column, span.end_line, span.end_column)

    @override
    def leave_FunctionDef(self, original_node: libcst.FunctionDef, updated_node: libcst.FunctionDef) -> libcst.CSTNode:
        """Convert a function."""
        if original_node not in self.converted:
            return updated_node
        assert original_node.asynchronous is None
        return updated_node.with_changes(asynchronous=libcst.Asynchronous())

    @override
    def leave_With(self, original_node: libcst.With, updated_node: libcst.With) -> libcst.CSTNode:
        """Enter with ``async with``."""
        if not any(self.at(item.item) in self.a.enter_sites for item in original_node.items):
            return updated_node
        return updated_node.with_changes(asynchronous=libcst.Asynchronous())

    @override
    def leave_Call(self, original_node: libcst.Call, updated_node: libcst.Call) -> libcst.BaseExpression:
        """Await a call, make an async session, or leave out what is reported."""
        site = self.at(original_node)
        if site in self.neutral:
            return libcst.parse_expression("Neutral()")
        if site in self.a.offload_sites:
            first, *rest = updated_node.args
            if isinstance(first.value, libcst.Call):
                first, *rest = first.value.args
            return libcst.Call(first.value, rest)
        if site in self.a.loop_sites:
            return libcst.Await(updated_node.args[0].value, lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])
        if site in self.a.factory_sites:
            name = ASYNC_NAMES[self.a.factory_sites[site].rpartition(".")[2]]
            updated_node = updated_node.with_changes(func=libcst.Name(name))
        if site not in self.a.await_sites:
            return updated_node
        return libcst.Await(updated_node, lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])

    @override
    def leave_WithItem(self, original_node: libcst.WithItem, updated_node: libcst.WithItem) -> libcst.WithItem:
        """Leave out an object that is entered in a way that is reported."""
        is_left = self.at(original_node.item) in self.neutral
        return updated_node.with_changes(item=libcst.parse_expression("Neutral()")) if is_left else updated_node

    @override
    def leave_Element(self, original_node: libcst.Element, updated_node: libcst.Element) -> libcst.Element:
        """Leave out a function in a table, when it is reported or nothing says that async code calls it."""
        name = self.symbols.resolve(original_node.value, self.symbols.module_scopes[self.module])
        if name not in self.symbols.functions or not self.to_run:
            return updated_node
        is_left = name not in self.a.in_event_loop or self.at(original_node.value) in self.neutral
        return updated_node.with_changes(value=libcst.parse_expression("Neutral()")) if is_left else updated_node


# -- what it runs with -----------------------------------------------------------------------------------------


class Neutral(int):
    """Zero, a session, an engine or an object: whatever is expected, awaited or not."""

    session = property(lambda self: self)
    size = 0

    def execute(self, _: object) -> "Neutral":
        """Return zero."""
        return self

    close = run = begin = lambda self: self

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

    async def __aenter__(self) -> Self:
        """Give the session."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Do nothing."""


class Engine:
    """An engine of either kind."""

    def __init__(self, *, is_async: bool) -> None:
        """Tell which kind it is."""
        self.is_async = is_async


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
        "inspect": inspect,
        "partial": partial,
        "APIRouter": Router,
        "crud_users": Users(),
        "Hook": object,
        "Neutral": Neutral,
        "Session": SyncSession,
        "create_engine": lambda _: Engine(is_async=False),
        "plain_engine": lambda _: Engine(is_async=False),
        "create_async_engine": lambda _: Engine(is_async=True),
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


def rewritten(analysis: Analysis, *, to_run: bool = False) -> dict[str, str]:
    """Return the sources of a converted project, by module."""
    modules = analysis.facts.symbols.index.modules
    rewrites = {name: Rewrite(analysis, _path(name), to_run=to_run) for name in MODULES}
    return {name: modules[_path(name)].wrapper.module.visit(rewrite).code for name, rewrite in rewrites.items()}


async def _last(items: AsyncIterator[object]) -> int:
    return len([item async for item in items])


def run(analysis: Analysis) -> None:
    """Convert a project and run every function of a module that is not only there for the others."""
    symbols = analysis.facts.symbols
    sources = [
        "\n".join(line for line in code.splitlines() if not line.startswith(("from ", "import ")))
        for code in rewritten(analysis, to_run=True).values()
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
            or (info.class_name is not None and not is_case)
            or "<locals>" in name
        ):
            continue
        given = namespace()
        for source in sources:
            exec(compile(source, "app", "exec"), given)  # noqa: S102
        # What nothing is known to call in the event loop keeps the sync session it had.
        is_async = name in analysis.in_event_loop
        takes_session = any(parameter.name == "session" for parameter in info.parameters)
        args = [(AsyncSession if is_async else SyncSession)(Engine(is_async=is_async))] if takes_session else []
        result = (given["TestCase0"]().test_case if is_case else given[info.node.name.value])(*args)
        if info.is_generator:
            result = _last(result) if name in analysis.to_async else len(list(result))
        # A wrapper that is reported gives a number, and no coroutine.
        result = asyncio.run(result) if inspect.iscoroutine(result) else result
        assert isinstance(result, int), name


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_project(tmp_path: Path, seed: int) -> None:
    """Whatever is not reported works once converted, and there is nothing left to convert."""
    first, second = tmp_path / "first", tmp_path / "second"
    files = random_project(seed)
    analysis = analyse_(first, project(first, files))
    check_invariants(analysis)
    assert analysis == analyse_backwards(first)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        run(analysis)

    converted = {
        "tests/test_checks.py" if name == "checks" else f"src/app/{name}.py": source
        for name, source in rewritten(analysis).items()
    }
    again = analyse_(second, project(second, files | converted))
    assert (again.to_async, again.await_sites, again.enter_sites) == (frozenset(), {}, {})
    assert (again.loop_sites, again.offload_sites) == ({}, {})
