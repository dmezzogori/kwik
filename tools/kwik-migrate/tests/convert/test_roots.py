"""Tests for the async and sync roots of a project, and for what is reachable from them."""

import inspect
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import libcst
import pytest
from kwik_migrate.convert import roots as kinds
from kwik_migrate.convert.calls import CallEdge, CallGraph
from kwik_migrate.convert.roots import Roots, reachable_from
from kwik_migrate.convert.symbols import SymbolIndex

from tests.conftest import write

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
                "app.dependency_overrides |= {f: h}\n",
                "app.dependency_overrides.setdefault(f, h)\n",
                "from unittest.mock import patch\nwith patch.dict(app.dependency_overrides, {f: h}): ...\n",
                "from unittest import mock\n@mock.patch.dict(app.dependency_overrides, values={f: h})\ndef e(): ...\n",
                "def e(mocker):\n    mocker.patch.dict(app.dependency_overrides, {f: h}, clear=True)\n",
                "def e(monkeypatch):\n    monkeypatch.setattr(app, 'dependency_overrides', {f: h})\n",
                "o = app.dependency_overrides\no[f] = h\n",
                "from unittest.mock import patch\nwith patch.dict('app.m.app.dependency_overrides', {f: h}): ...\n",
                "from unittest.mock import patch\n@patch('app.m.app.dependency_overrides', new={f: h})\ndef e(): ...\n",
                "def e(monkeypatch):\n    monkeypatch.setattr('app.m.app.dependency_overrides', {f: h})\n",
                "def e():\n    o = app.dependency_overrides\n    o.update({f: h})\n",
                "def e():\n    o = app.dependency_overrides\n    o |= {f: h}\n",
                "o = {**app.dependency_overrides, f: h}\napp.dependency_overrides = o\n",
                "o = app.dependency_overrides.copy()\no[f] = h\napp.dependency_overrides = o\n",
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
        "import queue, collections\nclass Q(queue.Queue): ...\nQ().add_task(f)\nqueue.Queue().add_task(f)\n",
        "import vendor\nc = vendor.Cache()\n@c.get('key')\ndef h(): ...\n",
        "import vendor\np = vendor.Progress()\np.add_task(f)\np.add_task('Downloading', total=3)\n",
        "import vendor\ndef e(p: vendor.Progress):\n    p.add_task(f)\n",
        "def e(p, text):\n    p.add_task('Downloading', total=3)\n    p.add_task(text)\n",
        "def e(text):\n    made().add_task(f'{text}')\n",
        "app.state.get('/')\n",
        "router.url_path_for(f)\n",
        "TABLE = {'f': f}\ndef e(name):\n    TABLE.get(name)(1)\n    made.get('f')(1)\n",
        "TABLE = {'f': f}\n",
        "x = Depends(made)\ny = Depends(made(1))\nz = Depends(router)\n",
        "a = FastAPI(lifespan=None, on_startup=None)\n",
        "old = dict(app.dependency_overrides)\napp.dependency_overrides.clear()\napp.dependency_overrides = old\n",
        "old = app.dependency_overrides.copy()\napp.dependency_overrides.update(old)\nlen(app.dependency_overrides)\n",
        "def e(monkeypatch):\n    monkeypatch.delitem(app.dependency_overrides, f)\n",
        "TABLE = {}\nTABLE[f] = g\nTABLE.update({f: g})\n",
        "def e(x=Depends(lambda: f())): ...\napp.dependency_overrides[made] = lambda: g()\n",
        "a = FastAPI(on_startup=[lambda: 1, lambda: print('up', len('a'))])\nrouter.add_route('/', lambda: made)\n",
        "class T:\n    def t(self):\n        self.assertEqual(app.dependency_overrides, {})\n",
        "from vendor import assert_empty\nassert_empty(app.dependency_overrides)\n",
        "assert app.dependency_overrides == {f: g}\n",
        "print('m.app.dependency_overrides', {f: g})\n",
        "a = FastAPI(lifespan=made)\n",
    ],
)
def test_what_registers_nothing(tmp_path: Path, source: str) -> None:
    """A function is no root for a name that only looks like a registration, and what is outside is none."""
    roots = source_roots(tmp_path, source)
    assert (roots.async_roots, roots.unfollowed) == ({}, ())


