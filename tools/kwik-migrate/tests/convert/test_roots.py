"""Tests for the async and sync roots of a project, and for what is reachable from them."""

import random
import time
from pathlib import Path

import pytest
from kwik_migrate.convert import roots as kinds
from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.roots import Roots, reachable_from

from .conftest import build, project, roots_of

HEADER = (
    "import functools\nfrom contextlib import asynccontextmanager\nfrom dataclasses import dataclass\n"
    "from functools import partial\nfrom typing import Annotated\n"
    "import fastapi\nfrom fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Security\n"
    "from fastapi.routing import APIRoute\n"
    "from kwik import Kwik\nfrom kwik.routers import ApiKeyRouter, AuthenticatedRouter\n"
    "from starlette.background import BackgroundTask, BackgroundTasks as Tasks\n"
    "from starlette.middleware import Middleware\n"
    "from starlette.middleware.base import BaseHTTPMiddleware\nfrom starlette.routing import Route\n"
    "from vendor import made, wrap\n"
    "router = APIRouter()\napp = FastAPI()\n"
    "def f(*args): ...\ndef g(*args): ...\n"
)


def source_roots(tmp_path: Path, source: str, **files: str) -> Roots:
    """Return the roots of a module ``app.m`` with the usual imports, ``f`` and ``g`` before ``source``."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    return roots_of(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + source, **others}))


def problems(roots: Roots) -> list[tuple[str, str]]:
    """Return the kind and the problem of each registration that was not followed."""
    return [(found.kind, found.problem) for found in roots.unfollowed]


@pytest.mark.parametrize(
    ("function", "reason"),
    [
        ("app.api.list_books", kinds.ROUTE),
        ("app.api.ws_handler", kinds.WEBSOCKET),
        ("app.api.handler_x", kinds.ROUTE),
        ("app.api.on_error", kinds.EXCEPTION_HANDLER),
        ("app.api.job", kinds.BACKGROUND_TASK),
        ("app.api.Timing.dispatch", kinds.MIDDLEWARE),
        ("app.deps.get_thing", kinds.DEPENDENCY),
        ("app.main.seed", kinds.SEED),
        ("app.main.make_lifespan", kinds.LIFESPAN),
        ("app.already.entry", kinds.ALREADY_ASYNC),
        ("tests.test_api.test_list", kinds.TEST),
    ],
)
def test_async_roots(convert_roots: Path, function: str, reason: str) -> None:
    """Each kind of async root is found, with its reason."""
    assert roots_of(convert_roots).async_roots[function] == reason


def test_the_roots_of_a_project(convert_roots: Path) -> None:
    """Nothing else is a root: a ``__main__`` block, a table of commands and a helper are not."""
    roots = roots_of(convert_roots)
    assert set(roots.async_roots) == {
        *(f"app.api.{name}" for name in ("list_books", "ws_handler", "handler_x", "on_error", "job", "bg", "count")),
        *("app.api.Timing.dispatch", "app.deps.get_thing", "app.main.seed", "app.main.make_lifespan"),
        *("app.already.entry", "tests.test_api.test_list"),
    }
    assert roots.sync_roots == {
        "app.tools.report.report": kinds.KEEP_SYNC,
        "app.tools.report.make_session": kinds.KEEP_SYNC,
        "app.hooks.PasswordCheck.check": "override of external base",
    }
    assert roots.unfollowed == ()


# -- registrations ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        *(
            (f"@{receiver}.{method}('/')\ndef h(): ...\n", kinds.ROUTE)
            for receiver in ("router", "app")
            for method in ("get", "post", "put", "patch", "delete", "options", "head", "trace", "api_route")
        ),
        ("@router.websocket('/')\ndef h(ws): ...\n", kinds.WEBSOCKET),
        ("@router.get('/a')\n@router.get('/b')\ndef h(): ...\n", kinds.ROUTE),
        ("@router.get('/')\n@wrap\ndef h(): ...\n", kinds.ROUTE),
        # Where the router comes from.
        ("r = AuthenticatedRouter('/x')\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("r = ApiKeyRouter('/x')\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("r = fastapi.APIRouter()\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("class Mine(APIRouter): ...\nr = Mine()\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("def make():\n    r = APIRouter()\n    return r\nr = make()\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("def make() -> APIRouter:\n    return made()\nr = make()\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("r: APIRouter = made()\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("from app.n import r\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("from app import n\n@n.r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("from app.n import build\nr = build()\n@r.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("k = Kwik(settings=1, api_router=router)\n@k.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("k = Kwik(settings=1, api_router=router)\n@k.app.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("a = Kwik(settings=1, api_router=router).app\n@a.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("@app.router.get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("class Api:\n    router = APIRouter()\n    @router.get('/')\n    def h(self): ...\nh = Api\n", kinds.ROUTE),
        (
            (
                "class Api:\n    def __init__(self):\n        self.router = APIRouter()\n"
                "        self.router.add_api_route('/', self.h)\n    def h(self): ...\n"
            ),
            kinds.ROUTE,
        ),
        ("def setup(r: APIRouter):\n    r.add_api_route('/', h)\ndef h(): ...\n", kinds.ROUTE),
        ("def setup(r):\n    r.add_api_route('/', h)\nsetup(router)\ndef h(): ...\n", kinds.ROUTE),
        # The other ways to register a route.
        ("def h(): ...\nrouter.get('/')(h)\n", kinds.ROUTE),
        ("def h(): ...\nrouter.add_api_route('/', endpoint=h)\n", kinds.ROUTE),
        ("def h(): ...\nrouter.add_api_websocket_route('/', h)\n", kinds.WEBSOCKET),
        ("def h(): ...\napp.add_route('/', h)\n", kinds.ROUTE),
        ("def h(): ...\nrouter.add_api_route('/', partial(h, 1))\n", kinds.ROUTE),
        ("def h(): ...\nROUTES = [Route('/', h)]\n", kinds.ROUTE),
        ("def h(): ...\nROUTES = [APIRoute('/', endpoint=h)]\n", kinds.ROUTE),
        ("get = router.get\n@get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("get = partial(router.get, tags=[1])\n@get('/')\ndef h(): ...\n", kinds.ROUTE),
        ("on_start = app.on_event('startup')\n@on_start\ndef h(): ...\n", kinds.EVENT_HANDLER),
        ("def get(path):\n    return router.get(path, tags=[1])\n@get('/')\ndef h(): ...\n", kinds.ROUTE),
        (
            (
                "def get(path):\n    def register(fn):\n        router.add_api_route(path, fn)\n        return fn\n"
                "    return register\n@get('/')\ndef h(): ...\n"
            ),
            kinds.ROUTE,
        ),
        ("def register(fn):\n    app.add_api_route('/', fn)\n    return fn\n@register\ndef h(): ...\n", kinds.ROUTE),
        # Dependencies, wherever ``Depends`` is.
        *(
            (f"def h(): ...\n{use}", kinds.DEPENDENCY)
            for use in (
                "def e(x=Depends(h)): ...\n",
                "def e(x: Annotated[int, Depends(h)]): ...\n",
                "def e(x: 'Annotated[int, Depends(h)]'): ...\n",
                "def e(x=Security(h, scopes=[])): ...\n",
                "def e(x=fastapi.Depends(dependency=h)): ...\n",
                "X = Annotated[int, Depends(h)]\n",
                "r = APIRouter(dependencies=[Depends(h)])\n",
                "@router.get('/', dependencies=[Depends(h)])\ndef e(): ...\n",
                "app.include_router(router, dependencies=[Depends(h)])\n",
                "@dataclass\nclass P:\n    x: Annotated[int, Depends(h)]\n",
                "def needs(n):\n    return Depends(h)\nr = APIRouter(dependencies=[needs(1)])\n",
                "def e(x=Depends(partial(h, 1))): ...\n",
                "def e(x=Depends(h if made else None)): ...\n",
                "def pick():\n    return h\ndef e(x=Depends(pick())): ...\n",
                "def needs(fn):\n    return Depends(fn)\nX = needs(h)\n",
                "def needs(*, fn=None):\n    return Depends(fn)\nX = needs(fn=h)\n",
                "app.dependency_overrides[f] = h\n",
                "app.dependency_overrides = {f: h}\n",
                "app.dependency_overrides.update({f: h})\n",
                "def e(monkeypatch):\n    monkeypatch.setitem(app.dependency_overrides, f, h)\n",
            )
        ),
        ("def needs(n):\n    def h(): ...\n    return h\ndef e(x=Depends(needs(1))): ...\n", kinds.DEPENDENCY),
        ("def needs(n):\n    def h(): ...\n    return Depends(h)\nX = needs(1)\n", kinds.DEPENDENCY),
        ("class S:\n    def h(self): ...\ns = S()\ndef e(x=Depends(s.h)): ...\n", kinds.DEPENDENCY),
        ("class S:\n    @classmethod\n    def h(cls): ...\ndef e(x=Depends(S.h)): ...\n", kinds.DEPENDENCY),
        # What else the application runs.
        ("def h(app): ...\na = FastAPI(lifespan=h)\n", kinds.LIFESPAN),
        ("def h(app): ...\nr = APIRouter(lifespan=h)\n", kinds.LIFESPAN),
        ("@asynccontextmanager\nasync def h(app):\n    yield\na = FastAPI(lifespan=h)\n", kinds.LIFESPAN),
        ("async def h(app):\n    yield\na = FastAPI(lifespan=asynccontextmanager(h))\n", kinds.LIFESPAN),
        (
            (
                "def make(n):\n    @asynccontextmanager\n    async def h(app):\n        yield\n    return h\n"
                "a = FastAPI(lifespan=make(1))\n"
            ),
            kinds.LIFESPAN,
        ),
        (
            "def h(app): ...\nclass A(FastAPI):\n    def __init__(self):\n        super().__init__(lifespan=h)\n",
            kinds.LIFESPAN,
        ),
        ("def h(s, t): ...\nk = Kwik(settings=1, api_router=router, seed_db=h)\n", kinds.SEED),
        ("def h(s, t): ...\nk = Kwik(settings=1, api_router=router, seed_db=h if made else None)\n", kinds.SEED),
        ("def h(s, t): ...\ndef create(seed):\n    return Kwik(settings=1, seed_db=seed)\nk = create(h)\n", kinds.SEED),
        ("@app.exception_handler(ValueError)\ndef h(r, e): ...\n", kinds.EXCEPTION_HANDLER),
        ("def h(r, e): ...\napp.add_exception_handler(ValueError, h)\n", kinds.EXCEPTION_HANDLER),
        ("def h(r, e): ...\napp.add_exception_handler(ValueError, handler=h)\n", kinds.EXCEPTION_HANDLER),
        ("def h(r, e): ...\na = FastAPI(exception_handlers={ValueError: h})\n", kinds.EXCEPTION_HANDLER),
        (
            "def h(r, e): ...\nHANDLERS = {ValueError: h}\na = FastAPI(exception_handlers=HANDLERS)\n",
            kinds.EXCEPTION_HANDLER,
        ),
        ("@app.on_event('startup')\ndef h(): ...\n", kinds.EVENT_HANDLER),
        ("@router.on_event('shutdown')\ndef h(): ...\n", kinds.EVENT_HANDLER),
        ("def h(): ...\nrouter.add_event_handler('startup', h)\n", kinds.EVENT_HANDLER),
        ("def h(): ...\na = FastAPI(on_startup=[f, h])\n", kinds.EVENT_HANDLER),
        ("@app.middleware('http')\ndef h(request, call_next): ...\n", kinds.MIDDLEWARE),
        ("def h(request, call_next): ...\napp.middleware('http')(h)\n", kinds.MIDDLEWARE),
        ("def h(r, n): ...\napp.add_middleware(BaseHTTPMiddleware, dispatch=h)\n", kinds.MIDDLEWARE),
        ("def h(r, n): ...\nM = [Middleware(BaseHTTPMiddleware, dispatch=h)]\n", kinds.MIDDLEWARE),
        # Background tasks, also in helpers.
        ("def h(): ...\ndef e(b: BackgroundTasks):\n    b.add_task(h, 1)\n", kinds.BACKGROUND_TASK),
        ("def h(): ...\ndef e(b: Tasks):\n    b.add_task(func=h)\n", kinds.BACKGROUND_TASK),
        ("def h(): ...\ndef e(b: 'BackgroundTasks | None' = None):\n    b.add_task(h)\n", kinds.BACKGROUND_TASK),
        ("def h(): ...\ndef e():\n    b = BackgroundTasks()\n    b.add_task(h)\n", kinds.BACKGROUND_TASK),
        ("def h(): ...\ndef e():\n    return BackgroundTask(h, 1)\n", kinds.BACKGROUND_TASK),
        (
            (
                "def h(): ...\ndef later(b, fn, *args):\n    b.add_task(fn, *args)\n"
                "def e(b: BackgroundTasks):\n    later(b, h, 1)\n"
            ),
            kinds.BACKGROUND_TASK,
        ),
        (
            (
                "class Mailer:\n    def __init__(self, b: BackgroundTasks):\n        self.b = b\n"
                "    def send(self):\n        self.b.add_task(self.h)\n    def h(self): ...\n"
            ),
            kinds.BACKGROUND_TASK,
        ),
    ],
)
def test_registrations(tmp_path: Path, source: str, reason: str) -> None:
    """``h`` is found, whatever form its registration has."""
    module = "from fastapi import APIRouter\nr = APIRouter()\ndef build():\n    return APIRouter()\n"
    roots = source_roots(tmp_path, source, n=module)
    (function,) = [name for name in roots.async_roots if name.rpartition(".")[2] == "h"]
    assert roots.async_roots[function] == reason
    assert roots.unfollowed == ()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("class P:\n    def __init__(self, a): ...\ndef e(x: P = Depends()): ...\n", {"P.__init__"}),
        ("class P:\n    def __init__(self, a): ...\ndef e(x: Annotated[P, Depends()]): ...\n", {"P.__init__"}),
        ("class P:\n    def __init__(self, a): ...\nX = Annotated[P, Depends()]\ndef e(x: X): ...\n", {"P.__init__"}),
        ("class P:\n    def __init__(self, a): ...\ndef e(x=Depends(P)): ...\n", {"P.__init__"}),
        ("class P:\n    def __init__(self, a): ...\nclass C(P): ...\ndef e(x=Depends(C)): ...\n", {"P.__init__"}),
        (
            "@dataclass\nclass P:\n    a: int\n    def __post_init__(self): ...\ndef e(x=Depends(P)): ...\n",
            {"P.__post_init__"},
        ),
        ("@dataclass\nclass P:\n    a: int\ndef e(x=Depends(P)): ...\n", set()),
        (
            "class P:\n    def __init__(self, a): ...\n    def __call__(self): ...\ndef e(x=Depends(P(1))): ...\n",
            {"P.__call__"},
        ),
        ("class P:\n    def __call__(self): ...\np = P()\ndef e(x=Depends(p)): ...\n", {"P.__call__"}),
        (
            "class E(made):\n    def get(self, request): ...\n    def other(self): ...\napp.add_route('/', E)\n",
            {"E.get"},
        ),
        # Middleware: ``dispatch`` of any subclass, the other forms when they are added.
        ("class M(BaseHTTPMiddleware):\n    def dispatch(self, r, n): ...\n", {"M.dispatch"}),
        ("class M:\n    def __call__(self, s, r, n): ...\napp.add_middleware(M, x=1)\n", {"M.__call__"}),
        ("class M:\n    def __call__(self, s, r, n): ...\n", set()),
        ("class M:\n    def __call__(self, s, r, n): ...\na = FastAPI(middleware=[Middleware(M)])\n", {"M.__call__"}),
    ],
)
def test_registered_classes(tmp_path: Path, source: str, expected: set[str]) -> None:
    """For a class or an object, the method that runs is the root."""
    roots = source_roots(tmp_path, source)
    assert set(roots.async_roots) == {f"app.m.{name}" for name in expected}
    assert roots.unfollowed == ()


@pytest.mark.parametrize(
    "source",
    [
        "@wrap(1)\ndef h(): ...\n",
        "class Cache:\n    def get(self, k): ...\n    def add_task(self, fn): ...\nc = Cache()\n",
        "class Cache:\n    def get(self, k): ...\nc = Cache()\n@c.get('/')\ndef h(): ...\n",
        "class Pool:\n    def add_task(self, fn): ...\nPool().add_task(f)\n",
        "app.state.get('/')\n",
        "router.url_path_for(f)\n",
        "TABLE = {'f': f}\ndef e(name):\n    TABLE.get(name)(1)\n    made.get('f')(1)\n",
        "TABLE = {'f': f}\n",
        "x = Depends(made)\ny = Depends(made(1))\nz = Depends(router)\n",
        "a = FastAPI(lifespan=None, on_startup=None)\n",
        "a = FastAPI(lifespan=made)\n",
    ],
)
def test_what_registers_nothing(tmp_path: Path, source: str) -> None:
    """A function is no root for a name that only looks like a registration, and what is outside is none."""
    roots = source_roots(tmp_path, source)
    assert (roots.async_roots, roots.unfollowed) == ({}, ())


@pytest.mark.parametrize(
    ("source", "kind", "problem"),
    [
        ("@made.get('/')\ndef h(): ...\n", kinds.ROUTE, kinds.UNKNOWN_RECEIVER),
        ("r = made()\n@r.websocket('/')\ndef h(): ...\n", kinds.WEBSOCKET, kinds.UNKNOWN_RECEIVER),
        ("def setup(r):\n    r.add_api_route('/', f)\n", kinds.ROUTE, kinds.UNKNOWN_RECEIVER),
        ("def setup(r):\n    r.exception_handler(ValueError)(f)\n", kinds.EXCEPTION_HANDLER, kinds.UNKNOWN_RECEIVER),
        ("def e(b):\n    b.add_task(f)\n", kinds.BACKGROUND_TASK, kinds.UNKNOWN_RECEIVER),
        ("@made.on_event('startup')\ndef h(): ...\n", kinds.EVENT_HANDLER, kinds.UNKNOWN_RECEIVER),
        ("def e(x=Depends(wrap(f))): ...\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        ("def needs(fn):\n    return Depends(fn)\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        (
            "def e(b: BackgroundTasks):\n    for t in [f, g]:\n        b.add_task(t)\n",
            kinds.BACKGROUND_TASK,
            kinds.UNKNOWN_TARGET,
        ),
        ("def e(x=Depends(lambda: f())): ...\n", kinds.DEPENDENCY, kinds.LAMBDA),
        ("def create(**options):\n    return FastAPI(**options)\n", kinds.LIFESPAN, kinds.UNPACKED),
        ("def create(**options):\n    return Kwik(**options)\n", kinds.SEED, kinds.UNPACKED),
        ("a = FastAPI(on_startup=[f] + [g])\n", kinds.EVENT_HANDLER, kinds.UNKNOWN_TARGET),
        ("def e(b: BackgroundTasks):\n    add = b.add_task\n    add(f)\n", kinds.BACKGROUND_TASK, kinds.PASSED_ON),
        ("app.dependency_overrides.update(made())\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        ("def m(app): ...\napp.add_middleware(m)\n", kinds.MIDDLEWARE, kinds.UNKNOWN_TARGET),
        ("def e(o):\n    return Depends(**o)\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        ("made.get('/')(f)\n", kinds.ROUTE, kinds.UNKNOWN_RECEIVER),
        ("app.add_middleware(made(f))\n", kinds.MIDDLEWARE, kinds.UNKNOWN_TARGET),
    ],
)
def test_registrations_that_are_not_followed(tmp_path: Path, source: str, kind: str, problem: str) -> None:
    """What is registered, or where, is not proven: no root, and an entry that says so."""
    roots = source_roots(tmp_path, source)
    assert roots.async_roots == {}
    assert problems(roots) == [(kind, problem)]


def test_equal_quoted_annotations_of_two_modules(tmp_path: Path) -> None:
    """The same text names the class of its own module."""
    source = "class P:\n    def __init__(self, a): ...\ndef e(x: 'Annotated[P, Depends()]'): ...\n"
    roots = source_roots(tmp_path, source, n=HEADER + source)
    assert set(roots.async_roots) == {"app.m.P.__init__", "app.n.P.__init__"}


def test_an_unfollowed_registration_says_where_it_is(tmp_path: Path) -> None:
    """The place is that of the call, or of the string that holds it, in the innermost function."""
    source = "def e(b):\n    b.add_task(f)\nclass C:\n    x: 'Annotated[int, Depends(wrap(f))]'\n"
    roots = source_roots(tmp_path, source)
    lines = (tmp_path / "src/app/m.py").read_text(encoding="utf-8").splitlines()
    places = [
        (u.module, u.function, lines[u.span.line - 1][u.span.column : u.span.end_column]) for u in roots.unfollowed
    ]
    assert places == [
        ("app.m", "app.m.e", "b.add_task(f)"),
        ("app.m", None, "'Annotated[int, Depends(wrap(f))]'"),
    ]


def test_a_part_that_is_known_is_a_root(tmp_path: Path) -> None:
    """Of several functions that may be registered, the known ones are roots and the rest is reported."""
    roots = source_roots(tmp_path, "router.add_api_route('/', f if made else wrap(g))\n")
    assert roots.async_roots == {"app.m.f": kinds.ROUTE}
    assert problems(roots) == [(kinds.ROUTE, kinds.UNKNOWN_TARGET)]


def test_a_rebound_function(tmp_path: Path) -> None:
    """A function whose name is bound again runs too, inside something that is not known."""
    roots = source_roots(tmp_path, "def h(): ...\nh = wrap(h)\nx = Depends(h)\n")
    assert roots.async_roots == {"app.m.h": kinds.DEPENDENCY}
    assert problems(roots) == [(kinds.DEPENDENCY, kinds.UNKNOWN_TARGET)]


# -- the other roots -------------------------------------------------------------------------------------------


def test_every_reason_is_kept(tmp_path: Path) -> None:
    """The first reason is that of the table, in a fixed order, and a root may be of both sides."""
    write_config(tmp_path, keep_sync=["app.m:h"], async_roots=["app.m:g"])
    roots = source_roots(
        tmp_path, "x = Depends(h)\n@router.get('/')\nasync def h(b: BackgroundTasks):\n    b.add_task(h)\n"
    )
    reasons = (kinds.ROUTE, kinds.DEPENDENCY, kinds.BACKGROUND_TASK, kinds.ALREADY_ASYNC)
    assert roots.async_reasons == {"app.m.g": (kinds.CONFIGURED,), "app.m.h": reasons}
    assert roots.async_roots == {"app.m.g": kinds.CONFIGURED, "app.m.h": kinds.ROUTE}
    assert roots.sync_roots == {"app.m.h": kinds.KEEP_SYNC}


def write_config(root: Path, **lists: list[str]) -> None:
    """Write the settings of a project."""
    lines = [f"{key} = {value!r}" for key, value in lists.items()]
    (root / "pyproject.toml").write_text("\n".join(["[tool.kwik-migrate]", *lines, ""]), encoding="utf-8")


def test_tests_and_fixtures(tmp_path: Path) -> None:
    """Tests and fixtures below the path of the tests are roots; a fixture elsewhere is reported."""
    header = "import unittest\nimport pytest\n"
    fixture = "@pytest.fixture\ndef made(): ...\n"
    test = (
        f"{header}{fixture}def helper(): ...\ndef test_x(): ...\n"
        "class TestY:\n    def test_y(self): ...\n    def helper(self): ...\n"
        "    @pytest.fixture\n    def own(self): ...\n"
        "class TestZ(unittest.TestCase):\n    def test_z(self): ...\n    async def test_a(self): ...\n"
    )
    files = {
        "src/app/plugin.py": f"{header}{fixture}",
        "checks/test_m.py": test,
        "checks/conftest.py": header + fixture,
    }
    (tmp_path / "pyproject.toml").write_text("[tool.kwik-migrate]\ntests_path = 'checks'\n", encoding="utf-8")
    roots = roots_of(tmp_path, project(tmp_path, files))
    assert roots.async_roots == {
        "checks.conftest.made": kinds.FIXTURE,
        "checks.test_m.made": kinds.FIXTURE,
        "checks.test_m.test_x": kinds.TEST,
        "checks.test_m.TestY.test_y": kinds.TEST,
        "checks.test_m.TestY.own": kinds.FIXTURE,
        "checks.test_m.TestZ.test_a": kinds.ALREADY_ASYNC,
    }
    # ``unittest`` calls its tests without awaiting them.
    assert roots.sync_roots == {"checks.test_m.TestZ.test_z": kinds.EXTERNAL_OVERRIDE}
    assert [(u.module, u.kind, u.problem) for u in roots.unfollowed] == [
        ("app.plugin", kinds.FIXTURE, kinds.OUTSIDE_TESTS)
    ]


BASES = (
    "import abc, collections, enum, typing\nfrom typing import Generic, NamedTuple, Protocol, TypeVar\n"
    "import pydantic\nfrom pydantic import BaseModel\nfrom pydantic_settings import BaseSettings\n"
    "from sqlalchemy.orm import DeclarativeBase, MappedAsDataclass, declarative_base, registry\n"
    "from kwik.crud import AutoCRUD\nfrom kwik.models import Base as KwikBase\nfrom kwik.unlisted import Thing\n"
    "from vendor import Hook, make\nT = TypeVar('T')\nMade = declarative_base()\nOther = registry().generate_base()\n"
    "Pair = collections.namedtuple('Pair', 'a b')\nUnknown = make()\n"
    "class Plain: ...\nclass Mid(Hook): ...\nclass Low(Mid): ...\nclass Rebound: ...\nRebound = make(Rebound)\n"
    "class Hooked(Hook): ...\nHooked = make(Hooked)\n"
)


@pytest.mark.parametrize(
    ("bases", "external"),
    [
        *(
            (bases, False)
            for bases in (
                *("", "Plain", "object", "Exception", "dict", "abc.ABC", "Generic[T]", "Protocol", "NamedTuple"),
                *("enum.Enum", "enum.StrEnum", "BaseModel", "pydantic.BaseModel", "BaseSettings", "Made", "Other"),
                *("DeclarativeBase", "MappedAsDataclass, DeclarativeBase", "AutoCRUD[T, T, T, int]", "KwikBase"),
                *("collections.UserDict", "Pair", "Thing", "collections.namedtuple('P', 'a')", "Rebound"),
            )
        ),
        *((bases, True) for bases in ("Hook", "Hook[T]", "Plain, Hook", "BaseModel, Hook", "Mid", "Low", "Hooked")),
        *((bases, True) for bases in ("Unknown", "make()")),
    ],
)
def test_overrides_of_an_external_base(tmp_path: Path, bases: str, *, external: bool) -> None:
    """The plain methods of a class with a base that is not known stay sync, also through classes of the project."""
    source = f"{BASES}class C({bases}):\n    def m(self):\n        def inner(): ...\n    async def a(self): ...\n"
    roots = roots_of(tmp_path, project(tmp_path, {"src/app/m.py": source}))
    assert roots.sync_roots == ({"app.m.C.m": kinds.EXTERNAL_OVERRIDE} if external else {})
    assert roots.async_roots == {"app.m.C.a": kinds.ALREADY_ASYNC}


def test_an_async_root_is_no_external_override(tmp_path: Path) -> None:
    """What the event loop runs is its own, whatever class it is in."""
    write_config(tmp_path, async_roots=["app.m:C.b"])
    source = "from vendor import Hook\nclass C(Hook):\n    def a(self): ...\n    def b(self): ...\nX = Depends(C().a)\n"
    roots = source_roots(tmp_path, source)
    assert roots.async_roots == {"app.m.C.a": kinds.DEPENDENCY, "app.m.C.b": kinds.CONFIGURED}
    assert roots.sync_roots == {}


# -- calls and reachability ------------------------------------------------------------------------------------


def test_what_is_reachable(convert_roots: Path) -> None:
    """Every function a root leads to is there with its callers, and nothing else."""
    symbols = build(convert_roots)
    roots = roots_of(convert_roots, symbols)
    assert reachable_from(["app.api.list_books", "app.api.count"], symbols) == {
        "app.api.count": set(),
        "app.api.list_books": set(),
        "app.common.count_users": {"app.api.count"},
        "app.common.load": {"app.api.list_books"},
    }
    found = reachable_from(roots.sync_roots, symbols)
    assert found["app.common.count_users"] == {"app.tools.report.report"}
    both = reachable_from(roots, symbols)
    assert both["app.common.count_users"] == {"app.api.count", "app.tools.report.report"}
    assert "app.bootstrap.setup_db" not in both
    assert "app.handlers.list_things" not in both


CALLS = (
    "import asyncio, anyio\nimport anyio.to_thread\nfrom anyio import to_thread\nfrom functools import partial\n"
    "from abc import ABC, abstractmethod\nfrom dataclasses import dataclass\nfrom typing import Protocol\n"
    "from fastapi.concurrency import run_in_threadpool\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
    "from vendor import made, retry\n"
    "def h(*a): ...\n@retry\ndef tried(): ...\ndef again(): ...\nagain = retry(again)\n"
    "class Repo:\n    def __init__(self): ...\n    def load(self): ...\n    @property\n    def size(self): ...\n"
    "    def __enter__(self): ...\n    def __exit__(self, *a): ...\n    def __call__(self): ...\n"
    "    @classmethod\n    def make(cls): ...\n"
    "@dataclass\nclass Data:\n    x: int\n    def __post_init__(self): ...\n"
    "class Bound: \n    def __init__(self): ...\n    def go(self): ...\nBound = retry(Bound)\n"
    "class Store(Protocol):\n    def get(self): ...\n"
    "def closure():\n    def inner(): ...\n    return inner\n"
)


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("h()", {("h", "call")}),
        ("[h() for _ in x]", {("h", "call")}),
        ("lambda: h()", {("h", "call")}),
        ("Repo()", {("Repo.__init__", "call")}),
        ("Repo().load()", {("Repo.__init__", "call"), ("Repo.load", "call")}),
        ("Repo.make()", {("Repo.make", "call")}),
        ("Data(1)", {("Data.__post_init__", "implicit")}),
        # The resolver does not trust these calls.
        ("tried()", {("tried", "unproven")}),
        ("again()", {("again", "unproven")}),
        ("Bound()", {("Bound.__init__", "unproven")}),
        ("s.get()", {("Store.get", "unproven")}),
        ("r()", {("Repo.__call__", "unproven")}),
        ("closure()()", {("closure", "call"), ("closure.<locals>.inner", "unproven")}),
        ("r.size", {("Repo.size", "implicit")}),
        ("r.size.real()", {("Repo.size", "implicit")}),
        # What another thread runs.
        *(
            (call, {("h", "thread")})
            for call in (
                *("to_thread.run_sync(h, 1)", "anyio.to_thread.run_sync(h)", "asyncio.to_thread(h, 1)"),
                *("run_in_threadpool(h)", "run_in_threadpool(partial(h, 1))", "asyncio.to_thread(partial(partial(h)))"),
                "asyncio.to_thread(func=h)",
            )
        ),
        ("asyncio.to_thread(r.load)", {("Repo.load", "thread")}),
        ("session.run_sync(h)", {("h", "run_sync")}),
        ("asyncio.run(h())", {("h", "call")}),
        # A value is not a call.
        *((call, set()) for call in ("partial(h, 1)", "made(h)", "[h]", "made.h()", "x.h()", "r.load")),
    ],
)
def test_the_calls_of_a_function(tmp_path: Path, call: str, expected: set[tuple[str, str]]) -> None:
    """Every function a call may lead to is an edge, which says how far the call can be trusted."""
    source = f"{CALLS}def e(x, r: Repo, s: Store, session: AsyncSession):\n    {call}\n"
    symbols = project(tmp_path, {"src/app/m.py": source})
    edges = CallGraph.build(symbols).edges_from("app.m.e")
    assert {(edge.callee.removeprefix("app.m."), edge.kind) for edge in edges} == expected
    assert set(reachable_from(["app.m.e"], symbols)) == {"app.m.e", *(f"app.m.{name}" for name, _ in expected)}


def test_the_site_of_a_call(tmp_path: Path) -> None:
    """An edge names the code that calls, a module or class too, and where the call is."""
    source = (
        "class M:\n    def __enter__(self): ...\n    def __exit__(self, *a): ...\ndef f(x=0): ...\nf()\n"
        "class C:\n    x = f()\n    @staticmethod\n    def m(a=f(), b: 'f()' = 1): ...\n"
        "def g():\n    def inner(y=f()):\n        return [f() for _ in y]\n    with M() as m:\n        inner()\n"
        "@f\ndef h(): ...\n"
    )
    symbols = project(tmp_path, {"src/app/m.py": source})
    lines = source.splitlines()
    graph = CallGraph.build(symbols)
    found = [
        (
            edge.caller,
            edge.callee.removeprefix("app.m."),
            lines[edge.span.line - 1][edge.span.column : edge.span.end_column],
        )
        for edge in graph.edges
    ]
    assert found == [
        ("app.m", "f", "f()"),
        ("app.m.C", "f", "f()"),
        ("app.m.C", "f", "f()"),
        ("app.m.g", "f", "f()"),
        ("app.m.g.<locals>.inner", "f", "f()"),
        ("app.m.g", "M.__enter__", "M()"),
        ("app.m.g", "M.__exit__", "M()"),
        ("app.m.g", "g.<locals>.inner", "inner()"),
    ]


def test_the_overrides_of_a_method_are_reachable(tmp_path: Path) -> None:
    """A call of a method may run what any class of the family puts in its place."""
    source = (
        "class A:\n    def m(self): ...\n    def run(self):\n        self.m()\n    def alone(self): ...\n"
        "class B(A):\n    def m(self): ...\nclass C(B):\n    def m(self):\n        super().m()\n"
        "class Mixin:\n    def m(self): ...\n    def go(self):\n        self.late()\nclass D(Mixin, A): ...\n"
        "class E(Mixin):\n    def late(self): ...\n"
        "class Other:\n    def m(self): ...\n    def alone(self): ...\n"
        "def one(a: A):\n    a.m()\ndef two(b: B):\n    b.m()\ndef three(m: Mixin):\n    m.go()\n"
    )
    symbols = project(tmp_path, {"src/app/m.py": source})

    def reached(function: str) -> set[str]:
        return {name.removeprefix("app.m.") for name in reachable_from([f"app.m.{function}"], symbols)} - {function}

    assert reached("one") == {"A.m", "B.m", "C.m", "Mixin.m"}
    assert reached("two") == {"B.m", "C.m"}
    assert reached("A.run") == {"A.m", "B.m", "C.m", "Mixin.m"}
    assert reached("three") == {"Mixin.go", "E.late"}
    assert reachable_from(["app.m.one"], symbols)["app.m.B.m"] == {"app.m.A.m", "app.m.C.m"}
    assert CallGraph.build(symbols).overrides["app.m.A.m"] == ("app.m.B.m", "app.m.C.m", "app.m.Mixin.m")


def test_what_a_decorator_puts_in_the_place_of_a_function_is_reachable(tmp_path: Path) -> None:
    """The wrapper runs when the function is called, and the function with it."""
    source = (
        "import functools\nfrom vendor import made\ndef commit(): ...\n"
        "def plain(fn):\n    @functools.wraps(fn)\n    def wrapper(*a):\n        commit()\n        return fn(*a)\n"
        "    return wrapper\ndef mark(fn):\n    return fn\n"
        "def named(n):\n    def wrap(fn):\n        def inner(*a): ...\n        return inner\n    return wrap\n"
        "@plain\ndef a(): ...\n@named(1)\n@made\ndef b(): ...\n@mark\ndef c(): ...\n"
        "def one():\n    a()\ndef two():\n    b()\ndef three():\n    c()\n"
    )
    symbols = project(tmp_path, {"src/app/m.py": source})
    wrapped = {"app.m.a": ("app.m.plain.<locals>.wrapper",), "app.m.b": ("app.m.named.<locals>.wrap.<locals>.inner",)}
    assert CallGraph.build(symbols).wrappers == wrapped
    assert set(reachable_from(["app.m.one"], symbols)) == {"app.m.one", "app.m.a", *wrapped["app.m.a"], "app.m.commit"}
    assert set(reachable_from(["app.m.two"], symbols)) == {"app.m.two", "app.m.b", *wrapped["app.m.b"]}
    assert set(reachable_from(["app.m.three"], symbols)) == {"app.m.three", "app.m.c"}


def test_edges_can_be_left_out(tmp_path: Path) -> None:
    """The caller of ``reachable_from`` says which calls count."""
    symbols = project(tmp_path, {"src/app/m.py": f"{CALLS}def e(r: Repo):\n    asyncio.to_thread(h)\n    r.load()\n"})
    found = reachable_from(["app.m.e"], symbols, follow=lambda edge: edge.kind != "thread")
    assert set(found) == {"app.m.e", "app.m.Repo.load"}


COUNT = 3000
SECONDS = 1.0


def test_reachability_is_linear_and_has_no_order(tmp_path: Path) -> None:
    """A long chain with many roots takes no more than its calls, and the order of the roots is of no account."""
    chain = "".join(f"def f{n}():\n    f{n + 1}()\n    f{n // 2}()\n" for n in range(COUNT))
    symbols = project(tmp_path, {"src/app/m.py": f"{chain}def f{COUNT}(): ...\n"})
    graph = CallGraph.build(symbols)
    names = [f"app.m.f{n}" for n in range(COUNT)]
    start = time.perf_counter()
    found = reachable_from(names, symbols, graph=graph)
    assert time.perf_counter() - start < SECONDS
    assert len(found) == COUNT + 1
    shuffled = random.Random(0).sample(names, len(names))
    again = reachable_from(shuffled, symbols, graph=graph)
    assert list(again.items()) == list(found.items())
