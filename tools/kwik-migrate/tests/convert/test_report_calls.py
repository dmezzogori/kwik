"""Tests for the report of calls that are not resolved, and of places that cannot await what they use."""

import re
from dataclasses import astuple, replace
from pathlib import Path

import pytest
from kwik_migrate.convert import callables, findings
from kwik_migrate.convert.analysis import CallSite, analyse
from kwik_migrate.convert.report_calls import report
from kwik_migrate.report import Entry

from tests.conftest import write

from .conftest import analyse_, analyse_backwards, last_call, project, symbol_row
from .snippets import KWIK, LOAD, READ, ROUTE, source_analysis

SHELF = f"class Shelf:\n    def fetch(self, key):\n        return {KWIK}\n"
"""A class with a method that is converted."""
F = "def f(x, *args, **kwargs):\n    "
CONVERTED = f"def f(x, *args, **kwargs):\n    {KWIK}\n    "
"""The start of a function that is converted, with an object of which nothing is known."""


def entries_of(tmp_path: Path, source: str, **files: str) -> list[Entry]:
    """Return the entries for a module ``app.m``."""
    analysis = source_analysis(tmp_path, source, **files)
    return report(analysis, analysis.facts.config)


def line_of(entry: Entry) -> str:
    """Return the line of the source an entry points at."""
    return entry.path.read_text(encoding="utf-8").splitlines()[entry.line - 1].strip()


def subjects(entries: list[Entry], code: str = "CV010") -> list[str]:
    """Return what the entries, which all have ``code``, name first."""
    assert {entry.code for entry in entries} <= {code}
    return [entry.message.split("`")[1] for entry in entries]


# -- calls that are not resolved ------------------------------------------------------------------------------


def test_method_of_an_unknown_object(tmp_path: Path) -> None:
    """A call that may be one of a converted method is reported once, with what it may call and what to do."""
    [entry] = entries_of(tmp_path, f"{SHELF}{F}return x.fetch(1)\n")
    assert (entry.code, entry.severity, entry.family) == ("CV010", "review", "conversion")
    assert line_of(entry) == "return x.fetch(1)"
    assert entry.message == (
        "`x.fetch` in `app.m.f` may be `app.m.Shelf.fetch`, a coroutine after the conversion: "
        "it is not known what `x` is"
    )
    assert entry.fix == (
        "if it is, make `f` an `async def` function, await the call there, and await what calls `f`; or annotate `x` "
        "with its class, as in `x: Shelf`, in the source before it is converted, and convert that; "
        "a dry run shows this entry before anything is written"
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Whatever holds the object, when nothing says what it is.
        ("x.fetch(1)", ["x.fetch"]),
        ("x.fetch(key=1)", ["x.fetch"]),
        ("x.fetch(*args)", ["x.fetch"]),
        ("x.shelf.fetch(1)", ["x.shelf.fetch"]),
        ("x[0].fetch(1)", ["x[0].fetch"]),
        ("x().fetch(1)", ["x().fetch"]),
        ("kwargs['x'].fetch(1)", ["kwargs['x'].fetch"]),
        ("kwargs.get('x').fetch(1)", ["kwargs.get('x').fetch"]),
        ("args[0].fetch(1)", ["args[0].fetch"]),
        ("[y.fetch(1) for y in args]", ["y.fetch"]),
        ("return lambda y: y.fetch(1)", ["y.fetch"]),
        ("for y in x:\n        y.fetch(1)", ["y.fetch"]),
        ("with x as y:\n        y.fetch(1)", ["y.fetch"]),
        ("y = getattr(x, 'y')\n    y.fetch(1)", ["y.fetch"]),
        ("y = {'a': x}\n    y.pop('a').fetch(1)", ["y.pop('a').fetch"]),
        ("y = contextvars.ContextVar('y')\n    y.get().fetch(1)", ["y.get().fetch"]),
        ("y = x[0] if x else {}\n    y.fetch(1)", ["y.fetch"]),
        ("y = x + x\n    y.fetch(1)", ["y.fetch"]),
        ("y = x + x if x else {}\n    y.fetch(1)", ["y.fetch"]),
        ("y = x\n    [y for y in made()]\n    y.fetch(1)", ["y.fetch"]),
        ("y = x\n    [y for y in 'ab']\n    y.fetch(1)", ["y.fetch"]),
        ("[y.fetch(1) for y in 'ab']", []),
        (f"y = {KWIK}\n    y.fetch(1)", ["y.fetch"]),
        ("x.fetch(1).upper()", ["x.fetch"]),
        ("x.fetch(\n        1,\n    )", ["x.fetch"]),
        # The name of another method, or arguments that the method does not take.
        ("x.find(1)", []),
        ("x.fetch()", []),
        ("x.fetch(1, 2)", []),
        ("x.fetch(name=1)", []),
        ("x.get('key')", []),
        ("x.update({'a': 1})", []),
        ("x.delete(1)", []),
        ("x.create()", []),
        # It is awaited, or given to what runs it.
        ("asyncio.run(x.fetch(1))", []),
        ("asyncio.gather(x.fetch(1), *[y.fetch(1) for y in x])", []),
        # A method of kwik takes its arguments by name.
        ("x.get(entity_id=1, context=x)", ["x.get"]),
        ("x[0].get_multi(context=x, name='a')", ["x[0].get_multi"]),
        ("x.get_multi(1)", []),
        ("x.build(session=x)", ["x.build"]),
        # A call of a name.
        ("fetch = x.fetch\n    fetch(1)", ["fetch"]),
        ("fetch = made()\n    fetch(1)", []),
        ("fetch = getattr(x, 'a')\n    fetch(1)", ["fetch"]),
        ("fetch = next(args)\n    fetch(1)", ["fetch"]),
        ("fetch = lambda y: y\n    fetch(1)", []),
        ("fetch(1)", ["fetch"]),
        ("fetch = None\n    fetch(1)", ["fetch"]),
        ("x[0](1)", []),
        # What does not fit in a message.
        ("x[\n        0].fetch(1)", ["(...).fetch"]),
        (f"x.{'y' * 60}.fetch(1)", ["(...).fetch"]),
    ],
)
def test_calls_by_name_and_arguments(tmp_path: Path, body: str, expected: list[str]) -> None:
    """The name of the method and the arguments say whether a call may be one of a coroutine."""
    assert subjects(entries_of(tmp_path, f"import contextvars\n{SHELF}{F}{body}\n")) == expected


@pytest.mark.parametrize(
    "body",
    [
        # Of a library, which knows nothing of the classes of the project.
        "asyncio.fetch(1)",
        "copy.fetch(1)",
        "sqlalchemy.fetch(1)",
        "wrap.fetch(1)",
        "y = made()\n    y.fetch(1)",
        "y = made().inner\n    y.other.fetch(1)",
        "made()['a'].fetch(1)",
        "y = made()\n    z = y.a if x else y.b\n    z.fetch(1)",
        "y = made().execute(1)\n    y.fetch(1)",
        "with made() as y:\n        y.fetch(1)",
        "for y in made().rows():\n        y.fetch(1)",
        "[y.fetch(1) for y in made()]",
        "y = made(1) or made(2)\n    y.fetch(1)",
        "y = MagicMock()\n    y.a.fetch(1)",
        "y = MagicMock()\n    y.return_value.fetch(1)",
        "with patch('a') as y:\n        y.b.fetch(1)",
        "x.model_dump().fetch(1)",
        "x.model_dump(mode='json')['a']['b'].fetch(1)",
        "Other().model_dump().fetch(1)",
        "for y in x.model_dump().values():\n        y.fetch(1)",
        "vendor.traced(Other()).fetch(1)",
        "vendor.traced(Shelf()).other.fetch(1)",
        "for y in vendor.traced(Shelf()):\n        y.fetch(1)",
        "y = contextvars.ContextVar('y')\n    y.fetch(1)",
        # Of a class of the project below one of a library, which may have the method.
        "y = Below()\n    y.fetch(1)",
        "Below.fetch(1)",
    ],
)
def test_objects_that_are_known(tmp_path: Path, body: str) -> None:
    """An object that is known to be of another class is not reported, whatever the name of its method."""
    imports = "import contextvars, copy, vendor\nfrom unittest.mock import MagicMock, patch\n"
    source = f"{imports}class Other: ...\nclass Below(Hook): ...\n{SHELF}{F}{body}\n"
    assert entries_of(tmp_path, source) == []


@pytest.mark.parametrize(
    ("body", "own"),
    [
        # Written in place, or made by Python.
        ("{}.{call}", "pop(1)"),
        ("y = {'a': 1}\n    y.{call}", "pop(1)"),
        ("y = [z for z in x]\n    y.{call}", "pop(1)"),
        ("y = dict(a=1)\n    y.{call}", "pop(1)"),
        ("y = x | {}\n    y.{call}", "pop(1)"),
        ("y = None if x else {}\n    y.{call}", "pop(1)"),
        ("y = collections.defaultdict(list)\n    y.{call}", "pop(1)"),
        ("'a'.{call}", "count(1)"),
        ("y = f'{x}'\n    y.{call}", "count(1)"),
        ("y = 'a' + x\n    y.{call}", "count(1)"),
        ("str(Shelf()).{call}", "count(1)"),
        ("args.{call}", "count(1)"),
        ("y = (z for z in x)\n    y.{call}", "send(1)"),
        ("kwargs.{call}", "pop(1)"),
        ("y = 1\n    y.{call}", None),
        ("y = not x\n    y.{call}", None),
        ("y = lambda: 1\n    y.{call}", None),
        ("f.{call}", None),
        # Of a class of the project, with nothing above it that may have the method.
        ("y = Other()\n    y.{call}", None),
        ("Other.{call}", None),
        ("y = Items()\n    y.{call}", "pop(1)"),
        ("y = Kind.A\n    y.{call}", None),
        # The annotation of a parameter, a module among them.
        ("def g(y: dict[str, int]):\n        y.{call}", "pop(1)"),
        ("def g(y: str):\n        y.{call}", "count(1)"),
        ("def g(y: types.ModuleType):\n        y.{call}", None),
        ("def g(y: types.SimpleNamespace):\n        y.{call}", None),
    ],
)
def test_objects_whose_class_lacks_the_method(tmp_path: Path, body: str, own: str | None) -> None:
    """The call would fail on them, so the object is another one; it is known when its class has the method."""
    methods = "".join(
        f"    def {name}(self, key):\n        return {KWIK}\n" for name in ("fetch", "pop", "count", "send")
    )
    source = (
        "import abc, collections, enum, types\nfrom typing import Generic, TypeVar\nT = TypeVar('T')\n"
        "class Other(abc.ABC, Generic[T]): ...\nclass Items(dict): ...\nclass Kind(enum.Enum):\n    A = 1\n"
        f"class Shelf:\n{methods}{F}{body}\n"
    )
    [entry] = entries_of(tmp_path / "a", source.replace("{call}", "fetch(1)"))
    assert "may be `app.m.Shelf.fetch`" in entry.message
    assert "every class" not in (entry.fix or "")
    if own is not None:
        assert entries_of(tmp_path / "b", source.replace("{call}", own)) == []


LIBRARY = (
    "import attr, attrs, httpx, logging, redis, structlog, vendor\n"
    "from dataclasses import dataclass, field\nfrom typing import Any\nfrom pydantic import PrivateAttr\n"
    "from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy\n"
    "from sqlalchemy.orm import relationship\nfrom sqlmodel import Relationship\n"
)


@pytest.mark.parametrize(
    ("attribute", "is_reported"),
    [
        ("x = relationship('Shelf')", True),
        ("x = association_proxy('y', 'z')", True),
        ("x: AssociationProxy[Any] = association_proxy('y', 'z')", True),
        ("x: Any = field(default=None)", True),
        ("x: Any = field(repr=False)", True),
        ("x: Any = PrivateAttr(None)", True),
        ("x = Relationship(back_populates='y')", True),
        ("x = attrs.field()", True),
        ("x = attr.ib(default=None)", True),
        # Another library, or Python, makes the object itself, and an annotation says what it is.
        ("x = vendor.Column(int)", False),
        ("x = httpx.Client()", False),
        ("x = redis.from_url('a')", False),
        ("x = structlog.get_logger()", False),
        ("x = logging.getLogger('a')", False),
        ("x = vendor.CLIENT", False),
        ("x = sqlalchemy.func", False),
        ("x: vendor.Client = field(repr=False)", False),
        ("def __init__(self):\n        self.x = vendor.Client()", False),
    ],
)
def test_attributes_that_a_library_fills(tmp_path: Path, attribute: str, *, is_reported: bool) -> None:
    """What describes an attribute in the body of a class stands for another object, which the instances have."""
    source = f"{LIBRARY}{SHELF}class Book:\n    {attribute}\ndef f(b: Book):\n    b.x.fetch(1)\n"
    assert subjects(entries_of(tmp_path / "a", source)) == ["b.x.fetch"] * is_reported
    session = f"{LIBRARY}class Book:\n    {attribute}\nasync def f(b: Book):\n    b.x.commit()\n"
    assert subjects(entries_of(tmp_path / "b", session)) == ["b.x.commit"] * is_reported


@pytest.mark.parametrize("value", ["1", "{}", "'a'", "made()"])
def test_member_of_an_enumeration(tmp_path: Path, value: str) -> None:
    """It has the methods of its class, whatever its value is."""
    source = (
        f"import enum\nclass Kind(enum.Enum):\n    A = {value}\n"
        f"    def get(self, key):\n        return {KWIK}\ndef f():\n    Kind.A.get(1)\n"
    )
    assert subjects([one for one in entries_of(tmp_path, source) if one.code == "CV010"]) == ["Kind.A.get"]


@pytest.mark.parametrize(
    ("annotation", "is_reported"),
    [
        ("", True),
        (": Any", True),
        (": object", True),
        (": T", True),
        (": Named", True),
        (": dict", False),
        (": dict[str, int]", False),
        (": Mapping[str, int] | None", False),
        (": 'httpx.Client'", False),
        (": Other", False),
        (": Derived", False),
        (": Open", True),
        (": types.ModuleType", True),
        ("={}", True),
        ("=made(items)", True),
        ("=Depends(items)", False),
        ("=Depends(Other)", False),
        ("=Depends(unknown)", True),
        ("=Depends(vendor.items)", False),
        (": Annotated[Any, Depends(items)]", False),
        (": Annotated[Any, Depends(unknown)]", True),
        (": Annotated[Any, Depends(Other)] | None", False),
        (": 'Items'", False),
        (": Annotated[Any, 1, vendor.Doc(items)]", True),
        (": Annotated[Any, Depends(items)] = None", False),
    ],
)
def test_parameters(tmp_path: Path, annotation: str, *, is_reported: bool) -> None:
    """The annotation of a parameter, or its dependency, says what it is; a base that is not known leaves it open."""
    source = (
        "import httpx, types, vendor\nfrom typing import Annotated, Any, Mapping, Protocol, TypeVar\nT = TypeVar('T')\n"
        "class Named(Protocol):\n    def get(self, key): ...\nclass Other(dict): ...\nclass Derived(Hook): ...\n"
        "class Open(bases()): ...\ndef items():\n    yield {}\ndef unknown(y):\n    return y\n"
        f"Items = Annotated[Any, Depends(items)]\n{SHELF.replace('fetch', 'get')}"
        f"def f(x{annotation}):\n    return x.get(1)\n"
    )
    assert subjects(entries_of(tmp_path, source)) == ["x.get"] * is_reported


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # An attribute holds what the class gives it.
        ("def __init__(self, x):\n        self.x = x\n    def g(self):\n        self.x.fetch(1)", ["self.x.fetch"]),
        ("def __init__(self):\n        self.x = vendor.Client()\n    def g(self):\n        self.x.fetch(1)", []),
        ("x = None\n    def g(self):\n        self.x.fetch(1)", ["self.x.fetch"]),
        ("x: vendor.Client\n    def g(self):\n        self.x.fetch(1)", []),
        ("def g(self):\n        self.x.fetch(1)", ["self.x.fetch"]),
        # The attribute may be the function itself.
        ("def __init__(self, x):\n        self.fetch = x\n    def g(self):\n        self.fetch(1)", ["self.fetch"]),
        ("def __init__(self):\n        self.fetch = made()\n    def g(self):\n        self.fetch(1)", []),
        ("def __init__(self):\n        self.fetch = Shelf()\n    def g(self):\n        self.fetch(1)", []),
        # A class below this one, or beside it, has the method.
        ("def g(self):\n        self.fetch(1)", ["self.fetch"]),
        ("def g(self):\n        super().fetch(1)", ["super().fetch"]),
    ],
)
def test_attributes(tmp_path: Path, source: str, expected: list[str]) -> None:
    """The attribute of an object of the project is what its class assigns to it."""
    assert subjects(entries_of(tmp_path, f"import vendor\n{SHELF}class C:\n    {source}\n")) == expected


HOLDER = "class A:\n    def __init__(self, y):\n        self.y = y\n    def go(self):\n        self.y.fetch(1)\n"
PROXY = "class Proxy:\n    def __init__(self, inner): ...\n    def __getattr__(self, name): ...\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # A class that gives whatever it is asked for, or that a class deriving from it stands for.
        (f"{PROXY}def f(y):\n    Proxy(y).fetch(1)\n", ["Proxy(y).fetch"]),
        (f"{PROXY}class Q(Proxy): ...\ndef f(y: Q):\n    y.fetch(1)\n", ["y.fetch"]),
        (f"{PROXY.replace('attr__', 'attribute__')}def f(y: Proxy):\n    y.fetch(1)\n", ["y.fetch"]),
        (f"{PROXY}def f(y: Proxy):\n    y.a.fetch(1)\n", ["y.a.fetch"]),
        ("class Lazy:\n    __getattr__ = made()\ndef f(y: Lazy):\n    y.fetch(1)\n", ["y.fetch"]),
        # An object annotated with the base of a library may be one of the project.
        (
            (
                f"class Item(BaseModel):\n    def fetch(self, key):\n        {KWIK}\n"
                "def f(b: BaseModel):\n    b.fetch(1)\n"
            ),
            ["b.fetch"],
        ),
        ("class Item(BaseModel):\n    inner = {}\ndef f(b: BaseModel):\n    b.inner.fetch(1)\n", ["b.inner.fetch"]),
        ("class Item(BaseModel):\n    other = 1\ndef f(b: BaseModel):\n    b.fetch(1)\n", []),
        ("class Items(dict):\n    fetch = made()\ndef f(b: dict):\n    b.fetch(1)\n", ["b.fetch"]),
        # Nearly all of these are plain dictionaries.
        (f"class Items(dict):\n    def get(self, key):\n        {KWIK}\ndef f(b: dict):\n    b.get(1)\n", []),
        # The callers in sight are not all of them.
        ("def go(y):\n    y.fetch(1)\ndef f():\n    go(made())\n", []),
        ("def go(y):\n    y.fetch(1)\ndef f(x):\n    go(made())\n    x.add(go)\n", ["y.fetch"]),
        ("def go(y):\n    return y\ndef f(x):\n    go(made()).fetch(1)\n    x.add(go)\n", []),
        (
            (
                "class A:\n    def go(self, y): ...\nclass B(A):\n    def go(self, y):\n        y.fetch(1)\n"
                "def f():\n    B().go(made())\n"
            ),
            ["y.fetch"],
        ),
        ("class A:\n    def go(self, y):\n        y.fetch(1)\ndef f(x):\n    A().go(made())\n", []),
        (
            "class A:\n    def go(self, y):\n        y.fetch(1)\ndef f(x):\n    A().go(made())\n    x.go(x)\n",
            ["y.fetch"],
        ),
        ("@vendor.on('a')\ndef go(y):\n    y.fetch(1)\ndef f():\n    go(made())\n", ["y.fetch"]),
        ("@functools.wraps(made)\ndef go(y):\n    y.fetch(1)\ndef f():\n    go(made())\n", []),
        (f"{HOLDER}def f():\n    A(made())\n", []),
        (f"{HOLDER}def f():\n    A(made())\nTABLE = [A]\n", ["self.y.fetch"]),
        ("def go(y):\n    y.fetch(1)\ndef f(x):\n    go(made())\n    x.go(x)\n", ["y.fetch"]),
        (
            (
                "class A:\n    def go(self, y):\n        y.fetch(1)\nclass B(A):\n    def go(self, y): ...\n"
                "def f():\n    A().go(made())\n"
            ),
            ["y.fetch"],
        ),
        # These calls are known to run it, or something else.
        (
            (
                "class A:\n    @functools.wraps(made)\n    def go(self, y):\n        y.fetch(1)\n"
                "class B(A):\n    def run(self):\n        super().go(made())\n"
            ),
            [],
        ),
        (
            (
                "class A:\n    def merge(self, y):\n        y.fetch(1)\n"
                "def f(ctx):\n    A().merge(made())\n    ctx.session.merge(ctx)\n"
            ),
            [],
        ),
        (
            (
                "class A:\n    def go(self, y):\n        y.fetch(1)\n"
                "def f(x: 'vendor.Client'):\n    A().go(made())\n    x.go(x)\n"
            ),
            [],
        ),
        # What another class has under the same name says nothing of an attribute that is known.
        (
            (
                "class A:\n    def __init__(self):\n        self.y = made()\nclass B(A):\n    y = {}\n"
                "def f(b: A):\n    b.y.fetch(1)\n"
            ),
            [],
        ),
        # A property that gives the function.
        (
            (
                "class C:\n    def __init__(self, y):\n        self.y = y\n    @property\n    def fetch(self):\n"
                "        return self.y.fetch\ndef f(c: C):\n    c.fetch(1)\n"
            ),
            ["c.fetch"],
        ),
        ("class C:\n    @property\n    def fetch(self):\n        return made()\ndef f(c: C):\n    c.fetch(1)\n", []),
        # A library gives back the object that it got, or one of its own.
        ("def f():\n    vendor.traced(Shelf()).fetch(1)\n", ["vendor.traced(Shelf()).fetch"]),
        ("def f():\n    y = vendor.Traced(name='a', inner=Shelf())\n    y.fetch(1)\n", ["y.fetch"]),
        ("def f():\n    vendor.traced(crud_users).get(entity_id=1, context=None)\n", ["vendor.traced(crud_users).get"]),
        ("def f():\n    vendor.traced(crud_users).fetch(1)\n", []),
        (
            (
                "class Bag:\n    def __iter__(self): ...\n"
                "def f():\n    for y in vendor.traced(Bag()):\n        y.fetch(1)\n"
            ),
            ["y.fetch"],
        ),
        # What is known of a class of the project, with one below it, stays known.
        (
            (
                "class A:\n    def go(self, key): ...\nclass B(A):\n    def go(self, key): ...\n"
                "def f(b: A):\n    fetch = b.go\n    fetch(1)\n"
            ),
            [],
        ),
    ],
)
def test_objects_that_only_seem_to_be_known(tmp_path: Path, source: str, expected: list[str]) -> None:
    """What is in sight of an object, or of the callers of a function, need not be all."""
    entries = entries_of(tmp_path, f"import vendor\n{SHELF}{source}")
    assert subjects([entry for entry in entries if entry.code == "CV010"]) == expected