ASSIGNMENTS = 10
ROOT_SECONDS = 2


@pytest.mark.parametrize("value", ["{**row}", "row.copy()", "dict(row)", "{**row, **dict(row)}"])
def test_a_dictionary_that_is_made_of_itself_many_times(tmp_path: Path, value: str) -> None:
    """The time to tell whether it is that of the overrides does not grow with the orders of its assignments."""
    lines = "".join(f"    if n == {number}:\n        row = {value}\n" for number in range(ASSIGNMENTS))
    symbols = project(tmp_path, {"src/app/m.py": f"{HEADER}def e(row, n):\n{lines}    made(row)\n"})
    start = time.process_time()
    assert roots_of(tmp_path, symbols).unfollowed == ()
    assert time.process_time() - start < ROOT_SECONDS


def test_a_list_that_is_made_of_itself(tmp_path: Path) -> None:
    """What is known of it is read once."""
    roots = source_roots(tmp_path, "row = [*row, f]\na = FastAPI(on_startup=row)\n")
    assert (roots.async_roots, roots.unfollowed) == ({"app.m.f": kinds.EVENT_HANDLER}, ())


def test_overrides_that_are_made_of_themselves(tmp_path: Path) -> None:
    """They are found after a variable that was read before in the same question."""
    source = "def e():\n    old = {}\n    old = {**old}\n    old = {**old, **app.dependency_overrides}\n    made(old)\n"
    roots = source_roots(tmp_path, source)
    assert problems(roots) == [(kinds.DEPENDENCY, kinds.PASSED_ON)]


