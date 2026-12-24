"""Tests for the symbol index: names, types and class hierarchies of a project."""

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import libcst
import libcst.matchers as m
import pytest
from kwik_migrate.convert import names
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.scopes import RawFunction
from kwik_migrate.convert.symbols import UNKNOWN, SymbolIndex

from .conftest import build, project

SESSION = "sqlalchemy.orm.Session"
ASYNC_SESSION = "sqlalchemy.ext.asyncio.AsyncSession"
SESSIONMAKER = "sqlalchemy.orm.sessionmaker"
CONTEXT = "kwik.crud.context.Context"
HIERARCHIES = 100
OPEN_BASES = 0.3
CHAIN = 40
CHAIN_SECONDS = 1.0  # quadratic or worse growth takes minutes at this length
AUTOCRUD = "kwik.crud.autocrud.AutoCRUD"
STORE = "class Store:\n    def get(self, i): ...\n"


def expression(text: str) -> libcst.BaseExpression:
    """Return the expression ``text``."""
    return libcst.parse_expression(text)


def local(symbols: SymbolIndex, function: str, name: str) -> str | None:
    """Return the type of the local ``name`` of ``function``, checking that both ways to read it agree."""
    info = symbols.functions[function]
    found = symbols.type_of(expression(name), info.scope)
    assert info.local_types.get(name) == found
    return found


# -- the fixture project ---------------------------------------------------------------------------------------


def test_package_chain_and_reexport(convert_index: Path) -> None:
    """A name bound in a package wins over the submodule of the same name."""
    s = build(convert_index)
    assert s.module_globals["app.crud"]["books"] == "app.crud.books.books"
    assert s.module_globals["app.crud"]["shelves"] == "app.crud.shelves"
    assert s.module_globals["app.tools.importer"]["books"] == "app.crud.books.books"
    assert s.module_globals["app.services"]["svc"] == "app.services.svc"


def test_subscripted_base_and_mro(convert_index: Path) -> None:
    """The subscript of a generic base is dropped, and a base is named where it is defined."""
    s = build(convert_index)
    assert s.classes["app.crud.books.BooksCRUD"].bases == [AUTOCRUD]
    assert AUTOCRUD in s.mro("app.crud.books.BooksCRUD")
    assert s.mro("app.custom_users.StrictUsers") == [
        "app.custom_users.StrictUsers",
        "kwik.crud.users._CRUDUsers",
        AUTOCRUD,
    ]


def test_init_assignment_types_attribute(convert_index: Path) -> None:
    """An attribute has the type of the parameter assigned to it; without an annotation it has none."""
    s = build(convert_index)
    assert s.classes["app.services.Svc"].attributes["_store"] == "app.auth.Store"
    assert s.classes["app.services.Svc"].annotations == {"repo": "app.repos.Repo"}
    assert "_session" not in s.classes["app.auth.Store"].attributes
    assert s.classes["app.auth.Store"].unknown_attributes == {"_session"}


def test_module_level_instances(convert_index: Path) -> None:
    """A module-level call of a class is an instance of it, wherever it is imported."""
    s = build(convert_index)
    assert s.instance_types["app.crud.books.books"] == "app.crud.books.BooksCRUD"
    assert s.instance_types["app.services.svc"] == "app.services.Svc"
    assert s.type_of(expression("books"), s.module_scopes["app.tools.importer"]) == "app.crud.books.BooksCRUD"


# -- functions -------------------------------------------------------------------------------------------------


def test_function_record(tmp_path: Path) -> None:
    """A function records its place in the original source, its class, decorators and parameters."""
    source = (
        "from fastapi import APIRouter\nfrom kwik.crud import UserCtx\nfrom .auth import Store\n"
        "router = APIRouter()\n\n\n"
        "class Api:\n"
        "    @staticmethod\n"
        '    @router.get("/")\n'
        "    async def read(ctx: UserCtx, /, store: Store, *rest: int, limit: int = 3, **more):\n"
        "        def inner():\n"
        "            yield 1\n"
        "        return inner\n"
    )
    s = project(tmp_path, {"src/app/api.py": source, "src/app/auth.py": STORE})
    read = s.functions["app.api.Api.read"]
    assert (read.module, read.class_name, read.is_async, read.is_generator) == ("app.api", "app.api.Api", True, False)
    assert read.decorators == ("builtins.staticmethod", "fastapi.APIRouter.get")
    assert [(p.name, p.kind, p.annotation, p.has_default) for p in read.parameters] == [
        ("ctx", "positional_only", "kwik.crud.context.UserCtx", False),
        ("store", "positional", "app.auth.Store", False),
        ("rest", "var_positional", "builtins.int", False),
        ("limit", "keyword_only", "builtins.int", True),
        ("more", "var_keyword", None, False),
    ]
    assert "rest" not in read.local_types
    lines = source.splitlines()
    assert lines[read.span.line - 1][read.span.column :].startswith("async def read")
    assert read.span.end_line == len(lines)
    inner = s.functions["app.api.Api.read.<locals>.inner"]
    assert (inner.class_name, inner.is_generator, inner.is_async) == (None, True, False)


def test_decorators_that_are_methods(tmp_path: Path) -> None:
    """A decorator method is named by the class of its receiver, or by the receiver when only that has a name."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from celery import Celery\nfrom fastapi import FastAPI\nfrom kwik.routers import AuthenticatedRouter\n"
                "queue = Celery('app')\n"
                "class C:\n    def __init__(self):\n        self.run = queue\n    def run(self): ...\n"
                "c = C()\n"
                "@queue.task\ndef job(): ...\n"
                "@c.run\ndef hidden(): ...\n"
                "def make(other):\n    router = AuthenticatedRouter()\n    app = FastAPI()\n"
                "    @router.get('/')\n    @app.exception_handler(ValueError)\n    @other.get('/')\n"
                "    def route(): ...\n"
            )
        },
    )
    assert s.functions["app.m.job"].decorators == ("app.m.queue.task",)
    assert s.functions["app.m.hidden"].decorators == (UNKNOWN,)
    assert s.functions["app.m.make.<locals>.route"].decorators == (
        "kwik.routers.AuthenticatedRouter.get",
        "fastapi.FastAPI.exception_handler",
        UNKNOWN,
    )


def test_every_definition_of_a_name_is_kept(tmp_path: Path) -> None:
    """The last definition of a function is the one of its name, the getter for a property; all are listed."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "def f(a): ...\ndef f(a, b): ...\n\n"
                "class C:\n    @property\n    def x(self): ...\n    @x.setter\n    def x(self, value): ...\n"
            )
        },
    )
    assert [p.name for p in s.functions["app.m.f"].parameters] == ["a", "b"]
    assert [p.name for p in s.functions["app.m.C.x"].parameters] == ["self"]
    assert {name: len(found) for name, found in s.redefinitions.items()} == {"app.m.f": 2, "app.m.C.x": 2}


# -- names -----------------------------------------------------------------------------------------------------


def test_relative_imports_at_several_levels(tmp_path: Path) -> None:
    """Relative imports are resolved from a module and from a package; one above the top is unknown."""
    s = project(
        tmp_path,
        {
            "src/app/a/b/__init__.py": "from .leaf import one\nfrom ..side import two\n",
            "src/app/a/b/leaf.py": (
                "from . import other\nfrom .other import x\nfrom .. import side\nfrom ...top import three as t\n"
                "from ....beyond import nothing\n"
                "def one(): ...\n"
            ),
            "src/app/a/b/other.py": "x = 1\n",
            "src/app/a/side.py": "def two(): ...\n",
            "src/app/top.py": "def three(): ...\n",
        },
    )
    assert s.module_globals["app.a.b"] == {"one": "app.a.b.leaf.one", "two": "app.a.side.two"}
    assert s.module_globals["app.a.b.leaf"] == {
        "other": "app.a.b.other",
        "x": "app.a.b.other.x",
        "side": "app.a.side",
        "t": "app.top.three",
        "one": "app.a.b.leaf.one",
    }


def test_aliases_and_attribute_chains(tmp_path: Path) -> None:
    """An alias, an ``import a.b`` chain and a chain of re-exports lead to the definition."""
    s = project(
        tmp_path,
        {
            "src/app/crud/__init__.py": "from .books import books\n",
            "src/app/crud/books.py": "class Books:\n    def get(self): ...\nbooks = Books()\n",
            "src/app/crud/other.py": "def run(): ...\n",
            "src/app/m.py": (
                "import app.crud\nimport app.crud.books as module\nimport app.crud.other as other\n"
                "from app import crud as c\n"
                "from kwik.crud import crud_users as cu\nimport kwik.crud\n"
                "shelf = c.books\nget = shelf.get\nusers = kwik.crud.crud_users\n"
            ),
            "src/app/n.py": "from .m import shelf as again\n",
        },
    )
    names = s.module_globals["app.m"]
    assert names["app"] == "app"
    # The package binds ``books`` to the object, so ``import app.crud.books as module`` gives the object.
    assert names["module"] == "app.crud.books.books"
    assert names["other"] == "app.crud.other"
    assert names["shelf"] == s.module_globals["app.n"]["again"] == "app.crud.books.books"
    assert names["get"] == "app.crud.books.Books.get"
    assert names["cu"] == names["users"] == "kwik.crud.users.crud_users"
    scope = s.module_scopes["app.m"]
    assert s.resolve(expression("app.crud.books.get"), scope) == "app.crud.books.Books.get"
    assert s.resolve(expression("module.get"), scope) == "app.crud.books.Books.get"
    assert s.type_of(expression("module"), scope) == "app.crud.books.Books"
    assert s.resolve(expression("other.run"), scope) == "app.crud.other.run"
    assert s.resolve(expression("cu.get"), scope) == f"{AUTOCRUD}.get"
    assert s.resolve(expression("cu.get_by_email"), scope) == "kwik.crud.users._CRUDUsers.get_by_email"
    assert s.resolve(expression("other.missing"), scope) is None
    assert s.lookup("None", scope) is None


def test_a_variable_assigned_from_an_attribute_is_a_name_of_its_own(tmp_path: Path) -> None:
    """Such a variable, its aliases and its imports have one name, whether or not its type is known."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": "class A:\n    n: int\nx = A()\ny = x.n\ndebug = x.other\nalias = debug\n",
            "src/app/n.py": "from . import m\nfrom .m import alias\nchain = m.debug\n",
        },
    )
    names = s.module_globals["app.m"]
    assert (names["y"], names["debug"], names["alias"]) == ("app.m.y", "app.m.debug", "app.m.debug")
    assert s.module_globals["app.n"] == {"m": "app.m", "alias": "app.m.debug", "chain": "app.m.debug"}
    assert s.instance_types == {"app.m.x": "app.m.A", "app.m.y": "builtins.int"}
    scope = s.module_scopes["app.n"]
    assert s.resolve(expression("m.debug"), scope) == s.lookup("alias", scope) == "app.m.debug"


def test_an_alias_of_a_variable_whose_sources_disagree_has_its_name(tmp_path: Path) -> None:
    """A variable of its own gives its name to its aliases and imports; names bound in a circle have none."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "def f(): ...\ndef g(): ...\ny = f\ny = g\nz = y\nx = z\nlast = x\n"
                "one = other\none = y\nother = one\n"
                "left = right\nleft = y\nright = left\nright = y\nafter = left\n"
            ),
            "src/app/n.py": (
                "from app import m\nfrom app.m import z as q\na = m.z\nb = a\nc = q\n"
                "def h():\n    d = z\n    e = d\n    d.run()\nfrom app.m import z\n"
            ),
        },
    )
    assert s.module_globals["app.m"] == {
        **{name: f"app.m.{name}" for name in ("f", "g", "after")},
        **dict.fromkeys(["z", "x", "last"], "app.m.z"),
        **dict.fromkeys(["one", "other"], "app.m.one"),
    }
    assert s.module_globals["app.n"] == {
        "m": "app.m",
        "h": "app.n.h",
        **dict.fromkeys(["q", "a", "b", "c", "z"], "app.m.z"),
    }
    scope = s.functions["app.n.h"].scope
    assert s.lookup("d", scope) == s.lookup("e", scope) == "app.m.z"
    assert s.resolve(expression("d.run"), scope) == "app.m.z.run"


def test_an_aliased_submodule_import_follows_the_package(tmp_path: Path) -> None:
    """``import a.b as m`` gives what ``a`` imports from ``a.b`` under that name; any other binding is ambiguous."""
    s = project(
        tmp_path,
        {
            "src/app/__init__.py": "from app.one import one\nfrom . import two\nclass Box: ...\nthree = Box()\n",
            "src/app/one.py": "class One: ...\none = One()\n",
            "src/app/two.py": "",
            "src/app/three.py": "def run(): ...\n",
            "src/app/m.py": "import app.one as a\nimport app.two as b\nimport app.three as c\nfrom app import three\n",
        },
    )
    assert s.module_globals["app.m"] == {"a": "app.one.one", "b": "app.two", "three": "app.three"}
    scope = s.module_scopes["app.m"]
    assert s.type_of(expression("a"), scope) == "app.one.One"
    assert (s.type_of(expression("c"), scope), s.resolve(expression("c.run"), scope)) == (None, None)