DECO = "def deco(fetch):\n    def inner(*a):\n        return fetch(*a)\n    return inner\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # The analysis follows a variable of the module, and awaits the call.
        ("fetch = Shelf().fetch\ndef f():\n    fetch(1)\n", []),
        # A decorator gets a function and not a coroutine, and the call that makes it is none.
        ("def f(x):\n    @x.fetch('/a')\n    def g(): ...\n", []),
        ("def f(x):\n    @x.fetch('/a').other\n    def g(): ...\n", ["x.fetch"]),
        # The wrapper of a decorator gives back what the function gives.
        (f"{DECO}@deco\ndef g(): ...\n", []),
        (f"{DECO}@deco\ndef fetch(key):\n    Shelf().fetch(1)\n", []),
        ("class C(bases()):\n    def g(self):\n        super().fetch(1)\n", ["super().fetch"]),
        # Items of an object whose class is known.
        ("def f(x: 'httpx.Client'):\n    for y in x:\n        y.fetch(1)\n", []),
        ("def f(x: dict):\n    for y in x:\n        y.fetch(1)\n", ["y.fetch"]),
        # What a session gives: a result has no methods of the project, and a row may.
        ("def f(session: Session):\n    y = session.scalars(1)\n    y.fetch(1)\n", []),
        ("def f(session: Session):\n    y = session.scalars(1).first()\n    y.fetch(1)\n", ["y.fetch"]),
        # What the callers in sight pass.
        ("def go(x=Depends(made)):\n    x.fetch(1)\ndef f(y):\n    go(y)\n", ["x.fetch"]),
        ("def go(x=Depends(made)):\n    x.fetch(1)\ndef f():\n    go(made())\n", []),
        (
            "def one(y):\n    return y\ndef go(x=Depends(one)):\n    x.fetch(1)\ndef f():\n    go(made())\n",
            ["x.fetch"],
        ),
        # A function that is given away has its entry there, and none where it is called.
        ("def go(fetch):\n    fetch(1)\ndef f():\n    go(Shelf().fetch)\n", []),
        ("def go(fetch):\n    fetch(1)\ndef f():\n    go(fetch=Shelf().fetch)\n    go(Shelf().fetch)\n", []),
        ("def go(fetch):\n    fetch(1)\ndef to(fetch):\n    go(fetch)\ndef f():\n    to(Shelf().fetch)\n", []),
        ("def go(fetch):\n    fetch(1)\ndef f(x):\n    go(Shelf().fetch)\n    go(x.fetch)\n", ["fetch"]),
        ("def go(fetch):\n    fetch(1)\ndef f(x):\n    go(x.fetch)\n", ["fetch"]),
        # A route has the entry of the analysis where it is given, and a task has it here.
        (
            (
                f"@router.get('/')\ndef fetch(key):\n    return {KWIK}\n"
                "def go(fetch):\n    fetch(1)\ndef f():\n    go(fetch)\n"
            ),
            [],
        ),
        # What a task does has none there.
        (
            (
                "from celery import shared_task\ndef go(fetch):\n    fetch(1)\n"
                "@shared_task\ndef f():\n    go(Shelf().fetch)\n"
            ),
            ["fetch"],
        ),
        # So is one in a table, but not a name that the table does not explain.
        (f"{LOAD}TABLE = [load]\ndef f():\n    load = TABLE[0]\n    load()\n", []),
        (f"{LOAD}TABLE = [load]\ndef f(load):\n    from app.other import load\n    load()\n", ["load"]),
        ("TABLE = [Shelf().fetch]\ndef go(fetch):\n    fetch(1)\ndef f():\n    go(Shelf().fetch)\n", []),
        ("def go(fetch):\n    fetch(1)\ndef other(key): ...\ndef f():\n    go(other)\n", []),
        # A call that is awaited already.
        ("async def f(x):\n    await x.fetch(1)\n", []),
        # Python does not run what is quoted.
        ("def f(x: 'x.fetch(1)'): ...\n", []),
        # Code outside functions, and code that stays sync.
        ("x = unknown()\nx.fetch(1)\n", ["x.fetch"]),
        ("class C:\n    x.fetch(1)\n", ["x.fetch"]),
        # Functions on a sync connection are those of migrations.
        ("def f(c: sqlalchemy.Connection, x):\n    x.fetch(1)\n", []),
        # What a call of another function has put in the place of a class.
        ("class A:\n    def fetch(self, key): ...\nA = made(A)\ndef f():\n    A().fetch(1)\n", ["A().fetch"]),
    ],
)
def test_calls_that_are_none_of_a_coroutine(tmp_path: Path, source: str, expected: list[str]) -> None:
    """What the code around a call says of it."""
    assert subjects(entries_of(tmp_path, f"import httpx\n{SHELF}{source}")) == expected


@pytest.mark.parametrize(
    "annotation",
    [
        *("int", "float", "bytes", "decimal.Decimal", "uuid.UUID"),
        *("datetime.date", "datetime.datetime", "datetime.time", "datetime.timedelta"),
    ],
)
def test_types_that_no_text_fits(tmp_path: Path, annotation: str) -> None:
    """A text that is written in place is none of these."""
    method = f"class Shelf:\n    def fetch(self, key: {annotation} | None):\n        return {KWIK}\n"
    source = f"import datetime, decimal, uuid\n{method}{F}x.fetch('a'), x.fetch(x)\n"
    assert len(entries_of(tmp_path, source)) == 1


@pytest.mark.parametrize(
    ("header", "call", "is_reported"),
    [
        ("def fetch(self, key: int):", "x.fetch('a')", False),
        ("def fetch(self, key: int):", "x.fetch(key=f'{x}')", False),
        ("def fetch(self, key: int):", "x.fetch(1)", True),
        ("def fetch(self, key: str):", "x.fetch('a')", True),
        ("def fetch(self, other, key: int):", "x.fetch('a', 1)", True),
        ("def fetch(self, other, key: int):", "x.fetch(1, 'a')", False),
        ("def fetch(self, *key: int):", "x.fetch('a')", True),
        ("def fetch(self, other, key: int = 1):", "x.fetch(*x, 'a')", True),
        ("@staticmethod\n    def fetch(key):", "x.fetch(1)", True),
        ("@classmethod\n    def fetch(cls, key):", "x.fetch(1)", True),
        ("@classmethod\n    def fetch(cls, key):", "x.fetch(1, 2)", False),
    ],
)
def test_the_method_that_is_called(tmp_path: Path, header: str, call: str, *, is_reported: bool) -> None:
    """The object is not an argument, and a text is no number."""
    source = f"class Shelf:\n    {header}\n        return {KWIK}\ndef f(x):\n    {call}\n"
    assert subjects(entries_of(tmp_path, source)) == ["x.fetch"] * is_reported


def test_method_that_is_given_and_not_called(tmp_path: Path) -> None:
    """The entry is where the function is given, and says what calls it without awaiting it."""
    [entry] = entries_of(tmp_path, f"{SHELF}{F}return asyncio.to_thread(\n        x.fetch,\n        1)\n")
    assert (entry.code, line_of(entry)) == ("CV010", "x.fetch,")
    assert entry.message == (
        "`x.fetch`, which `asyncio.to_thread` gets in `app.m.f`, may be `app.m.Shelf.fetch`, "
        "a coroutine after the conversion: it is not known what `x` is"
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # To another thread.
        ("asyncio.to_thread(x.fetch, 1)", ["x.fetch"]),
        ("asyncio.to_thread(x.a.fetch, key=1)", ["x.a.fetch"]),
        ("anyio.to_thread.run_sync(x.fetch, 1, limiter=x)", ["x.fetch"]),
        ("anyio.to_thread.run_sync(x.find if x else x.fetch, 1)", ["x.fetch"]),
        ("anyio.to_thread.run_sync(x.find or x.fetch, 1)", ["x.fetch"]),
        ("anyio.to_thread.run_sync(partial(x.fetch, 1))", ["x.fetch"]),
        ("anyio.to_thread.run_sync(partial(x.fetch), 1, limiter=x)", ["x.fetch"]),
        ("asyncio.to_thread(partial(x.pair, 1), 2)", ["x.pair"]),
        ("asyncio.to_thread(partial(x.pair, 1))", []),
        ("asyncio.to_thread(partial(x.fetch, 1) if x else x.pair, 1, 2)", ["x.fetch", "x.pair"]),
        ("x.submit(x.fetch, 1)", ["x.fetch"]),
        ("x.submit(x.fetch, *args)", ["x.fetch"]),
        ("x.run_in_executor(None, x.fetch, 1)", ["x.fetch"]),
        ("threading.Thread(target=x.fetch, args=(1,))", ["x.fetch"]),
        ("threading.Timer(1, x.fetch, [1])", []),
        ("asyncio.to_thread(getattr(x, 'fetch'), 1)", ["getattr(x, 'fetch')"]),
        ("asyncio.to_thread(fetch, 1)", ["fetch"]),
        # To what calls it at once.
        ("map(x.fetch, args)", ["x.fetch"]),
        ("x.map(x.fetch, args)", ["x.fetch"]),
        ("map(x.fetch, *args)", ["x.fetch"]),
        ("x.map(x.fetch, args, timeout=1)", ["x.fetch"]),
        ("map(x.pair, args)", []),
        ("map(x.pair, args, args)", ["x.pair"]),
        ("map(x.pair, *args)", ["x.pair"]),
        ("sorted(args, key=x.pair)", []),
        ("vendor.go(map(x.fetch, args))", ["x.fetch"]),
        ("sorted(args, key=x.fetch)", ["x.fetch"]),
        *((f"{call}", []) for call in ("filter(x.fetch, args)", "max(args, key=x.fetch)", "args.sort(key=x.fetch)")),
        # Something else calls it, with more arguments.
        ("partial(x.fetch, 1)", ["x.fetch"]),
        ("partial(x.fetch)", ["x.fetch"]),
        ("partial(x.get, context=x)", ["x.get"]),
        ("partial(x.get, entity_id=1, **kwargs)", ["x.get"]),
        ("partial(x.get, limit=1, **kwargs)", []),
        # It does not take these arguments, or is an object that is known.
        ("asyncio.to_thread(x.fetch)", []),
        ("asyncio.to_thread(x.fetch, 1, 2)", []),
        ("x.submit(x.fetch)", []),
        ("x.run_in_executor(None, x.fetch)", []),
        ("map(x.fetch, args, args)", []),
        ("partial(x.fetch, 1, 2)", []),
        ("asyncio.to_thread(made().fetch, 1)", []),
        ("asyncio.to_thread({}.fetch, 1)", ["{}.fetch"]),
        # An attribute that nothing is known to call is data.
        ("x.run_in_executor(x.fetch, print, x.fetch)", []),
        ("asyncio.to_thread(print, x.fetch)", []),
        ("max(x.fetch, x.find)", []),
        ("map(print, x.fetch)", []),
        ("x.add(x.fetch)", []),
        ("y = x.fetch", []),
        ("return [x.fetch, x.fetch.name]", []),
        ("asyncio.to_thread()", []),
        # A literal name.
        ("getattr(x, 'fetch')(1)", ["getattr(x, 'fetch')"]),
        ("getattr(x, 'fetch', None)(1)", ["getattr(x, 'fetch', None)"]),
        ("getattr(x, 'fetch')()", []),
        ("getattr(x, 'find')(1)", []),
        ("getattr(x, name)(1)", []),
        ("getattr(made(), 'fetch')(1)", []),
        ("getattr(x, 'fetch').other(1)", []),
        ("vendor.getattr(x, 'fetch')(1)", []),
        ("asyncio.run(getattr(x, 'fetch')(1))", []),
        # The object is known, and the call is awaited like any other one.
        ("getattr(Shelf(), 'fetch')(1)", []),
        ("getattr(crud_users, 'get')(entity_id=1, context=None)", []),
        ("getattr(crud_users, 'exists')(1)", []),
        # The analysis reports what an executor gets, and follows a method of kwik to what awaits it.
        ("x.submit(crud_users.get, entity_id=1, context=None)", []),
        ("asyncio.gather(*map(crud_users.get, args))", []),
        ("return partial(crud_users.get, entity_id=1)", []),
        ("map(create_engine, args)", []),
        ("def g(y: Named):\n        map(y.fetch, args)", ["y.fetch"]),
    ],
)
def test_methods_that_are_given_and_not_called(tmp_path: Path, body: str, expected: list[str]) -> None:
    """What a thread, an executor or a function of Python calls gives a coroutine that nothing awaits."""
    named = "from typing import Protocol\nclass Named(Protocol):\n    def fetch(self, key): ...\n"
    pair = f"    def pair(self, a, b):\n        return {KWIK}\n"
    source = f"import threading, vendor\n{named}{SHELF}{pair}{F}{body}\n"
    assert subjects(entries_of(tmp_path, source)) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("asyncio.to_thread(x.commit)", ["x.commit"]),
        ("asyncio.to_thread(x['db'].execute, 1)", ["x['db'].execute"]),
        ("asyncio.to_thread(x.execute, 'SELECT 1')", []),
        ("getattr(x, 'commit')()", ["getattr(x, 'commit')"]),
        # The analysis reports what an executor gets of a session that it knows.
        ("x.submit(session.commit)", []),
        ("asyncio.to_thread(session.add, x)", []),
        ("asyncio.gather(*map(session.merge, x))", []),
        ("getattr(session, 'commit')()", []),
        ("s = Session(eng)\n    map(s.merge, x)", []),
        ("session.run_sync(lambda s: map(s.merge, x))", []),
        ("session.run_sync(lambda s: map(session.merge, x))", []),
    ],
)
def test_methods_of_sessions_that_are_given_and_not_called(tmp_path: Path, body: str, expected: list[str]) -> None:
    """So does a method of a session, also of one that is known, where the analysis only sees calls."""
    start = "engine = create_engine('x')\nfactory = create_session_factory(engine)\n"
    route = f"{start}@router.get('/')\nasync def route(session: Session, x):\n    {body}\n"
    assert subjects(entries_of(tmp_path / "a", route)) == expected
    # In code that nothing runs in the event loop the session stays as it is.
    assert (
        entries_of(tmp_path / "b", f"{start}def f(session: Session, x):\n    {body}\n".replace("s.flush()", "")) == []
    )


@pytest.mark.parametrize(
    ("body", "target"),
    [
        ("map(crud_users.get, x)", "kwik.crud.autocrud.AutoCRUD.get"),
        ("sorted(x, key=crud_users.get)", "kwik.crud.autocrud.AutoCRUD.get"),
        ("map(session.merge, x)", "AsyncSession.merge"),
        ("filter(session.get_one, x)", "AsyncSession.get_one"),
        ("with create_session(engine) as s:\n        map(s.merge, x)\n        s.flush()", "AsyncSession.merge"),
        ("with factory() as s:\n        map(s.merge, x)\n        s.flush()", "AsyncSession.merge"),
    ],
)
def test_a_known_method_that_is_called_without_an_await(tmp_path: Path, body: str, target: str) -> None:
    """The analysis is certain of it, as of a function of the project, so the report asks nothing."""
    start = "engine = create_engine('x')\nfactory = create_session_factory(engine)\n"
    [entry] = entries_of(tmp_path, f"{start}@router.get('/')\nasync def route(session: Session, x):\n    {body}\n")
    message = f"`app.m.route` gives `{target}`, which is a coroutine, to what calls it without awaiting it"
    assert (entry.code, entry.message) == ("CV030", message)
    assert entry.fix == "call it in a loop of your own, and await each call"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("asyncio.to_thread(load, 1)", ["load"]),
        ("await asyncio.to_thread(load, 1)", ["load"]),
        ("map(load, xs)", ["load"]),
        ("list(map(load, xs))", ["load"]),
        ("await asyncio.gather(*map(load, xs))", []),
        ("y = map(load, xs)\n    await asyncio.gather(*y)", []),
        # What calls it may await it.
        ("partial(load, 1)", []),
        # One that is called in its place shows what becomes of the coroutine.
        ("partial(load, 1)()", []),  # the analysis has an entry for it
        ("await partial(load, 1)()", []),
        ("await asyncio.gather(partial(load, 1)(), partial(load)(1))", []),
    ],
)
def test_functions_that_are_async_already_and_given(tmp_path: Path, body: str, expected: list[str]) -> None:
    """A thread gives the coroutine back, and ``map`` gives coroutines that something may still run."""
    assert subjects(entries_of(tmp_path, f"{BEFORE}async def f(xs):\n    {body}\n")) == expected


@pytest.mark.parametrize(
    "use",
    [
        "await JOBS['a']()",
        "await asyncio.gather(*(job() for job in JOBS.values()))",
        # The table has the entry.
        *("JOBS['a']()", "await JOBS['a']()\n    print(JOBS['b']())", "return JOBS"),
    ],
)
@pytest.mark.parametrize("words", ["def return", "async def return await"])
def test_a_partial_that_a_table_has(tmp_path: Path, words: str, use: str) -> None:
    """What calls it from there decides, in the run that makes the function a coroutine and after it."""
    start, end = words.split(" return")
    source = f"{start} get(key):\n    return{end} {KWIK}\nJOBS = {{'a': partial(get, 1), 'b': partial(get, key=2)}}\n"
    assert entries_of(tmp_path, f"{source}async def f():\n    {use}\n") == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("await asyncio.to_thread(Shelf().fetch, 1)", []),
        ("asyncio.to_thread(partial(Shelf().fetch, 1))", []),
        ("partial(Shelf().fetch, 1)", []),
        # It stays sync because of this, and cannot await what it calls.
        ("map(Shelf().fetch, x)", ["CV030"]),
        ("x.submit(Shelf().fetch, 1)", ["CV030"]),
    ],
)
def test_functions_that_the_analysis_follows_where_they_are_given(
    tmp_path: Path, body: str, expected: list[str]
) -> None:
    """A function of the project that is known is replaced, reported or kept sync there, and has no entry of its own."""
    entries = entries_of(tmp_path, f"{SHELF}async def f(x):\n    {body}\n")
    assert [entry.code for entry in entries] == expected


@pytest.mark.parametrize(
    "before",
    [
        "def f(x, shelf: Shelf):\n    x.add_job(partial(shelf.fetch, 1))\n    ",
        "def f(x, shelf: Shelf):\n    x.add_job(shelf.fetch)\n    ",
        "def f(x, shelf: Shelf):\n    x.go(lambda: shelf.fetch(1))\n    ",
        "def f(x, shelf: Shelf):\n    any(shelf.fetch(key) for key in 'ab')\n    ",
        "class C:\n    def __init__(self, x, shelf: Shelf):\n        self.a = shelf.fetch(1)\n        ",
    ],
)
def test_partial_of_an_unknown_object_beside_a_known_one(tmp_path: Path, before: str) -> None:
    """What the analysis says of a method in the same function is about the object that it knows there."""
    entries = entries_of(tmp_path, f"{SHELF}{before}x.add_job(partial(x.state.shelf.fetch, 2))\n")
    assert subjects([entry for entry in entries if entry.code == "CV010"]) == ["x.state.shelf.fetch"]


@pytest.mark.parametrize(
    ("call", "given"),
    [
        ("asyncio.to_thread(session.commit)", "session.commit"),
        ("asyncio.to_thread(partial(session.get, Shelf), 1)", "session.get"),
        ("anyio.to_thread.run_sync(partial(crud_users.get, entity_id=1, context=None))", "crud_users.get"),
        ("asyncio.to_thread(partial(x.fetch, 1))", "x.fetch"),
        # Nothing replaces this one.
        ("asyncio.to_thread(getattr(session, 'commit'))", None),
    ],
)
def test_threads_that_the_analysis_replaces(tmp_path: Path, call: str, given: str | None) -> None:
    """A call in ``offload_sites`` has no entry, whether the function is in it directly or in ``partial``."""
    analysis = source_analysis(tmp_path, f"{SHELF}async def f(session: Session, x):\n    await {call}\n")
    analysis = replace(analysis, offload_sites={})
    assert len(report(analysis, analysis.facts.config)) == 1
    [at] = [site for site in analysis.facts.graph.code.calls if site.node in analysis.facts.graph.code.awaited]
    place = CallSite("app.m", *astuple(analysis.facts.symbols.span_of("app.m", at.node)))
    replaced = {place: given} if given is not None else {}
    analysis = replace(analysis, offload_sites=replaced)
    assert len(report(analysis, analysis.facts.config)) == (given is None)