@pytest.mark.parametrize(
    ("source", "kind", "problem"),
    [
        ("@made.get('/')\ndef h(): ...\n", kinds.ROUTE, kinds.UNKNOWN_RECEIVER),
        ("r = made()\n@r.websocket('/')\ndef h(): ...\n", kinds.WEBSOCKET, kinds.UNKNOWN_RECEIVER),
        ("def setup(r):\n    r.add_api_route('/', f)\n", kinds.ROUTE, kinds.UNKNOWN_RECEIVER),
        *(
            (f"import vendor\n{source}", kinds.ROUTE, kinds.UNKNOWN_RECEIVER)
            for source in (
                "r = vendor.InferringRouter()\n@r.get('/')\ndef h(): ...\n",
                "r = vendor.InferringRouter()\nr.add_api_route('/', f)\n",
                "r = vendor.InferringRouter()\nr.get('/')(f)\n",
                "def setup(r: vendor.InferringRouter):\n    r.add_api_route('/', f)\n",
                "class Mine(vendor.InferringRouter): ...\nr = Mine()\n@r.get('/')\ndef h(): ...\n",
            )
        ),
        ("def setup(r):\n    r.exception_handler(ValueError)(f)\n", kinds.EXCEPTION_HANDLER, kinds.UNKNOWN_RECEIVER),
        ("def e(b):\n    b.add_task(f)\n", kinds.BACKGROUND_TASK, kinds.UNKNOWN_RECEIVER),
        ("made().add_task(partial(f, 1))\n", kinds.BACKGROUND_TASK, kinds.UNKNOWN_RECEIVER),
        ("def e(b):\n    b.add_task(lambda: f())\n", kinds.BACKGROUND_TASK, kinds.UNKNOWN_RECEIVER),
        ("@made.on_event('startup')\ndef h(): ...\n", kinds.EVENT_HANDLER, kinds.UNKNOWN_RECEIVER),
        ("def e(x=Depends(wrap(f))): ...\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        ("def needs(fn):\n    return Depends(fn)\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        (
            "def e(b: BackgroundTasks):\n    for t in [f, g]:\n        b.add_task(t)\n",
            kinds.BACKGROUND_TASK,
            kinds.UNKNOWN_TARGET,
        ),
        ("a = FastAPI(on_startup=[lambda: f()])\n", kinds.EVENT_HANDLER, kinds.LAMBDA),
        ("go = lambda: 1\na = FastAPI(on_startup=[go])\n", kinds.EVENT_HANDLER, kinds.LAMBDA),
        ("a = FastAPI(on_startup=[lambda: print(f())])\n", kinds.EVENT_HANDLER, kinds.LAMBDA),
        ("from kwik import Kwik\na = Kwik(seed_db=lambda session, settings: None)\n", kinds.SEED, kinds.LAMBDA),
        ("def create(**options):\n    return FastAPI(**options)\n", kinds.LIFESPAN, kinds.UNPACKED),
        ("def create(**options):\n    return Kwik(**options)\n", kinds.SEED, kinds.UNPACKED),
        ("a = FastAPI(on_startup=[f] + [g])\n", kinds.EVENT_HANDLER, kinds.UNKNOWN_TARGET),
        ("def e(b: BackgroundTasks):\n    add = b.add_task\n    add(f)\n", kinds.BACKGROUND_TASK, kinds.PASSED_ON),
        ("app.dependency_overrides.update(made())\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        ("app.dependency_overrides |= made()\n", kinds.DEPENDENCY, kinds.UNKNOWN_TARGET),
        (
            "def e(mocker):\n    mocker.patch.dict(app.dependency_overrides, made())\n",
            kinds.DEPENDENCY,
            kinds.UNKNOWN_TARGET,
        ),
        ("made(app.dependency_overrides)\n", kinds.DEPENDENCY, kinds.PASSED_ON),
        (
            "def e(mocker):\n    mocker.patch.dict('m.app.dependency_overrides', made())\n",
            kinds.DEPENDENCY,
            kinds.UNKNOWN_TARGET,
        ),
        ("def e(o):\n    o[f] = g\ne(app.dependency_overrides)\n", kinds.DEPENDENCY, kinds.PASSED_ON),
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


ORDER = """
import sys
from pathlib import Path
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.roots import find_roots
from kwik_migrate.convert.symbols import SymbolIndex
from kwik_migrate.index import ProjectIndex
root = Path(sys.argv[1])
config = Config.load(root)
index = ProjectIndex.build([root / "src"], root=root)
symbols = SymbolIndex.build(index, Manifest.load(), tests_path=config.tests_path)
roots = find_roots(symbols, config, symbols.manifest)
print(roots, roots.graph.edges, roots.graph.references, roots.graph.overrides, roots.graph.wrappers)
"""


def test_the_order_does_not_depend_on_hashes(tmp_path: Path) -> None:
    """Two problems of one registration come in the same order in every run."""
    given = "(lambda: f()) if made else wrap(g)"
    source = "".join(f"router.add_api_route('/{n}', {given})\nrouter.add_api_route('/', f)\n" for n in range(9))
    project(tmp_path, {"src/app/m.py": HEADER + source})
    found = {
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", ORDER, str(tmp_path)],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2", "3")
    }
    assert len(found) == 1
    assert kinds.LAMBDA in found.pop()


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


@pytest.mark.parametrize(
    ("base", "is_awaited"),
    [
        *(
            (base, True)
            for base in ("vendor.TestBase", "vendor.make()", "Unknown", "Mid", "Plain", "pydantic.BaseModel")
        ),
        *((f"unittest.{name}", False) for name in ("TestCase", "IsolatedAsyncioTestCase", "case.TestCase")),
        *((base, False) for base in ("django.test.TestCase", "TransactionTestCase", "Case", "Plain, Case")),
    ],
)
def test_the_base_of_a_class_of_tests(tmp_path: Path, base: str, *, is_awaited: bool) -> None:
    """Only the classes of ``unittest`` call their tests without awaiting them; any other unknown base is reported."""
    source = (
        "import unittest, vendor, pydantic, django.test, pytest\nfrom django.test import TransactionTestCase\n"
        "Unknown = vendor.make()\nclass Plain: ...\nclass Mid(vendor.TestBase): ...\n"
        "class Case(unittest.TestCase): ...\n"
        f"class TestX({base}):\n    def test_a(self): ...\n    def test_b(self): ...\n"
        "    @pytest.fixture\n    def own(self): ...\n"
    )
    roots = roots_of(tmp_path, project(tmp_path, {"src/app/__init__.py": "", "tests/test_m.py": source}))
    names = [f"tests.test_m.TestX.{name}" for name in ("own", "test_a", "test_b")]
    if is_awaited:
        assert roots.async_roots == dict(zip(names, (kinds.FIXTURE, kinds.TEST, kinds.TEST), strict=True))
        assert roots.sync_roots == {}
    else:
        assert roots.async_roots == {}
        assert roots.sync_roots == dict.fromkeys(names, kinds.EXTERNAL_OVERRIDE)
    is_reported = is_awaited and base not in {"Plain", "pydantic.BaseModel"}
    line = next(n for n, text in enumerate(source.splitlines(), 1) if text.startswith("class TestX"))
    expected = [("tests.test_m", None, line, kinds.TEST, kinds.UNKNOWN_BASE)] if is_reported else []
    assert [(u.module, u.function, u.span.line, u.kind, u.problem) for u in roots.unfollowed] == expected


@pytest.mark.parametrize(
    ("subclass", "expected"),
    [
        ("class TestD(Base): ...\n", {"test_shared": True, "fixed": True}),
        ("class Mid(Base): ...\nclass TestD(Mid): ...\n", {"test_shared": True, "fixed": True}),
        ("class TestO:\n    class TestD(Base): ...\n", {"test_shared": True, "fixed": True}),
        ("class TestD(Base):\n    def test_shared(self): ...\n", {"fixed": True}),
        ("class D(Base): ...\n", {"fixed": True}),
        ("class O:\n    class TestD(Base): ...\n", {"fixed": True}),
        ("class TestD(Base, unittest.TestCase): ...\n", {"test_shared": False, "fixed": False}),
        ("class TestD(Base): ...\nclass TestE(Base, unittest.TestCase): ...\n", {"test_shared": False, "fixed": False}),
    ],
)
def test_tests_that_a_subclass_inherits(tmp_path: Path, subclass: str, expected: dict[str, bool]) -> None:
    """The tests of a base class run in the subclasses that pytest collects, as their own tests do."""
    base = "import pytest\nclass Base:\n    def test_shared(self): ...\n    @pytest.fixture\n    def fixed(self): ...\n"
    files = {
        "src/app/__init__.py": "",
        "tests/base.py": base,
        "tests/test_m.py": f"import unittest\nfrom tests.base import Base\n{subclass}",
    }
    roots = roots_of(tmp_path, project(tmp_path, files))
    inherited = {name.removeprefix("tests.base.Base."): True for name in roots.async_roots if ".Base." in name}
    inherited |= {name.removeprefix("tests.base.Base."): False for name in roots.sync_roots if ".Base." in name}
    assert inherited == expected


@pytest.mark.parametrize(
    ("classes", "reported"),
    [
        ("class TestD(Base, vendor.Mixin): ...\n", ["TestD"]),
        ("class TestD(Base, vendor.Mixin): ...\nclass TestE(TestD): ...\nclass TestF(Base): ...\n", ["TestD"]),
        ("class TestD(Base, vendor.Mixin): ...\nclass TestE(Base, vendor.Other): ...\n", ["TestD", "TestE"]),
        ("class D(Base, vendor.Mixin): ...\nclass TestD(Base): ...\n", []),
        ("class TestD(Base): ...\n", []),
    ],
)
def test_the_unknown_base_of_a_subclass_that_inherits_tests(tmp_path: Path, classes: str, reported: list[str]) -> None:
    """The class that brings the unknown base in is reported, once, although the tests are in another."""
    test = f"import vendor\nclass Base:\n    def test_shared(self): ...\n{classes}"
    roots = roots_of(tmp_path, project(tmp_path, {"src/app/__init__.py": "", "tests/test_m.py": test}))
    assert roots.async_roots == {"tests.test_m.Base.test_shared": kinds.TEST}
    lines = [test.splitlines()[found.span.line - 1] for found in roots.unfollowed]
    assert [line.removeprefix("class ").partition("(")[0] for line in lines] == reported
    assert {found.problem for found in roots.unfollowed} <= {kinds.UNKNOWN_BASE}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("class TestX(vendor.Base):\n    def helper(self): ...\n", set()),
        ("class Base(vendor.Base):\n    def helper(self): ...\nclass TestX(Base): ...\n", set()),
        ("class Fake(vendor.Base):\n    def helper(self): ...\n", {"Fake.helper"}),
        ("class TestX(unittest.TestCase):\n    def helper(self): ...\n", {"TestX.helper"}),
        (
            "class Base(vendor.Base):\n    def helper(self): ...\nclass TestX(Base, unittest.TestCase): ...\n",
            {"Base.helper"},
        ),
    ],
)
def test_the_helpers_of_a_class_of_tests(tmp_path: Path, source: str, expected: set[str]) -> None:
    """They are the project's own, whatever base the class has, unless ``unittest`` runs it."""
    files = {
        "tests/test_m.py": f"import unittest, vendor\n{source}",
        "src/app/m.py": "import vendor\nclass TestRun(vendor.Base):\n    def helper(self): ...\n",
    }
    roots = roots_of(tmp_path, project(tmp_path, files))
    # Outside the path of the tests, the name of a class says nothing.
    assert set(roots.sync_roots) == {"app.m.TestRun.helper", *(f"tests.test_m.{name}" for name in expected)}


SHARED = "class BaseTest:\n    def helper(self): ...\n"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"tests/base.py": SHARED, "tests/test_m.py": "from base import BaseTest\n"}, "tests.base"),
        ({"tests/base.py": SHARED, "tests/test_m.py": "import base\nBaseTest = base.BaseTest\n"}, "tests.base"),
        ({"tests/base.py": SHARED, "tests/test_m.py": "from base import *\n"}, "tests.base"),
        ({"tests/conftest.py": SHARED, "tests/test_m.py": "from conftest import BaseTest\n"}, "tests.conftest"),
        (
            {"tests/support/base.py": SHARED, "tests/test_m.py": "from support.base import BaseTest\n"},
            "tests.support.base",
        ),
        (
            {
                "tests/support/base.py": SHARED,
                "tests/test_m.py": "from support import base\nBaseTest = base.BaseTest\n",
            },
            "tests.support.base",
        ),
        (
            {
                "tests/support/base.py": SHARED,
                "tests/test_m.py": "import support.base\nBaseTest = support.base.BaseTest\n",
            },
            "tests.support.base",
        ),
        (
            {"tests/support/__init__.py": SHARED, "tests/test_m.py": "from support import BaseTest\n"},
            "tests.support",
        ),
        # The nearest directory first, then those above with a conftest.
        (
            {
                "tests/base.py": SHARED,
                "tests/api/base.py": SHARED,
                "tests/api/test_m.py": "from base import BaseTest\n",
            },
            "tests.api.base",
        ),
        (
            {"tests/base.py": SHARED, "tests/conftest.py": "", "tests/api/test_m.py": "from base import BaseTest\n"},
            "tests.base",
        ),
        ({"tests/base.py": SHARED, "tests/api/test_m.py": "from base import BaseTest\n"}, None),
        # In a package, names start at the directory above it.
        (
            {
                "tests/base.py": SHARED,
                "tests/api/__init__.py": "",
                "tests/api/test_m.py": "from base import BaseTest\n",
            },
            "tests.base",
        ),
        (
            {
                "tests/api/base.py": SHARED,
                "tests/api/__init__.py": "",
                "tests/api/test_m.py": "from api.base import BaseTest\n",
            },
            "tests.api.base",
        ),
        ({"tests/__init__.py": "", "tests/base.py": SHARED, "tests/test_m.py": "from base import BaseTest\n"}, None),
        # A module of the project under that name wins, and a directory is not a library.
        (
            {"src/base/__init__.py": SHARED, "tests/base.py": "", "tests/test_m.py": "from base import BaseTest\n"},
            "base",
        ),
        ({"src/base.py": "", "tests/base.py": SHARED, "tests/test_m.py": "from base import BaseTest\n"}, "tests.base"),
        ({"src/base.py": SHARED, "tests/test_m.py": "from base import BaseTest\n"}, "base"),
        ({"tests/redis/test_m.py": "from redis import BaseTest\n", "tests/conftest.py": ""}, None),
        ({"src/app/base.py": SHARED, "src/app/other.py": "from base import BaseTest\n"}, None),
        # Only the path of the tests has such directories, and the standard library is never hidden.
        (
            {
                "src/app/services/base.py": SHARED,
                "src/app/services/load_test.py": "",
                "src/app/services/other.py": "from base import BaseTest\n",
            },
            None,
        ),
        ({"tests/queue.py": SHARED, "tests/test_m.py": "from queue import BaseTest\n"}, None),
    ],
)
def test_the_imports_of_a_directory_without_a_package(
    tmp_path: Path, files: dict[str, str], expected: str | None
) -> None:
    """Pytest puts the directory of a test on the path, so a bare name is the file beside it."""
    for name, text in files.items():
        write(tmp_path / name, text)
    write(tmp_path / "src/app/__init__.py", "")
    symbols = build(tmp_path)
    importer = next(name for name, text in files.items() if text not in {"", SHARED})
    module = importer.removesuffix(".py").replace("/", ".")
    scope = symbols.module_scopes[module.removeprefix("src.")]
    found = symbols.resolve(libcst.Name("BaseTest"), scope)
    assert (found if found in symbols.classes else None) == (expected and f"{expected}.BaseTest")