def test_a_package_that_imports_its_submodule_as_its_name(tmp_path: Path) -> None:
    """``import app.sub as sub`` in ``app`` itself is the submodule."""
    s = project(
        tmp_path,
        {
            "src/app/__init__.py": "import app.sub as sub\n",
            "src/app/sub.py": "def run(): ...\n",
            "src/app/m.py": "from app import sub\nimport app.sub as alias\nimport app\n",
        },
    )
    assert s.module_globals["app"] == {"sub": "app.sub"}
    assert s.module_globals["app.m"] == {"sub": "app.sub", "alias": "app.sub", "app": "app"}
    assert s.resolve(expression("app.sub.run"), s.module_scopes["app.m"]) == "app.sub.run"


def test_a_submodule_read_through_its_package(tmp_path: Path) -> None:
    """After ``import app.t``, ``app.t`` is only certain when ``app`` does not bind ``t`` to something else."""
    s = project(
        tmp_path,
        {
            "src/app/__init__.py": ("from .kept import kept\nclass Box:\n    def run(self): ...\nt = Box()\n"),
            "src/app/t.py": "def run(): ...\n",
            "src/app/kept.py": "class Kept:\n    def run(self): ...\nkept = Kept()\n",
            "src/app/plain.py": "def run(): ...\n",
            "src/app/m.py": "import app.t\nimport app.kept, app.plain\ndef f():\n    value = app.t\n",
            "src/app/n.py": "import app\n",
        },
    )
    scope = s.functions["app.m.f"].scope
    for text in ("app.t", "app.t.run", "app.t.other"):
        assert s.resolve(expression(text), scope) is None, text
    assert local(s, "app.m.f", "value") is None
    assert s.resolve(expression("app.kept.run"), scope) == "app.kept.Kept.run"
    assert s.resolve(expression("app.plain.run"), scope) == "app.plain.run"
    assert s.resolve(expression("app.t.run"), s.module_scopes["app.n"]) == "app.Box.run"


def test_star_imports(tmp_path: Path) -> None:
    """A star import gives the public names of an indexed module, or those its ``__all__`` lists."""
    s = project(
        tmp_path,
        {
            "src/app/models/__init__.py": "from .books import *\nfrom .rows import *\n",
            "src/app/models/books.py": "from os import path\nclass Book: ...\nclass _Private: ...\n",
            "src/app/models/rows.py": "__all__ = ['Row']\nclass Row: ...\nclass Other: ...\n",
            "src/app/late.py": "from .models import *\nclass Book: ...\n",
            "src/app/early.py": "class Book: ...\nfrom .models import *\n",
            "src/app/vendored.py": "from vendor import *\nclass E(ValueError): ...\n",
        },
    )
    assert s.module_globals["app.models"] == {
        "path": "os.path",
        "Book": "app.models.books.Book",
        "Row": "app.models.rows.Row",
    }
    assert s.module_globals["app.late"]["Book"] == "app.late.Book"
    assert "Book" not in s.module_globals["app.early"]
    assert s.classes["app.vendored.E"].bases == [UNKNOWN]


def test_a_shadowed_name_is_not_the_global(tmp_path: Path) -> None:
    """A parameter, local, loop, comprehension or lambda name hides the module's; a class body's does not."""
    s = project(
        tmp_path,
        {
            "src/app/store.py": STORE + "store = Store()\n",
            "src/app/m.py": (
                "from .store import store\n"
                "def parameter(store): ...\n"
                "def loop(xs):\n    for store in xs: ...\n"
                "def unpacked(pair):\n    store, other = pair\n"
                "def comprehension(xs):\n    return [store.get(1) for store in xs]\n"
                "def function(xs):\n    return map(lambda store: store.get(1), xs)\n"
                "def matched(x):\n    match x:\n        case {'a': store}: ...\n"
                "def handled():\n    try: ...\n    except ValueError as store: ...\n"
                "def outer(store):\n    def inner():\n        return store\n    return inner\n"
                "class C:\n    store = 1\n    def method(self):\n        return store\n"
                "def plain():\n    return store\n"
            ),
        },
    )
    name = expression("store")
    hidden = ("parameter", "loop", "unpacked", "comprehension", "function", "matched", "handled", "outer")
    for function in (*hidden, "outer.<locals>.inner"):
        scope = s.functions[f"app.m.{function}"].scope
        assert (s.resolve(name, scope), s.type_of(name, scope)) == (None, None), function
    for function in ("plain", "C.method"):
        scope = s.functions[f"app.m.{function}"].scope
        assert (s.resolve(name, scope), s.type_of(name, scope)) == ("app.store.store", "app.store.Store"), function


def test_conditional_imports(tmp_path: Path) -> None:
    """A type-checking import and an import with a None fallback resolve; two different targets do not."""
    s = project(
        tmp_path,
        {
            "src/app/auth.py": STORE,
            "src/app/m.py": (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n    from .auth import Store\n"
                "try:\n    import redis\nexcept ImportError:\n    redis = None\n"
                "try:\n    from fast import dumps\nexcept ImportError:\n    from slow import dumps\n"
                "def f(store: Store, d: dumps): ...\n"
            ),
        },
    )
    names = s.module_globals["app.m"]
    assert (names["Store"], names["redis"]) == ("app.auth.Store", "redis")
    assert "dumps" not in names
    assert [p.type for p in s.functions["app.m.f"].parameters] == ["app.auth.Store", None]


def test_circular_imports_end(tmp_path: Path) -> None:
    """Modules that import each other resolve what one of them defines, and nothing else."""
    s = project(
        tmp_path,
        {
            "src/app/a.py": "from .b import loop, thing\ndef own(): ...\n",
            "src/app/b.py": "from .a import loop, own\ndef thing(): ...\n",
        },
    )
    assert s.module_globals["app.a"] == {"thing": "app.b.thing", "own": "app.a.own"}
    assert s.module_globals["app.b"] == {"thing": "app.b.thing", "own": "app.a.own"}


def test_a_function_level_import_and_a_global_statement(tmp_path: Path) -> None:
    """An import inside a function binds there; a name declared global binds in the module."""
    s = project(
        tmp_path,
        {
            "src/app/auth.py": STORE + "store = Store()\n",
            "src/app/m.py": (
                "from .auth import Store\nshared = None\nmixed = None\n"
                "def f():\n    from .auth import store\n    return store\n"
                "def start():\n    global shared, mixed\n    shared = Store()\n    mixed = Store()\n"
                "def other():\n    global mixed\n    mixed = object()\n"
            ),
        },
    )
    assert s.resolve(expression("store.get"), s.functions["app.m.f"].scope) == "app.auth.Store.get"
    assert "store" not in s.module_globals["app.m"]
    assert s.instance_types["app.m.shared"] == "app.auth.Store"
    assert "app.m.mixed" not in s.instance_types


def test_project_definitions_win_over_the_manifest(tmp_path: Path) -> None:
    """When kwik itself is indexed, its own modules define its names."""
    s = project(
        tmp_path,
        {
            "src/kwik/crud/__init__.py": "from .autocrud import AutoCRUD\nfrom .context import UserCtx\n",
            "src/kwik/crud/autocrud.py": "class AutoCRUD:\n    def only_here(self): ...\n",
            "src/kwik/crud/context.py": (
                "from sqlalchemy.orm import Session\n"
                "class Context[U]:\n    session: Session\n    user: U\n"
                "type UserCtx = Context[int]\n"
            ),
            "src/app/m.py": (
                "from kwik.crud import AutoCRUD, UserCtx\nclass C(AutoCRUD): ...\n"
                "def f(ctx: UserCtx):\n    session = ctx.session\n"
            ),
        },
    )
    assert s.find_method("app.m.C", "only_here") == f"{AUTOCRUD}.only_here"
    assert s.find_method("app.m.C", "create") is None
    assert s.functions["app.m.f"].parameters[0].type == "kwik.crud.context.Context"
    assert local(s, "app.m.f", "session") == SESSION


# -- annotations -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        ("Store", "app.auth.Store"),
        ('"Store"', "app.auth.Store"),
        ('"auth.Store | None"', "app.auth.Store"),
        ("Store | None", "app.auth.Store"),
        ("None | Store", "app.auth.Store"),
        ("Optional[Store]", "app.auth.Store"),
        ('Optional["Store"]', "app.auth.Store"),
        ("t.Union[Store, None]", "app.auth.Store"),
        ("Annotated[Store, Depends(make)]", "app.auth.Store"),
        ("Annotated[Store | None, Depends(make)]", "app.auth.Store"),
        ("StoreDep", "app.auth.Store"),
        ("StoreType", "app.auth.Store"),
        ("Context[int]", "kwik.crud.context.Context"),
        ("UserContext", "kwik.dependencies.context.UserContext"),
        ("Session", SESSION),
        ("OtherSession", SESSION),
        ("RequestSession", "kwik.dependencies.session.Session"),
        ("list[Store]", "builtins.list"),
        ("type[Store]", "builtins.type"),
        ("Store | int", None),
        ("T", None),
        ("Missing", None),
        ("auth", None),
        ("make", None),
        ("table['x']", None),
        ("Looked", None),
        ('"not python("', None),
        ("None", None),
    ],
)
def test_annotation_types(tmp_path: Path, annotation: str, expected: str | None) -> None:
    """The type of an annotation is the one class it names; anything else is unknown."""
    header = (
        "import typing as t\nfrom typing import Annotated, Optional, TypeVar\n"
        "from fastapi import Depends\nfrom kwik.crud import Context\nfrom kwik.dependencies import UserContext\n"
        "from kwik.dependencies import Session as RequestSession\n"
        "from sqlalchemy.orm import Session\nfrom sqlalchemy.orm.session import Session as OtherSession\n"
        "from . import auth\nfrom .auth import Store\n"
        "T = TypeVar('T')\ntable = {}\ndef make(): ...\n"
        "made = make()\nLooked = made['x']\n"
        "StoreDep = Annotated[Store, Depends(make)]\ntype StoreType = StoreDep\n"
    )
    s = project(tmp_path, {"src/app/auth.py": STORE, "src/app/m.py": f"{header}def f(x: {annotation}): ...\n"})
    assert s.functions["app.m.f"].parameters[0].type == expected
    assert local(s, "app.m.f", "x") == expected


def test_an_alias_is_kept_as_the_name_of_the_annotation(tmp_path: Path) -> None:
    """``annotation`` is the name in the source, ``type`` what it stands for."""
    source = (
        "from typing import Annotated\nfrom sqlalchemy import engine\nfrom sqlalchemy.orm import Session\n"
        "SessionDep = Annotated[Session, 1]\ndef f(s: SessionDep | None, c: engine.Connection): ...\n"
    )
    first, second = project(tmp_path, {"src/app/m.py": source}).functions["app.m.f"].parameters
    assert (first.annotation, first.type) == ("app.m.SessionDep", SESSION)
    assert (second.annotation, second.type) == ("sqlalchemy.Connection", "sqlalchemy.Connection")


def test_type_parameters_hide_module_names(tmp_path: Path) -> None:
    """A type parameter is not the class of the same name."""
    s = project(
        tmp_path,
        {"src/app/m.py": STORE + "def f[Store](x: Store): ...\nclass C[Store]:\n    def g(self, x: Store): ...\n"},
    )
    assert s.functions["app.m.f"].parameters[0].type is None
    assert s.functions["app.m.C.g"].parameters[1].type is None


# -- classes ---------------------------------------------------------------------------------------------------