def test_objects_that_take_too_long_to_follow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past a limit an object is unknown, and the call is reported; names that lead to each other end there."""
    known = f"{SHELF}{F}y = made()\n    y.fetch(1)\n"
    steps = "".join(f"    y = y.a{number} if x else y.b{number}\n" for number in range(30))
    circle = f"{SHELF}def f(x):\n    y = made()\n{steps}    y.fetch(1)\n"
    assert subjects(entries_of(tmp_path / "a", known)) == []
    assert subjects(entries_of(tmp_path / "b", circle)) == ["y.fetch"]
    monkeypatch.setattr(callables, "MAX_READS", 1)
    assert subjects(entries_of(tmp_path / "c", known)) == ["y.fetch"]
    # Each question has a limit of its own.
    monkeypatch.setattr(callables, "MAX_READS", 5)
    calls = "".join(f"    y{number} = made()\n    y{number}.fetch(1)\n" for number in range(5))
    assert subjects(entries_of(tmp_path / "d", f"{SHELF}def f():\n{calls}")) == []
    monkeypatch.setattr(callables, "MAX_READS", 2)
    lookups = "async def f(x):\n    y = x\n    y.get(vendor.Book, 'a')\n    y.get(vendor.Book, 'a')\n"
    assert subjects(entries_of(tmp_path / "e", f"import vendor\n{lookups}")) == ["y.get"] * 2


@pytest.mark.parametrize("count", [30, 200])
def test_long_chains_of_callers(tmp_path: Path, count: int) -> None:
    """The callers of callers are followed as far as that is safe, and beyond it the object is unknown."""
    first = f"{SHELF}def f0(x):\n    x.fetch(1)\n"
    steps = "".join(f"def f{number}(x):\n    f{number - 1}(x)\n" for number in range(1, count))
    is_far = count > callables.MAX_DEPTH
    chain = entries_of(tmp_path / "a", f"{first}{steps}f{count - 1}(made())\n")
    assert subjects(chain) == ["x.fetch"] * is_far
    # What one expression reads after the other is not deep.
    wide = "".join(f"    x = made({number})\n" for number in range(count))
    assert entries_of(tmp_path / "e", f"{SHELF}def f():\n{wide}    x.fetch(1)\n") == []
    circle = steps.replace("f0(x)", f"f0(x)\n    f{count - 1}(x)")
    assert subjects(entries_of(tmp_path / "b", f"{first}{circle}f1(made())\n")) == ["x.fetch"] * is_far
    returned = "".join(f"def g{number}():\n    return g{number - 1}()\n" for number in range(1, count))
    given = f"{BEFORE}def g0():\n    return load(1)\n{returned}"
    assert entries_of(tmp_path / "c", f"{given}async def h():\n    await g{count - 1}()\n") == []
    assert subjects(entries_of(tmp_path / "d", f"{given}def h():\n    bool(g{count - 1}())\n")) == ["load"]


@pytest.mark.parametrize(
    ("parameters", "named"),
    [
        (
            ["a", "b", "c, d", "e", "f", "g=1"],
            "`app.m.ShelfA.fetch`, `app.m.ShelfB.fetch`, `app.m.ShelfD.fetch` or 2 more",
        ),
        (["a", "b, c", "d", "e"], "`app.m.ShelfA.fetch`, `app.m.ShelfC.fetch` or `app.m.ShelfD.fetch`"),
    ],
)
def test_several_functions_of_a_name(tmp_path: Path, parameters: list[str], named: str) -> None:
    """The entry names those that fit, in order, and not more than three."""
    methods = "".join(
        f"class Shelf{letter}:\n    def fetch(self, {own}):\n        return {KWIK}\n"
        for letter, own in zip("ABCDEF", parameters, strict=False)
    )
    [entry] = entries_of(tmp_path, f"{methods}{F}x.fetch(1)\n")
    assert f"may be {named}, coroutines after the conversion" in entry.message


@pytest.mark.parametrize(
    "method", ["def fetch(self, key):\n        return", "async def fetch(self, key):\n        await"]
)
@pytest.mark.parametrize(
    "call",
    [
        "{}.fetch(1)",
        "bool({}.fetch(1))",
        "asyncio.to_thread({}.fetch, 1)",
        "map({}.fetch, 'ab')",
        "getattr({}, 'fetch')(1)",
    ],
)
@pytest.mark.parametrize(
    ("holder", "source"),
    [
        (
            "self.x",
            (
                "class C:\n    def __init__(self, y):\n        self.x = Other()\n"
                "        if y:\n            self.x = Shelf()\n    def f(self):\n        "
            ),
        ),
        ("x", "x = Other()\ndef use():\n    global x\n    x = Shelf()\ndef f():\n    "),
        (
            "self.x",
            "class C:\n    x = Other()\n    def use(self):\n        self.x = Shelf()\n    def f(self):\n        ",
        ),
    ],
)
def test_object_that_is_one_of_two(tmp_path: Path, holder: str, source: str, call: str, method: str) -> None:
    """
    The method of the first one is known, and is no proof that it is the one that runs.

    Where it is called by its name, and becomes a coroutine now, the analysis has the entry, which names both.
    """
    classes = f"class Other:\n    def fetch(self, key): ...\nclass Shelf:\n    {method} {KWIK}\n"
    entries = entries_of(tmp_path, f"{classes}{source}{call.format(holder)}\n")
    if method.startswith("def ") and f"{holder}.fetch(1)" in call.format(holder):
        assert entries == []
        [entry] = source_analysis(tmp_path, f"{classes}{source}{call.format(holder)}\n").entries
        assert (entry.code, "of another class as well, with `app.m.Other.fetch`" in entry.message) == ("CV022", True)
        assert (entry.fix or "").endswith(", and make the method a coroutine in every class that may be there")
        return
    [entry] = entries
    assert "may be `app.m.Shelf.fetch`" in entry.message
    assert entry.message.endswith(f"it is not known what `{holder}` is")
    # An annotation with one of the classes would be wrong for the other one.
    assert (entry.fix or "").endswith("; make the method a coroutine in every class that may be there")
    assert "annotat" not in (entry.fix or "")


@pytest.mark.parametrize(
    "source",
    [
        "def f(y):\n    x = One()\n    if y:\n        x = Other()\n    x.fetch(1)\n",
        "def f(y):\n    x = One() if y else Other()\n    x.fetch(1)\n",
        "def f(y):\n    x = One if y else Other\n    x.fetch(1)\n",
        "def go(x):\n    x.fetch(1)\ndef f():\n    go(One())\n    go(Other())\n",
    ],
)
def test_object_of_two_classes_that_stay_sync(tmp_path: Path, source: str) -> None:
    """Nothing proves which one it is, so a converted method of the name in a third class counts."""
    classes = "".join(f"class {name}:\n    def fetch(self, key): ...\n" for name in ("One", "Other"))
    [entry] = entries_of(tmp_path / "a", f"{SHELF}{classes}{source}")
    assert "may be `app.m.Shelf.fetch`" in entry.message
    assert (entry.fix or "").endswith("; make the method a coroutine in every class that may be there")
    assert entries_of(tmp_path / "b", f"{classes}{source}") == []


def test_function_that_is_passed(tmp_path: Path) -> None:
    """When it is known what a call runs, no other function of the name counts."""
    route = f"@router.get('/')\ndef fetch(key):\n    return {KWIK}\n"
    source = f"{SHELF}{route}def go(fetch):\n    fetch(1)\ndef f():\n    go(fetch)\n"
    assert entries_of(tmp_path / "a", source) == []
    [entry] = source_analysis(tmp_path / "b", source).entries
    assert (entry.code, "`app.m.fetch` becomes a coroutine" in entry.message) == ("CV022", True)
    source = (
        f"from celery import shared_task\ndef fetch(key):\n    return {KWIK}\ndef go(fetch):\n    fetch(1)\n"
        "@shared_task\ndef f():\n    go(fetch)\n"
    )
    [entry] = entries_of(tmp_path / "c", SHELF + source)
    assert "may be `app.m.fetch`, a coroutine" in entry.message


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # A function in another one is an attribute only where code gives an object something of its name.
        (f"def other():\n    def fetch(key):\n        {KWIK}\n    fetch(1)\n", []),
        (f"def other(y):\n    def fetch(key):\n        {KWIK}\n    y.fetch = fetch\n", ["x.fetch"]),
        (
            f"def other():\n    def fetch(key):\n        {KWIK}\n    return fetch\nmade(1).fetch = other()\n",
            ["x.fetch"],
        ),
        (f"def other(y):\n    def fetch(key):\n        {KWIK}\n    setattr(y, 'fetch', fetch)\n", ["x.fetch"]),
        (f"def other(y):\n    def fetch(key):\n        {KWIK}\n    y.setattr('app.a.fetch', fetch)\n", ["x.fetch"]),
        # What gets it otherwise has the entry of the place that gives it.
        (f"def other():\n    def fetch(key):\n        {KWIK}\n    return fetch\n", []),
        (f"def other(y):\n    def fetch(key):\n        {KWIK}\n    y.add(fetch)\n", []),
        (f"def other(on):\n    @on('a')\n    def fetch(key):\n        {KWIK}\n", []),
        (f"def go(fetch):\n    fetch(1)\ndef other():\n    def fetch(key):\n        {KWIK}\n    go(fetch=fetch)\n", []),
        (f"def other():\n    @functools.wraps(made)\n    def fetch(key):\n        {KWIK}\n", []),
        # In a second run that place has none, and an object may have the function: what a function gets is its own.
        (f"def other():\n    async def fetch(key):\n        await {KWIK}\n    return made(fetch=fetch)\n", ["x.fetch"]),
        (f"def other():\n    async def fetch(key):\n        await {KWIK}\n    return made(get=fetch, fetch=1)\n", []),
        (
            (
                f"def go(fetch):\n    made(fetch)\ndef other():\n    async def fetch(key):\n        await {KWIK}\n"
                "    go(fetch=fetch)\n"
            ),
            [],
        ),
        # An object of a class in it has its methods.
        (
            f"def other():\n    class Shelf:\n        def fetch(self, key):\n            {KWIK}\n    return Shelf()\n",
            ["x.fetch"],
        ),
        (f"def fetch(key):\n    {KWIK}\n", ["x.fetch"]),
        # An earlier conversion made it ``async def``; what an async generator gives is never awaited.
        (f"class Shelf:\n    async def fetch(self, key):\n        await {KWIK}\n", ["x.fetch"]),
        ("class Shelf:\n    async def fetch(self, key): ...\n", []),
        (f"class Shelf:\n    async def fetch(self, key):\n        yield await {KWIK}\n", []),
        ("if made():\n    def fetch(key): ...\nelse:\n    async def fetch(key): ...\n", []),
    ],
)
def test_functions_that_count(tmp_path: Path, source: str, expected: list[str]) -> None:
    """A method and a function of a module may be what any object has; a function in another one mostly not."""
    entries = entries_of(tmp_path, f"{source}{F}x.fetch(1)\n")
    assert subjects([entry for entry in entries if entry.code == "CV010"]) == expected


@pytest.mark.parametrize(
    ("above", "gives", "code"),
    [
        ("", "return fetch", "CV022"),
        ("", "y.add(fetch)", "CV022"),
        ("", "return made(fetch=fetch)", "CV011"),
        ("@y('a')\n    ", "...", "CV022"),
    ],
)
def test_a_function_that_goes_to_something_unknown(tmp_path: Path, above: str, gives: str, code: str) -> None:
    """The place that gives it away has the entry, and no object with an attribute of its name."""
    source = f"def other(y):\n    {above}def fetch(key):\n        {KWIK}\n    {gives}\n{F}x.fetch(1)\n"
    analysis = source_analysis(tmp_path, source)
    assert [entry.code for entry in (*analysis.entries, *report(analysis, analysis.facts.config))] == [code]


def test_a_function_in_a_test_with_the_name_of_a_common_method(tmp_path: Path) -> None:
    """The other tests ask dictionaries and rows for something with ``get``."""
    page = (
        "from fastapi.testclient import TestClient\ndef walk(get):\n    return get({})\n"
        "def test_pages(client: TestClient):\n    def get(params):\n        return client.get('/', params=params)\n"
        "    assert walk(get)\n"
    )
    files = {
        "tests/test_a.py": page,
        "tests/test_b.py": "def first(rows):\n    return next(row.get('name') for row in rows)\n",
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    assert "tests.test_a.test_pages.<locals>.get" in analysis.to_async
    assert report(analysis, analysis.facts.config) == []


def test_functions_of_tests(tmp_path: Path) -> None:
    """A helper of a test is nothing that the application calls; that of another test may be."""
    helper = f"from kwik.crud import crud_users\ndef count():\n    return {KWIK}\n"
    files = {
        "src/app/m.py": "def f(q):\n    q.count()\n",
        "tests/test_a.py": helper,
        "tests/test_b.py": "def test_b(q):\n    q.count()\n",
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    [entry] = report(analysis, analysis.facts.config)
    assert "in `tests.test_b.test_b` may be `tests.test_a.count`" in entry.message


def test_helper_that_another_test_calls(tmp_path: Path) -> None:
    """A call on an unknown object in a test may be one of a method of the tests."""
    helper = "class Helper:\n    def go(self, y):\n        y.fetch(1)\ndef test_a():\n    Helper().go(vendor.made())\n"
    files = {
        "src/app/m.py": f"from kwik.crud import crud_users\n{SHELF}",
        "tests/test_a.py": f"import vendor\n{helper}",
        "tests/test_b.py": "def test_b(x):\n    x.go(x)\n",
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    assert subjects(report(analysis, analysis.facts.config)) == ["y.fetch"]


def test_methods_are_named_first(tmp_path: Path) -> None:
    """An object has methods, so they come before the functions of a module."""
    function = f"def fetch(key):\n    {KWIK}\n"
    [entry] = entries_of(tmp_path, f"{SHELF}{F}x.fetch(1)\n", a=function)
    assert "may be `app.m.Shelf.fetch` or `app.a.fetch`, coroutines after the conversion" in entry.message


def test_each_call_has_an_entry(tmp_path: Path) -> None:
    """Equal calls on one line are as many entries."""
    entries = entries_of(tmp_path, f"{SHELF}{F}return x.fetch(1), x.fetch(1), [x.fetch(1) for _ in args]\n")
    assert subjects(entries) == ["x.fetch"] * 3


ALREADY = "class Shelf:\n    async def fetch(self, key): ...\nasync def load(key): ...\n"
BEFORE = f"async def load(key):\n    return await {KWIK}\nasync def outer(key):\n    await load(key)\n"
"""Functions that a conversion has made coroutines: they await one of kwik, or one another."""
AWAITS = f"await {KWIK}"


TAKEN_FOR_PLAIN = (
    ("async def f():\n    load(1)\n", ["load"]),
    ("def f():\n    x = load(1)\n    return x.name\n", ["load"]),
    ("def f():\n    return 1 if load(1) else 2\n", ["load"]),
    ("def f():\n    return load(1)[0], load(1) + 1\n", ["load", "load"]),
    ("def f(xs):\n    return [x for x in load(1)]\n", ["load"]),
    ("class C:\n    load(1)\n", ["load"]),
    ("def f():\n    getattr(Shelf(), 'fetch')(1)\n", ["getattr(Shelf(), 'fetch')"]),
    ("def held():\n    return load\ndef f():\n    held()(1)\n", ["held()"]),
    ("def f(x):\n    (load if x else outer)(1)\n", ["(load if x else outer)"]),
    ("async def f(x):\n    await (x if load(1) else x)\n", ["load"]),
    ("def f():\n    load(1)\nasync def g():\n    await f()\n", ["load"]),
    ("def f():\n    return load(1)\nf()\n", ["load"]),
    ("async def f():\n    return load(1)\nasync def g():\n    await f()\n", ["load"]),
    ("def f():\n    if (x := load(1)):\n        return 1\n", ["load"]),
)
"""Calls that drop what they get, or use it as no coroutine can be used: they alone show that it was none before."""


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        *TAKEN_FOR_PLAIN,
        # Nothing awaits it, whether or not it is known what is called.
        ("def f(x: Shelf):\n    return x.fetch(1)\n", ["x.fetch"]),
        ("def f(x):\n    return x.fetch(1)\n", ["x.fetch"]),
        ("def f():\n    x: int = load(1)\n", ["load"]),
        ("def f():\n    print(load(1))\n", ["load"]),
        ("def f(xs):\n    return [load(x) for x in xs]\n", ["load"]),
        ("x = load(1)\n", ["load"]),
        # What a call or a conditional expression gives is called.
        ("def held():\n    return load\nasync def f():\n    await held()(1)\n", []),
        ("async def f():\n    await (x := load(1))\n", []),
        # A class below the one that is known has it, and an unknown decorator may give it back.
        (f"class A: ...\nclass B(A):\n    async def go(self):\n        {AWAITS}\ndef f(x: A):\n    x.go()\n", ["x.go"]),
        (f"@wrap\nasync def go():\n    {AWAITS}\ndef f():\n    go()\n", ["go"]),
        # The analysis has the entry, where the variable gets the function.
        ("def f(x):\n    go = load if x else print\n    go(1)\n", []),
        # The coroutine is awaited, or run, somewhere else.
        ("async def f():\n    await load(1)\n", []),
        ("def f():\n    asyncio.run(load(1))\n", []),
        ("async def f():\n    x = load(1)\n    await x\n", []),
        ("async def f():\n    x = None or load(1)\n    await asyncio.wait_for(x, 1)\n", []),
        ("async def f():\n    if x := load(1):\n        await x\n", []),
        ("async def f(xs):\n    x = [load(y) for y in xs]\n    await asyncio.gather(*x)\n", []),
        ("async def f(xs):\n    x = tuple(load(y) for y in xs)\n    await asyncio.gather(*x)\n", []),
        ("async def f(xs):\n    x = []\n    x.append(load(1))\n    await asyncio.gather(*x)\n", []),
        ("async def f(xs):\n    await asyncio.gather(*(load(y) if y else load(1) for y in xs))\n", []),
        ("async def f():\n    x = {'a': load(1)}\n    await asyncio.gather(*x.values())\n", []),
        ("async def f(x):\n    x['a'] = load(1)\n    await x['a']\n", []),
        ("def f():\n    return load(1)\nasync def g():\n    await f()\n", []),
        # A log only looks at it.
        ("def f():\n    x = load(1)\n    made.info('%s', x)\n    return x\nasync def g():\n    await f()\n", []),
        (
            (
                "def f():\n    x = load(1)\n    made.info('%s', x)\n    return x\n"
                "async def g():\n    await f()\n    bool(f())\n"
            ),
            ["load"],
        ),
        ("def f():\n    x = load(1)\n    made.info('%s', x)\n", ["load"]),
        ("def f():\n    x = load(1)\n    made(x)\n    return x\nasync def g():\n    await f()\n", ["load"]),
        ("def f():\n    return [load(1)]\nasync def g():\n    await asyncio.gather(*f())\n", []),
        ("def f():\n    return load(1)\nasyncio.run(f())\n", []),
        # Everything that calls the function awaits what it gives, or some of it does not.
        ("def f():\n    return load(1)\nasync def g():\n    await f()\n    bool(f())\n", ["load"]),
        ("def f():\n    return load(1)\ndef g():\n    return f()\nasync def h():\n    await g()\n", []),
        ("def f():\n    return load(1)\ndef g():\n    return f()\nasync def h():\n    await f()\n", ["load"]),
        ("def f():\n    return load(1)\nasync def g(x):\n    await f()\n    x.add(f)\n", ["load"]),
        ("@wrap\ndef f():\n    return load(1)\nasync def g():\n    await f()\n", ["load"]),
        ("class C:\n    def f(self):\n        return load(1)\nasync def g(x):\n    await C().f()\n    x.go()\n", []),
        (
            "class C:\n    def f(self):\n        return load(1)\nasync def g(x):\n    await C().f()\n    x.f()\n",
            ["load"],
        ),
        (
            "class C:\n    def f(self):\n        return load(1)\nasync def g(x):\n    await C().f()\n    await x.f()\n",
            [],
        ),
        ("def f(n):\n    return f(n - 1) if n else load(1)\nasync def g():\n    await f(1)\n", []),
        # The conversion awaits it where it makes the function around it a coroutine.
        (f"def f():\n    {KWIK}\n    return load(1)\nasync def g():\n    await f()\n", []),
        (
            "class C:\n    @property\n    def f(self):\n        return load(1)\nasync def g(c: C):\n    await c.f\n",
            [],
        ),
        (
            (
                "class A:\n    def f(self): ...\nclass B(A):\n    def f(self):\n        return load(1)\n"
                "async def g(a: A):\n    await a.f()\n"
            ),
            [],
        ),
        ("class C:\n    def __await__(self):\n        return load(1).__await__()\n", []),
        (
            "class C:\n    def f(self):\n        self.x = load(1)\n    async def g(self):\n        await self.x\n",
            [],
        ),
        ("from kwik import bridge\ndef f():\n    bridge.wait(load(1))\n", []),
        ("def f(task_runner):\n    task_runner.run(load(1))\n", ["load"]),
        ("from kwik.runner import AsyncRunner\ndef f(r: AsyncRunner):\n    r.run(lambda: load(1))\n", []),
        # Another variable, or another function, is awaited.
        ("async def f(y):\n    x = load(1)\n    await y\n", ["load"]),
        ("async def f(y):\n    x, z = load(1), y\n    await (y or z)\n", ["load"]),
        ("def f():\n    x = load(1)\nasync def g(x):\n    await x\n", ["load"]),
        ("async def f():\n    async for _ in load(1):\n        pass\n", ["load"]),
        # What an async generator gives is not awaited.
        (f"async def rows():\n    yield {AWAITS}\ndef f():\n    return rows()\n", []),
    ],
)
def test_functions_that_are_async_already(tmp_path: Path, source: str, expected: list[str]) -> None:
    """Nothing adds an ``await`` for them any more, so a coroutine that nothing uses is reported."""
    before = f"class Shelf:\n    async def fetch(self, key):\n        await load(key)\n{BEFORE}"
    assert subjects(entries_of(tmp_path / "a", f"{before}{source}")) == expected
    # Code that was written with coroutines awaits them wherever it has to, and does nothing else with them.
    if AWAITS not in source:
        found = subjects(entries_of(tmp_path / "b", f"{ALREADY}{source}"))
        assert found == (expected if (source, expected) in TAKEN_FOR_PLAIN else [])


FETCH = "import httpx\nasync def fetch(code):\n    async with httpx.AsyncClient() as client:\n        {}\n"
CORRECTED = {
    "httpx": FETCH.format("return (await client.get(code)).text"),
    "sleep": "async def fetch(code):\n    await asyncio.sleep(1)\n    return code\n",
    "nothing": "async def fetch(code):\n    return code\n",
}
"""Functions that somebody has made ``async def``, by what they await."""
AS_VALUES = (
    *("fetch(1)", "return fetch(1).upper()", "return f'{fetch(1)}'", "return fetch(1) + '!'", "return '!' + fetch(1)"),
    *("return fetch(1)[0]", "return fetch(1) == 'a'", "return 'a' in fetch(1)", "return -fetch(1)"),
    *(
        "if fetch(1):\n        made()",
        "while not fetch(1):\n        made()",
        "assert fetch(1)",
        "return fetch(1) or 'a'",
    ),
    *("return 1 if fetch(1) else 2", "for one in fetch(1):\n        made(one)", "return [one for one in fetch(1)]"),
    *("first, second = fetch(1)", "return [*fetch(1)]", "x = fetch(1)\n    return x.upper()"),
    *("x = fetch(1)\n    if x is None:\n        made()", "x = fetch(1)\n    return f'{x}'", "return int(fetch(1))"),
    *("self.assertEqual(fetch(1), 'a')", "return sorted(fetch(1))"),
    # The result has a variable first, or is what a model is made of.
    *("x: str = fetch(1)\n    return x.upper()", "if (x := fetch(1)):\n        return x", "x = ''\n    x += fetch(1)"),
    *("made(x := fetch(1))\n    return x.upper()", "x = fetch(1)\n    return int(x)"),
    *("match fetch(1):\n        case 'a':\n            made()", "x = fetch(1)\n    match x:\n        case 'a': ..."),
    "return Row(name=fetch(1))",
    # A class has these too, and nothing else is done with it.
    *("return fetch(1).__name__", "x = fetch(1)\n    return x.__name__, x.__qualname__"),
)
"""What code does with the text that a function gives, and that it cannot do with a coroutine."""


@pytest.mark.parametrize("use", AS_VALUES)
@pytest.mark.parametrize("awaits", CORRECTED)
def test_what_calls_a_function_that_somebody_made_a_coroutine(tmp_path: Path, awaits: str, use: str) -> None:
    """One call that uses the result, or drops it, shows that it was none before, whatever it awaits."""
    others = (
        "def bare():\n    return fetch(1)\ndef given():\n    made(fetch(1))\nasync def right():\n    await fetch(1)\n"
    )
    row = "class Row(BaseModel):\n    name: str\n"
    entries = entries_of(tmp_path, f"{row}{CORRECTED[awaits]}def f():\n    {use}\n{others}")
    assert [(entry.code, entry.message.split("`")[3]) for entry in entries] == [
        ("CV010", f"app.m.{name}") for name in ("f", "bare", "given")
    ]
    assert all("a coroutine already, and nothing in sight awaits it" in entry.message for entry in entries)


@pytest.mark.parametrize(
    "use",
    [
        *("return fetch(1)", "made(fetch(1))", "return [fetch(1), fetch(2)]", "return {'a': fetch(1)}"),
        *("asyncio.create_task(fetch(1))", "return asyncio.gather(fetch(1))", "x = fetch(1)\n    return x"),
        *("x = fetch(1)\n    x.close()", "return fetch(1) if made() else None", "return made() or fetch(1)"),
        *("return lambda: fetch(1)", "yield fetch(1)", "return partial(fetch, 1)"),
        *(
            "x: Hook = fetch(1)\n    return x",
            "if made(x := fetch(1)):\n        return x",
            "xs = []\n    xs += [fetch(1)]",
        ),
        *("x = fetch(1)\n    return {'a': x}", "x = fetch(1)\n    x = made(x)\n    return x.name"),
        "return Hook(a=fetch(1))",
        *(
            "x = fetch(1)\n    made(x.__qualname__, x.cr_code)\n    return x",
            "x = fetch(1)\n    made(x.__name__)\n    return x",
        ),
        *("self.assertIsInstance(fetch(1), Coroutine)", "with made(TypeError):\n        fetch()"),
    ],
)
def test_a_coroutine_that_code_hands_on(tmp_path: Path, use: str) -> None:
    """So does code that was written for 2.0: nothing shows that the function was no coroutine."""
    start = "from collections.abc import Coroutine\n"
    assert entries_of(tmp_path, f"{start}{CORRECTED['httpx']}def f():\n    {use}\n") == []


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("self.assertIsInstance(load(1), Coroutine)", 0),
        ("assert isinstance(load(1), Coroutine)", 0),
        ("x = load(1)\n    return self.later(x) if isinstance(x, Coroutine) else x", 0),
        ("with made(TypeError):\n        load()", 0),
        ("with made((TypeError, ValueError)):\n        load()", 0),
        ("assert isinstance(load(1), (Coroutine, Awaitable))", 0),
        ("self.assertIsInstance(load(1), (Coroutine, Awaitable))", 0),
        ("assert inspect.iscoroutine(load(1))", 0),
        ("assert hasattr(load(1), '__await__')", 0),
        ("x = load(1)\n    return self.later(x) if hasattr(x, '__await__') else x", 0),
        # This asks for something else, and that call is right.
        ("assert isinstance(load(1), dict)", 1),
        ("assert isinstance(load(1), (dict, list))", 1),
        ("self.assertIsInstance(load(1), (dict, list))", 1),
        ("assert not inspect.iscoroutine(load(1))", 1),
        ("if inspect.iscoroutine(load(1)):\n        made()", 1),
        ("assert hasattr(load(1), 'name')", 1),
        ("if hasattr(load(1), '__await__'):\n        made()", 1),
        ("with made((KeyError, ValueError)):\n        load()", 1),
        ("with made((TypeError, ValueError)):\n        load(1)", 1),
        ("with made(TypeError):\n        load(1)", 1),
        ("with made(TypeError):\n        fetch('5')", 1),
        ("with made(TypeError):\n        Shelf.go(Shelf(), 1)", 1),
        # The parameters alone do not tell: something may have changed them.
        ("with made(ValueError):\n        load()", 1),
        ("load()", 1),
        ("return fetch('5')['a']", 1),
        ("return Shelf.go(Shelf(), 1)['a']", 1),
    ],
)
def test_what_a_test_asks_of_a_coroutine_function(tmp_path: Path, use: str, expected: int) -> None:
    """That it gives a coroutine, or refuses its arguments, says nothing of a missing ``await``."""
    more = f"async def fetch(key: int):\n    return {AWAITS}\n"
    more += f"class Shelf:\n    async def go(self, key):\n        {AWAITS}\n"
    start = "import inspect\nfrom collections.abc import Awaitable, Coroutine\n"
    source = f"{start}{BEFORE}{more}def f(self):\n    {use}\n"
    assert [entry.code for entry in entries_of(tmp_path, source)] == ["CV010"] * expected


FINDS = (
    "class K:\n    async def on_a(self, code):\n        print(code)\n    async def go(self, name, code):\n"
    "        return await getattr(self, f'on_{name}')(code)\n"
)
IN_ROUTE = "@router.get('/')\ndef route(code):\n    return {}\n"
BETWEEN = "def price(code):\n    return fetch(code)\n"
VARIABLE = "def price(code):\n    found{} = fetch(code)\n    return found\n"


@pytest.mark.parametrize(
    ("source", "subject"),
    [
        # The framework awaits nothing of a plain function.
        (CORRECTED["httpx"] + IN_ROUTE.format("fetch(code)"), "fetch"),
        (CORRECTED["httpx"] + IN_ROUTE.format("{'text': [fetch(code)]}"), "fetch"),
        (CORRECTED["httpx"] + IN_ROUTE.format("fetch(code)").replace("def", "async def"), "fetch"),
        (CORRECTED["httpx"] + IN_ROUTE.format("found").replace("    r", "    found = fetch(code)\n    r"), "fetch"),
        (CORRECTED["httpx"] + IN_ROUTE.format("[a]").replace("    r", "    a: str = fetch(code)\n    r"), "fetch"),
        # What is done with what another function gives back.
        (f"{CORRECTED['httpx']}{VARIABLE.format('')}{IN_ROUTE.format('price(code)')}", "fetch"),
        (f"{CORRECTED['httpx']}{VARIABLE.format(': str')}def f():\n    x = price(1)\n    return x * 2\n", "fetch"),
        (
            CORRECTED["httpx"]
            + BETWEEN.replace("def", "async def")
            + IN_ROUTE.format("await price(code)").replace("def", "async def"),
            "fetch",
        ),
        (f"{CORRECTED['httpx']}{BETWEEN}{IN_ROUTE.format('price(code)')}", "fetch"),
        (f"{CORRECTED['httpx']}{BETWEEN}def f():\n    return price(1) * 2\n", "fetch"),
        # What they find by a name shows nothing, but its caller does.
        (FINDS + IN_ROUTE.format("K().go('a', code)"), "K().go"),
        (
            (
                "async def on_a(code: 'sqlalchemy.ext.asyncio.AsyncSession'): ...\nasync def go(name, code):\n"
                "    return await globals()[f'on_{name}'](code)\ndef f():\n    return go('a', 1)\n"
            ),
            "go",
        ),
    ],
)
def test_where_a_coroutine_ends_that_is_given_back(tmp_path: Path, source: str, subject: str) -> None:
    """Of the function that somebody made a coroutine, the entry is where it is called."""
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, entry.severity, entry.message.split("`")[1]) == ("CV010", "edit", subject)


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        ("threading.Thread(target={}, args=(load(1),)).start()", 0),
        ("threading.Thread(None, {}, args=[load(1)]).start()", 0),
        ("threading.Thread(None, {}, None, (load(1),)).start()", 0),
        ("threading.Thread(target={}, kwargs={{'main': load(1)}}).start()", 0),
        ("x = load(1)\n    threading.Thread(None, {}, None, (x,)).start()", 0),
        ("pytest.raises(ValueError, {}, load(1))", 0),
        ("await asyncio.to_thread({}, load(1))", 0),
        ("x = load(1)\n    await asyncio.to_thread({}, x)", 0),
        # Another argument is run, or another function gets it.
        ("await asyncio.to_thread({}, y, load(1))", 1),
        ("threading.Thread(target=print, args=(load(1), {})).start()", 1),
        ("threading.Thread(None, print, str({}), (load(1),)).start()", 1),
        ("threading.Thread(target=print, name={}, kwargs={{'main': load(1)}}).start()", 1),
    ],
)
@pytest.mark.parametrize("runner", ["asyncio.run", "loop.run_until_complete"])
def test_a_coroutine_beside_the_function_that_runs_it(tmp_path: Path, runner: str, use: str, expected: int) -> None:
    """What gets both calls the one with the other, in a thread or where it is."""
    start = f"import threading\n{BEFORE}async def f(y):\n    loop = asyncio.new_event_loop()\n"
    entries = entries_of(tmp_path, f"{start}    {use.format(runner)}\n")
    assert [entry.code for entry in entries] == ["CV010"] * expected


@pytest.mark.parametrize(
    ("between", "use"),
    [
        *((BETWEEN, "await price(code)"), (BETWEEN.replace("def", "async def"), "await (await price(code))")),
        *((VARIABLE.format(""), "await price(code)"), (VARIABLE.format(": Hook"), "{'a': await price(code)}")),
        (VARIABLE.format("").replace("def", "async def"), "await (await price(code))"),
    ],
)
def test_a_coroutine_that_is_given_back_to_what_awaits_it(tmp_path: Path, between: str, use: str) -> None:
    """The function between them is right as it is."""
    source = f"{CORRECTED['httpx']}{between}{IN_ROUTE.format(use).replace('def', 'async def')}"
    assert entries_of(tmp_path, source) == []


WRAPPER = "def deco(fn):\n    @functools.wraps(fn)\n    {} wrapper(*args):\n        {}\n    return wrapper\n"
STARTS = WRAPPER.format("def", "return asyncio.create_task(fn(*args))")
RUNS = WRAPPER.format("def", "found = fn(*args)\n        return asyncio.run(found)")
GIVES_BACK = WRAPPER.format("def", "made(args)\n        return fn(*args)")
AWAITS_IT = WRAPPER.format("async def", "return await fn(*args)")
ADDS_ONE = tuple(
    WRAPPER.format(kind, f"return {result}fn(made(), *args)") for kind, result in (("async def", "await "), ("def", ""))
)
ASKS = WRAPPER.format("async def", "x = fn(*args)\n        return await x if inspect.isawaitable(x) else x")


@pytest.mark.parametrize(
    ("before", "above"),
    [("", "@wrap\n"), ("", "@router.on_event('startup')\n@wrap\n"), (STARTS, "@deco\n"), (RUNS, "@deco\n")],
)
def test_a_function_whose_decorator_may_run_it(tmp_path: Path, before: str, above: str) -> None:
    """What a call gives is what the decorator gives, which may have run the coroutine."""
    source = f"{before}{above}{CORRECTED['sleep']}def f():\n    fetch(1)\n    return fetch(1).upper()\n"
    assert entries_of(tmp_path, source) == []


@pytest.mark.parametrize(
    ("before", "own"), [(GIVES_BACK, "code"), (AWAITS_IT, "code"), *((before, "client, code") for before in ADDS_ONE)]
)
def test_a_function_whose_decorator_gives_its_coroutine(tmp_path: Path, before: str, own: str) -> None:
    """A call gives a coroutine there as well, which nothing awaits, also when the decorator adds an argument."""
    function = CORRECTED["sleep"].replace("(code)", f"({own})")
    source = f"{before}@deco\n{function}def f():\n    return fetch(1).upper()\n"
    assert [entry.code for entry in entries_of(tmp_path, source)] == ["CV010"]


@pytest.mark.parametrize("function", ["httpx", "kwik"])
@pytest.mark.parametrize(
    ("before", "use", "expected"),
    [
        (AWAITS_IT, "return price(1) * 2", ["CV010"]),
        (AWAITS_IT, "price(1)", ["CV010"]),
        (AWAITS_IT, "asyncio.run(price(1))", []),
        (RUNS, "return price(1) * 2", []),
    ],
)
def test_the_calls_of_a_function_whose_decorator_awaits_what_it_gives(
    tmp_path: Path, function: str, before: str, use: str, expected: list[str]
) -> None:
    """An async wrapper gives a coroutine again, which its callers have to await; a plain one gives the result."""
    fetch = CORRECTED.get(function, f"async def fetch(code):\n    return {AWAITS}\n")
    awaited = "" if before == RUNS else "async def right():\n    await price(1)\n"
    source = f"{before}{fetch}@deco\n{BETWEEN}def f():\n    {use}\n{awaited}"
    assert [entry.code for entry in entries_of(tmp_path, source)] == expected


IN_THREADS = tuple(
    f"from fastapi.concurrency import run_in_threadpool\n{WRAPPER.format('async def', f'return await {call}')}"
    for call in (
        *("asyncio.to_thread(fn, *args)", "run_in_threadpool(fn, *args)", "asyncio.to_thread(partial(fn, *args))"),
        "asyncio.get_running_loop().run_in_executor(None, fn, *args)",
    )
)
GIVES_THREAD = tuple(one.replace("async def", "def").replace("await ", "") for one in IN_THREADS[:2])
"""Plain wrappers that give back what awaits the thread."""


@pytest.mark.parametrize("function", ["httpx", "kwik"])
@pytest.mark.parametrize("before", IN_THREADS)
@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("def route(code):\n    return fetch(code)\n", ["CV010"]),
        ("def route(code):\n    x = fetch(code)\n    return x\n", ["CV010"]),
        ("async def route(code):\n    return fetch(code)\n", ["CV010"]),
        ("def route(code):\n    return asyncio.run(fetch(code))\n", []),
    ],
)
def test_a_route_that_its_decorator_runs_in_a_thread(
    tmp_path: Path, function: str, before: str, route: str, expected: list[str]
) -> None:
    """The ``await`` there is for the thread, which gives the coroutine back, and so the framework gets it."""
    fetch = CORRECTED.get(function, f"async def fetch(code):\n    return {AWAITS}\n")
    source = f"{before}{fetch}@router.get('/')\n@deco\n{route}"
    assert [entry.code for entry in entries_of(tmp_path, source)] == expected


@pytest.mark.parametrize(
    ("before", "expected"),
    [(AWAITS_IT, []), (f"import inspect\n{ASKS}", []), (GIVES_BACK, ["CV010"]), ("deco = made\n", ["CV010"])],
)
@pytest.mark.parametrize("more", ["", "def g():\n    return fetch(1).upper()\n"])
@pytest.mark.parametrize("found", ["return fetch(code)", "x = fetch(code)\n    return x"])
def test_a_route_whose_decorator_awaits_what_it_gives(
    tmp_path: Path, before: str, expected: list[str], more: str, found: str
) -> None:
    """The coroutine that it gives back is awaited there, before the framework gets the result."""
    route = IN_ROUTE.replace("def route", "@deco\ndef route").replace("return {}", found)
    entries = entries_of(tmp_path, f"{before}{CORRECTED['httpx']}{route}{more}")
    assert [entry.code for entry in entries if "`app.m.g`" not in entry.message] == expected
    assert len(entries) == len(expected) + bool(more)


RETRIES = WRAPPER.format("async def", "for _ in range(3):\n            return await fn(*args)")
CHOOSES = (
    "import inspect\ndef deco(fn):\n    async def awaits(*args):\n        return await fn(*args)\n"
    "    def plain(*args):\n        return fn(*args)\n"
    "    return awaits if inspect.iscoroutinefunction(fn) else plain\n"
)


@pytest.mark.parametrize("function", ["httpx", "kwik"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (AWAITS_IT, "@router.get('/')\n@deco\nasync def price(code):\n    return fetch(code)\n"),
        (AWAITS_IT, "@router.get('/')\n@deco\n@deco\nasync def price(code):\n    return fetch(code)\n"),
        (AWAITS_IT, "@router.get('/')\n@deco\nasync def price(code):\n    x = fetch(code)\n    return x\n"),
        (AWAITS_IT, f"@deco\nasync {BETWEEN}{IN_ROUTE.format('await price(code)').replace('def', 'async def')}"),
        (
            AWAITS_IT,
            "class Shelf:\n    @router.get('/')\n    @deco\n    async def price(self):\n        return fetch(1)\n",
        ),
        (RETRIES, "@router.get('/')\n@deco\nasync def price(code):\n    return fetch(code)\n"),
        (f"import inspect\n{ASKS}", "@router.get('/')\n@deco\nasync def price(code):\n    return fetch(code)\n"),
        (CHOOSES, "@router.get('/')\n@deco\nasync def price(code):\n    return fetch(code)\n"),
        # The plain wrapper is the one that runs.
        (CHOOSES, "@router.get('/')\n@deco\ndef price(code):\n    return fetch(code)\n"),
    ],
)
def test_a_decorator_that_awaits_the_function_and_not_what_it_gives(
    tmp_path: Path, function: str, before: str, after: str
) -> None:
    """A coroutine function has a coroutine of its own, so another one that it gives is still there after that."""
    fetch = CORRECTED.get(function, f"async def fetch(code):\n    return {AWAITS}\n")
    [entry] = entries_of(tmp_path, f"{before}{fetch}{after}")
    assert (entry.code, entry.severity) == ("CV010", "edit")
    assert line_of(entry).endswith(("fetch(code)", "fetch(1)"))


@pytest.mark.parametrize("inner", [*IN_THREADS, *GIVES_THREAD])
@pytest.mark.parametrize("outer", [AWAITS_IT, RETRIES, f"import inspect\n{ASKS}"])
@pytest.mark.parametrize(
    ("function", "after"),
    [
        ("httpx", "@router.get('/')\n@outer\n@deco\ndef price(code):\n    return fetch(code)\n"),
        ("kwik", f"@outer\n@deco\n{BETWEEN}{IN_ROUTE.format('await price(code)').replace('def', 'async def')}"),
    ],
)
def test_a_decorator_that_awaits_above_one_with_a_thread(
    tmp_path: Path, function: str, inner: str, outer: str, after: str
) -> None:
    """The outer one awaits the coroutine of the wrapper below it, and gets the one that the thread gave."""
    fetch = CORRECTED.get(function, f"async def fetch(code):\n    return {AWAITS}\n")
    [entry] = entries_of(tmp_path, f"{inner}{outer.replace('deco', 'outer')}{fetch}{after}")
    assert (entry.code, entry.severity, line_of(entry)) == ("CV010", "edit", "return fetch(code)")


LAMBDAS_IN_THREADS = [one.replace("fn, *args)", "lambda: fn(*args))") for one in IN_THREADS]
THREAD_IF_SYNC = (
    "import inspect\ndef deco(fn):\n    async def awaits(*args):\n        return await fn(*args)\n"
    "    async def threads(*args):\n        return await asyncio.to_thread(fn, *args)\n"
    "    return awaits if inspect.iscoroutinefunction(fn) else threads\n"
)


@pytest.mark.parametrize(
    ("before", "above", "of_decorator"),
    [
        (IN_THREADS[0], "@deco\n", findings.AWAIT_OR_THREAD),
        (f"{IN_THREADS[0]}{AWAITS_IT.replace('deco', 'outer')}", "@outer\n@deco\n", findings.AWAIT_OR_THREAD),
        (GIVES_THREAD[0], "@deco\n", findings.AWAIT_IN_WRAPPER),
        *((one, "@deco\n", findings.AWAIT_OR_THREAD) for one in LAMBDAS_IN_THREADS),
        (LAMBDAS_IN_THREADS[0].replace("async def", "def").replace("await ", ""), "@deco\n", findings.AWAIT_IN_WRAPPER),
        (GIVES_BACK, "@deco\n", None),
        (THREAD_IF_SYNC, "@deco\n", None),
        (THREAD_IF_SYNC.replace("fn, *args)", "lambda: fn(*args))"), "@deco\n", None),
    ],
)
def test_what_to_do_with_a_function_that_a_decorator_runs_in_a_thread(
    tmp_path: Path, before: str, above: str, of_decorator: str | None
) -> None:
    """A thread would only give the coroutine of the function back, so its decorator has to change as well."""
    source = f"{before}{CORRECTED['httpx']}@router.get('/')\n{above}def price(code):\n    return fetch(code)\n"
    [entry] = entries_of(tmp_path, source)
    text = "make `price` an `async def` function, and await the call there"
    wrapper = "`app.m.deco.<locals>.wrapper` has a thread call it, which only gives its coroutine back, so "
    assert entry.fix == text + (f"; {wrapper}{of_decorator}" if of_decorator else "")


def test_an_untyped_session_below_a_decorator_with_a_thread(tmp_path: Path) -> None:
    """The type belongs to the function, and is said before what its decorator needs."""
    source = f"{IN_THREADS[0]}@router.get('/')\n@deco\ndef price(code, db=None):\n    return db.scalar(1)\n"
    [entry] = entries_of(tmp_path, source)
    text = "await the call there, and write the type of its session, as in `db: AsyncSession`; `app.m.deco.<locals>."
    assert text in (entry.fix or "")


@pytest.mark.parametrize("function", ["httpx", "kwik"])
@pytest.mark.parametrize(
    ("inner", "outer"),
    [
        *((GIVES_BACK, AWAITS_IT), (AWAITS_IT, AWAITS_IT), (AWAITS_IT, GIVES_BACK), (AWAITS_IT, RUNS)),
        (RUNS, IN_THREADS[0]),
        (RUNS, GIVES_THREAD[0]),
    ],
)
def test_two_decorators_of_which_one_awaits_what_a_function_gives(
    tmp_path: Path, function: str, inner: str, outer: str
) -> None:
    """The nearest one that is async does, or a plain one leaves it to the next."""
    fetch = CORRECTED.get(function, f"async def fetch(code):\n    return {AWAITS}\n")
    route = "@router.get('/')\n@outer\n@deco\ndef price(code):\n    return fetch(code)\n"
    assert entries_of(tmp_path, f"{inner}{outer.replace('deco', 'outer')}{fetch}{route}") == []


@pytest.mark.parametrize("function", ["httpx", "kwik"])
@pytest.mark.parametrize(
    ("before", "found"),
    [
        (WRAPPER.format("async def", "return await fn(*args) if args else fn()"), "return fetch(code)"),
        (f"import inspect\n{ASKS}", "return {'text': fetch(code)}"),
        (f"import inspect\n{ASKS}", "x = fetch(code)\n    return [x]"),
    ],
)
def test_a_route_whose_decorator_awaits_not_all_that_it_gives(
    tmp_path: Path, function: str, before: str, found: str
) -> None:
    """The framework gets a coroutine from one of its ways out, or in what the decorator gives back as it is."""
    fetch = CORRECTED.get(function, f"async def fetch(code):\n    return {AWAITS}\n")
    route = IN_ROUTE.replace("def route", "@deco\ndef route").replace("return {}", found)
    assert [entry.code for entry in entries_of(tmp_path, f"{before}{fetch}{route}")] == ["CV010"]


@pytest.mark.parametrize(
    ("table", "use", "expected"),
    [
        ("ALL = {'a': lambda x: load(x)}\n", "await ALL['a'](1)", 0),
        ("ALL = {'a': lambda x: load(x), 'b': lambda x: outer(x)}\n", "await ALL[y](1)", 0),
        ("ALL = {}\nALL['a'] = lambda x: load(x)\n", "await ALL['a'](1)", 0),
        ("go = lambda x: load(x)\n", "await go(1)", 0),
        ("ALL = {'a': lambda x: load(x)}\n", "return [await one(1) for one in ALL.values()]", 0),
        ("ALL = {'a': lambda x: load(x)}\n", "ALL['a'](1)", 1),
        ("ALL = {'a': lambda x: load(x)}\n", "await ALL['a'](1)\n    ALL['a'](2)", 1),
        ("ALL = {'a': lambda x: load(x)}\n", "return y", 1),
        ("ALL = {'a': lambda x: print(load(x))}\n", "await ALL['a'](1)", 1),
    ],
)
def test_a_lambda_in_a_table(tmp_path: Path, table: str, use: str, expected: int) -> None:
    """What it gives is awaited when each call of the lambda from there is."""
    entries = entries_of(tmp_path, f"{BEFORE}{table}async def f(y):\n    {use}\n")
    assert [entry.code for entry in entries] == ["CV010"] * expected


@pytest.mark.parametrize(
    ("kind", "body", "expected"),
    [
        # The plain wrapper works on the coroutine, or is done before it has run.
        ("def", "return 1 + function(*args)", ["function"]),
        ("def", "try:\n            return function(*args)\n        finally:\n            made()", ["function"]),
        ("def", "return function(*args)", []),
        ("async def", "return await function(*args)", []),
        ("async def", "return function(*args)", ["function"]),
    ],
)
def test_wrappers_of_functions_that_are_async_already(
    tmp_path: Path, kind: str, body: str, expected: list[str]
) -> None:
    """A wrapper that needed a correction before the conversion still needs it afterwards."""
    decorator = f"def deco(function):\n    {kind} wrapper(*args):\n        {body}\n    return wrapper\n"
    before = f"{decorator}@deco\ndef load(key):\n    return {KWIK}\nasync def f():\n    await load(1)\n"
    after = before.replace("def load(key):\n    return", "async def load(key):\n    return await")
    entries = entries_of(tmp_path / "after", after)
    assert subjects(entries) == expected
    assert [entry.code for entry in source_analysis(tmp_path / "before", before).entries] == ["CV022"] * len(expected)
    assert {"`app.m.load`, a coroutine already" in entry.message for entry in entries} <= {True}
    assert {entry.fix for entry in entries} <= {findings.AWAIT_IN_WRAPPER, "await the call"}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # It asks whether it got a coroutine, whatever it does with one.
        ("x = function(*args)\n        if inspect.isawaitable(x):\n            return later(x)\n        return x", []),
        ("x = function(*args)\n        return later(x) if asyncio.iscoroutine(x) else x", []),
        (
            "x = function(*args)\n        if inspect.isawaitable(made()):\n            made()\n        return -x",
            ["function"],
        ),
        ("return inspect.isawaitable(function(*args))", ["function"]),
        # What comes after the call is done before the coroutine has run, whoever awaits that.
        ("x = function(*args)\n        made()\n        return x", ["function"]),
        ("x = function(*args)\n        made(x)\n        return x", ["function"]),
        ("x = function(*args)\n        made()\n        return 1", ["function"]),
        ("with made():\n            x = function(*args)\n        return x", ["function"]),
    ],
)
def test_wrappers_that_are_right_with_coroutines(tmp_path: Path, body: str, expected: list[str]) -> None:
    """A wrapper that asks whether it got a coroutine knows what to do with one."""
    source = (
        f"import inspect\nasync def later(x):\n    return await x\ndef deco(function):\n    def wrapper(*args):\n"
        f"        {body}\n    return wrapper\n@deco\nasync def load(key):\n    return await {KWIK}\n"
    )
    assert subjects(entries_of(tmp_path, f"{source}async def f():\n    await load(1)\n")) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("return asyncio.run(function(*args))", []),
        ("return anyio.run(functools.partial(function, *args))", []),
        ("task = function(*args)\n        return asyncio.run(task)", []),
        ("return function(*args)", ["load"]),
    ],
)
def test_a_command_that_starts_an_event_loop(tmp_path: Path, body: str, expected: list[str]) -> None:
    """A call of the function is one of its wrapper, which gives the result and no coroutine."""
    source = f"def deco(function):\n    def wrapper(*args):\n        {body}\n    return wrapper\n"
    source += f"@deco\nasync def load(key):\n    return await {KWIK}\nif __name__ == '__main__':\n    load(1)\n"
    assert subjects(entries_of(tmp_path, source)) == expected


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    vendor.go({})\n",
        "def f(x):\n    x.go({})\n",
        "def f(xs):\n    return sorted(xs, key=lambda x: {})\n",
        "def f():\n    x = {}\n    vendor.go(x)\n",
        "def f():\n    x = {}\n    return x\n",
        "def f(x):\n    x.y = {}\n",
        "def f(x):\n    x = y = {}\n",
        "def f():\n    yield {}\n",
        "def f():\n    return {}\nx = Depends(f)\n",
        "def f(x):\n    x.runs.run({})\n",
        "def f(x):\n    return lambda: {}\n",
    ],
)
def test_coroutines_that_other_code_gets(tmp_path: Path, source: str) -> None:
    """Whether they are lost is not in sight: they are right in the source as it was, and not after a conversion."""
    assert entries_of(tmp_path / "a", f"import vendor\n{ALREADY}{source.format('load(1)')}") == []
    for name in ("load", "outer"):
        entries = entries_of(tmp_path / name, f"import vendor\n{BEFORE}{source.format(f'{name}(1)')}")
        assert subjects(entries) == [name]


@pytest.mark.parametrize("inner", ["load(1)", KWIK])
def test_functions_that_no_conversion_has_made_async(tmp_path: Path, inner: str) -> None:
    """One that starts a coroutine without awaiting it was ``async def`` before: ``def`` would have done."""
    source = f"async def go():\n    asyncio.create_task({inner})\ndef f(x):\n    x.run_later(go())\n"
    assert entries_of(tmp_path, f"{BEFORE}{source}") == []


@pytest.mark.parametrize(
    ("inner", "expected"),
    [
        # As an entry asks for: ``get`` gives the coroutine of an object that is not known.
        ("self.inner.load(key)", ["s.get", "s.get", "y.get"]),
        ("asyncio.gather(self.inner.load(key))", ["s.get", "s.get", "y.get"]),
        ("crud_users.get(entity_id=key, context=self.inner)", ["s.get", "s.get", "y.get"]),
        ("self.inner.get(entity_id=key, context=None)", ["s.get", "s.get", "y.get"]),
        ("self.inner.db.scalar(key)", ["s.get", "s.get", "y.get"]),
        # Its own name is one of those that count then.
        ("self.other(key)", ["s.get", "s.get", "y.get"]),
        # Two of them are awaited together.
        ("asyncio.gather(self.other(key), self.other(1))", ["s.get", "s.get", "y.get"]),
        ("asyncio.gather(crud_users.get(entity_id=key, context=None))", ["s.get", "s.get", "y.get"]),
        # No coroutine that a conversion makes has the name, or takes the arguments.
        ("self.inner.find(key)", []),
        ("self.inner.load(key, 1)", []),
        ("asyncio.sleep(key)", []),
        ("asyncio.create_task(self.inner.load(key))", []),
    ],
)
def test_functions_that_were_corrected_by_hand(tmp_path: Path, inner: str, expected: list[str]) -> None:
    """One that awaits what may be a coroutine of the conversion is ``async def`` because of an entry."""
    source = (
        f"class Repo:\n    async def load(self, key):\n        return {AWAITS}\nclass Svc:\n"
        "    def __init__(self, inner):\n        self.inner = inner\n"
        f"    async def get(self, key):\n        return await {inner}\n"
        "    async def other(self, key):\n        return await self.inner.load(key)\n"
        "def f(s: Svc, y):\n    y.add(s.get(1))\n    return bool(s.get(1)), y.get(1)\n"
    )
    assert subjects(entries_of(tmp_path, source)) == expected


@pytest.mark.parametrize(
    ("body", "counts"),
    [
        # What it awaits is in a variable, a container or a ``partial``, whether or not it is known what gives it.
        ("y = x.load(1)\n    return await y", True),
        ("y = load(1)\n    return await y", True),
        ("y = crud_users.get(entity_id=1, context=None)\n    await y", True),
        ("y = x.commit()\n    await y", True),
        ("if y := x.load(1):\n        await y", True),
        ("y = [x.load(1)]\n    await asyncio.gather(*y)", True),
        ("await partial(x.load, 1)()", True),
        ("await partial(load, 1)()", True),
        ("await partial(crud_users.get, entity_id=1, context=None)()", True),
        ("y = partial(x.load, 1)\n    await y()", True),
        ("x.y = partial(x.load, 1)\n    await x.y()", True),
        ("y = partial(x.load, 1)()\n    await y", True),
        ("y = partial(x.load, 1)\n    await asyncio.gather(y(), y())", True),
        ("await asyncio.gather(*map(x.load, x))", True),
        ("await asyncio.gather(*map(load, x))", True),
        # It reads a generator, or enters one.
        ("async for _ in rows(1):\n        pass", True),
        ("async for _ in x.rows(1):\n        pass", True),
        ("return [y async for y in x.rows(1)]", True),
        ("y = rows(1)\n    async for _ in y:\n        pass", True),
        ("async with rows(1):\n        pass", True),
        ("async with x.rows(1):\n        pass", True),
        # It names what only 2.0 has.
        ("async with async_session_scope(session=x) as s:\n        s.add(1)", True),
        ("y: AsyncSession = x\n    y.add(1)", True),
        ("y: aio.AsyncEngine = x", True),
        ("return isinstance(x, AsyncSession)", True),
        ("return create_async_session(x)", True),
        ("await run_blocking(x)", True),
        # Nothing awaits it, or it is another one.
        ("y = x.load(1)\n    return y", False),
        ("y = x.load(1)\n    asyncio.create_task(y)", False),
        ("y = x.load(1)\n    await x", False),
        ("y = x.find(1)\n    await y", False),
        ("y = partial(x.load, 1)\n    y()", False),
        ("y = partial(x.load, 1)\n    await y", False),
        ("await partial(x.find, 1)()", False),
        ("await vendor.go(partial(x.load, 1))", False),
        ("await asyncio.to_thread(x.load, 1)", False),
        ("for _ in x.rows(1):\n        pass", False),
        ("async for _ in x.find(1):\n        pass", False),
        ("async for _ in x:\n        x.rows(1)", False),
        ("return create_session(x)", False),
        ("ctx.session.add(1)", False),
        ("y = ctx.session\n    y.add(1)", False),
    ],
)
def test_ways_to_be_corrected(tmp_path: Path, body: str, *, counts: bool) -> None:
    """A function is ``async def`` because of a conversion when it awaits, reads or names what one has made."""
    source = (
        "import vendor\nimport sqlalchemy.ext.asyncio as aio\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "from kwik.concurrency import run_blocking\n"
        "from kwik.database import async_session_scope, create_async_session\n"
        f"async def load(key):\n    return {AWAITS}\nasync def rows(key):\n    yield {AWAITS}\n"
        f"async def go(x, ctx: Context):\n    {body}\ndef f(y):\n    made(go(y, None))\n"
    )
    assert ("go" in subjects(entries_of(tmp_path, source))) == counts


def test_function_that_awaits_another_one_of_the_name(tmp_path: Path) -> None:
    """When it is known what it awaits, a function of the same name that was converted is no sign."""
    source = "async def load(key): ...\nasync def go():\n    await load(1)\ndef f():\n    made(go())\n"
    assert entries_of(tmp_path, source, a=f"async def load(key):\n    return {AWAITS}\n") == []


@pytest.mark.parametrize(
    ("annotation", "counts"),
    [
        ("AsyncSession", True),
        ("'AsyncSession | None' = None", True),
        ("Annotated[AsyncSession, Depends(made)]", True),
        ("Own", True),
        # Those that 1.x has too.
        ("Session", False),
        ("kwik.dependencies.Session", False),
        ("kwik.dependencies.UserContext", False),
    ],
)
def test_annotations_that_only_new_code_has(tmp_path: Path, annotation: str, *, counts: bool) -> None:
    """A function that a conversion has made ``async def`` may await nothing, as a dependency."""
    source = (
        "import kwik.dependencies\nfrom typing import Annotated\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        f"Own = Annotated[AsyncSession, Depends(made)]\nasync def go(s: {annotation}):\n    s.add(1)\n"
    )
    assert subjects(entries_of(tmp_path, f"{source}def f(y):\n    made(go(y))\n")) == ["go"] * counts


@pytest.mark.parametrize(
    "source",
    [
        "def f(x):\n    asyncio.run(x.fetch(1))\n",
        "if made():\n    async def f(x):\n        await x.fetch(1)\nelse:\n    def f(x): ...\n",
        "x = made\nasyncio.run(x.fetch(1))\n",
    ],
)
def test_code_that_no_conversion_has_made_async(tmp_path: Path, source: str) -> None:
    """What awaits or runs a coroutine there does not make it one of the functions that count."""
    assert entries_of(tmp_path, f"{SHELF}{source}") == []


def test_functions_that_are_corrected_one_after_the_other(tmp_path: Path) -> None:
    """The name of each of them counts for the next one."""
    source = "".join(
        f"class {name.title()}:\n    async def {name}(self, x):\n        return await x.{inner}(x)\n"
        for name, inner in (("first", "second"), ("second", "third"), ("third", "last"))
    )
    last = f"class Last:\n    async def last(self, x):\n        return {AWAITS}\n"
    calls = "def f(x):\n    x.first(x)\n    x.second(x)\n    x.third(x)\n"
    assert subjects(entries_of(tmp_path / "a", f"{source}{last}{calls}")) == ["x.first", "x.second", "x.third"]
    assert entries_of(tmp_path / "b", f"{source}{calls}") == []


def test_method_of_a_class_below_the_one_that_is_known(tmp_path: Path) -> None:
    """It is one of the methods that may run, and not the one that does."""
    source = f"class A: ...\nclass B(A):\n    async def go(self):\n        {AWAITS}\ndef f(x: A):\n    x.go()\n"
    [entry] = entries_of(tmp_path, source)
    assert entry.message == (
        "`x.go` in `app.m.f` may be `app.m.B.go`, a coroutine already: it is not known what `x.go` is"
    )


def test_method_that_kwik_awaits(tmp_path: Path) -> None:
    """It is a coroutine because of a conversion, also when it awaits nothing itself."""
    source = "class Books(AutoCRUD):\n    async def get(self, *, entity_id, context, options=()):\n        return 1\n"
    use = "def f(x, y):\n    x.later(y.get(entity_id=1, context=None, options=()))\n"
    [entry] = entries_of(tmp_path, f"from kwik.crud import AutoCRUD\n{source}{use}")
    assert "may be `app.m.Books.get`, a coroutine already" in entry.message


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("asyncio.gather(x.start(1))", ["x.start"]),
        ("y = x.start(1)\n    asyncio.gather(y)", ["x.start"]),
        ("asyncio.gather(await x.start(1))", []),
        # The task was there before, and the conversion does not touch what gives it.
        ("asyncio.gather(x.begin(1))", []),
        ("asyncio.gather(x.fetch(1))", []),
        ("asyncio.gather(x.start(1), x.fetch(1))", ["x.start"]),
    ],
)
def test_method_that_gave_something_to_run(tmp_path: Path, body: str, expected: list[str]) -> None:
    """A coroutine that gives a task has to be awaited before the task is, also where something runs what it gets."""
    task = "        return asyncio.create_task(job(key))\n"
    source = (
        f"async def job(key): ...\nclass Service:\n    def start(self, key):\n        {KWIK}\n{task}"
        f"    def begin(self, key):\n{task}{SHELF}async def f(x):\n    {body}\n"
    )
    assert subjects(entries_of(tmp_path, source)) == expected


@pytest.mark.parametrize("before", [KWIK, "asyncio.sleep(0)"])
def test_coroutine_that_goes_out_of_sight(tmp_path: Path, before: str) -> None:
    """The analysis has an entry for the call, whether or not a conversion made a coroutine of what it calls."""
    source = (
        f"async def notify(key):\n    await {before}\ndef f():\n    {KWIK}\n    y = made(notify(1))\n    return y\n"
    )
    analysis = source_analysis(tmp_path, source)
    assert ([entry.code for entry in analysis.entries], report(analysis, analysis.facts.config)) == (["CV011"], [])


def test_coroutine_that_is_awaited_after_the_commit(tmp_path: Path) -> None:
    """Kwik awaits what the function that it is given returns."""
    source = "from kwik.database import after_commit\ndef f(s):\n    after_commit(s, lambda: load(1))\n"
    assert entries_of(tmp_path, f"{BEFORE}{source}") == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [("...", []), (f"await {KWIK}", ["x.get"]), ("await session.execute(1)", ["x.get"])],
)
def test_names_of_the_methods_of_containers(tmp_path: Path, body: str, expected: list[str]) -> None:
    """A client whose ``get`` was a coroutine before is awaited wherever it is used: ``x.get(1)`` is something else."""
    source = f"class Client:\n    async def get(self, url, *, session: Session = None):\n        {body}\n"
    assert subjects(entries_of(tmp_path, f"{source}{F}return x.get(1)\n")) == expected


@pytest.mark.parametrize(
    ("body", "is_reported"),
    [
        ("if 'a' in x:\n        x['a'] = x.get('b', False)\n    return x", False),
        ("return [x['a'], x.get('b'), x.items(), {**x}]", False),
        # The function does not say it, does something else with it as well, or has another object under the name.
        ("return x.get('b', False)", True),
        ("return x[0], x.get('b')", True),
        ("x['a'] = 1\n    x.name = x.get('b')", True),
        ("made(x, x['a'], x.get('b'))", True),
        ("x = made(x)\n    return x['a'], x.get('b')", True),
        ("y = x\n    return y['a'], y.get('b')", True),
    ],
)
def test_a_parameter_that_is_only_used_as_a_dictionary(tmp_path: Path, body: str, *, is_reported: bool) -> None:
    """Its ``get`` is that of a dictionary, unless a class that has the method can be asked for items too."""
    source = f"class Prices:\n    def get(self, key, other=None):\n        return {KWIK}\nMOREdef f(x):\n    {body}\n"
    found = subjects([one for one in entries_of(tmp_path / "a", source.replace("MORE", "")) if one.code == "CV010"])
    assert [name.partition(".")[2] for name in found] == ["get"] * is_reported
    items = "    def __getitem__(self, key): ...\n"
    assert len([one for one in entries_of(tmp_path / "b", source.replace("MORE", items)) if one.code == "CV010"]) == 1


@pytest.mark.parametrize(
    ("bases", "more", "is_reported"),
    [
        ("", "", False),
        ("ABC, Generic[T]", "", False),
        ("dict", "", True),
        ("UserDict", "", True),
        ("", "class Shelf(Prices):\n    def __getitem__(self, key): ...\n", True),
        ("", "class Shelf(Prices, dict): ...\n", True),
    ],
)
def test_what_may_be_asked_for_items(tmp_path: Path, bases: str, more: str, *, is_reported: bool) -> None:
    """A base from elsewhere may give them to a class, and a class that derives from it may have them."""
    source = (
        "from abc import ABC\nfrom collections import UserDict\nfrom typing import Generic, TypeVar\n"
        f"T = TypeVar('T')\nclass Prices({bases}):\n    def get(self, key, other=None):\n        return {KWIK}\n{more}"
        "def f(x):\n    return x['a'], x.get('b')\n"
    )
    assert [one.code for one in entries_of(tmp_path, source) if one.code == "CV010"] == ["CV010"] * is_reported


def test_what_overrides_a_function_that_was_converted(tmp_path: Path) -> None:
    """Methods of one name are converted together, also those that await nothing."""
    source = (
        f"class A:\n    async def get(self, key):\n        await {KWIK}\n"
        "class B(A):\n    async def get(self, key, other): ...\n"
    )
    assert subjects(entries_of(tmp_path / "a", f"{source}{F}return x.get(1, x)\n")) == ["x.get"]
    # One that was left a ``def`` gives no coroutine.
    source = source.replace("async def get(self, key, other)", "def get(self, key, other)")
    assert entries_of(tmp_path / "b", f"{source}{F}return x.get(1, x)\n") == []


def test_function_with_several_definitions(tmp_path: Path) -> None:
    """The arguments may fit any of them."""
    source = f"if made():\n    def fetch(a):\n        {KWIK}\nelse:\n    def fetch(a, b):\n        {KWIK}\n"
    assert subjects(entries_of(tmp_path, f"{source}{F}x.fetch(1)\n    x.fetch(1, 2)\n")) == ["x.fetch"] * 2


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("store.get('a')", ["store.get"]),
        ("x.app.state.auth_store.get('a')", ["x.app.state.auth_store.get"]),
        ("x.auth_sessions.update(x)", ["x.auth_sessions.update"]),
        ("get_store(x).create(x)", ["get_store(x).create"]),
        ("x.STORE.get('a')", ["x.STORE.get"]),
        ("x.get(session_id='a')", ["x.get"]),
        ("x.revoke('a', at=1)", ["x.revoke"]),
        ("x.revoke('a')", []),
        ("x.get('a')", []),
        ("x.update(x)", []),
        ("x['store'].get('a')", []),
    ],
)
@pytest.mark.parametrize(
    "stores",
    [
        "",
        "from kwik.auth import AuthSessionStore\nclass Mine(AuthSessionStore):\n    def get(self, session_id): ...\n",
        (
            "from kwik import Kwik\nclass Mine:\n    def get(self, session_id): ...\n"
            "app = Kwik(auth_session_store=Mine())\n"
        ),
        # A class with all the methods of a store.
        "class Mine:\n"
        + "".join(
            f"    async def {name}(self, one):\n        await {KWIK}\n"
            for name in ("get", "create", "update", "rotate", "revoke")
        ),
    ],
)
def test_stores_of_auth_sessions(tmp_path: Path, body: str, expected: list[str], stores: str) -> None:
    """The methods of a store take one argument, as those of a dictionary: the object has to be named like one."""
    source = f"{stores}def f(x, store, get_store):\n    {body}\n"
    assert subjects(entries_of(tmp_path, source)) == expected


REPO = f"class Repo:\n    def load(self, key):\n        return {KWIK}\n"
LATE = "in the source before it is converted, and convert that; a dry run shows this entry before anything is written"
PROTOCOL = "from typing import Protocol\nclass Loads(Protocol):\n    def load(self, key): ...\n"


@pytest.mark.parametrize("held", ["list[Book]", "'list[Book]'", "set[Book]", "list[Book] | None", "unknown[Book]"])
def test_a_method_of_a_collection_of_a_model(tmp_path: Path, held: str) -> None:
    """``Mapped[list[Book]]`` says that it is a list, whose methods nothing converts."""
    source = (
        "from sqlalchemy.orm import Mapped\nclass Book: ...\n"
        f"class Repo:\n    def clear(self):\n        return {KWIK}\n"
        f"class Shelf:\n    books: Mapped[{held}]\nasync def f(shelf: Shelf):\n    shelf.books.clear()\n"
    )
    entries = [entry for entry in entries_of(tmp_path, source) if entry.code == "CV010"]
    assert subjects(entries) == (["shelf.books.clear"] if held == "unknown[Book]" else [])


@pytest.mark.parametrize(
    ("source", "unknown", "fix"),
    [
        # The function around the call.
        ("async def f(x: Any):\n    x.load(1)\n", "`x`", "await the call"),
        (f"def f(x):\n    {KWIK}\n    x.load(1)\n", "`x`", "await the call"),
        (
            "@router.get('/')\ndef f(x):\n    x.load(1)\n",
            "`x`",
            "make `f` an `async def` function, and await the call there",
        ),
        ("x = made\nx.y.load(1)\n", None, None),
        ("x = unknown\nx.load(1)\n", "`x`", "await it in an `async def` function, and give this code the result"),
        (
            "class C:\n    @property\n    def f(self):\n        return self.x.load(1)\n",
            "`self.x`",
            "make it a method that is a coroutine, or load what it needs before it is read",
        ),
        (
            "class C:\n    def __init__(self, x):\n        x.load(1)\n",
            "`x`",
            "await it before, and give the object what it needs",
        ),
        (
            "@contextmanager\ndef f(x):\n    yield x.load(1)\n",
            "`x`",
            "make it an `@asynccontextmanager`, which `async with` enters",
        ),
        (
            "class C(Hook):\n    def run(self, x):\n        x.load(1)\n",
            "`x`",
            findings.THROUGH_BRIDGE,
        ),
        (
            "import threading\nclass C(threading.Thread):\n    def run(self, x):\n        x.load(1)\n",
            "`x`",
            findings.IN_OWN_THREAD,
        ),
        (
            "from celery import shared_task\n@shared_task\ndef f(x):\n    x.load(1)\n",
            "`x`",
            "await it in an `async def` function, and give this code the result",
        ),
        # The innermost code around it.
        (
            "async def f(x):\n    return lambda: x.load(1)\n",
            "`x`",
            "make the lambda an `async def` function, and await what calls it",
        ),
        (
            "async def f(x):\n    return sorted(x, key=lambda y: x.load(y))\n",
            "`x`",
            "await what it needs before, and give the callback the results",
        ),
        (
            "async def f(x):\n    return any(x.load(y) for y in x)\n",
            "`x`",
            "use a list comprehension, which can await in an `async def` function",
        ),
        # What is given and not called.
        (
            "async def f(x):\n    await asyncio.to_thread(x.load, 1)\n",
            "`x`",
            "call it in the event loop and not in a thread, and await the call",
        ),
        (
            "def f(x, pool):\n    pool.submit(x.load, 1)\n",
            "`x`",
            "call it in the event loop and not in a thread, and await the call, in an `async def` function",
        ),
        ("async def f(x):\n    map(x.load, x)\n", "`x`", "call it in a loop of your own, and await each call"),
        ("async def f(x):\n    partial(x.load, 1)\n", "`x`", "await what a call of the `partial` gives"),
        ("def f(x):\n    partial(x.load, 1)\n", "`x`", "await what a call of the `partial` gives"),
        (
            "async def f(session: Session, x):\n    await session.run_sync(lambda s: x.load(1))\n",
            "`x`",
            "await it before or after `run_sync`",
        ),
        (
            "from typing import Annotated\ndef f(y: Annotated[int, unknown.load(1)]): ...\n",
            "`unknown`",
            "take the call out of the annotation",
        ),
    ],
)
def test_what_to_do_about_a_call(tmp_path: Path, source: str, unknown: str | None, fix: str | None) -> None:
    """The entry says how to await the coroutine there, and not only that it has to be."""
    entries = entries_of(tmp_path, f"from typing import Any\n{REPO}{source}")
    assert len(entries) == (fix is not None)
    for entry in entries:
        assert entry.message.endswith(f": it is not known what {unknown} is")
        assert (entry.fix or "").partition("; or ")[0] == f"if it is, {fix}"


def test_what_to_do_in_code_that_stays_sync(tmp_path: Path) -> None:
    """The code of ``keep_sync`` needs a sync version, and a test of ``unittest`` cannot await either."""
    kept = "def f(x):\n    x.load(1)\n"
    [entry] = entries_of(tmp_path / "a", REPO, kept=kept)
    assert entry.fix == "if it is, keep a sync version of it for this code, which stays sync for `app.kept.f`"
    # The conversion leaves a coroutine there as it is, so an annotation gives no ``await``.
    kept = "async def f(x):\n    x.load(1)\n    await asyncio.to_thread(x.load, 1)\n"
    entries = entries_of(tmp_path / "c", REPO, kept=kept)
    assert [entry.fix for entry in entries] == [
        "if it is, await the call",
        "if it is, call it in the event loop and not in a thread, and await the call",
    ]
    files = {
        "src/app/m.py": f"from kwik.crud import crud_users\n{REPO}",
        "tests/test_m.py": (
            "import unittest\nclass TestA(unittest.TestCase):\n    def test_a(self):\n        unknown.load(1)\n"
        ),
    }
    analysis = analyse_(tmp_path / "b", project(tmp_path / "b", files))
    [entry] = report(analysis, analysis.facts.config)
    assert (entry.fix or "").startswith("if it is, write it as a plain test function or class")


@pytest.mark.parametrize(
    ("source", "unknown", "advice"),
    [
        ("def f(x):\n    x.load(1)\n", "`x` is", "annotate `x` with its class, as in `x: Repo`"),
        ("def f():\n    x = unknown\n    x.load(1)\n", "`x` is", "annotate `x` with its class, as in `x: Repo`"),
        ("def f(y):\n    x: object = y\n    x.load(1)\n", "`x` is", "annotate `x` with its class, as in `x: Repo`"),
        # Anything else gets a name for it, also what is bound twice: the class of a model has its own annotations.
        *(
            (
                f"class C:\n    a = None\ndef f(x{annotation}):\n    {code}.load(1)\n",
                f"`{code}` is",
                f"give `{code}` to a variable that is annotated with its class, as in `{name}: Repo = {code}`, and use",
            )
            for code, name, annotation in (
                *(("x.a", "a", ""), ("x[0]", "repo", ""), ("x()", "repo", ""), ("x.a['b']", "repo", "")),
                ("x.a", "a", ": C"),
            )
        ),
        (
            "class C:\n    def __init__(self, x):\n        self.x = x\n    def f(self):\n        self.x.load(1)\n",
            "`self.x` is",
            "as in `x: Repo = self.x`",
        ),
        ("def f(x):\n    for y in x:\n        y.load(1)\n", "`y` is", "as in `repo: Repo = y`"),
        ("def f(x):\n    with x as y:\n        y.load(1)\n", "`y` is", "as in `repo: Repo = y`"),
        ("def f(x):\n    y = None\n    y = x\n    y.load(1)\n", "`y` is", "as in `repo: Repo = y`"),
        # Python takes no annotation there.
        ("def f(x):\n    if (y := x[0]):\n        y.load(1)\n", "`y` is", "as in `repo: Repo = y`"),
        ("def f(x):\n    y = z = x[0]\n    y.load(z)\n", "`y` is", "as in `repo: Repo = y`"),
        ("def g():\n    global y\n    y = unknown\ndef f():\n    y.load(1)\n", "`y` is", "as in `repo: Repo = y`"),
        ("y = unknown\ndef f():\n    global y\n    y.load(1)\n", "`y` is", "annotate `y` with its class"),
        # The name is not one that the code has already.
        ("def f(x):\n    for repo in x:\n        repo.load(1)\n", "`repo` is", "as in `a_repo: Repo = repo`"),
        ("def f(x, repo):\n    x[0].load(1)\n", "`x[0]` is", "as in `a_repo: Repo = x[0]`"),
        ("repo = 1\ndef f(x):\n    x[repo].load(1)\n", "`x[repo]` is", "as in `a_repo: Repo = x[repo]`"),
        ("def f(x, a, a_a):\n    x.a.load(1)\n", "`x.a` is", "as in `a_a_a: Repo = x.a`"),
        ("def f(x):\n    x.type.load(1)\n", "`x.type` is", "as in `a_type: Repo = x.type`"),
        # Nothing can be annotated.
        ("class C:\n    def f(self, x):\n        self.load = x\n        self.load(1)\n", "`self.load` is", None),
        ("class C(bases()):\n    def f(self):\n        super().load(1)\n", "`super().load` is", None),
        ("class C(bases()):\n    def f(self):\n        self.load(1)\n", "`self.load` is", None),
        ("class C(bases()):\n    @classmethod\n    def f(cls):\n        cls.load(1)\n", "`cls.load` is", None),
        ("class C(bases()): ...\ndef f():\n    C.load(1)\n", "`C.load` is", None),
        ("async def f(x):\n    return [y.load(1) for y in x]\n", "`y` is", None),
        ("def f(x):\n    return [y.a.load(1) for y in x]\n", "`y.a` is", None),
        ("def f(x):\n    return lambda y: y.load(1)\n", "`y` is", None),
        ("def f(load):\n    load(1)\n", "`load` is", None),
        ("def f():\n    load(1)\n", "`load` is", None),
        ("def f():\n    y.load(1)\n", "`y` is", None),
    ],
)
def test_what_can_be_annotated(tmp_path: Path, source: str, unknown: str, advice: str | None) -> None:
    """An annotation shows what an object is where Python has a place for one, and has to be there from the start."""
    [entry] = [entry for entry in entries_of(tmp_path, f"{REPO}{source}") if entry.code == "CV010"]
    assert entry.message.endswith(f"it is not known what {unknown}")
    fix, _, annotation = (entry.fix or "").partition("; or ")
    assert "annotat" not in fix
    if advice is None:
        assert annotation == ""
    else:
        assert advice in annotation
        assert annotation.endswith(LATE)


@pytest.mark.parametrize(
    ("source", "is_offered"),
    [
        ("async def f(x):\n    x.load(1)\n", True),
        ("def f(x):\n    x.load(1)\n", True),
        ("@router.get('/')\ndef f(x):\n    x.load(1)\n", True),
        ("def f(x):\n    yield x.load(1)\ny = Depends(f)\n", True),
        ("async def f(x):\n    return [x.load(1) for _ in x]\n", True),
        ("async def f(x):\n    await asyncio.to_thread(x.load, 1)\n", True),
        ("async def f(x):\n    await asyncio.to_thread(partial(x.load, 1))\n", True),
        # Something else calls the function, and would keep it sync.
        ("async def f(x):\n    return asyncio.to_thread(x.load, 1)\n", False),
        ("async def f(x):\n    await asyncio.to_thread(x.load if x else x.a, 1)\n", False),
        ("async def f(x):\n    x.submit(x.load, 1)\n", False),
        ("async def f(x):\n    await x.run_in_executor(None, x.load, 1)\n", False),
        ("async def f(x):\n    map(x.load, x)\n", False),
        ("async def f(x):\n    sorted(x, key=x.load)\n", False),
        ("async def f(x):\n    threading.Thread(target=x.load)\n", False),
        ("async def f(x):\n    partial(x.load, 1)\n", False),
        ("async def f(x):\n    getattr(x, 'load')(1)\n", False),
        # Nothing can await there.
        ("class C:\n    @property\n    def f(self):\n        self.x.load(1)\n", False),
        ("class C:\n    def __init__(self, x):\n        x.load(1)\n", False),
        ("def f(x):\n    yield x.load(1)\n", False),
        ("@contextmanager\ndef f(x):\n    yield x.load(1)\n", False),
        ("async def f(x):\n    return lambda: x.load(1)\n", False),
        ("async def f(x):\n    return any(x.load(1) for _ in x)\n", False),
        ("x = unknown\nx.load(1)\n", False),
        ("class C(Hook):\n    def run(self, x):\n        x.load(1)\n", False),
        # It stays sync with a method that does.
        ("class A:\n    def f(self, x):\n        x.load(1)\nclass C(A, Hook):\n    def f(self, x): ...\n", False),
    ],
)
def test_where_an_annotation_helps(tmp_path: Path, source: str, *, is_offered: bool) -> None:
    """Only where the analysis then writes the ``await``, or replaces the thread."""
    [entry] = [one for one in entries_of(tmp_path / "a", f"import threading\n{REPO}{source}") if one.code == "CV010"]
    assert ("annotate" in (entry.fix or "")) == is_offered
    if is_offered:
        annotated = re.sub(r"(def \w+\((?:self, )?x)\)", r"\1: Repo)", source)
        assert [one for one in entries_of(tmp_path / "c", f"{REPO}{annotated}") if one.code == "CV010"] == []
    # The same for the source that a conversion has left so.
    already = REPO.replace("def", "async def").replace("return", "return await")
    source = re.sub(r"(def \w+\((?:self, )?x)\)", r"\1: Repo)", source)
    for entry in entries_of(tmp_path / "b", f"import threading\n{already}{source}"):
        assert ("annotations" in (entry.fix or "")) == is_offered


@pytest.mark.parametrize("function", ["load", "Repo.load"])
def test_functions_of_modules_have_no_class(tmp_path: Path, function: str) -> None:
    """Annotated with the type of a module, the object is as unknown as before, so the entry does not ask for that."""
    source = REPO if function == "Repo.load" else f"def load(key):\n    return {KWIK}\n"
    [entry] = entries_of(tmp_path / "a", f"{source}def f(x):\n    x.load(1)\n")
    assert ("annotate" in (entry.fix or "")) == (function == "Repo.load")
    [entry] = entries_of(tmp_path / "b", f"import types\n{source}def f(x: types.ModuleType):\n    x.load(1)\n")
    assert f"may be `app.m.{function}`" in entry.message


def test_class_whose_name_is_a_keyword(tmp_path: Path) -> None:
    """The variable gets another name."""
    source = f"{REPO.replace('Repo', 'Import')}def f(x):\n    x[0].load(1)\n"
    [entry] = entries_of(tmp_path, source)
    assert "as in `a_import: Import = x[0]`" in (entry.fix or "")


def test_several_functions_have_no_common_class(tmp_path: Path) -> None:
    """The entry gives no example of an annotation when it names more than one function."""
    other = REPO.replace("Repo", "Other")
    [entry] = entries_of(tmp_path / "a", f"{REPO}{other}def f(x):\n    x.load(1)\n")
    assert (entry.fix or "").endswith(f"or annotate `x` with its class, {LATE}")
    [entry] = entries_of(tmp_path / "c", f"{REPO}{other}def f(x):\n    x[0].load(1)\n")
    variable = "give `x[0]` to a variable that is annotated with its class, and use that in the call"
    assert (entry.fix or "").endswith(f"or {variable}, {LATE}")
    function = "def load(key):\n    return Repo().load(key)\n"
    [entry] = entries_of(tmp_path / "b", f"{REPO}{function}def f(x):\n    x.load(1)\n")
    assert (entry.fix or "").endswith(f"or annotate `x` with its class, {LATE}")


def test_object_of_a_protocol(tmp_path: Path) -> None:
    """It has an annotation, and any class may take the place of the protocol."""
    [entry] = entries_of(tmp_path, f"{PROTOCOL}{REPO}async def f(x: Loads):\n    x.load(1)\n")
    assert entry.message.endswith("it is not known which class takes the place of the protocol `app.m.Loads`")
    assert entry.fix == (
        "if it is, await the call; make the method a coroutine in every class that takes the place of the protocol"
    )


def test_what_to_do_about_a_function_that_is_async_already(tmp_path: Path) -> None:
    """An annotation that came after the conversion changes nothing: it belongs in the source as it was before."""
    how = "make `f` an `async def` function, await the call there, and await what calls `f`"
    source = f"{REPO.replace('def', 'async def').replace('return', 'return await')}def f(x: Repo):\n    x.load(1)\n"
    [entry] = entries_of(tmp_path / "a", source)
    assert entry.message == (
        "`x.load` in `app.m.f` is `app.m.Repo.load`, a coroutine already, and nothing in sight awaits it"
    )
    assert entry.fix == (f"{how}; or put the annotations that show what is called {LATE}")
    # Where no annotation is needed, there is only one thing to do.
    for name in ("self", "super()"):
        [entry] = entries_of(
            tmp_path / name,
            f"{REPO.replace('def', 'async def').replace('return', 'return await')}"
            f"class Own(Repo):\n    def f(self):\n        {name}.load(1)\n",
        )
        assert entry.fix == how
    [entry] = entries_of(tmp_path / "c", f"{BEFORE}def f():\n    load(1)\n")
    assert entry.fix == how


AWAITABLES = "import typing\nfrom collections.abc import Awaitable\n"


@pytest.mark.parametrize(
    ("source", "severity"),
    [
        (f"{BEFORE}def f():\n    load(1)\n", "edit"),
        (
            f"{REPO.replace('def', 'async def').replace('return', 'return await')}def f(x: Repo):\n    x.load(1)\n",
            "edit",
        ),
        # It is not known what is called, or the conversion makes the coroutine and does not see the call.
        (f"{BEFORE}{REPO}def f(x):\n    x.load(1)\n", "review"),
        (f"{REPO.replace('def', 'async def').replace('return', 'return await')}def f(x):\n    x.load(1)\n", "review"),
        # Code that is not in sight may await it: what calls the lambda or the function, or gets it from an ``await``.
        (f"{BEFORE}def f():\n    return made(lambda: load(1))\n", "review"),
        (f"{BEFORE}def f(xs):\n    return made(lambda: [load(x) for x in xs])\n", "review"),
        (f"{AWAITABLES}{BEFORE}def f() -> Awaitable[int]:\n    return load(1)\n", "review"),
        (f"{AWAITABLES}{BEFORE}def f() -> 'typing.Coroutine[None, None, int]':\n    return load(1)\n", "review"),
        (f"{BEFORE}async def f():\n    await made(load(1))\n", "review"),
        (f"{BEFORE}async def f():\n    await made(3, job=load(1))\n", "review"),
        # And here nothing gets it.
        (f"{AWAITABLES}{BEFORE}def f() -> Awaitable[int]:\n    load(1)\n    return made()\n", "edit"),
        (f"{BEFORE}def f() -> int:\n    return load(1)\n", "edit"),
        (f"{BEFORE}async def f():\n    made(load(1))\n", "edit"),
        (f"{BEFORE}async def f():\n    await made(str(load(1)))\n", "edit"),
    ],
)
def test_what_is_lost_for_certain(tmp_path: Path, source: str, severity: str) -> None:
    """A function that is known, and that an earlier conversion made a coroutine function, needs its ``await``."""
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, entry.severity) == ("CV010", severity)


# -- sessions that are not proven to be one -------------------------------------------------------------------


def test_method_of_what_may_be_a_session(tmp_path: Path) -> None:
    """In a function that is converted, a method of a session is reported on an object that is not known."""
    [entry] = entries_of(tmp_path, f"{CONVERTED}return x.execute(1)\n")
    assert (entry.code, line_of(entry)) == ("CV010", "return x.execute(1)")
    assert entry.message == (
        "`x.execute` in `app.m.f` may be `AsyncSession.execute`, a coroutine after the conversion: "
        "it is not known what `x` is"
    )
    assert entry.fix == (
        "if it is, await the call; or annotate `x` with its class, as in `x: Session`, "
        "in the source before it is converted, and convert that; a dry run shows this entry before anything is written"
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("x.scalar(1)", ["x.scalar"]),
        ("x.commit()", ["x.commit"]),
        ("x.flush([x])", []),
        ("x.db.flush([x])", ["x.db.flush"]),
        ("lambda: x.commit()", ["x.commit"]),
        ("def g():\n        x.commit()", ["x.commit"]),
        ("y = getattr(x, 'db')\n    y.commit()", ["y.commit"]),
        ("y = kwargs.pop('db')\n    y.commit()", ["y.commit"]),
        # It is no call of a sync session today, whatever the object is.
        ("x.get('key')", []),
        ("x.get(x)", []),
        # A class is the first argument of a session, and a constant after anything else is a default.
        *((f"x.get(x, {key})", []) for key in ("None", "True", "0", "-1", "'IT'", "f'{x}'", "()", "(0, 'a')")),
        *((f"x.get(x, {key})", []) for key in ("[]", "[0]", "{}", "dict()", "set()", "...")),
        *((f"x.get(x, {key})", ["x.get"]) for key in ("x", "{'id': 1}", "(1, x)", "[x]", "dict(id=1)", "x()", "~x")),
        *((f"x.get(Other, {key})", ["x.get"]) for key in ("'IT'", "0", "None", "()", "ident='IT'", "ident=0")),
        ("x.get_one(Other, 'IT')", ["x.get_one"]),
        ("x.get_one(x, 0)", []),
        ("x.get(ident='IT', entity=Other)", ["x.get"]),
        # Nor does a dictionary take these arguments.
        ("x.get(x, 1, with_for_update=True)", ["x.get"]),
        ("x.get(x, 1, populate_existing=True)", ["x.get"]),
        ("x.get('a', 1, options=x)", []),
        ("x.get(x, float('inf'))", []),
        ("x.get(x, float(x))", ["x.get"]),
        ("x.get(x, ident='IT')", ["x.get"]),
        ("x.get(vendor.Book, 'IT')", ["x.get"]),
        ("x.get(vendor.BOOK, 'IT')", []),
        ("x.get(vendor.book, 'IT')", []),
        ("x.get(type(x), 'IT')", ["x.get"]),
        ("x.get(model, 'IT')", ["x.get"]),
        ("y = Other if x else dict\n    x.get(y, 'IT')", ["x.get"]),
        ("y = Other()\n    x.get(y.__class__, 'IT')", ["x.get"]),
        ("x.get('IT', x)", []),
        ("x.get(*args)", ["x.get"]),
        ("x.flush(None)", []),
        ("x.db.flush(None)", ["x.db.flush"]),
        ("x.db.flush(1, 2)", []),
        ("x.execute(1, None)", ["x.execute"]),
        ("x.commit(1)", []),
        ("x.delete('key')", []),
        ("x.execute('SELECT 1')", []),
        ("x.stream(1)", []),
        ("x.add(1)", []),
        ("y = made() if x else Session(eng)\n    y.commit()", ["y.commit"]),
        # An item is an object that something holds; what is made in place, by a call, may be anything.
        ("x[0].commit()", ["x[0].commit"]),
        ("x['db'].commit()", ["x['db'].commit"]),
        ("x.a['db'].b.commit()", ["x.a['db'].b.commit"]),
        ("y = x['db']\n    y.commit()", ["y.commit"]),
        ("y = x.first()\n    y[0].commit()", ["y[0].commit"]),
        ("y = x.execute(1)\n    y[0].commit()", ["x.execute"]),
        ("x().commit()", []),
        ("x()[0].commit()", []),
        ("(x or None).commit()", []),
        # What is made there has the name of a session, or gives one under such a name.
        ("x().session.commit()", ["x().session.commit"]),
        ("x(1).y().db.flush()", ["x(1).y().db.flush"]),
        ("x()['db'].commit()", ["x()['db'].commit"]),
        ("x.current_session().commit()", ["x.current_session().commit"]),
        ("(x or None).session.commit()", ["(x or None).session.commit"]),
        ("x().a.commit()", []),
        ("x.session().a.commit()", []),
        # What a session gives is no session.
        ("y = x.execute(1)\n    y.scalars(1)", ["x.execute"]),
        ("y = x.scalars(1)\n    for z in y:\n        z.commit()", ["x.scalars"]),
        ("y = x.execute(1).unique()\n    y.commit()", ["x.execute"]),
        ("y = x.get('db')\n    y.commit()", ["y.commit"]),
        ("y = x.connection()\n    y.commit()", ["x.connection", "y.commit"]),
        ("y = x.get('db', None)\n    y.commit()", ["y.commit"]),
        ("y = x.get(x, None)\n    y.commit()", ["y.commit"]),
        ("y = x.get(Other, 1)\n    y.commit()", ["x.get"]),
        # An object that a library may have around the session.
        ("y = vendor.traced(session)\n    y.commit()", ["y.commit"]),
        ("y = vendor.traced(session)\n    y.a.commit()", []),
        ("y = vendor.traced(session)\n    y.go()", []),
        # Objects that are known.
        ("y = MagicMock()\n    y.a.commit()", []),
        ("y = MagicMock()\n    y.return_value.get(Other, 1)", []),
        ("y = Below()\n    y.commit()", []),
        # Those whose class has no such method are not what is called.
        ("y = lambda: 1\n    y.commit()", ["y.commit"]),
        ("y = {}\n    y.close()", []),
        ("y = {}\n    y.commit()", ["y.commit"]),
        ("kwargs.close()", []),
        ("kwargs.commit()", ["kwargs.commit"]),
        ("y = Other()\n    y.close()", []),
        ("y = Other()\n    y.commit()", ["y.commit"]),
        ("db = (z for z in x)\n    db.close()", []),
        ("y = Owner()\n    y.commit()", []),
        ("asyncio.commit()", []),
        ("functools.commit()", []),
        ("sqlalchemy.commit()", []),
        ("wrap.commit()", []),
        ("y = made()\n    y.commit()", []),
        ("y = made()\n    y.db.commit()", []),
        ("y = made() if x else sqlalchemy.create_engine('x')\n    y.commit()", []),
        ("db = open('f')\n    db.close()", []),
        ("with open('f') as db:\n        db.close()", []),
        ("commit()", []),
        ("other.commit()", []),
        ("y = None\n    y.commit()", ["y.commit"]),
        ("asyncio.run(x.commit())", []),
    ],
)
def test_methods_of_sessions(tmp_path: Path, body: str, expected: list[str]) -> None:
    """The object is a name or an attribute of one, and nothing shows that it is no session."""
    imports = "import vendor\nfrom unittest.mock import MagicMock\nfrom app import other\nclass Other: ...\n"
    imports += "class Below(Hook): ...\nclass Owner:\n    commit = made()\n"
    parameters = "x, model: type[Other], session: Session, *args, **kwargs"
    function = f"def f({parameters}):\n    {KWIK}\n    "
    assert subjects(entries_of(tmp_path / "a", f"{imports}{function}{body}\n", other="")) == expected
    # The same in a function that is ``async def`` already.
    already = f"async def f({parameters}):\n    {body}\n"
    assert subjects(entries_of(tmp_path / "b", f"{imports}{already}", other="")) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Many objects have these two methods: the name says which are sessions.
        ("x.close()", []),
        ("x.flush()", []),
        ("x.client.close()", []),
        ("x[0].close()", []),
        ("x.session.close()", ["x.session.close"]),
        ("x.db_session.flush()", ["x.db_session.flush"]),
        ("x._sess.close()", ["x._sess.close"]),
        ("x.DB.flush()", ["x.DB.flush"]),
        ("x['db'].close()", ["x['db'].close"]),
        ("x.session[0].close()", []),
        ("x.session.client.close()", []),
        ("x.sessions.close()", []),
        ("asyncio.to_thread(x.close)", []),
        ("asyncio.to_thread(x.db.close)", ["x.db.close"]),
        # So does what else the function does with the object.
        ("x.commit()\n    x.close()", ["x.commit", "x.close"]),
        ("x.add(1)\n    x.flush()", ["x.flush"]),
        ("x.close()\n    x.s.add(1)\n    x.s.flush()", ["x.s.flush"]),
        ("x[0].add(1)\n    x[0].flush()\n    x[1].flush()", ["x[0].flush"]),
        ("x.flush()\n    x.close()", []),
        ("x.write(1)\n    x.flush()", []),
        ("x.get('a')\n    x.close()", []),
        ("def g():\n        x.add(1)\n    x.flush()", []),
        # The arguments show a method of another class of the project.
        ("x.dump()\n    x.close(1)", ["x.close"]),
    ],
)
def test_methods_of_sessions_that_other_objects_have(tmp_path: Path, body: str, expected: list[str]) -> None:
    """To close or to flush something is a call of a session when its name or the code around it says so."""
    shelf = SHELF.replace("fetch", "close")
    assert subjects(entries_of(tmp_path, f"{shelf}async def f(x):\n    {body}\n")) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # The name says which class it is.
        ("x.close()", []),
        ("x.flush()", []),
        ("x.works.close()", []),
        ("x.db.close()", []),
        ("x.unit_of_work.close()", ["x.unit_of_work.close"]),
        ("x._unit_of_work.flush()", ["x._unit_of_work.flush"]),
        ("x['my_unitofwork'].close()", ["x['my_unitofwork'].close"]),
        # So does another method of the class, with arguments that it takes.
        ("x.track(1)\n    x.close()", ["x.close"]),
        ("x.a.track(1)\n    x.a.flush()", ["x.a.flush"]),
        ("x.track()\n    x.close()", []),
        ("x.a.track(1)\n    x.close()", []),
        ("x.write(1)\n    x.close()", []),
        ("x.flush()\n    x.close()", []),
        ("def g():\n        x.track(1)\n    x.close()", []),
        # And arguments, which the methods of files and clients do not take.
        ("x.flush([x])", ["x.flush"]),
        ("x.flush(1, 2)", []),
        ("close = x.close\n    close()", []),
    ],
)
def test_objects_of_the_project_that_are_closed(tmp_path: Path, body: str, expected: list[str]) -> None:
    """A class whose ``close`` becomes a coroutine says nothing of the files and clients that others close."""
    unit = (
        f"class UnitOfWork:\n    def close(self):\n        {KWIK}\n    def flush(self, objects=()):\n        {KWIK}\n"
        "    def track(self, one): ...\n"
    )
    assert subjects(entries_of(tmp_path, f"{unit}def f(x):\n    {body}\n")) == expected


def test_function_of_a_module_that_closes(tmp_path: Path) -> None:
    """It is called by its name, or on what has the name of the module."""
    source = "from vendor import *\ndef f(x):\n    close()\n    x.close()\n    x.other.close()\n"
    entries = entries_of(tmp_path, source, other=f"def close():\n    return {KWIK}\n")
    assert subjects(entries) == ["close", "x.other.close"]


def test_sessions_of_the_project_that_are_closed(tmp_path: Path) -> None:
    """The class of a session of the project says no more of an object that is closed than the one of SQLAlchemy."""
    own = "from sqlalchemy.ext.asyncio import AsyncSession\nclass Own(AsyncSession):\n"
    own += f"    async def close(self):\n        await {KWIK}\n"
    body = "x.close()\n    x.db.close()\n    x.a.add(1)\n    x.a.close()\n"
    entries = entries_of(tmp_path, f"{own}def f(x):\n    {body}")
    assert subjects(entries) == ["x.db.close", "x.a.close"]
    assert all("may be `app.m.Own.close`, a coroutine" in entry.message for entry in entries)


def test_methods_of_what_the_project_defines(tmp_path: Path) -> None:
    """A class is no session, also in a module that has the name of what holds one."""
    source = f"from app.context import Helper\n{CONVERTED}Helper.commit()\n"
    assert entries_of(tmp_path, source, context="class Helper(Hook): ...\n") == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # It stays ``def``, and nothing says that it runs with an async session.
        (f"{F}x.commit()\n", []),
        ("async def f(x):\n    x.commit()\n", ["x.commit"]),
        ("async def f(x):\n    def g():\n        x.commit()\n", ["x.commit"]),
        ("async def f(x):\n    await x.commit()\n", []),
        ("class A:\n    x = made()\n    x.session.commit()\n", []),
        ("async def f(x):\n    class A:\n        x.commit()\n", ["x.commit"]),
        # A decorator has a variant of its wrapper for sync code.
        (
            (
                "def deco(fn):\n    async def outer(x):\n        await x.commit()\n"
                "    def inner(x):\n        x.commit()\n"
                f"    return outer if asyncio.iscoroutinefunction(fn) else inner\n{ROUTE}deco(unknown)\n"
            ),
            [],
        ),
        # The event loop runs it, although nothing converts it, unless a caller gives it a sync session.
        (f"{F}x.commit()\n{ROUTE}f(unknown)\n", ["x.commit"]),
        (f"{F}x.commit()\n{ROUTE}f(unknown)\n    f(Session(eng))\n", []),
        (f"def f():\n    def g(x):\n        x.commit()\n    return g\n{ROUTE}f()\n", ["x.commit"]),
        # SQLAlchemy gives the sync session to what it runs.
        ("async def f(session: Session):\n    await session.run_sync(lambda s: s.commit())\n", []),
        (
            "async def f(session: Session):\n    def g(s):\n        s.commit()\n    await session.run_sync(g)\n",
            [],
        ),
        (f"def f():\n    {KWIK}\n    @event.listens_for(Session, 'x')\n    def g(s):\n        s.execute(1)\n", []),
        # A task that is not converted, and code that the configuration keeps, have sync sessions.
        ("from celery import shared_task\n@shared_task\ndef f():\n    async def g(x):\n        x.commit()\n", []),
    ],
)
def test_methods_of_sessions_elsewhere(tmp_path: Path, source: str, expected: list[str]) -> None:
    """What may be a session counts in code that the event loop runs."""
    kept = "async def f(x):\n    x.commit()\n"
    entries = entries_of(tmp_path, f"import sqlalchemy.event\n{source}", kept=kept)
    assert subjects([entry for entry in entries if entry.code == "CV010"]) == expected


@pytest.mark.parametrize(
    ("parameter", "receiver", "is_reported"),
    [
        ("x: 'fastapi.Request'", "x.state.db", True),
        ("x: 'fastapi.Request'", "x.app.state.db", True),
        ("x: 'fastapi.Request'", "x.state", False),
        ("x: 'fastapi.Request'", "x.headers", False),
        ("x: 'fastapi.Request'", "x", False),
        ("x: 'strawberry.Info'", "x.context.db", True),
        ("x: 'orm.scoped_session'", "x", True),
        ("x: 'sqlmodel.Session'", "x", True),
        ("x: 'requests.Session'", "x", False),
        ("x: 'Executor'", "x", True),
        ("x: 'Open'", "x", True),
        ("x: 'Hook'", "x", False),
        ("x: 'strawberry.context.Info'", "x", False),
    ],
)
def test_annotations_of_what_may_be_a_session(
    tmp_path: Path, parameter: str, receiver: str, *, is_reported: bool
) -> None:
    """What the application puts in an object of a library may be a session, and so may an object of a protocol."""
    source = (
        "import fastapi, requests, sqlmodel, strawberry\nfrom sqlalchemy import orm\nfrom typing import Protocol\n"
        "class Executor(Protocol):\n    def commit(self): ...\nclass Open(bases()): ...\n"
        f"def f({parameter}):\n    {KWIK}\n    {receiver}.commit()\n"
    )
    assert subjects(entries_of(tmp_path, source)) == [f"{receiver}.commit"] * is_reported


def test_a_call_that_may_be_either(tmp_path: Path) -> None:
    """One entry names a method of the project and one of a session."""
    source = f"class Shelf:\n    def merge(self, key):\n        return {KWIK}\n{CONVERTED}x.merge(x)\n"
    [entry] = entries_of(tmp_path, source)
    assert "may be `app.m.Shelf.merge` or `AsyncSession.merge`, coroutines after the conversion:" in entry.message


STORE = (
    "from kwik.auth import AuthSessionStore\nclass Mine(AuthSessionStore):\n    def __init__(self, session):\n"
    "        self.db = session\n    def get(self, session_id):\n        return self.db.get(Session, session_id)\n"
    "def make_store(session):\n    return Mine(session)\n"
)


@pytest.mark.parametrize(
    "source",
    [
        # Awaited, run by something else, or on a session that stays sync.
        "def f(session: Session):\n    session.commit()\nx = Depends(f)\n",
        f"def f(x):\n    {KWIK}\n    s = Session(sqlalchemy.create_engine('x'))\n    s.commit()\n",
        # The parameter of the constructor of a store is a session, and only the analysis knows.
        f"{STORE}from kwik import Kwik\napp = Kwik(auth_session_store_factory=make_store)\n",
        # The callers alone show that the object is a session: the analysis reports it.
        f"def low(db):\n    {KWIK}\n    db.commit()\ndef f(session: Session):\n    low(session)\nx = Depends(f)\n",
    ],
)
def test_a_session_that_is_known(tmp_path: Path, source: str) -> None:
    """A call that the resolver or the analysis explains has no entry here."""
    assert entries_of(tmp_path, source) == []


def test_functions_that_a_file_of_the_project_adds(tmp_path: Path) -> None:
    """The parameters of a coroutine that the configuration adds to the table are not known: any call may be one."""
    write(tmp_path / "extra.toml", symbol_row("acme.crud.Rows.fetch", kind="method"))
    config = '[tool.kwik-migrate]\nmanifest_overlays = ["extra.toml"]\n'
    files = {"pyproject.toml": config, "src/app/m.py": "def f(x):\n    x.fetch(1, 2)\n    x.find(1)\n"}
    analysis = analyse_(tmp_path, project(tmp_path, files))
    [entry] = report(analysis, analysis.facts.config)
    assert "may be `acme.crud.Rows.fetch`, a coroutine" in entry.message


def test_tests_and_fixtures(tmp_path: Path) -> None:
    """A test gets what the fixture of the name gives; a fixture is never called by its own name."""
    conftest = (
        "import pytest\nfrom fastapi.testclient import TestClient\nfrom kwik.crud import crud_users\n"
        "@pytest.fixture\ndef web():\n    with TestClient(None) as c:\n        yield c\n"
        "@pytest.fixture\ndef data():\n    return TestClient.data()\n"
        "@pytest.fixture\ndef open_one(session, key):\n    return key\n"
        f"@pytest.fixture\ndef fetch(session):\n    {KWIK}\n    return lambda key: key\n"
        f"@pytest.fixture\ndef load(session):\n    {KWIK}\n    return session.info\n"
        "thing = pytest.fixture(TestClient)\n"
    )
    tests = (
        "from kwik.crud import crud_users\ndef test_a(web, data, open_one, fetch, load, thing, other):\n"
        f"    {KWIK}\n    web.fetch(1)\n    data.fetch(1)\n    web.commit()\n    data.commit()\n"
        "    open_one.fetch(1)\n    open_one.commit()\n    fetch(1)\n    load(1)\n    thing.close()\n"
        "    thing.commit()\n    both = thing or {}\n    both.commit()\n    other.commit()\n    other.close()\n"
    )
    files = {
        "src/app/m.py": f"from kwik.crud import crud_users\n{SHELF}",
        "tests/conftest.py": conftest,
        "tests/test_m.py": tests,
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    entries = report(analysis, analysis.facts.config)
    assert subjects(entries) == [
        *("open_one.fetch", "open_one.commit"),
        *("thing.close", "thing.commit", "both.commit", "other.commit", "other.close"),
    ]


@pytest.mark.parametrize(("deeper", "expected"), [("made()", []), ("Own()", ["thing.fetch"])])
def test_fixture_of_kwik_and_another_of_its_name(tmp_path: Path, deeper: str, expected: list[str]) -> None:
    """For some tests it is an object of kwik, and for others that of a library, or one that has the method."""
    fixtures = (
        "import pytest\nfrom kwik.testing.fixtures import regular_user as thing\n"
        "@pytest.fixture\ndef shown(thing):\n    return thing.fetch(1)\n"
    )
    own = "import pytest\nfrom vendor import made\nclass Own:\n    def fetch(self, key): ...\n"
    files = {
        "src/app/m.py": f"from kwik.crud import crud_users\n{SHELF}",
        "tests/conftest.py": fixtures,
        "tests/test_m.py": "def test_a(shown): ...\n",
        "tests/deep/conftest.py": f"{own}@pytest.fixture\ndef thing():\n    return {deeper}\n",
        "tests/deep/test_d.py": "def test_d(shown): ...\n",
    }
    analysis = analyse_(tmp_path, project(tmp_path, files))
    assert subjects(report(analysis, analysis.facts.config)) == expected


def test_function_that_the_graph_of_the_fixtures_finds(tmp_path: Path) -> None:
    """A call that it explains is known, also when what it leads to stays sync."""
    files = {
        "src/app/m.py": f"from kwik.crud import crud_users\n{SHELF}",
        "tests/conftest.py": (
            "import pytest\ndef plain(key): ...\n@pytest.fixture\ndef fetch(web):\n    return web.plain\n"
        ),
        "tests/test_m.py": "def test_a(fetch):\n    fetch(1)\n",
    }
    symbols = project(tmp_path, files)
    analysis = analyse_(tmp_path, symbols)
    assert subjects(report(analysis, analysis.facts.config)) == ["fetch"]
    facts, call = analysis.facts, last_call(symbols.functions["tests.test_m.test_a"].node.body)
    fixtures = replace(facts.fixtures, calls={call: "tests.conftest.plain"})
    analysis = analyse(symbols, facts.roots, facts.config, facts.manifest, fixtures)
    assert report(analysis, analysis.facts.config) == []


def test_what_tests_pass_to_the_application(tmp_path: Path) -> None:
    """A test that passes an object of its own does not say what the application passes."""
    source = f"def service(x):\n    {KWIK}\n    x.fetch(1)\n    x.commit()\n"
    tests = "from app.m import service\nfrom unittest.mock import Mock\ndef test_a():\n    service(Mock())\n"
    files = {"src/app/m.py": f"from kwik.crud import crud_users\n{SHELF}{source}", "tests/test_m.py": tests}
    analysis = analyse_(tmp_path / "a", project(tmp_path / "a", files))
    assert subjects(report(analysis, analysis.facts.config)) == ["x.fetch", "x.commit"]
    files["src/app/other.py"] = "import vendor\nfrom app.m import service\ndef f():\n    service(vendor.made())\n"
    analysis = analyse_(tmp_path / "b", project(tmp_path / "b", files))
    assert report(analysis, analysis.facts.config) == []


@pytest.mark.parametrize("use", ["TABLE = [go, A]", "def test_a(x):\n    x.go(x)"])
def test_tests_are_no_other_callers_of_the_application(tmp_path: Path, use: str) -> None:
    """What a test does with a function says nothing of who else calls it."""
    source = f"{SHELF}{HOLDER}def go(y):\n    y.fetch(1)\ndef f():\n    go(vendor.made()), A(vendor.made())\n"
    source = f"import vendor\nfrom kwik.crud import crud_users\n{source}"
    files = {"src/app/m.py": source, "tests/test_m.py": f"from app.m import A, go\n{use}\n"}
    analysis = analyse_(tmp_path, project(tmp_path, files))
    assert [entry for entry in report(analysis, analysis.facts.config) if entry.code == "CV010"] == []


def test_kwik_itself(tmp_path: Path) -> None:
    """The definitions of the project count and not those of the API table."""
    crud = "class AutoCRUD:\n    def get(self, key):\n        return self.make(key)\n    def make(self, key): ...\n"
    files = {"src/kwik/crud/autocrud.py": crud, "src/kwik/m.py": "def f(x):\n    x.get(entity_id=1, context=x)\n"}
    analysis = analyse_(tmp_path / "a", project(tmp_path / "a", files))
    assert report(analysis, analysis.facts.config) == []
    # What is new in 2.0 is its own code, and no sign of a conversion.
    use = "from kwik.concurrency import run_blocking\nasync def go(x):\n    await run_blocking(x)\n"
    use += "def f(x):\n    print(go(x))\n"
    files = {"src/kwik/concurrency.py": "async def run_blocking(x): ...\n", "src/kwik/m.py": use}
    analysis = analyse_(tmp_path / "b", project(tmp_path / "b", files))
    assert report(analysis, analysis.facts.config) == []


# -- places that cannot await ---------------------------------------------------------------------------------


BOOKS = "from kwik.crud import AutoCRUD\nclass Books(AutoCRUD):\n    def get(self, **_): ...\n"
IN_CLASS = "class K{}:\n    {}def x(self, *args):\n        return load()\n"


@pytest.mark.parametrize(
    ("source", "holder", "what", "fix"),
    [
        (
            IN_CLASS.format("", "").replace("x(", "__init__("),
            "K.__init__",
            "a special method that Python calls without awaiting it",
            "await it before, and give the object what it needs",
        ),
        (
            IN_CLASS.format("", "@property\n    "),
            "K.x",
            "a property",
            "make it a method that is a coroutine, or load what it needs before it is read",
        ),
        (
            IN_CLASS.format("(BaseModel)", "@field_validator('x')\n    "),
            "K.x",
            "a function that Pydantic calls",
            "check it in the route or in a dependency, where it can be awaited",
        ),
        (
            "@event.listens_for(Session, 'x')\ndef on(s):\n    load()\n",
            "on",
            "an event handler of SQLAlchemy",
            "call a sync version of it, and give that what the handler is given, `s`",
        ),
        (
            "from sqlalchemy.ext.compiler import compiles\n@compiles(Hook)\ndef f(*args):\n    return load()\n",
            "f",
            "a function that SQLAlchemy calls",
            "await it before, or read it with SQL on what SQLAlchemy gives the function",
        ),
        (
            "@functools.lru_cache\ndef f():\n    return load()\n",
            "f",
            "a function whose result a cache keeps",
            "keep the result and not the coroutine, which can only be awaited once",
        ),
        (
            "@contextmanager\ndef f():\n    yield load()\n",
            "f",
            "a generator that is neither a dependency nor a fixture",
            "make it an `@asynccontextmanager`, which `async with` enters",
        ),
        (
            "def f():\n    yield load()\n",
            "f",
            "a generator that is neither a dependency nor a fixture",
            "make it an async generator, which `async for` reads, or return a list",
        ),
        (
            "def dep():\n    yield from load()\nx = Depends(dep)\n",
            "dep",
            "a generator with `yield from` or a returned value, which an async one cannot have",
            "write it with `async for` in the place of `yield from`, and without a returned value",
        ),
        (
            "def key(x):\n    return load()\ndef f(xs):\n    return sorted(xs, key=key)\n",
            "key",
            "a callback that is called without being awaited",
            "await what it needs before, and give the callback the results",
        ),
        (
            "def work(s):\n    load()\nasync def f(session: Session):\n    await session.run_sync(work)\n",
            "work",
            "a function run by `run_sync`",
            "use the sync session that `run_sync` gives it, or await it before or after `run_sync`",
        ),
        *(
            (
                f"from kwik.bridge import call_sync\ndef work(x):\n    load()\n{ROUTE}call_sync(session, {given})\n",
                "work",
                "a function run by the bridge of kwik",
                "give it to `kwik.bridge.wait`, which runs it and returns its result",
            )
            for given in ("work, 1", "partial(work, 1)")
        ),
        (
            (
                "def deco(f):\n    async def outer():\n        load()\n    def inner():\n        load()\n"
                "    return outer if made() else inner\n"
            ),
            "deco.<locals>.inner",
            "a sync variant of a function that is also defined as async",
            "keep a sync version of what it needs, or take the variant out when nothing uses it any more",
        ),
    ],
)
def test_function_that_cannot_await(tmp_path: Path, source: str, holder: str, what: str, fix: str) -> None:
    """The entry is at the use, and says what the function around it is."""
    [entry] = entries_of(tmp_path, LOAD + source)
    assert (entry.code, entry.severity, entry.family, entry.fix) == ("CV030", "edit", "conversion", fix)
    assert "load()" in line_of(entry)
    assert entry.message == f"`app.m.{holder}` uses `app.m.load` and cannot await it: it is {what}"


@pytest.mark.parametrize(
    ("source", "message", "fix"),
    [
        (
            "def f():\n    return lambda: load()\n",
            "`app.m.f` uses `app.m.load` in a lambda, which cannot await",
            "make the lambda an `async def` function, and await what calls it",
        ),
        *(
            (
                f"def f(xs):\n    return {call}\n",
                "`app.m.f` uses `app.m.load` in a lambda, which cannot await",
                "await what it needs before, and give the callback the results",
            )
            for call in ("sorted(xs, key=lambda x: load())", "made(lambda: load())", "xs.sort(key=lambda x: load())")
        ),
        *(
            (
                f"from kwik.database import after_commit\ndef f(go):\n    return {call}\n",
                "`app.m.f` uses `app.m.load` in a lambda, which cannot await",
                "make the lambda an `async def` function, and await what calls it",
            )
            for call in (
                "f(lambda: load())",
                "go(lambda: load())",
                "Depends(lambda: load())",
                "[lambda: load()]",
            )
        ),
        (
            "def f():\n    return made(load() for _ in made())\n",
            "`app.m.f` uses `app.m.load` in a generator expression, which would become an async one",
            "use a list comprehension, which can await in an `async def` function",
        ),
        (
            "from typing import Annotated\ndef f(x: Annotated[int, load()]): ...\n",
            "`app.m` uses `app.m.load` in an annotation or type alias, which cannot await",
            "take the call out of the annotation",
        ),
        (
            "async def f(session: Session):\n    await session.run_sync(lambda s: load())\n",
            "`app.m.f` uses `app.m.load` in a function run by `run_sync`, which cannot await",
            "await it before or after `run_sync`",
        ),
        (
            f"{BOOKS}x = map(Books().get, 'ab')\n",
            "`app.m` gives `app.m.Books.get`, which is a coroutine, to what calls it without awaiting it",
            "call it in a loop of your own, and await each call, in an `async def` function",
        ),
        (
            f"{BOOKS}async def f(session: Session):\n    await session.run_sync(Books().get)\n",
            "`app.m.f` gives `app.m.Books.get`, which is a coroutine, to `run_sync`, which does not await it",
            "await it before or after `run_sync`",
        ),
        (
            f"engine = create_engine('x')\n{ROUTE}create_session(engine).flush()\n    META.create_all(engine)\n",
            "`app.m.route` uses `create_all`: it needs a sync engine, connection or session, and gets an async one",
            "call it through `run_sync`: `await connection.run_sync(...)`, or `await session.run_sync(...)`",
        ),
        (
            (
                "engine = create_engine('x')\n@contextmanager\ndef work():\n"
                f"    with create_session(engine) as s:\n        yield s\n{ROUTE}with work() as s:\n        s.flush()\n"
            ),
            (
                "`app.m.work` stays sync: it is a context manager that makes a sync session, "
                "which async code would have to be able to await"
            ),
            "make it an `@asynccontextmanager`, or use `kwik.database.async_session_scope`",
        ),
        (
            (
                "class K:\n    def __init__(self, engine):\n        self.s = create_session(engine)\n"
                f"engine = create_engine('x')\n{ROUTE}K(engine).s.flush()\n    create_session(engine).flush()\n"
            ),
            (
                "`app.m.K.__init__` uses `kwik.database.create_session`: "
                "it makes a session that `app.m.route` uses, in a function that stays sync"
            ),
            "make it in the code that uses it, and give it to this code",
        ),
        (
            (
                "def rows():\n    yield load()\nx = Depends(rows)\n"
                "class K:\n    def __len__(self):\n        return len(rows())\n"
            ),
            (
                "`app.m.K.__len__` uses `app.m.rows`: "
                "it becomes an async generator, which only `async for` or FastAPI can read"
            ),
            "await it before, and give the object what it needs",
        ),
    ],
)
def test_place_that_cannot_await(tmp_path: Path, source: str, message: str, fix: str) -> None:
    """The entry says what is used, why it cannot be awaited there, and what to do."""
    [entry] = entries_of(tmp_path, LOAD + source)
    assert (entry.message, entry.fix) == (message, fix)
    assert (entry.code, entry.severity, entry.family) == ("CV030", "edit", "conversion")


def test_name_that_nothing_binds(tmp_path: Path) -> None:
    """It may be any function, also one in a table that has an entry: that is about what is called from the table."""
    source = "from vendor import *\ndef f():\n    load()\n"
    assert subjects(entries_of(tmp_path, source, other=f"{LOAD}TABLE = [load]\n")) == ["load"]


def test_lambda_with_several_calls(tmp_path: Path) -> None:
    """It has one entry for all of them, since it is made one function; another lambda has its own."""
    calls = "lambda: (load(), more(), load()), lambda: load()"
    source = f"{LOAD}{LOAD.replace('load', 'more')}def f():\n    return made({calls})\n"
    first, second = entries_of(tmp_path, source)
    assert first.message == "`app.m.f` uses `app.m.load` and `app.m.more` in a lambda, which cannot await"
    assert second.message == "`app.m.f` uses `app.m.load` in a lambda, which cannot await"
    assert first.fix == second.fix


def test_lambda_that_is_registered(tmp_path: Path) -> None:
    """It has one entry to review, unless a call in it has one, which says what the lambda has to become."""
    lines = (
        "router.add_api_route('/', lambda: made())\n" * 2 + "router.add_api_route(\n    '/',\n    lambda: load(),\n)\n"
    )
    other, *entries = entries_of(tmp_path, f"{LOAD}any(load() for _ in 'ab')\n{lines}")
    assert other.code == "CV034"
    assert [(entry.code, entry.severity) for entry in entries] == [("CV011", "review")] * 2 + [("CV030", "edit")]
    assert [line_of(entry) for entry in entries][1:] == ["router.add_api_route('/', lambda: made())", "lambda: load(),"]
    assert entries[0].message == "route handler: registers a lambda"


def test_session_in_a_context_manager_that_only_callers_show(tmp_path: Path) -> None:
    """An annotation would not help: the function could still not await."""
    source = (
        f"@contextmanager\ndef work(db):\n    db.commit()\n    yield 1\n{ROUTE}with work(session):\n        load()\n"
    )
    entries = entries_of(tmp_path, LOAD + source)
    assert {entry.fix for entry in entries} == {"make it an `@asynccontextmanager`, which `async with` enters"}


def test_what_the_analysis_reports(tmp_path: Path) -> None:
    """What has an entry already, or is covered by that of another place, gets none here."""
    source = f"{LOAD}def make():\n    return made(load)\nclass H(Hook):\n    def run(self):\n        load()\nload()\n"
    assert entries_of(tmp_path, source) == []


@pytest.mark.parametrize(
    ("expression", "reader", "targets"),
    [
        ("any(load() for _ in xs)", "any", "`app.m.load`"),
        ("','.join(load() for _ in xs)", "str.join", "`app.m.load`"),
        ("dict((load(), other()) for _ in xs)", "dict", "`app.m.load` and `app.m.other`"),
        ("sum(load() + load() for x in xs if load())", "sum", "`app.m.load`"),
        ("any(any(load() for _ in x) for x in xs)", "any", "`app.m.load`"),
    ],
)
def test_generator_expression(tmp_path: Path, expression: str, reader: str, targets: str) -> None:
    """There is one entry for the expression, whatever it uses, and it says what reads it."""
    source = f"{LOAD}def other():\n    return load()\ndef f(xs):\n    return (\n        {expression}\n    )\n"
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, entry.severity, entry.family) == ("CV034", "edit", "conversion")
    assert line_of(entry) == expression
    assert entry.message == (
        f"`app.m.f` uses {targets} in a generator expression that `{reader}` reads, which cannot read an async one"
    )
    assert entry.fix == f"give `{reader}` a list comprehension, which can await in an `async def` function"


def test_two_generator_expressions(tmp_path: Path) -> None:
    """Each of them has an entry; one that something else reads is a place that cannot await."""
    first = "def f(xs):\n    return any(load() for _ in xs) or all(\n        "
    source = f"{first}load() for _ in xs), made(load() for _ in xs)\n"
    entries = entries_of(tmp_path, LOAD + source)
    assert [(entry.code, line_of(entry).split("(")[0]) for entry in entries] == [
        ("CV034", "return any"),
        ("CV030", "load"),
        ("CV034", "load"),
    ]


# -- the session of an object ---------------------------------------------------------------------------------


OBJECTS = (
    "import sqlalchemy.orm, vendor\nfrom sqlalchemy import inspect\nfrom sqlalchemy.orm import object_session\n"
    "from sqlalchemy.ext.asyncio import AsyncSession, async_object_session\nclass Own(Session): ...\n"
)
SYNC_INSIDE = "gives the sync session inside the async one, which can only be used in `run_sync`"


def test_session_of_an_object(tmp_path: Path) -> None:
    """The entry is at the call, and says what to use instead."""
    [entry] = entries_of(tmp_path, f"{OBJECTS}{ROUTE}return object_session(ctx).info\n")
    assert (entry.code, entry.severity, entry.family) == ("CV035", "edit", "conversion")
    assert line_of(entry) == "return object_session(ctx).info"
    assert entry.message == f"`object_session(ctx)` in `app.m.route` {SYNC_INSIDE}"
    assert entry.fix == (
        "use `sqlalchemy.ext.asyncio.async_object_session` and await its methods, or take the session as a parameter"
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("sqlalchemy.orm.object_session(x)", ["sqlalchemy.orm.object_session(x)"]),
        ("Session.object_session(x)", ["Session.object_session(x)"]),
        ("Own.object_session(x)", ["Own.object_session(x)"]),
        ("AsyncSession.object_session(x)", ["AsyncSession.object_session(x)"]),
        ("session.object_session(x)", ["session.object_session(x)"]),
        ("x.object_session(x)", ["x.object_session(x)"]),
        ("inspect(x).session", ["inspect(x).session"]),
        ("inspect(x).async_session", ["inspect(x).async_session"]),
        ("sqlalchemy.inspect(x).session.flush()", ["sqlalchemy.inspect(x).session"]),
        ("s = inspect(x)\n    s.session", ["s.session"]),
        ("s = None\n    if x:\n        s = inspect(x)\n    s.session", ["s.session"]),
        ("s = inspect(x) if x else x\n    s.session", ["s.session"]),
        ("(s := inspect(x)).session", ["(s := inspect(x)).session"]),
        ("[inspect(y).session for y in x]", ["inspect(y).session"]),
        ("lambda: object_session(x)", ["object_session(x)"]),
        ("s = object_session(x)\n    s.scalar(1)", ["object_session(x)"]),
        ("s = inspect(x).session\n    s.scalar(1)", ["inspect(x).session"]),
        # One state has one session, however often it is read.
        ("s = inspect(x)\n    s.session and s.session.flush()", ["s.session"]),
        ("s = inspect(x)\n    s.session\n    s.session.flush()\n    return s.session", ["s.session"]),
        ("s = inspect(x)\n    def g():\n        s.session\n    s.session", ["s.session"]),
        ("s = inspect(x)\n    s.session\n    s.async_session", ["s.session", "s.async_session"]),
        (
            "s, t = inspect(x), 1\n    u = inspect(x)\n    u.session\n    inspect(x).session",
            ["u.session", "inspect(x).session"],
        ),
        ("inspect(x).session, inspect(x).session", ["inspect(x).session"] * 2),
        ("object_session(x), object_session(x)", ["object_session(x)"] * 2),
        # What is right in 2.0, and other things with these names.
        ("async_object_session(x)", []),
        ("vendor.object_session(x)", []),
        ("wrap.object_session(x)", []),
        ("Other().object_session(x)", []),
        ("vendor.inspect(x).session", []),
        ("inspect(x).attrs", []),
        ("inspect(x)", []),
        ("x.session", []),
        ("made(x).session", []),
        ("await session.run_sync(lambda s: object_session(x).flush())", []),
        ("await session.run_sync(lambda s: inspect(x).session.flush())", []),
    ],
)
def test_ways_to_the_session_of_an_object(tmp_path: Path, body: str, expected: list[str]) -> None:
    """The function, the method of a session, and the attributes of the state of an object, also in a variable."""
    other = "class Other:\n    def object_session(self, x): ...\n"
    source = f"{OBJECTS}{other}@router.get('/')\nasync def route(session: Session, x):\n    {body}\n"
    entries = entries_of(tmp_path, source)
    assert subjects(entries, "CV035") == expected
    assert all(
        ("whose methods have to be awaited" in entry.message) == (".async_session" in entry.message)
        for entry in entries
    )


HOOK = "class H(Hook):\n    def run(self, x):\n        return self.go(x)\n"


@pytest.mark.parametrize(
    ("source", "is_reported"),
    [
        ("class Row:\n    @property\n    def x(self):\n        return object_session(self)\n", True),
        ("class Row:\n    x = property(lambda self: object_session(self))\n", True),
        ("def f(x):\n    return object_session(x)\n", True),
        (
            f"{HOOK}    def go(self, x):\n        object_session(x)\n",
            True,
        ),
        # SQLAlchemy gives these the sync session.
        ("@event.listens_for(Session, 'x')\ndef on(x):\n    object_session(x)\n", False),
        ("def f(x):\n    object_session(x)\nasync def g(session: Session):\n    await session.run_sync(f)\n", False),
        ("def f(s, x):\n    object_session(x)\ndef g():\n    f(Session(eng), 1)\n", False),
        ("def f(c: sqlalchemy.Connection, x):\n    object_session(x)\n", False),
        ("from celery import shared_task\n@shared_task\ndef f(x):\n    object_session(x)\n", False),
        ("def f(x: 'object_session(x)'): ...\n", False),
    ],
)
def test_where_the_session_of_an_object_is_async(tmp_path: Path, source: str, *, is_reported: bool) -> None:
    """Code that may run in the event loop is reported, and code that has a sync session for certain is not."""
    entries = entries_of(tmp_path, OBJECTS + source)
    assert subjects(entries, "CV035") == ["object_session(self)" if "self)" in source[:99] else "object_session(x)"] * (
        is_reported
    )


@pytest.mark.parametrize("taken", ["object_session(x)", "inspect(x).session", "inspect(x).async_session"])
def test_session_of_an_object_is_one_finding(tmp_path: Path, taken: str) -> None:
    """What is done with it in a function that is converted is not reported a second time."""
    source = f"{OBJECTS}def f(x):\n    {KWIK}\n    s = {taken}\n    s.scalar(1)\n"
    assert subjects(entries_of(tmp_path, source), "CV035") == [taken]


def test_state_that_an_object_keeps(tmp_path: Path) -> None:
    """The first read in the class stands for the others; those of another class are of another state."""
    methods = "    def {}(self):\n        return self.s.session\n"
    cls = (
        "class {}:\n    def __init__(self, x):\n        self.s = inspect(x)\n"
        + methods.format("a")
        + methods.format("b")
    )
    entries = entries_of(tmp_path, f"{OBJECTS}{cls.format('A')}{cls.format('B')}")
    assert [entry.message.split("`")[3] for entry in entries] == ["app.m.A.a", "app.m.B.a"]
    both = cls.format("A").replace("return self.s.session", "return self.s.session, self.s.async_session")
    entries = entries_of(tmp_path / "b", f"{OBJECTS}{both}")
    assert [entry.message.split("`")[1] for entry in entries] == ["self.s.async_session", "self.s.session"]
    # The first one is that of the source, and not the one that is visited first.
    pairs = "{\n        s.session: (\n            s.session)\n        for _ in x}"
    [entry] = entries_of(tmp_path / "c", f"{OBJECTS}def f(x):\n    s = inspect(x)\n    return {pairs}\n")
    assert line_of(entry) == "s.session: ("


def test_session_of_an_object_in_a_property(tmp_path: Path) -> None:
    """A property cannot await what the session gives."""
    source = f"{OBJECTS}class Row:\n    @property\n    def x(self):\n        return object_session(self)\n"
    [entry] = entries_of(tmp_path, source)
    assert entry.fix == "load what it needs before, or make it a coroutine that takes the session as a parameter"


def test_session_of_an_object_in_code_that_stays_sync(tmp_path: Path) -> None:
    """Neither the modules of ``keep_sync`` nor the tests that stay sync are reported."""
    use = "from sqlalchemy.orm import object_session\ndef f(x):\n    object_session(x)\nobject_session(1)\n"
    assert entries_of(tmp_path / "a", "", kept=use) == []
    assert [entry.line for entry in entries_of(tmp_path / "b", "", other=use)] != []
    route = "@router.get('/')\nasync def test_b(x):\n    object_session(x)\n"
    files = {
        "src/app/m.py": "",
        "tests/test_m.py": f"from fastapi import APIRouter\nrouter = APIRouter()\n{use}{route}",
    }
    analysis = analyse_(tmp_path / "c", project(tmp_path / "c", files))
    [entry] = report(analysis, analysis.facts.config)
    assert "in `tests.test_m.test_b`" in entry.message


# -- together ------------------------------------------------------------------------------------------------


PROJECT = {
    "src/app/models.py": (
        "from sqlalchemy import inspect\nfrom sqlalchemy.orm import object_session\n\n\n"
        "class Book:\n    @property\n    def others(self):\n        return object_session(self).scalars(1).all()\n\n"
        "    def is_new(self):\n        state = inspect(self)\n        return state.session is None\n"
    ),
    "src/app/crud.py": (
        "from kwik.crud import AutoCRUD\n\nfrom app.models import Book\n\n\n"
        "class Books(AutoCRUD[Book, Book, Book]):\n    def by_title(self, title: str, *, context):\n"
        "        return context.session.scalar(title)\n\n"
        "    def exists(self, title: str, *, context):\n"
        "        return bool(self.by_title(title, context=context))\n\n\n"
        "class Cache:\n    def __init__(self, books):\n        self.books = books\n        self.items = {}\n\n"
        "    def get(self, title):\n        if title not in self.items:\n"
        "            self.items[title] = self.books.by_title(title, context=None)\n"
        "        return self.items.get(title)\n\n\n"
        "books = Books()\n"
    ),
    "src/app/routes.py": (
        "from fastapi import APIRouter, Request\nfrom kwik.dependencies import UserContext\n\n"
        "from app.crud import Cache, books\n\nrouter = APIRouter()\n\n\n"
        "@router.get('/known')\ndef known(titles: list[str], context: UserContext):\n"
        "    return all(books.exists(title, context=context) for title in titles)\n\n\n"
        "@router.get('/raw')\ndef raw(request: Request, context: UserContext):\n"
        "    limit = request.query_params.get('limit')\n    db = request.state.db\n    row = db.execute(limit)\n"
        "    first = sorted([1], key=lambda x: books.exists(x, context=context))\n"
        "    return books.exists(row.scalar(), context=context), first\n\n\n"
        "@router.get('/any')\ndef any_of(request: Request, context: UserContext):\n"
        "    crud = request.app.state.cruds['books']\n    options = {'a': 1}\n"
        "    return crud.get(entity_id=options.get('a'), context=context), crud.get('a')\n"
    ),
}


def test_all_entries_of_a_project(tmp_path: Path) -> None:
    """Several shapes together give these entries and no other, in the order of the source, whatever the index has."""
    analysis = analyse_(tmp_path, project(tmp_path, PROJECT))
    entries = report(analysis, analysis.facts.config)
    assert [(e.code, e.path.name, line_of(e).partition(" ")[2], e.message.partition(", ")[0]) for e in entries] == [
        (
            "CV010",
            "crud.py",
            "= self.books.by_title(title, context=None)",
            "`self.books.by_title` in `app.crud.Cache.get` may be `app.crud.Books.by_title`",
        ),
        (
            "CV035",
            "models.py",
            "object_session(self).scalars(1).all()",
            "`object_session(self)` in `app.models.Book.others` gives the sync session inside the async one",
        ),
        (
            "CV035",
            "models.py",
            "state.session is None",
            "`state.session` in `app.models.Book.is_new` gives the sync session inside the async one",
        ),
        (
            "CV034",
            "routes.py",
            "all(books.exists(title, context=context) for title in titles)",
            "`app.routes.known` uses `app.crud.Books.exists` in a generator expression that `all` reads",
        ),
        (
            "CV010",
            "routes.py",
            "= db.execute(limit)",
            "`db.execute` in `app.routes.raw` may be `AsyncSession.execute`",
        ),
        (
            "CV030",
            "routes.py",
            "= sorted([1], key=lambda x: books.exists(x, context=context))",
            "`app.routes.raw` uses `app.crud.Books.exists` in a lambda",
        ),
        (
            "CV010",
            "routes.py",
            "crud.get(entity_id=options.get('a'), context=context), crud.get('a')",
            "`crud.get` in `app.routes.any_of` may be `kwik.crud.autocrud.AutoCRUD.get`",
        ),
    ]
    assert report(analyse_backwards(tmp_path), analysis.facts.config) == entries


UNIT = (
    "class Unit:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def __enter__(self):\n        {}\n        return self\n    def __exit__(self, *_):\n        {}\n"
)


@pytest.mark.parametrize(
    ("enters", "leaves", "used"),
    [
        (
            "self.tx = self.session.begin()",
            "self.tx.commit()\n        self.session.close()",
            "`AsyncSession.begin`, `AsyncSessionTransaction.commit` and `AsyncSession.close`",
        ),
        ("print()", "self.session.commit()", "`AsyncSession.commit`"),
    ],
)
def test_a_class_that_a_plain_with_enters(tmp_path: Path, enters: str, leaves: str, used: str) -> None:
    """It has one entry for all that it would have to await there, which asks for the methods of ``async with``."""
    source = f"{UNIT.format(enters, leaves)}{ROUTE}with Unit(session):\n        session.flush()\n"
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, line_of(entry)) == ("CV030", enters if "begin" in enters else leaves)
    assert entry.message == (f"`app.m.Unit` uses {used} where a plain `with` enters or leaves it, which cannot await")
    assert "write `__aenter__` and `__aexit__` in their place" in (entry.fix or "")
    # Without a type as well, only the call that makes the object shows what it has.
    [other] = entries_of(tmp_path / "untyped", source.replace("(self, session: Session)", "(self, session)"))
    assert (other.code, line_of(other), other.fix) == (entry.code, line_of(entry), entry.fix)


@pytest.mark.parametrize(
    ("threads", "used"),
    [
        ("to_thread(read, session), asyncio.to_thread(read, session)", "`app.m.read`: it runs in a thread that is"),
        (
            "to_thread(session.scalar, 1), asyncio.to_thread(read, session)",
            "`AsyncSession.scalar` and `app.m.read`: they run in threads that are",
        ),
    ],
)
def test_threads_that_start_together(tmp_path: Path, threads: str, used: str) -> None:
    """They use one session at the same time, which is one thing to mend."""
    [entry] = entries_of(tmp_path, f"{READ}{ROUTE}made(asyncio.gather(asyncio.{threads}))\n")
    assert (entry.code, entry.message.startswith(f"`app.m.route` uses {used} not awaited where")) == ("CV030", True)


def test_a_property_that_gives_a_coroutine_its_session(tmp_path: Path) -> None:
    """Nothing can await it there, whatever its session is: that is the one thing to say."""
    source = (
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "async def add(s: AsyncSession):\n    return await s.scalar(1)\n"
        "class Shelf:\n    def __init__(self, session: AsyncSession):\n        self.session = session\n"
        "    @property\n    def size(self):\n        return add(self.session)\n"
    )
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, line_of(entry)) == ("CV010", "return add(self.session)")
    assert source_analysis(tmp_path / "again", source).entries == ()


def test_a_property_that_gives_a_coroutine_a_session_of_its_own(tmp_path: Path) -> None:
    """The same goes for a sync session, also when the coroutine only gives it to another one."""
    source = (
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "async def add(s: AsyncSession):\n    return await s.scalar(1)\n"
        "async def go(s: AsyncSession):\n    return await add(s)\n"
        "class Shelf:\n    @property\n    def size(self):\n        return go(create_session(create_engine(1)))\n"
    )
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, line_of(entry)) == ("CV010", "return go(create_session(create_engine(1)))")
    assert source_analysis(tmp_path / "again", source).entries == ()