@pytest.mark.parametrize("directory", ["", "{root}/"])
def test_the_path_of_the_tests_is_a_setting(tmp_path: Path, directory: str) -> None:
    """Bare imports are looked up in the directory that the configuration names, also by its absolute path."""
    path = f"{directory.format(root=tmp_path)}src/checks/unit"
    (tmp_path / "pyproject.toml").write_text(f"[tool.kwik-migrate]\ntests_path = '{path}'\n", encoding="utf-8")
    files = {"checks/unit/base.py": SHARED, "checks/unit/test_m.py": "from base import BaseTest\n"}
    for name, text in files.items():
        write(tmp_path / "src" / name, text)
    symbols = build(tmp_path)
    found = symbols.resolve(libcst.Name("BaseTest"), symbols.module_scopes["checks.unit.test_m"])
    assert found == "checks.unit.base.BaseTest"


def test_the_symbols_need_the_path_of_the_tests() -> None:
    """Without it, the bare imports of a project with another path would be unresolved and nothing would say so."""
    parameters = inspect.signature(SymbolIndex.build).parameters
    assert parameters["tests_path"].default is inspect.Parameter.empty


def test_a_test_with_a_base_beside_it(tmp_path: Path) -> None:
    """Its helpers are its own, and nothing is reported."""
    test = "from base import BaseTest\nclass TestX(BaseTest):\n    def test_a(self):\n        self.helper()\n"
    files = {"src/app/__init__.py": "", "tests/base.py": SHARED, "tests/test_m.py": test}
    symbols = project(tmp_path, files)
    roots = roots_of(tmp_path, symbols)
    assert (roots.async_roots, roots.sync_roots, roots.unfollowed) == (
        {"tests.test_m.TestX.test_a": kinds.TEST},
        {},
        (),
    )
    assert "tests.base.BaseTest.helper" in reachable_from(roots, symbols)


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