def test_bases_that_cannot_be_resolved(tmp_path: Path) -> None:
    """A cycle or a computed base leaves the rest of the hierarchy unknown."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from vendor import Hook, Repo\nfrom sqlalchemy.orm import declarative_base\n"
                "def make(): ...\n"
                "class A(B): ...\nclass B(A): ...\nclass C(A): ...\n"
                "class Computed(make()): ...\nclass Repo(Repo): ...\nmade = make()\nclass Looked(made['x']): ...\n"
                "class Mixin:\n    def run(self): ...\n"
                "class Mixed(Computed, Mixin): ...\n"
                "class Plugin(Hook, Mixin): ...\n"
                "class Impossible(Mixin, Mixed): ...\n"
                "Base = declarative_base()\nclass Row(Base): ...\n"
            )
        },
    )
    assert s.mro("app.m.A") == ["app.m.A", UNKNOWN]
    assert s.mro("app.m.B") == ["app.m.B", UNKNOWN]
    assert s.mro("app.m.C") == ["app.m.C", "app.m.A", UNKNOWN]
    for name in ("Computed", "Repo", "Looked"):
        assert s.classes[f"app.m.{name}"].bases == [UNKNOWN], name
    assert s.mro("app.m.Mixed") == ["app.m.Mixed", "app.m.Computed", UNKNOWN, "app.m.Mixin"]
    assert s.mro("app.m.Plugin") == ["app.m.Plugin", "vendor.Hook", "app.m.Mixin"]
    assert s.mro("app.m.Impossible") == [
        "app.m.Impossible",
        UNKNOWN,
        "app.m.Mixin",
        "app.m.Mixed",
        "app.m.Computed",
    ]
    assert s.find_method("app.m.Mixed", "run") is None
    assert s.find_method("app.m.Plugin", "run") is None
    assert s.find_method("app.m.Mixin", "run") == "app.m.Mixin.run"
    assert s.classes["app.m.Row"].bases == ["app.m.Base"]
    assert s.results_of["app.m.Base"] == "sqlalchemy.orm.declarative_base"


def test_the_class_of_an_object_of_kwik_as_a_base(tmp_path: Path) -> None:
    """
    ``type(crud_users)`` and ``crud_users.__class__`` name the class of kwik, also in a variable.

    That of an object of the project is not known.
    """
    s = project(
        tmp_path,
        {
            "src/app/own.py": "from kwik.crud import crud_users\ndef type(x): ...\nclass Own(type(crud_users)): ...\n",
            "src/app/bases.py": "from kwik.crud import crud_roles\nOfRoles = crud_roles.__class__\n",
            "src/app/m.py": (
                "import kwik.crud\nfrom kwik.crud import crud_roles as roles, crud_users\nfrom vendor import other\n"
                "from app import bases\nfrom app.bases import OfRoles\n"
                "class Asked(crud_users.__class__): ...\nclass Imported(OfRoles): ...\nclass Read(bases.OfRoles): ...\n"
                "def make():\n    base = type(crud_users)\n    class Inner(base): ...\n"
                "    asked = crud_users.__class__\n    class Second(asked): ...\n"
                "    twice = type(crud_users)\n    twice = other\n    class Third(twice): ...\n"
                "class Users(type(crud_users)): ...\nclass Roles(type(roles)): ...\n"
                "Base = type(kwik.crud.crud_permissions)\nclass Permissions(Base): ...\nclass More(Users): ...\n"
                "mine = Users()\nclass Mine(type(mine)): ...\nclass Other(type(other)): ...\n"
                "class Itself(mine.__class__): ...\n"
                "class Made(type('Made', (), {})): ...\n"
                "again = crud_users\nagain = mine\nclass Again(type(again)): ...\n"
            ),
        },
    )
    users = "kwik.crud.users._CRUDUsers"
    bases = {name.removeprefix("app."): info.bases for name, info in s.classes.items()}
    assert bases == {
        "own.Own": [UNKNOWN],
        "m.Users": [users],
        "m.Roles": ["kwik.crud.roles.CRUDRole"],
        "m.Permissions": ["kwik.crud.permissions.CRUDPermission"],
        "m.More": ["app.m.Users"],
        "m.Asked": [users],
        "m.Imported": ["kwik.crud.roles.CRUDRole"],
        "m.Read": ["kwik.crud.roles.CRUDRole"],
        "m.make.<locals>.Inner": [users],
        "m.make.<locals>.Second": [users],
        **{name: [UNKNOWN] for name in ("m.Mine", "m.Other", "m.Made", "m.Again", "m.Itself")},
        "m.make.<locals>.Third": [UNKNOWN],
    }
    assert s.mro("app.m.More") == ["app.m.More", "app.m.Users", users, AUTOCRUD]
    assert s.find_method("app.m.More", "has_roles") == f"{users}.has_roles"


def test_a_class_defined_twice_has_no_known_members(tmp_path: Path) -> None:
    """Which of two definitions a name means is not known, so nothing is concluded from either."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "import sys\n"
                "if sys.platform:\n    class C:\n        x = 1\n        def run(self): ...\n"
                "else:\n    class C:\n        def run(self): ...\n"
                "class D(C): ...\n"
            )
        },
    )
    assert s.mro("app.m.D") == ["app.m.D", "app.m.C", UNKNOWN]
    assert s.find_method("app.m.D", "run") is None
    assert s.attribute_type("app.m.D", "x") is None
    assert {name: len(found) for name, found in s.redefinitions.items()} == {"app.m.C": 2, "app.m.C.run": 2}


def test_a_class_whose_base_is_its_own_member_ends(tmp_path: Path) -> None:
    """A base that depends on the class itself is unknown."""
    s = project(tmp_path, {"src/app/m.py": "class A(A.B): ...\nx = C.y\nclass C(x):\n    y = x\n"})
    assert s.mro("app.m.A") == ["app.m.A", UNKNOWN]
    assert s.mro("app.m.C") == ["app.m.C", UNKNOWN]


def test_module_variables_keep_their_callee(tmp_path: Path) -> None:
    """The callee of a variable is known when every assignment calls it; a bare ``Final`` says nothing of the type."""
    s = project(
        tmp_path,
        {
            "src/app/auth.py": STORE,
            "src/app/m.py": (
                "from typing import Final\nfrom celery import Celery\nfrom .auth import Store\n"
                "queue = Celery('app')\nstore: Final = Store()\n"
                "mixed = Celery('a')\nfor mixed in []: ...\n"
                "table = {}\ntotal = 0\ntotal += 1\n"
            ),
        },
    )
    assert s.results_of == {"app.m.queue": "celery.Celery", "app.m.store": "app.auth.Store"}
    assert s.instance_types == {"app.m.store": "app.auth.Store"}
    assert s.module_globals["app.m"]["mixed"] == "app.m.mixed"


def test_an_unknown_base_may_come_before_what_a_known_base_inherits(tmp_path: Path) -> None:
    """Only the class and the bases listed before the unknown one are certain to come before it."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from abc import ABC\nfrom typing import Generic, Protocol, TypeVar\nfrom kwik.crud import AutoCRUD\n"
                "from x import make\nT = TypeVar('T')\n"
                "class P:\n    tag: P\n    def run(self): ...\n    def own(self): ...\n"
                "class A(P):\n    name: P\n    def own(self): ...\n"
                "class C(A, make()): ...\n"
                "class D(C): ...\n"
                "class B(make()): ...\n"
                "class Second(A, B): ...\n"
                "class First(make(), A): ...\n"
                "class Crud(AutoCRUD, make()): ...\n"
                "class Sub(Crud): ...\n"
                "class Known(A, Generic[T], Protocol[T], ABC, object): ...\n"
            )
        },
    )
    assert s.mro("app.m.C") == ["app.m.C", "app.m.A", UNKNOWN, "app.m.P", UNKNOWN]
    for name in ("C", "D", "Second"):
        cls = f"app.m.{name}"
        assert s.find_method(cls, "own") == "app.m.A.own", name
        assert s.attribute_type(cls, "name") == "app.m.P", name
        assert (s.find_method(cls, "run"), s.attribute_type(cls, "tag")) == (None, None), name
        assert s.find_method(cls, "own", after="app.m.A") is None, name
        assert s.is_subclass(cls, "app.m.P"), name
    assert (s.find_method("app.m.First", "own"), s.attribute_type("app.m.First", "name")) == (None, None)
    assert s.find_method("app.m.Sub", "get") == f"{AUTOCRUD}.get"
    assert s.find_method("app.m.Known", "run") == "app.m.P.run"
    assert s.attribute_type("app.m.Known", "tag") == "app.m.P"


def test_a_class_derives_from_its_bases_whatever_an_unknown_base_does_to_the_order(tmp_path: Path) -> None:
    """The place of an unknown base is not certain, but it never undoes that a class derives from a known one."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from vendor import make\nclass Base:\n    def run(self): ...\n"
                "class A(Base): ...\nclass Z(Base): ...\nclass C(A, make()): ...\nclass D(C, Z): ...\n"
                "class X(A, Z): ...\nclass E(X, C): ...\nclass F(D, E): ...\nclass G(F): ...\n"
                "class Never(Base, A): ...\n"
            )
        },
    )
    known = {f"app.m.{name}" for name in ("D", "E", "X", "C", "A", "Z", "Base")}
    for name in ("F", "G"):
        cls = f"app.m.{name}"
        assert all(s.is_subclass(cls, base) for base in known), name
        assert s.find_method(cls, "run") is None, name
    assert s.mro("app.m.F")[:2] == ["app.m.F", UNKNOWN]
    assert set(s.mro("app.m.F")) == {"app.m.F", UNKNOWN, *known}
    assert s.mro("app.m.Never") == ["app.m.Never", UNKNOWN]


@pytest.mark.parametrize(
    "bases",
    [
        {"Left": "P", "Right": "P", "Open": "make(Right), Left", "First": "Open, Right", "Second": "Right, Left"},
        {"A": "P", "First": "A, Made, P", "Second": "A, Made"},
    ],
)
def test_a_class_without_a_proven_order_still_derives_from_its_bases(tmp_path: Path, bases: dict[str, str]) -> None:
    """The bases a class names are its bases, also when an unknown one leaves its order open."""
    classes = "".join(f"class {name}({given}): ...\n" for name, given in bases.items())
    source = (
        "from vendor import make\nclass P:\n    def run(self): ...\nMade = make(P)\n"
        f"{classes}class Last(First, Second): ...\n"
    )
    s = project(tmp_path, {"src/app/m.py": source})
    ancestors = {f"app.m.{name}" for name in ("P", *bases)}
    assert {name for name in ancestors if s.is_subclass("app.m.Last", name)} == ancestors
    assert s.mro("app.m.Last")[:2] == ["app.m.Last", UNKNOWN]
    assert ancestors < set(s.mro("app.m.Last"))
    assert s.find_method("app.m.Last", "run") is None


def test_random_hierarchies_keep_every_named_base(tmp_path: Path) -> None:
    """``is_subclass`` is the closure of the named bases, whatever the order of the class is."""
    for seed in range(HIERARCHIES):
        rng = random.Random(seed)
        lines, closure = [], {}
        for number in range(rng.randint(3, 9)):
            bases = rng.sample(sorted(closure), min(len(closure), rng.randint(0, 3)))
            listed = list(bases)
            if rng.random() < OPEN_BASES:
                listed.insert(rng.randint(0, len(listed)), rng.choice(["make()", f"make({(bases or ['1'])[0]})"]))
            lines.append(f"class Cls{number}({', '.join(listed)}): ...\n")
            closure[f"Cls{number}"] = {f"Cls{number}", *bases, *(name for base in bases for name in closure[base])}
        s = project(tmp_path, {"src/app/m.py": "from vendor import make\n" + "".join(lines)})
        for cls, expected in closure.items():
            found = {name for name in closure if s.is_subclass(f"app.m.{cls}", f"app.m.{name}")}
            assert found == expected, (seed, cls, lines)


def test_a_base_made_by_a_call_is_as_unknown_as_the_call(tmp_path: Path) -> None:
    """A class a call returned may override what the bases before it inherit; a class with a name may not."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "import vendor\nfrom sqlalchemy.ext.declarative import declarative_base\n"
                "def make(base): ...\n"
                "class P:\n    def run(self): ...\nclass A(P):\n    def own(self): ...\n"
                "Mixin = make(P)\nAlias = Mixin\nOutside = vendor.make(P)\nBase = declarative_base()\n"
                "class Inline(A, make(P)): ...\nclass Named(A, Mixin): ...\nclass Aliased(A, Alias): ...\n"
                "class External(A, Outside): ...\nclass Sub(Named): ...\nclass First(Mixin, A): ...\n"
                "class Row(A, Base): ...\nclass Library(A, vendor.Mixin): ...\n"
            ),
            "src/app/n.py": "from app.m import A, Mixin\nclass Imported(A, Mixin): ...\n",
        },
    )
    for cls in (*(f"app.m.{name}" for name in ("Inline", "Named", "Aliased", "External", "Sub")), "app.n.Imported"):
        assert s.find_method(cls, "own") == "app.m.A.own", cls
        assert s.find_method(cls, "run") is None, cls
        assert s.is_subclass(cls, "app.m.P"), cls
    assert s.find_method("app.m.First", "own") is None
    assert s.classes["app.m.Named"].bases == ["app.m.A", "app.m.Mixin"]
    assert s.is_subclass("app.m.Sub", "app.m.Mixin")
    for name in ("Row", "Library"):
        assert s.find_method(f"app.m.{name}", "run") == "app.m.P.run", name


def test_diamond_order_and_the_next_method(tmp_path: Path) -> None:
    """The order is Python's; the search can start after a class, as ``super()`` does."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from kwik.crud import AutoCRUD\n"
                "Books = AutoCRUD[int, int, int, int, int]\n"
                "class Root(Books):\n    def create(self): ...\n"
                "class Left(Root): ...\n"
                "class Right(Root):\n    def create(self): ...\n    remove = AutoCRUD.delete\n    update = 1\n"
                "class Leaf(Left, Right): ...\n"
            )
        },
    )
    order = [f"app.m.{name}" for name in ("Leaf", "Left", "Right", "Root")]
    assert s.mro("app.m.Leaf") == [*order, AUTOCRUD]
    assert s.find_method("app.m.Leaf", "create") == "app.m.Right.create"
    assert s.find_method("app.m.Leaf", "create", after="app.m.Right") == "app.m.Root.create"
    assert s.find_method("app.m.Leaf", "create", after="app.m.Root") == f"{AUTOCRUD}.create"
    assert s.find_method("app.m.Leaf", "get") == f"{AUTOCRUD}.get"
    assert s.find_method("app.m.Leaf", "remove") == f"{AUTOCRUD}.delete"
    assert s.find_method("app.m.Leaf", "update") is None


def test_manifest_classes_reach_the_canonical_sqlalchemy_names(tmp_path: Path) -> None:
    """Every import path of a SQLAlchemy or FastAPI class is one name, also as a base in the manifest."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from fastapi.routing import APIRouter\nfrom sqlalchemy.ext.asyncio.session import AsyncSession\n"
            )
        },
    )
    assert s.module_globals["app.m"] == {"APIRouter": "fastapi.APIRouter", "AsyncSession": ASYNC_SESSION}
    assert ASYNC_SESSION in s.mro("kwik.database.KwikAsyncSession")
    assert "fastapi.APIRouter" in s.mro("kwik.routers.AuthenticatedRouter")


def test_attribute_types(tmp_path: Path) -> None:
    """An attribute is typed when every assignment agrees, an annotation decides, and a subclass can unset it."""
    s = project(
        tmp_path,
        {
            "src/app/auth.py": STORE,
            "src/app/m.py": (
                "from kwik.crud import AutoCRUD\nfrom .auth import Store\nfrom vendor import make\n"
                "class Svc:\n"
                "    declared: Store\n    level = Store()\n"
                "    def __init__(self, store: Store | None = None, other=None):\n"
                "        self.built = Store()\n        self.given = store\n        self.either = store or Store()\n"
                "        self.declared = other\n        self.changed = store\n        self.unknown = other\n"
                "        self.closed = store\n        self.typed: Store = other\n"
                "        self.left, self.right = other\n"
                "    def close(self):\n        self.closed = None\n        self.changed = make()\n"
                "    @property\n    def computed(self): ...\n"
                "class Child(Svc):\n    def __init__(self):\n        self.built = make()\n"
                "class Crud(AutoCRUD, Svc): ...\n"
            ),
        },
    )
    info = s.classes["app.m.Svc"]
    assert info.attributes == dict.fromkeys(["built", "given", "either", "closed", "typed", "level"], "app.auth.Store")
    assert info.unknown_attributes == {"changed", "unknown", "left", "right"}
    assert s.attribute_type("app.m.Svc", "declared") == "app.auth.Store"
    assert s.attribute_type("app.m.Child", "given") == "app.auth.Store"
    assert s.attribute_type("app.m.Child", "built") is None
    assert s.attribute_type("app.m.Svc", "computed") is None
    assert s.attribute_type("app.m.Crud", "given") is None
    assert s.type_of(expression("self.given"), s.functions["app.m.Svc.close"].scope) == "app.auth.Store"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("give(store)", "app.m.Store"),
        ("give(None or store)", "app.m.Store"),
        ("made()", "app.m.Store"),
        ("made().itself()", "app.m.Store"),
        ("Shop().itself()", "app.m.Shop"),
        ("through(store)", "app.m.Store"),
        # What a subclass has in the place of a method may give something else, unless it is in sight that it does not.
        ("Steady().make(store)", "app.m.Store"),
        ("Varied().make(store)", None),
        ("Varied().itself()", None),
        ("Typed().make(store)", "app.m.Store"),
        # What ``self`` is bound to again may be another object.
        ("Linked(store).last()", None),
        ("Linked(store).own()", "app.m.Linked"),
        ("either()", "app.m.Store"),
        ("one_of(store)", None),
        ("nothing()", None),
        ("items(store)", None),
        ("vendored()", None),
        ("later()", None),
        ("circle(store)", None),
    ],
)
def test_what_a_function_without_an_annotation_gives(tmp_path: Path, value: str, expected: str | None) -> None:
    """It is the class that all it returns have, which an annotation would name."""
    source = (
        "from vendor import make, wrap\nclass Store:\n    def itself(self): return self\nclass Other: ...\n"
        "def give(store: Store): return store\ndef made(): return Store()\n"
        "def through(store: Store): return give(store)\nclass Shop(Store): ...\n"
        "def either(x=None):\n    if x: return None\n    return Store()\n"
        "def one_of(store: Store):\n    if store: return store\n    return Other()\ndef nothing(): ...\n"
        "def items(store: Store): yield store\n@wrap\ndef vendored(): return Store()\n"
        "async def later(): return Store()\ndef circle(x): return circle(x)\n"
        "class Steady:\n    def make(self, store: Store): return store\n"
        "class Steadier(Steady):\n    def make(self, store): return Store()\n"
        "class Varied:\n    def make(self, store: Store): return store\n    def itself(self): return self\n"
        "class Variant(Varied):\n    def make(self, store): return Other()\n    def itself(self): return Other()\n"
        "class Typed:\n    def make(self, store) -> Store: ...\n"
        "class Untyped(Typed):\n    def make(self, store): return Other()\n"
        "class Linked:\n    def __init__(self, store: Store):\n        self.other, self.next = store, self\n"
        "    def last(self):\n        self = self.other\n        return self\n    def own(self): return self\n"
        f"def f(store: Store):\n    found = {value}\n    found\n"
    )
    assert local(project(tmp_path, {"src/app/m.py": source}), "app.m.f", "found") == expected


@pytest.mark.parametrize(
    ("entered", "expected"),
    [
        ("with lent(store) as found: ...", "app.m.Store"),
        ("async with lent_later(store) as found: ...", "app.m.Store"),
        ("with Itself() as found: ...", "app.m.Itself"),
        ("with Declared() as found: ...", "app.m.Declared"),
        ("with Below() as found: ...", "app.m.Below"),
        ("with Holds(store) as found: ...", "app.m.Store"),
        ("async with Later() as found: ...", "app.m.Later"),
        ("async with OwnSession(1) as found: ...", "app.m.OwnSession"),
        ("async with KwikClient(1) as found: ...", "kwik.testing.KwikClient"),
        ("with lent_later(store) as found: ...", "app.m.Store"),  # it becomes ``async with``
        ("with Later() as found: ...", "app.m.Later"),
        ("with Gives() as found: ...", None),
        ("with Hook() as found: ...", None),
        ("with store as found: ...", None),
    ],
)
def test_what_a_context_manager_without_an_annotation_gives(tmp_path: Path, entered: str, expected: str | None) -> None:
    """It is what the function yields, or what the method of the object returns, which may be the object itself."""
    source = (
        "from contextlib import asynccontextmanager, contextmanager\nfrom typing import Self\n"
        "from kwik.testing import KwikClient\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "from vendor import Hook, make\nclass Store: ...\n@contextmanager\ndef lent(store: Store): yield store\n"
        "@asynccontextmanager\nasync def lent_later(store: Store): yield store\n"
        "class Itself:\n    def __enter__(self): return self\n"
        "class Declared:\n    def __enter__(self) -> Self: ...\nclass Below(Itself): ...\n"
        "class Holds:\n    def __init__(self, store: Store): self.store = store\n"
        "    def __enter__(self): return self.store\n"
        "class Later:\n    async def __aenter__(self): return self\n"
        "class Gives:\n    def __enter__(self): return make()\nclass OwnSession(AsyncSession): ...\n"
        f"async def f(store: Store):\n    {entered}\n    found\n"
    )
    assert local(project(tmp_path, {"src/app/m.py": source}), "app.m.f", "found") == expected


REPLACED = {
    "result": ("def make(self): return self.store", "found = self.make()"),
    "itself": ("def make(self): return self", "found = self.make()"),
    "enter": ("def __enter__(self): return self.store", "with self as found: ..."),
    "manager": ("@contextmanager\n    def make(self): yield self.store", "with self.make() as found: ..."),
    "another name": ("def _make(self): return self.store\n    make = _make", "found = self.make()"),
}
"""A method of ``Repo`` without an annotation, and what uses it there, which knows no subclass."""
IN_ITS_PLACE = {
    "a mixin": "class Muted:\n    {}\nclass Quiet(Muted, Repo): ...\n",
    "a mixin of a library": "class Quiet(vendor.Muted, Repo): ...\n",
    "a lambda": "class Quiet(Repo):\n    {} = lambda self: Other()\n",
    "a class": "class Quiet(Repo):\n    {} = Other\n",
    "an attribute": "class Quiet(Repo):\n    def __init__(self):\n        self.{} = Other\n",
    "nothing": "class Quiet(Repo): ...\n",
}
"""What a subclass has in the place of that method, by its name or, for a mixin, as a method like it."""


@pytest.mark.parametrize("place", IN_ITS_PLACE)
@pytest.mark.parametrize("form", REPLACED)
def test_a_method_that_a_subclass_has_from_elsewhere(tmp_path: Path, form: str, place: str) -> None:
    """What it gives is not known, unless each class of the family has the same method."""
    method, use = REPLACED[form]
    name = "__enter__" if form == "enter" else "make"
    other = method.replace("self.store", "Other()").replace("return self", "return Other()")
    given = IN_ITS_PLACE[place].format(other if place == "a mixin" else name)
    source = (
        "import vendor\nfrom contextlib import contextmanager\nclass Store: ...\nclass Other: ...\n"
        f"class Repo:\n    def __init__(self, store: Store): self.store = store\n    {method}\n"
        f"    def f(self):\n        {use}\n        found\n{given}"
    )
    own = "app.m.Repo" if form == "itself" else "app.m.Store"
    found = local(project(tmp_path, {"src/app/m.py": source}), "app.m.Repo.f", "found")
    assert found == (own if place == "nothing" else None)


# -- values ----------------------------------------------------------------------------------------------------

FACTORIES = (
    "from kwik.database import (\n    async_session_scope, create_async_engine, create_async_session,\n"
    "    create_async_session_factory, create_engine, create_session, create_session_factory, session_scope,\n)\n"
    "from kwik.runner import AsyncRunner\n"
    "from kwik.testing.fixtures import rolled_back_session\n"
    "from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker\n"
    "from sqlalchemy.orm import Session, sessionmaker\n"
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("create_session(e)", SESSION),
        ("create_async_session(e)", ASYNC_SESSION),
        ("create_engine(e)", "sqlalchemy.Engine"),
        ("create_async_engine(e)", "sqlalchemy.ext.asyncio.AsyncEngine"),
        ("create_session_factory(e)", SESSIONMAKER),
        ("create_session_factory(e)()", SESSION),
        ("create_async_session_factory(e)()", ASYNC_SESSION),
        ("sessionmaker(e)", SESSIONMAKER),
        ("sessionmaker(e)()", SESSION),
        ("sessionmaker[Session](e)()", SESSION),
        ("sessionmaker(e, class_=AsyncSession)()", ASYNC_SESSION),
        ("sessionmaker(e, class_=unknown)()", None),
        ("async_sessionmaker(e)()", ASYNC_SESSION),
        ("Session(e)", SESSION),
        ("vendor(e)", None),
    ],
)
def test_factory_results(tmp_path: Path, value: str, expected: str | None) -> None:
    """The result of a factory is typed in a module and in a function, directly and through a name."""
    source = f"{FACTORIES}from vendor import vendor\nx = {value}\ndef f(e):\n    y = {value}\n    z = x\n"
    s = project(tmp_path, {"src/app/m.py": source, "src/app/n.py": "from . import m\ndef g():\n    w = m.x\n"})
    assert s.instance_types.get("app.m.x") == expected
    assert local(s, "app.m.f", "y") == expected
    assert local(s, "app.m.f", "z") == expected
    assert local(s, "app.n.g", "w") == expected


RETURNS = (
    "import contextlib\nimport functools\nimport typing\nfrom collections.abc import AsyncIterator, Generator\n"
    "from collections.abc import Iterator\nfrom contextlib import asynccontextmanager, contextmanager\n"
    "from typing import Annotated, Optional, Self, overload\n"
    "from vendor import made, retry\n"
    "class A:\n    def run(self): ...\nclass B: ...\n"
    "def plain() -> A: ...\ndef quoted() -> 'A': ...\ndef optional() -> Optional[A]: ...\n"
    "def either() -> A | None: ...\n"
    "def noted() -> Annotated[A, 1]: ...\ndef listed() -> list[A]: ...\ndef mixed() -> A | B: ...\ndef bare(): ...\n"
    "def nothing() -> None: ...\n"
    "def generated() -> A:\n    yield\n"
    "@retry\ndef retried() -> A: ...\n"
    "async def later() -> A: ...\n"
    "@contextmanager\ndef scope() -> Iterator[A]:\n    yield made\n"
    "@contextlib.contextmanager\ndef full() -> 'Generator[A, None, None]':\n    yield made\n"
    "@contextmanager\ndef odd() -> A:\n    yield made\n"
    "@asynccontextmanager\nasync def later_scope() -> AsyncIterator[A]:\n    yield made\n"
    "@overload\ndef over(x: int) -> B: ...\n@overload\ndef over(x: str) -> A: ...\ndef over(x) -> A: ...\n"
    "if made:\n    def agreed() -> A: ...\n    def differ() -> A: ...\n"
    "else:\n    def agreed() -> 'A': ...\n    def differ() -> B: ...\n"
    "class Proto(typing.Protocol):\n    def get(self) -> A: ...\n"
    "class Repo:\n"
    "    def get(self) -> A: ...\n    def same(self) -> Self: ...\n    def maybe(self) -> Self | None: ...\n"
    "    @classmethod\n    def new(cls) -> Self: ...\n    @staticmethod\n    def static() -> A: ...\n"
    "    @property\n    def prop(self) -> A: ...\n    @prop.setter\n    def prop(self, value): ...\n"
    "    @functools.cached_property\n    def cached(self) -> A: ...\n"
    "    @property\n    def me(self) -> Self: ...\n    @property\n    def untyped(self): ...\n"
    "    @property\n    @retry\n    def tried(self) -> A: ...\n"
    "    def fill(self, x):\n        self.prop = x\n"
    "class Sub(Repo): ...\n"
    "module_level = plain()\n"
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        *((f"{name}()", "A") for name in ("plain", "quoted", "optional", "either", "noted", "over", "agreed")),
        *(
            (f"{name}()", None)
            for name in ("mixed", "bare", "nothing", "generated", "retried", "later", "scope", "differ")
        ),
        ("listed()", "builtins.list"),
        ("await later()", "A"),
        ("await plain()", None),
        ("plain() or None", "A"),
        ("module_level", "A"),
        ("repo.get()", "A"),
        ("sub.get()", "A"),
        ("repo.static()", "A"),
        ("Repo.static()", "A"),
        ("proto.get()", None),
        ("repo.same()", "Repo"),
        ("sub.same()", "Sub"),
        ("sub.same().maybe().get()", "A"),
        ("Sub.new()", "Sub"),
        ("sub.new()", "Sub"),
        ("repo.prop", "A"),
        ("sub.cached", "A"),
        ("sub.me", "Sub"),
        ("sub.me.same().prop", "A"),
        ("Repo.prop", None),
        ("repo.get", None),
        ("repo.untyped", None),
        ("repo.tried", None),
        ("repo.prop()", None),
    ],
)
def test_return_annotations(tmp_path: Path, value: str, expected: str | None) -> None:
    """A call of a function of the project, and a property, have the annotated type, when nothing may change it."""
    source = f"{RETURNS}async def f(repo: Repo, sub: Sub, proto: Proto):\n    x = {value}\n"
    s = project(tmp_path, {"src/app/m.py": source})
    wanted = f"app.m.{expected}" if expected and "." not in expected else expected
    assert local(s, "app.m.f", "x") == wanted


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("with scope() as x: ...", "app.m.A"),
        ("with full() as x: ...", "app.m.A"),
        ("with odd() as x: ...", None),
        ("with generated() as x: ...", None),
        ("with plain() as x: ...", None),
        ("async with later_scope() as x: ...", "app.m.A"),
        ("with later_scope() as x: ...", "app.m.A"),  # it becomes ``async with``
        ("async with scope() as x: ...", None),
    ],
)
def test_context_managers_of_the_project(tmp_path: Path, statement: str, expected: str | None) -> None:
    """``with`` binds what the annotation of a ``contextmanager`` function says it yields."""
    s = project(tmp_path, {"src/app/m.py": f"{RETURNS}async def f():\n    {statement}\n"})
    assert local(s, "app.m.f", "x") == expected


def test_names_of_what_a_property_or_result_has(tmp_path: Path) -> None:
    """A method reached through a property or a result is named in its class."""
    s = project(tmp_path, {"src/app/m.py": f"{RETURNS}def f(repo: Repo): ...\n"})
    scope = s.functions["app.m.f"].scope
    for receiver in ("repo.prop", "repo.get()", "repo.me.same().cached", "plain()"):
        assert s.resolve(expression(f"{receiver}.run"), scope) == "app.m.A.run", receiver
    assert s.resolve(expression("Repo.prop.run"), scope) is None
    assert s.attribute_type("app.m.Sub", "me") == "app.m.Sub"


def test_a_sessionmaker_kept_in_a_module(tmp_path: Path) -> None:
    """Calling an instance of ``sessionmaker`` imported from another module gives a session."""
    s = project(
        tmp_path,
        {
            "src/app/db.py": FACTORIES + "Local = sessionmaker()\nAsyncLocal = async_sessionmaker()\n",
            "src/app/m.py": (
                "from . import db\nfrom .db import Local\n"
                "def f():\n    a = Local()\n    b = db.AsyncLocal()\n"
                "    with Local() as c: ...\n"
            ),
        },
    )
    assert [local(s, "app.m.f", name) for name in "abc"] == [SESSION, ASYNC_SESSION, SESSION]


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("with session_scope(session=x, commit=True) as s: ...", SESSION),
        ("async with async_session_scope(session=x) as s: ...", ASYNC_SESSION),
        ("with rolled_back_session(x) as s: ...", SESSION),
        ("async with rolled_back_session(x) as s: ...", ASYNC_SESSION),
        ("async with runner.transaction(commit=True) as s: ...", ASYNC_SESSION),
        ("async with x.transaction(commit=True) as s: ...", None),
        ("with create_session(x) as s: ...", SESSION),
        ("with x.open() as s: ...", None),
        ("s = request.app.state.SessionLocal()", SESSION),
        ("s = app.state.SessionLocal()", SESSION),
        ("make = app.state.SessionLocal; s = make()", SESSION),
        ("async with request.app.state.SessionLocal() as s: ...", ASYNC_SESSION),
        ("s = x.state.SessionLocal()", None),
        ("s = celery.state.SessionLocal()", None),
    ],
)
def test_context_manager_targets_and_the_application_factory(
    tmp_path: Path, statement: str, expected: str | None
) -> None:
    """The ``as`` target of kwik's session context managers, and the factory kwik keeps on the application."""
    source = f"{FACTORIES}runner = AsyncRunner(x)\nasync def f(x, request, app, celery):\n    {statement}\n"
    assert local(project(tmp_path, {"src/app/m.py": source}), "app.m.f", "s") == expected