SIZES = (200, 400)


def test_reachability_is_linear_and_has_no_order(tmp_path: Path) -> None:
    """Each call is looked at once, however many roots there are, and the order of the roots is of no account."""
    looked_at = []
    for size in SIZES:
        chain = "".join(f"def f{n}():\n    f{n + 1}()\n    f{n // 2}()\n" for n in range(size))
        symbols = project(tmp_path / str(size), {"src/app/m.py": f"{chain}def f{size}(): ...\n"})
        names = [f"app.m.f{n}" for n in range(size)]
        edges: list[CallEdge] = []
        found = reachable_from(names, symbols, follow=lambda edge, seen=edges: seen.append(edge) is None)
        assert len(found) == size + 1
        assert len(edges) == len(set(edges)) == len(CallGraph.build(symbols).edges)
        looked_at.append(len(edges))
        shuffled = random.Random(0).sample(names, len(names))
        assert list(reachable_from(shuffled, symbols).items()) == list(found.items())
    assert looked_at[1] / looked_at[0] == SIZES[1] / SIZES[0]


def test_the_graph_is_built_once(tmp_path: Path) -> None:
    """Everything that asks for the calls of one index gets the same graph."""
    symbols = project(tmp_path, {"src/app/m.py": "def f(): ...\n"})
    assert CallGraph.build(symbols) is CallGraph.build(symbols)
    assert roots_of(tmp_path, symbols).graph is CallGraph.build(symbols)
    assert CallGraph.build(build(tmp_path)) is not CallGraph.build(symbols)