def test_a_project_package_named_app_is_not_the_application(tmp_path: Path) -> None:
    """``app.state`` of a package named ``app`` is its submodule."""
    s = project(
        tmp_path,
        {
            "src/app/state.py": "class SessionLocal: ...\n",
            "src/app/m.py": "import app\nimport app.state\ndef f():\n    s = app.state.SessionLocal()\n",
        },
    )
    assert local(s, "app.m.f", "s") == "app.state.SessionLocal"


def test_a_local_with_several_assignments(tmp_path: Path) -> None:
    """A local is typed when all its assignments agree; None, and the name itself, say nothing."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                f"{FACTORIES}"
                "def agree(e, session: Session | None = None):\n"
                "    session = session or create_session(e)\n"
                "    with session_scope(session=session) as session: ...\n"
                "def later(e):\n    session = None\n    if e:\n        session = create_session(e)\n"
                "def differ(e):\n    session = create_session(e)\n    session = create_async_session(e)\n"
                "def rebound(session: Session, e):\n    session = e.other\n"
                "def cycle(e):\n    a = create_session(e)\n    b = a\n    a = b\n    b = create_engine(e)\n"
                "def walrus(e):\n    if (session := create_session(e)): ...\n"
                "def either(e):\n    session = create_session(e) if e else create_session(e)\n"
                "def outer(e):\n    session = create_session(e)\n    def inner():\n        copy = session\n"
                "def changed(e):\n    session = create_session(e)\n    def inner():\n"
                "        nonlocal session\n        session = e\n"
                "def changed_later(e):\n    def inner():\n        nonlocal session\n        session = e\n"
                "    session = create_session(e)\n"
                "def changed_in_class(e):\n    session = create_session(e)\n    class C:\n"
                "        nonlocal session\n        session = e\n"
                "def changed_deeper(e):\n    def middle():\n        nonlocal session\n        def inner():\n"
                "            nonlocal session\n            session = e\n    session = create_session(e)\n"
            )
        },
    )
    for function in ("agree", "later", "walrus", "either", "outer"):
        assert local(s, f"app.m.{function}", "session") == SESSION, function
    for function in ("differ", "rebound", "changed", "changed_later", "changed_in_class", "changed_deeper"):
        assert local(s, f"app.m.{function}", "session") is None, function
    assert (local(s, "app.m.cycle", "a"), local(s, "app.m.cycle", "b")) == (None, None)
    assert local(s, "app.m.outer.<locals>.inner", "copy") == SESSION


# -- pytest ----------------------------------------------------------------------------------------------------


def test_parameters_named_like_a_kwik_fixture(tmp_path: Path) -> None:
    """Parameters of tests and fixtures take the type of the manifest's fixture; those of other functions do not."""
    s = project(
        tmp_path,
        {
            "tests/conftest.py": (
                "import pytest\nfrom pytest import fixture\n"
                "@pytest.fixture(scope='session')\ndef thing(engine): ...\n"
                "@fixture\ndef other(admin_context): ...\n"
                "def helper(session): ...\n"
            ),
            "tests/test_m.py": (
                "import pytest\nfrom unittest.mock import patch\nfrom sqlalchemy.orm import Session\n"
                "class ApiClient: ...\n"
                "def test_f(session, user_factory, thing, client=None): ...\n"
                "def test_annotated(session: Session, client: ApiClient): ...\n"
                "@pytest.mark.parametrize('settings, x', [])\ndef test_given(settings, x, session): ...\n"
                "@pytest.mark.parametrize(('settings', 'x'), [])\ndef test_listed(settings, x, session): ...\n"
                "@patch('app.m.send')\n@patch('app.m.x', new=1)\ndef test_patched(client, session): ...\n"
                "class TestApi:\n    def test_m(self, session): ...\n"
                "def helper(session): ...\n"
            ),
        },
    )
    kwik_session = "kwik.database.KwikAsyncSession"
    assert local(s, "tests.conftest.thing", "engine") == "sqlalchemy.ext.asyncio.AsyncEngine"
    assert local(s, "tests.conftest.other", "admin_context") == "kwik.crud.context.Context"
    session, factory, thing, client = s.functions["tests.test_m.test_f"].parameters
    assert (session.type, session.fixture, session.annotation) == (kwik_session, "session", None)
    assert (factory.type, factory.fixture) == ("collections.abc.Callable", "user_factory")
    assert (thing.type, thing.fixture, client.type, client.fixture) == (None, None, None, None)
    session, client = s.functions["tests.test_m.test_annotated"].parameters
    assert (session.type, session.annotation, session.fixture) == (SESSION, SESSION, "session")
    assert (client.type, client.fixture) == ("tests.test_m.ApiClient", "client")
    for name in ("test_given", "test_listed"):
        assert [p.fixture for p in s.functions[f"tests.test_m.{name}"].parameters] == [None, None, "session"]
    assert [p.fixture for p in s.functions["tests.test_m.test_patched"].parameters] == [None, "session"]
    assert local(s, "tests.test_m.TestApi.test_m", "session") == kwik_session
    assert local(s, "tests.conftest.helper", "session") is None
    assert local(s, "tests.test_m.helper", "session") is None
    assert s.functions["tests.conftest.thing"].pytest_role == "fixture"
    assert s.functions["tests.test_m.TestApi.test_m"].pytest_role == "test"
    assert s.functions["tests.test_m.helper"].pytest_role is None


MOCKED = "from unittest.mock import MagicMock\nimport pytest\n"
TEST = "def test_f(session):\n    found = session.get(1)\n"


@pytest.mark.parametrize(
    "files",
    [
        {"tests/test_m.py": f"{MOCKED}@pytest.fixture\ndef session():\n    return MagicMock()\n{TEST}"},
        {
            "tests/conftest.py": f"{MOCKED}@pytest.fixture\ndef session():\n    return MagicMock()\n",
            "tests/test_m.py": TEST,
        },
        {"tests/conftest.py": f"{MOCKED}session = pytest.fixture(MagicMock)\n", "tests/test_m.py": TEST},
        {
            "tests/conftest.py": f"{MOCKED}session = pytest.fixture(scope='session')(MagicMock)\n",
            "tests/test_m.py": TEST,
        },
        {"tests/conftest.py": f"{MOCKED}x = pytest.fixture(MagicMock, name='session')\n", "tests/test_m.py": TEST},
        {
            "tests/conftest.py": f"{MOCKED}@pytest.fixture(name='session')\ndef fake():\n    return MagicMock()\n",
            "tests/test_m.py": TEST,
        },
    ],
)
def test_a_project_fixture_hides_the_kwik_fixture_type(tmp_path: Path, files: dict[str, str]) -> None:
    """When a fixture of the project fills the parameter, its type is what that fixture gives: here, unknown."""
    s = project(tmp_path, files)
    (session,) = s.functions["tests.test_m.test_f"].parameters
    assert (session.type, session.fixture) == (None, "session")
    assert local(s, "tests.test_m.test_f", "session") is None
    assert s.resolve(expression("session.get"), s.functions["tests.test_m.test_f"].scope) is None


def fixtures_of(s: SymbolIndex, function: RawFunction, name: str) -> list[str | None]:
    """Return the functions of the fixtures of the project that a request may get, None for one that is not known."""
    return [one and one.function and one.function.name for one in s.fixtures_filling(function, name)]


MAKES = "import pytest\nimport functools\nfrom kwik.database import create_session\n"
BODY = "(engine):\n    return create_session(engine)\n"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        # The marker is kept in a variable, called or not, also of another module, or in a ``partial``.
        ({"tests/test_m.py": f"{MAKES}fx = pytest.fixture\n@fx\ndef db{BODY}"}, "tests.test_m.db"),
        ({"tests/test_m.py": f"{MAKES}fx = pytest.fixture(scope='module')\n@fx\ndef db{BODY}"}, "tests.test_m.db"),
        ({"tests/test_m.py": f"{MAKES}fx = pytest.fixture(name='db')\n@fx\ndef other{BODY}"}, "tests.test_m.other"),
        (
            {"tests/test_m.py": f"{MAKES}fx = functools.partial(pytest.fixture, name='db')\n@fx()\ndef other{BODY}"},
            "tests.test_m.other",
        ),
        (
            {
                "tests/marks.py": "import pytest\nfx = pytest.fixture(scope='module')\n",
                "tests/test_m.py": f"{MAKES}from tests.marks import fx\n@fx\ndef db{BODY}",
            },
            "tests.test_m.db",
        ),
        # The function is given to the marker by hand.
        ({"tests/test_m.py": f"{MAKES}def raw{BODY}db = pytest.fixture(raw)\n"}, "tests.test_m.raw"),
        ({"tests/test_m.py": f"{MAKES}def raw{BODY}x = pytest.fixture(name='db')(raw)\n"}, "tests.test_m.raw"),
        (
            {
                "tests/fakes.py": f"{MAKES}def raw{BODY}made = pytest.fixture(raw)\n",
                "tests/test_m.py": "from tests.fakes import made as db\n",
            },
            "tests.fakes.raw",
        ),
        # A fixture has a second name, in the module that defines it or in another one.
        ({"tests/test_m.py": f"{MAKES}@pytest.fixture\ndef fake{BODY}db = fake\n"}, "tests.test_m.fake"),
        (
            {
                "tests/fakes.py": f"{MAKES}@pytest.fixture\ndef fake{BODY}",
                "tests/test_m.py": "from tests import fakes\ndb = fakes.fake\n",
            },
            "tests.fakes.fake",
        ),
        (
            {
                "tests/fakes.py": f"{MAKES}@pytest.fixture\ndef fake{BODY}db = fake\n",
                "tests/test_m.py": "from tests.fakes import db\n",
            },
            "tests.fakes.fake",
        ),
        # A plugin that lies beside the conftest that names it, or in a directory without ``__init__.py`` there.
        (
            {
                "tests/conftest.py": "pytest_plugins = ('beside',)\n",
                "tests/beside.py": f"{MAKES}@pytest.fixture\ndef db{BODY}",
            },
            "tests.beside.db",
        ),
        (
            {
                "tests/conftest.py": "pytest_plugins = ['support.more']\n",
                "tests/support/more.py": f"{MAKES}@pytest.fixture\ndef db{BODY}",
            },
            "tests.support.more.db",
        ),
    ],
)
def test_how_a_fixture_can_be_made(tmp_path: Path, files: dict[str, str], expected: str) -> None:
    """Each of these is what pytest gives a test that asks for ``db``, and nothing else can be."""
    test = "def test_f(db):\n    db.get(1)\n"
    s = project(tmp_path, files | {"tests/test_m.py": files.get("tests/test_m.py", "") + test})
    function = s.raw_functions[s.functions["tests.test_m.test_f"].scope]
    assert fixtures_of(s, function, "db") == [expected]
    assert s.functions[expected].pytest_role == "fixture"
    assert [parameter.fixture for parameter in s.functions[expected].parameters] == ["engine"]
    assert local(s, "tests.test_m.test_f", "db") == SESSION


@pytest.mark.parametrize("value", ["pytest.fixture(scope='module')", "functools.partial(pytest.fixture, name='db')"])
def test_a_marker_is_no_fixture(tmp_path: Path, value: str) -> None:
    """A variable that holds what makes fixtures has the name of none."""
    s = project(tmp_path, {"tests/test_m.py": f"{MAKES}db = {value}\ndef test_f(db): ...\n"})
    assert fixtures_of(s, s.raw_functions[s.functions["tests.test_m.test_f"].scope], "db") == []


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        ("'client, x', [], indirect=True", ["client", None, "session"]),
        ("'client, x', [], True", ["client", None, "session"]),
        ("('client', 'x'), [], indirect=['client']", ["client", None, "session"]),
        ("('client', 'x'), [], indirect=['x']", [None, None, "session"]),
        ("('client', 'x'), [], indirect=False", [None, None, "session"]),
        ("('client', 'x'), [], indirect=NAMES", [None, None, "session"]),
    ],
)
def test_indirect_parameters(tmp_path: Path, mark: str, expected: list[str | None]) -> None:
    """A fixture fills the parameters that ``indirect`` gives to it, and the values of the mark the others."""
    source = f"import pytest\n@pytest.mark.parametrize({mark})\ndef test_f(client, x, session): ...\n"
    s = project(tmp_path, {"tests/test_m.py": source})
    assert [parameter.fixture for parameter in s.functions["tests.test_m.test_f"].parameters] == expected


def test_a_name_that_is_a_fixture_twice(tmp_path: Path) -> None:
    """Which of the two is there may depend on a condition, so both count."""
    fixture = "import pytest\n@pytest.fixture\ndef {}(): ...\n"
    source = f"{fixture.format('own')}db = own\nif own:\n    from tests.fakes import other as db\ndef test_f(db): ...\n"
    s = project(tmp_path, {"tests/fakes.py": fixture.format("other"), "tests/test_m.py": source})
    function = s.raw_functions[s.functions["tests.test_m.test_f"].scope]
    assert set(fixtures_of(s, function, "db")) == {"tests.test_m.own", "tests.fakes.other"}


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        ("@pytest.fixture\ndef db(): ...\n", ["tests.plugin.db"]),
        ("@pytest.fixture(name=str())\ndef made(): ...\n", ["tests.plugin.made", None]),
        ("", []),
    ],
)
def test_a_fixture_that_asks_for_its_own_name(tmp_path: Path, other: str, expected: list[str | None]) -> None:
    """It gets the next one out, which is known when nothing else has the name."""
    files = {
        "tests/conftest.py": "pytest_plugins = ['tests.plugin', 'tests.second']\n",
        "tests/plugin.py": f"import pytest\n{other}",
        "tests/second.py": "import pytest\n@pytest.fixture\ndef db(db): ...\n",
    }
    s = project(tmp_path, files)
    assert fixtures_of(s, s.raw_functions[s.functions["tests.second.db"].scope], "db") == expected


@pytest.mark.parametrize(
    ("source", "leads"),
    [
        ("def test_d(thing): ...\n", True),
        ("@pytest.fixture\ndef other(thing): ...\ndef test_d(other): ...\n", True),
        ("pytestmark = pytest.mark.usefixtures('thing')\ndef test_d(): ...\n", True),
        # A mark may be in a variable, also of another module, and in a list there.
        ("db = pytest.mark.usefixtures('thing')\n@db\ndef test_d(): ...\n", True),
        ("from tests.base import with_thing\n@with_thing\nclass TestD:\n    def test_d(self): ...\n", True),
        ("db = [pytest.mark.usefixtures('thing')]\nmarks = db\npytestmark = marks\ndef test_d(): ...\n", True),
        ("db = pytest.mark.usefixtures('thing')\npytestmark = [pytest.mark.slow, db]\ndef test_d(): ...\n", True),
        ("db = pytest.mark.usefixtures('thing')\ndb = pytest.mark.slow\ndef test_d(): ...\n", False),
        ("def test_d(request):\n    request.getfixturevalue('thing')\n", True),
        # It may be any fixture.
        (
            (
                "@pytest.fixture\ndef get(request):\n    return lambda name: request.getfixturevalue(name)\n"
                "def test_d(get): ...\n"
            ),
            True,
        ),
        ("@pytest.mark.parametrize(NAMES, [])\ndef test_d(thing): ...\n", True),
        # The tests of a base class run in the classes that derive from it, and pytest runs those of ``unittest``.
        ("from tests.base import Base\nclass TestD(Base): ...\n", True),
        (
            (
                "import unittest\nclass Books(unittest.TestCase):\n    @pytest.fixture(autouse=True)\n"
                "    def setup(self, thing): ...\n    def test_d(self): ...\n"
            ),
            True,
        ),
        # A fixture of kwik requests one of the project.
        ("def test_d(client): ...\n", True),
        ("def test_d(session): ...\n", False),
        ("def helper(thing): ...\nclass Other:\n    def test_d(self, thing): ...\ndef test_d(): ...\n", False),
    ],
)
def test_the_tests_that_lead_to_a_fixture(tmp_path: Path, source: str, *, leads: bool) -> None:
    """What a deeper conftest puts in the place of kwik's session counts when a test there leads to the fixture."""
    files = {
        "tests/conftest.py": (
            "import pytest\n@pytest.fixture\ndef thing(session): ...\n@pytest.fixture\ndef kwik_app(thing): ...\n"
        ),
        "tests/base.py": (
            "import pytest\nwith_thing = pytest.mark.usefixtures('thing')\n"
            "class Base:\n    def test_b(self, thing): ...\n"
        ),
        "tests/test_a.py": "def test_a(thing): ...\n",
        "tests/deep/conftest.py": "import pytest\n@pytest.fixture\ndef session(): ...\n",
        "tests/deep/test_d.py": f"import pytest\n{source}",
    }
    s = project(tmp_path, files)
    found = s.fixtures_filling(s.raw_functions[s.functions["tests.conftest.thing"].scope], "session")
    assert {one and (one.kwik or one.function.name) for one in found} == (
        {"session", "tests.deep.conftest.session"} if leads else set()
    )


FROM_PLUGINS = {
    "('tests.one', 'tests.two')": "tests.two.session",
    "('tests.two', 'tests.one')": "tests.one.session",
    # Each is loaded once, and before those that it names.
    "('tests.two', 'tests.one', 'tests.two')": "tests.one.session",
    "('tests.names_two', 'tests.one')": "tests.one.session",
    "('tests.one', 'tests.names_two')": "tests.two.session",
    "('tests.names_two', 'tests.names_two')": "tests.two.session",
    "('kwik.testing.fixtures', 'tests.one')": "tests.one.session",
    "('tests.one', 'kwik.testing.fixtures')": "session",
    "('tests.one', 'kwik.testing.fixtures', 'tests.two')": "tests.two.session",
    "('tests.one', 'kwik.testing.fixtures', 'kwik.testing.fixtures.factories')": "session",
    "NAMES": "tests.one.session tests.two.session",
}