# -- contexts and references -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("h()", []),
        ("lambda: h()", ["Lambda"]),
        ("lambda a=h(): a", []),
        ("[h() for a in x]", ["ListComp"]),
        ("{h() for a in x}", ["SetComp"]),
        ("{a: h() for a in x}", ["DictComp"]),
        ("list(a for a in x if h())", ["GeneratorExp"]),
        # The first iterable is evaluated outside.
        ("list(a for a in h())", []),
        ("list(b for a in x for b in h())", ["GeneratorExp"]),
        ("[a for a in (b for b in x if h())]", ["GeneratorExp"]),
        ("[lambda: h() for a in x]", ["ListComp", "Lambda"]),
        ("sorted(x, key=lambda a: [h() for b in a])", ["Lambda", "ListComp"]),
    ],
)
def test_the_expressions_around_a_call(tmp_path: Path, code: str, expected: list[str]) -> None:
    """An edge has the lambdas and comprehensions between the call and its function, the outermost first."""
    symbols = project(tmp_path, {"src/app/m.py": f"def h(): ...\ndef e(x):\n    {code}\n"})
    graph = CallGraph.build(symbols)
    (edge,) = graph.edges
    assert (edge.caller, [type(node).__name__ for node in edge.within]) == ("app.m.e", expected)
    assert [site.within for site in graph.code.calls if site.node is edge.node] == [edge.within]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("made(h)", ("h", "argument", "made(h)")),
        ("made(key=h)", ("h", "argument", "made(key=h)")),
        ("made(*[h])", ("h", "item", None)),
        ("made(partial(h, 1))", ("h", "argument", "partial(h, 1)")),
        ("asyncio.to_thread(h)", ("h", "argument", "asyncio.to_thread(h)")),
        ("[h]", ("h", "item", None)),
        ("(1, h)", ("h", "item", None)),
        ("{h}", ("h", "item", None)),
        ("{'a': h}", ("h", "item", None)),
        ("made({'a': [h]})", ("h", "item", None)),
        ("made(h if x else None)", ("h", "argument", "made(h if x else None)")),
        ("y = h", ("h", "value", None)),
        ("y: object = h", ("h", "value", None)),
        ("return h", ("h", "value", None)),
        ("yield h", ("h", "value", None)),
        ("def g(a=h): ...", ("h", "value", None)),
        ("lambda: h", ("h", "value", None)),
        ("lambda f=h: f()", ("h", "value", None)),
        ("[h for a in x]", ("h", "value", None)),
        ("{a: h for a in x}", ("h", "value", None)),
        ("[made(h) for a in x]", ("h", "argument", "made(h)")),
        ("made([a for a in x], h)", ("h", "argument", "made([a for a in x], h)")),
        # The first iterable and the defaults do not see the names of the expression.
        ("[1 for h in made(h)]", ("h", "argument", "made(h)")),
        ("lambda h=h: h", ("h", "value", None)),
        ("made(r.load)", ("Repo.load", "argument", "made(r.load)")),
        ("made(again)", ("again", "argument", "made(again)")),
        # A name that a lambda or comprehension binds is not the function.
        *(
            (code, None)
            for code in (
                *("[a for h in x]", "[h for h in x]", "[h.id for h in x]", "[made(h) for h in x]", "{h: 1 for a in x}"),
                *("map(lambda h: made(h), x)", "lambda *h: h", "[a for a in x if h]", "[h for a, (h, b) in x]"),
                *("[[h for a in b] for b, h in x]", "[made(h) for a in x for h in a]", "[lambda: h for h in x]"),
                "[made(r.load) for r in x]",
            )
        ),
        # These are calls, properties, and names of something else.
        *(
            (code, None)
            for code in ("h()", "made(h())", "made(r.size)", "made(x)", "h.name", "made(h.name)", "made(Repo)")
        ),
        *((code, None) for code in ("h, y = x", "@h\n    def g(): ...", "del h")),
    ],
)
def test_functions_that_are_values(tmp_path: Path, code: str, expected: tuple[str, str, str | None] | None) -> None:
    """A function that is named without being called is a reference, with its place and the call it is given to."""
    source = f"{CALLS}def e(x, r: Repo):\n    {code}\n"
    symbols = project(tmp_path, {"src/app/m.py": source})
    found = [ref for ref in CallGraph.build(symbols).references if ref.holder == "app.m.e"]
    text = libcst.Module([]).code_for_node
    assert [
        (ref.function.removeprefix("app.m."), ref.use, None if ref.call is None else text(ref.call)) for ref in found
    ] == ([] if expected is None else [expected])
    for ref in found:
        line = source.splitlines()[ref.span.line - 1]
        assert line[ref.span.column : ref.span.end_column] == text(ref.node)