@pytest.mark.parametrize("plugins", FROM_PLUGINS)
def test_the_order_of_the_plugins(tmp_path: Path, plugins: str) -> None:
    """The one that pytest loads last wins, also over that of kwik."""
    fixture = "import pytest\n@pytest.fixture\ndef session(): ...\n"
    files = {
        "tests/conftest.py": f"pytest_plugins = {plugins}\n",
        "tests/one.py": fixture,
        "tests/two.py": fixture,
        "tests/names_two.py": "pytest_plugins = 'tests.two'\n",
        "tests/test_m.py": "def test_f(session): ...\n",
    }
    s = project(tmp_path, files)
    function = s.raw_functions[s.functions["tests.test_m.test_f"].scope]
    found = s.fixtures_filling(function, "session") or [s.kwik_fixture_at("session", function)]
    assert " ".join(one.kwik or one.function.name for one in found if one) == FROM_PLUGINS[plugins]


def test_the_plugins_of_a_test_module(tmp_path: Path) -> None:
    """They are loaded after those of the conftest."""
    fixture = "import pytest\n@pytest.fixture\ndef db(): ...\n"
    files = {
        "tests/conftest.py": "pytest_plugins = ('tests.one',)\n",
        "tests/one.py": fixture,
        "tests/two.py": fixture,
        "tests/a_test.py": "pytest_plugins = ('tests.two',)\ndef test_f(db): ...\n",
    }
    s = project(tmp_path, files)
    assert s.registered_plugins() == ("tests.one", "tests.two")
    assert fixtures_of(s, s.raw_functions[s.functions["tests.a_test.test_f"].scope], "db") == ["tests.two.db"]


def test_a_name_that_is_new_in_a_plugin_before_that_of_kwik(tmp_path: Path) -> None:
    """Kwik's plugin of 1.x has no fixture of that name, so the one of the project is what the tests get."""
    fixture = "import pytest\n@pytest.fixture\ndef {}(): ...\n"
    files = {
        "tests/conftest.py": "pytest_plugins = ('tests.one', 'kwik.testing.fixtures')\n",
        "tests/one.py": fixture.format("sync_session") + fixture.format("engine"),
        "tests/test_m.py": "def test_f(sync_session, engine): ...\n",
    }
    s = project(tmp_path, files)
    function = s.raw_functions[s.functions["tests.test_m.test_f"].scope]
    assert fixtures_of(s, function, "sync_session") == ["tests.one.sync_session"]
    assert fixtures_of(s, function, "engine") == []


def test_a_module_that_nothing_loads(tmp_path: Path) -> None:
    """Its fixtures may be meant when there is no other, but not next to those of a plugin."""
    fixture = "import pytest\n@pytest.fixture\ndef {}(): ...\n"
    files = {
        "tests/conftest.py": "pytest_plugins = ['tests.plugin']\n",
        "tests/plugin.py": fixture.format("db"),
        "tests/unused.py": fixture.format("db") + fixture.format("other"),
        "tests/test_m.py": "def test_f(db, other): ...\n",
    }
    s = project(tmp_path, files)
    function = s.raw_functions[s.functions["tests.test_m.test_f"].scope]
    assert fixtures_of(s, function, "db") == ["tests.plugin.db"]
    assert fixtures_of(s, function, "other") == ["tests.unused.other", None]


def test_a_kwik_fixture_under_another_name(tmp_path: Path) -> None:
    """A fixture of kwik that is imported under another name, or gets a second one, is still that fixture."""
    files = {
        "tests/conftest.py": (
            "import pytest\nfrom kwik.testing.fixtures import session as kwik_session, user_factory\n"
            "users = user_factory\n@pytest.fixture\ndef session(kwik_session):\n    return kwik_session\n"
        ),
        "tests/test_m.py": "def test_f(session, users): ...\n",
    }
    s = project(tmp_path, files)
    assert [p.fixture for p in s.functions["tests.conftest.session"].parameters] == ["session"]
    assert local(s, "tests.conftest.session", "kwik_session") == "kwik.database.KwikAsyncSession"
    assert [p.fixture for p in s.functions["tests.test_m.test_f"].parameters] == ["session", "user_factory"]


def test_what_a_library_puts_in_the_place_of_a_kwik_fixture(tmp_path: Path) -> None:
    """Tests that import something of the name may get another fixture; elsewhere such an import says nothing."""
    test = "def test_f(session, client): ...\n"
    files = {
        "tests/conftest.py": "from vendor.fixtures import make as session\n",
        "tests/test_m.py": test,
        "src/app/m.py": "from vendor import client\n",
    }
    s = project(tmp_path, files)
    session, client = s.functions["tests.test_m.test_f"].parameters
    assert (session.type, client.type) == (None, "kwik.testing.KwikClient")


def test_the_annotation_of_a_fixture_parameter_wins(tmp_path: Path) -> None:
    """A test's annotation decides the type of a parameter, also one named like a kwik fixture."""
    s = project(
        tmp_path,
        {
            "tests/conftest.py": f"{MOCKED}@pytest.fixture\ndef client():\n    return MagicMock()\n",
            "tests/test_m.py": (
                f"{MOCKED}def test_f(session: MagicMock, client):\n    found = session.get(1)\n    client.get('/')\n"
            ),
        },
    )
    session, client = s.functions["tests.test_m.test_f"].parameters
    assert (session.type, session.fixture) == ("unittest.mock.MagicMock", "session")
    assert (client.type, client.fixture) == (None, "client")
    scope = s.functions["tests.test_m.test_f"].scope
    assert s.resolve(expression("session.get"), scope) == "unittest.mock.MagicMock.get"
    assert s.resolve(expression("client.get"), scope) is None


def test_a_name_rebound_from_its_own_attribute_or_call_is_unknown(tmp_path: Path) -> None:
    """``x = x.attr`` and ``x = x.method()`` change the class of ``x``, unless the attribute has the same class."""
    s = project(
        tmp_path,
        {
            "src/app/db.py": (
                "from sqlalchemy.orm import Session\n"
                "class Other:\n    def execute(self): ...\n"
                "class Db:\n    session: Other\n    parent: Other\n"
                "    def execute(self): ...\n    def child(self): ...\n"
                "db = Db()\n"
            ),
            "src/app/m.py": (
                "from sqlalchemy.orm import Session\nfrom .db import Db\n"
                "def attribute(db: Db):\n    db = db.session\n    db.execute()\n"
                "def call(db: Db):\n    db = db.child()\n"
                "def chain(db: Db):\n    db = db.session.execute\n"
                "def loop(db: Db):\n    while db:\n        db = db.parent\n"
                "def connection(db: Session):\n    db = db.connection()\n"
                "def branch(db: Db):\n    db = (db or Db()).session\n"
                "class Node:\n    parent: 'Node | None'\n    other: Db\n"
                "def node(db: Node):\n    while db:\n        db = db.parent\n"
                "def node_or(db: Node):\n    db = (db or Node()).parent.parent\n"
                "def same(db: Db):\n    db = db\n"
                "def either(db: Db):\n    db = db or Db()\n"
            ),
            "src/app/n.py": "from .db import db\ndb = db.session\n",
        },
    )
    for function in ("attribute", "call", "chain", "loop", "connection", "branch"):
        assert local(s, f"app.m.{function}", "db") is None, function
        assert s.resolve(expression("db.execute"), s.functions[f"app.m.{function}"].scope) is None, function
    for function in ("node", "node_or"):
        assert local(s, f"app.m.{function}", "db") == "app.m.Node", function
    for function in ("same", "either"):
        assert local(s, f"app.m.{function}", "db") == "app.db.Db", function
    assert "db" not in s.module_globals["app.n"]
    assert "app.n.db" not in s.instance_types


def test_long_chains_are_typed_in_linear_time(tmp_path: Path) -> None:
    """Each expression is typed once, however long the chain of calls or attributes."""
    calls = "".join(f".where(c{number})" for number in range(CHAIN))
    attributes = ".".join(f"a{number}" for number in range(CHAIN))
    source = (
        "from sqlalchemy import select\nfrom vendor import Book, x\n"
        f"stmt = select(Book){calls}\ndeep = x.{attributes}\n"
        f"def f(y):\n    stmt = select(Book){calls}\n    deep = y.{attributes}\n    deep.run()\n"
    )
    start = time.process_time()
    s = project(tmp_path, {"src/app/m.py": source})
    assert time.process_time() - start < CHAIN_SECONDS
    assert local(s, "app.m.f", "stmt") is None


def test_names_with_several_paths_to_their_definition(tmp_path: Path) -> None:
    """A name reached along many paths is defined once, in a module, through ``resolve`` and through ``lookup``."""
    twice = "".join(f"x{number + 1} = x{number}\n" * 2 for number in range(CHAIN))
    branches = "".join(
        f"if v.c:\n    a{number + 1} = a{number}\n    b{number + 1} = b{number}\n"
        f"else:\n    a{number + 1} = b{number}\n    b{number + 1} = a{number}\n"
        for number in range(CHAIN)
    )
    ring = "".join(f"r{number % 20} = r{(number * 7 + number // 20) % 20}\n" for number in range(4 * CHAIN))
    body = "".join(f"    {line}\n" for line in twice.splitlines())
    source = (
        f"from vendor import v\nclass A: ...\nx0 = v()\nx0 = v.b\n{twice}a0 = v.a\nb0 = v.b\n{branches}"
        f"r0 = v.r\n{ring}def f(x0):\n{body}def g(x0: A):\n{body}"
    )
    start = time.process_time()
    s = project(tmp_path, {"src/app/m.py": source})
    unknown, known = s.functions["app.m.f"].scope, s.functions["app.m.g"].scope
    last = f"x{CHAIN}"
    assert s.resolve(expression(f"{last}.run"), unknown) is None
    assert (s.lookup(last, unknown), s.lookup(last, known)) == (None, None)
    assert s.type_of(expression(last), known) == "app.m.A"
    assert time.process_time() - start < CHAIN_SECONDS


def test_star_imports_with_several_paths(tmp_path: Path) -> None:
    """Star imports that reach a module along many paths are followed once."""
    files = {
        f"src/app/{side}{level}.py": f"from .a{level + 1} import *\nfrom .b{level + 1} import *\n"
        for level in range(CHAIN)
        for side in "ab"
    }
    files |= {f"src/app/a{CHAIN}.py": "class Book: ...\n", f"src/app/b{CHAIN}.py": "from .a0 import *\n"}
    start = time.process_time()
    s = project(tmp_path, files)
    assert time.process_time() - start < CHAIN_SECONDS
    assert s.module_globals["app.a0"] == {"Book": f"app.a{CHAIN}.Book"}


def test_names_may_depend_on_each_other_deeply(tmp_path: Path) -> None:
    """The depth of the dependencies is not limited by the interpreter's default recursion limit."""
    count = sys.getrecursionlimit()
    steps = "".join(f"    x{number} = x{number + 1}\n" for number in range(count))
    s = project(tmp_path, {"src/app/m.py": f"{STORE}def f(x{count}: Store):\n{steps}"})
    assert local(s, "app.m.f", "x0") == "app.m.Store"
    assert sys.getrecursionlimit() == count


@pytest.mark.parametrize("indent", ["", "    "])
@pytest.mark.parametrize(
    "statement",
    [
        "x = x" + "".join(f".where(c{number})" for number in range(CHAIN)),
        "x = x" + ".parent" * CHAIN,
        "with x" + "".join(f".where(c{number})" for number in range(CHAIN)) + " as x: ...",
        "x = (x or y)" + ".where(x)" * CHAIN,
    ],
)
def test_long_chains_that_rebind_their_own_name(tmp_path: Path, statement: str, indent: str) -> None:
    """A chain that starts from the name it binds is evaluated a few times, not once per path through it."""
    header = "from sqlalchemy import select\nfrom vendor import Book, y\n" + ("def f():\n" if indent else "")
    source = f"{header}{indent}x = select(Book)\n{indent}{statement}\n{indent}{statement}\n"
    start = time.process_time()
    s = project(tmp_path, {"src/app/m.py": source})
    assert time.process_time() - start < CHAIN_SECONDS
    scope = s.functions["app.m.f"].scope if indent else s.module_scopes["app.m"]
    assert s.type_of(expression("x"), scope) is None


def test_an_import_of_an_unknown_module_hides_earlier_names(tmp_path: Path) -> None:
    """``from vendor import *`` may rebind any name bound before it."""
    s = project(
        tmp_path,
        {
            "src/app/models.py": "class Book: ...\n",
            "src/app/before.py": "from app.models import Book\nfrom vendor import *\ndef f(b: Book): ...\n",
            "src/app/after.py": "from vendor import *\nfrom app.models import Book\ndef f(b: Book): ...\n",
            "src/app/star.py": "from vendor import *\nfrom app.models import *\ndef f(b: Book): ...\n",
            "src/app/compat.py": "from vendor import *\n",
            "src/app/closed.py": "from vendor import *\n__all__ = ['thing']\n",
            "src/app/grown.py": "from vendor import *\n__all__ = ['thing']\n__all__.append('Book')\n",
            "src/app/late.py": "from app.models import Book\nfrom app.grown import *\ndef f(b: Book): ...\n",
            "src/app/through.py": "from app.models import Book\nfrom app.compat import *\ndef f(b: Book): ...\n",
            "src/app/listed.py": "from app.models import Book\nfrom app.closed import *\ndef f(b: Book): ...\n",
        },
    )
    for module in ("before", "through", "late"):
        assert "Book" not in s.module_globals[f"app.{module}"], module
        assert s.functions[f"app.{module}.f"].parameters[0].type is None, module
    for module in ("after", "star", "listed"):
        assert s.module_globals[f"app.{module}"]["Book"] == "app.models.Book", module
        assert s.functions[f"app.{module}.f"].parameters[0].type == "app.models.Book", module


def test_a_kwik_class_without_a_row_for_a_private_name_ends_the_search(tmp_path: Path) -> None:
    """The table lists the public methods of kwik: it may define any other name, which a later class then does not."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from kwik.crud import AutoCRUD\n"
                "class Mixin:\n    tag: int\n    def run(self): ...\n    def _run(self): ...\n    def get(self): ...\n"
                "class C(AutoCRUD, Mixin): ...\n"
            )
        },
    )
    assert s.find_method("app.m.C", "run") == "app.m.Mixin.run"
    assert s.find_method("app.m.C", "_run") is None
    assert s.attribute_type("app.m.C", "tag") is None
    assert s.find_method("app.m.C", "get") == f"{AUTOCRUD}.get"
    assert s.find_method("kwik.crud.users._CRUDUsers", "get") == f"{AUTOCRUD}.get"
    assert s.find_method("app.m.Mixin", "run") == "app.m.Mixin.run"


def test_mapped_attributes_have_the_type_of_their_value(tmp_path: Path) -> None:
    """``Mapped[X]``, also optional, types the attribute ``X``, and that is ``list`` for ``Mapped[list[X]]``."""
    s = project(
        tmp_path,
        {
            "src/app/models.py": (
                "from typing import Optional\nfrom sqlalchemy.orm import Mapped\n"
                "class Shelf: ...\nclass Row: ...\n"
                "class Book:\n"
                "    shelf: Mapped[Shelf]\n    maybe: Mapped[Shelf | None]\n    other: Mapped[Optional[Shelf]]\n"
                "    quoted: Mapped['Shelf']\n    count: Mapped[int]\n"
                "    rows: Mapped[list[Row]]\n    quoted_rows: Mapped['list[Row]']\n"
                "    maybe_rows: Mapped[list[Row] | None]\n    other_rows: Mapped[Optional[list[Row]]]\n"
                "    items: Mapped[made[Row]]\n"
            )
        },
    )
    info = s.classes["app.models.Book"]
    shelf = "app.models.Shelf"
    assert info.annotations == {
        "shelf": shelf,
        "maybe": shelf,
        "other": shelf,
        "quoted": shelf,
        "count": "builtins.int",
        **dict.fromkeys(("rows", "quoted_rows", "maybe_rows", "other_rows"), "builtins.list"),
    }
    assert info.unknown_attributes == {"items"}


def test_a_mapped_attribute_of_the_class_is_not_its_value(tmp_path: Path) -> None:
    """``Book.shelf`` is a column or relationship, ``book.shelf`` a shelf."""
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from sqlalchemy import select\nfrom sqlalchemy.orm import Mapped\n"
                "class Shelf:\n    def has(self): ...\n"
                "class Book:\n    shelf: Mapped[Shelf]\n    title: Mapped[str]\n    plain: Shelf\n"
                "def f(book: Book):\n    stmt = select(Book).where(Book.shelf.has(), Book.title.contains('x'))\n"
                "    column = Book.shelf\n    value = book.shelf\n    plain = Book.plain\n"
            )
        },
    )
    info = s.functions["app.m.f"]
    calls = [node.func for node in m.findall(info.node, m.Call()) if isinstance(node, libcst.Call)]
    resolved = {s.resolve(func, info.scope) for func in calls}
    assert resolved == {"app.m.Book.shelf.has", "app.m.Book.title.contains", "sqlalchemy.select", None}
    assert local(s, "app.m.f", "column") is None
    assert local(s, "app.m.f", "value") == local(s, "app.m.f", "plain") == "app.m.Shelf"
    assert s.resolve(expression("book.shelf.has"), info.scope) == "app.m.Shelf.has"


def test_the_first_parameter_of_a_class_level_method_is_the_class(tmp_path: Path) -> None:
    """``cls`` is never an instance: it is the class where the decorator says so, else unknown."""
    decorators = {
        "classmethod": "classmethod",
        "declared": "declared_attr",
        "directive": "orm.declared_attr.directive",
        "expression": "total.expression",
        "comparator": "total.comparator",
        "inplace": "total.inplace.expression",
        "validator": "field_validator('shelf')",
        "before": "model_validator(mode='before')",
    }
    methods = "".join(
        f"    @{decorator}\n    def {name}(cls, x=None):\n        found = cls.shelf\n        made = cls()\n"
        for name, decorator in decorators.items()
    )
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from pydantic import field_validator, model_validator\nfrom sqlalchemy import orm\n"
                "from sqlalchemy.ext.hybrid import hybrid_property\nfrom sqlalchemy.orm import Mapped, declared_attr\n"
                "class Shelf:\n    def has(self): ...\n"
                "class Book:\n    shelf: Mapped[Shelf]\n    def load(self): ...\n"
                "    @hybrid_property\n    def total(self):\n        return self.shelf\n"
                f"{methods}"
                "    @total.expression\n    def named_self(self):\n        found = self.shelf\n"
                "    def __init_subclass__(cls):\n        found = cls.shelf\n"
            )
        },
    )
    proven = {"classmethod", "declared", "directive", "expression", "comparator", "inplace"}
    for name in (*decorators, "named_self", "__init_subclass__"):
        scope = s.functions[f"app.m.Book.{name}"].scope
        first = "self" if name == "named_self" else "cls"
        assert local(s, f"app.m.Book.{name}", first) is None, name
        assert local(s, f"app.m.Book.{name}", "found") is None, name
        assert s.resolve(expression(f"{first}.shelf.has"), scope) != "app.m.Shelf.has", name
        is_class = name in {*proven, "named_self", "__init_subclass__"}
        assert s.resolve(expression(f"{first}.load"), scope) == ("app.m.Book.load" if is_class else None), name
        if name in decorators:
            assert local(s, f"app.m.Book.{name}", "made") == ("app.m.Book" if name in proven else None), name
    scope = s.functions["app.m.Book.total"].scope
    assert s.resolve(expression("self.shelf.has"), scope) == "app.m.Shelf.has"


def test_the_session_of_a_kwik_context_is_async(tmp_path: Path) -> None:
    """The context types of kwik derive from ``Context``, whose session is an ``AsyncSession`` in 2.0."""
    aliases = {
        "b": "kwik.crud.context.UserCtx",
        "c": "kwik.crud.context.MaybeUserCtx",
        "d": "kwik.crud.context.NoUserCtx",
        "e": "kwik.dependencies.context.UserContext",
        "g": "kwik.dependencies.context.NoUserContext",
        "h": "kwik.dependencies.api_key.ApiKeyContext",
    }
    reads = "".join(f"    s{name} = {name}.session\n" for name in ("a", *aliases))
    s = project(
        tmp_path,
        {
            "src/app/m.py": (
                "from kwik.crud import Context, MaybeUserCtx, NoUserCtx, UserCtx\n"
                "from kwik.dependencies import ApiKeyContext, NoUserContext, UserContext\n"
                "def f(a: Context, b: UserCtx, c: MaybeUserCtx, d: NoUserCtx, e: UserContext, g: NoUserContext,"
                f" h: ApiKeyContext):\n{reads}"
            ),
            "tests/test_m.py": "def test_f(admin_context):\n    session = admin_context.session\n",
        },
    )
    for name in ("a", *aliases):
        assert local(s, "app.m.f", f"s{name}") == ASYNC_SESSION, name
    for alias in aliases.values():
        assert s.is_subclass(alias, CONTEXT), alias
    assert local(s, "tests.test_m.test_f", "session") == ASYNC_SESSION


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("x = sqlalchemy.create_engine(url)", names.ENGINE),
        ("x = create_async_engine(url)", names.ASYNC_ENGINE),
        ("x = engine.connect()", names.CONNECTION),
        ("with engine.connect() as x: ...", names.CONNECTION),
        ("with engine.begin() as x: ...", names.CONNECTION),
        ("x = engine.begin()", None),
        ("x = session.connection()", names.CONNECTION),
        ("x = aengine.connect()", names.ASYNC_CONNECTION),
        ("x = await aengine.connect()", names.ASYNC_CONNECTION),
        ("async with aengine.connect() as x: ...", names.ASYNC_CONNECTION),
        ("async with aengine.begin() as x: ...", names.ASYNC_CONNECTION),
        ("x = await asession.connection()", names.ASYNC_CONNECTION),
        # a coroutine in right code, of which nothing is called; code of 1.x takes it for the connection
        ("x = asession.connection()", names.ASYNC_CONNECTION),
        ("with other.connect() as x: ...", None),
    ],
)
def test_engines_and_connections(tmp_path: Path, statement: str, expected: str | None) -> None:
    """Engines made by SQLAlchemy, and the connections of engines and sessions."""
    source = (
        "import sqlalchemy\nfrom sqlalchemy import Engine\n"
        "from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine\n"
        "from sqlalchemy.orm import Session\n"
        "async def f(url, engine: Engine, aengine: AsyncEngine, session: Session, asession: AsyncSession, other):\n"
        f"    {statement}\n"
    )
    assert local(project(tmp_path, {"src/app/m.py": source}), "app.m.f", "x") == expected


def test_a_connection_in_code_that_is_written_for_a_sync_session(tmp_path: Path) -> None:
    """A plain function has the connection, and not a coroutine: it is to be converted yet."""
    source = "from sqlalchemy.ext.asyncio import AsyncSession\ndef f(s: AsyncSession):\n    x = s.connection()\n"
    source += "    y = x.execution_options(a=1)\n"
    s = project(tmp_path, {"src/app/m.py": source})
    assert [local(s, "app.m.f", name) for name in "xy"] == [names.ASYNC_CONNECTION, names.ASYNC_CONNECTION]


def test_the_factories_and_context_managers_are_rows_of_the_table() -> None:
    """The kwik names whose results are known are names of the API table."""
    assert {*names.FACTORY_RESULTS, *names.SESSION_CONTEXTS} <= Manifest.load().symbols.keys()


SUMMARY = """
import dataclasses, json, sys
from pathlib import Path
from tests.convert.conftest import build

s = build(Path(sys.argv[1]))
print(json.dumps({
    "functions": [
        [name, f.module, dataclasses.astuple(f.span), f.class_name, f.decorators, f.is_async, f.is_generator,
         [dataclasses.astuple(p) for p in f.parameters], list(f.local_types.items()), f.pytest_role]
        for name, f in s.functions.items()
    ],
    "classes": [
        [name, c.bases, list(c.annotations.items()), list(c.attributes.items()), sorted(c.unknown_attributes)]
        for name, c in s.classes.items()
    ],
    "module_globals": [[module, list(table.items())] for module, table in s.module_globals.items()],
    "instance_types": list(s.instance_types.items()),
    "results_of": list(s.results_of.items()),
}))
"""
SEEDS = ("1", "2")


def test_the_index_does_not_depend_on_the_hash_seed(tmp_path: Path, convert_index: Path) -> None:
    """Two runs index a project identically, in the same order."""
    exported = "".join(f"class Model{number}: ...\n" for number in range(CHAIN))
    project(
        tmp_path,
        {
            "src/app/models/__init__.py": "from .a import *\nfrom .b import *\n",
            "src/app/models/a.py": exported,
            "src/app/models/b.py": exported.replace("Model", "Other"),
            "src/app/m.py": "from .models import *\ndef f(x: Model1, y: Other2):\n    z = Model3()\n",
        },
    )
    tool = Path(__file__).resolve().parents[2]
    for path in (tmp_path, convert_index):
        outputs = {
            subprocess.run(  # noqa: S603
                [sys.executable, "-c", SUMMARY, str(path)],
                cwd=tool,
                env={**os.environ, "PYTHONHASHSEED": seed},
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            for seed in SEEDS
        }
        assert len(outputs) == 1
        assert json.loads(outputs.pop())["functions"]