@pytest.mark.parametrize(
    "code",
    [
        "[h() for h in x]",
        "[r.load() for r in x]",
        "[r().load() for r in x]",
        "[Repo() for Repo in x]",
        "[again() for again in x]",
        "[asyncio.to_thread(h) for h in x]",
        "[session.run_sync(h) for h in x]",
        "lambda h, r: h(r.load())",
        "[r.size for r in x]",
        "[repo.load() for repo in x]",
        "[router.add_api_route('/', h) for h in x]",
        "[o.update({1: h}) for o in x]",
    ],
)
def test_a_name_bound_by_an_expression_hides_the_one_outside(tmp_path: Path, code: str) -> None:
    """Inside a lambda or comprehension, its own names are not the functions and objects of the module."""
    header = "from fastapi import APIRouter\nrouter = APIRouter()\n"
    names = "repo = Repo()\no = router.dependency_overrides\n"
    source = f"{header}{CALLS}{names}def e(x, r: Repo, session: AsyncSession):\n    {code}\n"
    symbols = project(tmp_path, {"src/app/m.py": source})
    assert CallGraph.build(symbols).edges_from("app.m.e") == ()
    assert roots_of(tmp_path, symbols).async_roots == {}


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ("asyncio.to_thread(h)", "thread"),
        ("run_in_threadpool(partial(h, 1))", "thread"),
        ("run_in_threadpool(partial(partial(h), 1))", "thread"),
        ("session.run_sync(h)", "run_sync"),
        ("session.run_sync(partial(h))", "run_sync"),
        ("made(partial(h))", None),
        ("made(run_in_threadpool, h)", None),
        ("run_in_threadpool(made(h))", None),
        ("run_in_threadpool(partial(made, h))", None),
        ("y = partial(h)", None),
    ],
)
def test_a_reference_leads_to_the_edge_that_runs_it(tmp_path: Path, code: str, kind: str | None) -> None:
    """``receiver`` is the call that gets the function, whatever ``partial`` puts around it."""
    symbols = project(tmp_path, {"src/app/m.py": f"{CALLS}def e(x, session: AsyncSession):\n    {code}\n"})
    graph = CallGraph.build(symbols)
    (reference,) = [ref for ref in graph.references if ref.holder == "app.m.e"]
    found = [edge.kind for edge in graph.edges_from("app.m.e") if edge.node is reference.receiver]
    assert found == ([] if kind is None else [kind])


def test_references_outside_functions(tmp_path: Path) -> None:
    """A table of a module or class and a quoted annotation: the first two are references."""
    source = (
        "from vendor import made\ndef h(): ...\nTABLE = {'h': h}\n"
        "class C:\n    run = [lambda: made(h)]\n    x: 'made(h)'\n"
    )
    references = CallGraph.build(project(tmp_path, {"src/app/m.py": source})).references
    found = [(ref.holder, ref.module, ref.use, [type(node).__name__ for node in ref.within]) for ref in references]
    assert found == [("app.m", "app.m", "item", []), ("app.m.C", "app.m", "argument", ["Lambda"])]
