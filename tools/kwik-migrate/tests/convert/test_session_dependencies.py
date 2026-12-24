"""Tests for the dependencies and routes that get the session of the request, or the auth session store, from kwik."""

from pathlib import Path

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert
from kwik_migrate.report import Entry

from .snippets import Project, convert_files

HEADER = (
    "import asyncio, functools, time\nfrom typing import Annotated\nfrom fastapi import Depends, Security\n"
    "from kwik.dependencies import (\n    ApiKeyContext, NoUserContext, Session, UserContext, verify_api_key\n)\n"
    "from kwik.dependencies.session import _get_session\nfrom kwik.routers import AuthenticatedRouter\n"
    "from kwik.dependencies.token import AuthSessions, _get_auth_session_store\n"
    "from sqlalchemy.orm import Session as Plain\nfrom vendor import deco, made, other\n"
    "router = AuthenticatedRouter()\n"
    "class Report:\n    def __init__(self, session):\n        self.session = session\n"
)
ROUTE = "@router.get('/')\ndef route({}):\n    return 1\n"
USED = ROUTE.format("got = Depends(dependency)")
GETS = "gets the session of the request or the auth session store, and stays `def`"
STOPS = "the application does not start on kwik 2.0"


def convert_(tmp_path: Path, source: str, **files: str) -> Project:
    """Convert a module ``app.deps`` twice, with other files by their path without ``.py``."""
    others = {f"{name.replace('__', '/')}.py": text for name, text in files.items()}
    return convert_files(tmp_path, {"pyproject.toml": "", "src/app/deps.py": HEADER + source} | others)


def is_async(result: Project, name: str = "dependency") -> bool:
    """Tell whether a function of ``app.deps`` is ``async def`` once it is converted."""
    source = result.files["src/app/deps.py"]
    assert f"def {name}(" in source
    return f"async def {name}(" in source


def said(entries: list[Entry]) -> list[tuple[str, str]]:
    """Return the code and the severity of some entries."""
    return [(entry.code, entry.severity) for entry in entries]


@pytest.mark.parametrize(
    "parameter",
    [
        "session: Session",
        "context: UserContext",
        "context: NoUserContext",
        "context: ApiKeyContext",
        "session: Annotated[Plain, Depends(_get_session)]",
        "session: Plain = Depends(_get_session)",
        "context=Depends(verify_api_key)",
        "db: Db",
        "db: 'Db'",
        "db: Other",
        "n: int, *, db: Db",
        "store: AuthSessions",
        "store: Annotated[object, Depends(_get_auth_session_store)]",
        "store=Depends(_get_auth_session_store)",
        "store: Store",
    ],
)
def test_a_dependency_that_gets_the_session(tmp_path: Path, parameter: str) -> None:
    """It becomes a coroutine function, as kwik wants it, also when it only gives the session on."""
    alias = "Db = Annotated[Plain, Depends(_get_session)]\nOther = Session\nStore = AuthSessions\n"
    result = convert_(tmp_path, f"{alias}def dependency({parameter}):\n    return made()\n{USED}")
    assert (is_async(result), result.entries) == (True, [])


DEPENDENCIES = {
    "in the route": f"def dependency(session: Session):\n    return Report(session)\n{USED}",
    "of a decorator": (
        "def dependency(context: UserContext):\n    context.session.info['a'] = context.user.id\n"
        "@router.get('/', dependencies=[Depends(dependency)])\ndef route():\n    return 1\n"
    ),
    "of a router": (
        "def dependency(context: UserContext):\n    other(context.user.id)\n"
        "inner = AuthenticatedRouter(dependencies=[Security(dependency)])\n"
    ),
    "of another one": (
        "def dependency(session: Session):\n    return Report(session)\n"
        "def outer(report: Annotated[Report, Depends(dependency)]):\n    return made(report)\n"
        + USED.replace("dependency", "outer")
    ),
    "by an alias": (
        "def dependency(session: Session):\n    return Report(session)\n"
        f"Got = Annotated[Report, Depends(dependency)]\n{ROUTE.format('got: Got')}"
    ),
    "a generator": f"def dependency(session: Session):\n    yield Report(session)\n    other()\n{USED}",
    "a function that another one gives back": (
        "def allow(role):\n    def dependency(context: UserContext):\n        if context.user.name != role:\n"
        "            raise ValueError\n    return dependency\n"
        f"is_admin = allow('admin')\n{ROUTE.format("a = Depends(allow('a')), b = Depends(is_admin)")}"
    ),
}
"""The ways to register a dependency that gets the session."""


@pytest.mark.parametrize("where", DEPENDENCIES)
def test_where_a_dependency_is_registered(tmp_path: Path, where: str) -> None:
    """Wherever it is, FastAPI awaits it."""
    result = convert_(tmp_path, DEPENDENCIES[where])
    assert (is_async(result), result.entries) == (True, [])


def test_an_object_that_is_a_dependency(tmp_path: Path) -> None:
    """FastAPI calls its ``__call__``; the constructor of a class cannot be a coroutine, and kwik asks nothing of it."""
    source = (
        "class Allow:\n    def __init__(self, role):\n        self.role = role\n"
        "    def __call__(self, context: UserContext):\n        return context.user.name == self.role\n"
        "class Books:\n    def __init__(self, session: Session):\n        self.session = session\n"
        f"{ROUTE.format("a = Depends(Allow('a')), b = Depends(Books), c: Books = Depends()")}"
    )
    result = convert_(tmp_path, source)
    assert (is_async(result, "__call__"), is_async(result, "__init__"), result.entries) == (True, False, [])


ALLOW = "def allow(role):\n    def dependency(context: UserContext):\n        return role\n    return dependency\n"
GUARD = (
    "class Allow:\n    def __init__(self, role):\n        self.role = role\n"
    "    def __call__(self, context: UserContext):\n        return self.role\n"
)


@pytest.mark.parametrize(
    ("source", "is_used"),
    [
        ("allowed = {}('a')\n", False),
        ("allowed = {}('a')\nmade(allowed)\n", True),
        ("allowed = {}('a')\ndef outer(context: UserContext):\n    return allowed(context)\n", True),
        ("allowed = {}('a')\ndef outer(context: UserContext):\n    return {}('b')(context)\n", True),
        ("allowed = {}('a')\nALL = [{}('b')]\n", True),
        ("allowed = {}('a')\ndef outer():\n    one = {}('b')\n    made(one)\n", True),
    ],
)
def test_what_a_call_makes_for_a_dependency(tmp_path: Path, source: str, is_used: bool) -> None:  # noqa: FBT001
    """It is one of FastAPI alone when each call that makes it is in ``Depends``, or its variable is."""
    for name, code, called in (("allow", ALLOW, "dependency"), ("Allow", GUARD, "__call__")):
        used = f"{ROUTE.format(f"a = Depends(allowed), b = Depends({name}('b'))")}"
        result = convert_(tmp_path / name, f"{code}{source.replace('{}', name)}{used}")
        assert (is_async(result, called), said(result.entries)) == (not is_used, [("CV021", "edit")] * is_used)


INNER = (
    "def create_app():\n    app = FastAPI()\n    def dependency(context: UserContext):\n        return context.user\n"
)
INNER_ROUTE = "    @app.get('/')\n    def route(got = Depends(dependency)):\n        return 1\n"


@pytest.mark.parametrize(
    ("body", "holder"),
    [
        (f"{INNER_ROUTE}    return app\n", None),
        (f"{INNER_ROUTE}    return app, dependency\n", "app.deps.create_app"),
        (f"{INNER_ROUTE}    made(dependency)\n    return app\n", "app.deps.create_app"),
        (f"{INNER_ROUTE}    dependency(None)\n    return app\n", "app.deps.create_app"),
        (f"{INNER_ROUTE}    return dependency\n", "app.deps"),
    ],
)
def test_a_dependency_inside_a_function(tmp_path: Path, body: str, holder: str | None) -> None:
    """What the function around it gives back is not the dependency, unless it says so."""
    result = convert_(tmp_path, f"from fastapi import FastAPI\n{INNER}{body}app = create_app()\nmade(app)\n")
    assert (is_async(result), said(result.entries)) == (holder is None, [("CV021", "edit")] * (holder is not None))
    assert holder is None or f"`{holder}`, line" in (result.entries[0].fix or "")


def test_a_dependency_with_subclasses(tmp_path: Path) -> None:
    """They convert together, unless code calls one of them."""
    source = f"{GUARD}class More(Allow):\n    def __call__(self, context: UserContext):\n        {{}}\n"
    source += ROUTE.format("a = Depends(Allow('a')), b = Depends(More('b'))")
    result = convert_(tmp_path / "a", source.format("return 2"))
    text = result.files["src/app/deps.py"]
    assert (text.count("async def __call__("), result.entries) == (source.count("def __call__("), [])
    result = convert_(tmp_path / "b", source.format("return super().__call__(context)"))
    assert (is_async(result, "__call__"), {*said(result.entries)}) == (False, {("CV021", "edit")})


def test_a_method_that_is_a_dependency(tmp_path: Path) -> None:
    """It becomes one unless code calls a method of its name on an object that is not known."""
    source = (
        "class Books:\n    def report(self, session: Session):\n        return Report(session)\n"
        f"books = Books()\n{ROUTE.format('got = Depends(books.report)')}"
    )
    result = convert_(tmp_path / "a", source)
    assert (is_async(result, "report"), result.entries) == (True, [])
    result = convert_(tmp_path / "b", f"{source}def show(one):\n    return one.report(1)\n")
    assert (is_async(result, "report"), said(result.entries)) == (False, [("CV021", "edit")])


@pytest.mark.parametrize(
    ("source", "name"),
    [
        (f"def dependency(got: Annotated[Report, Depends(other)]):\n    return made(got)\n{USED}", "dependency"),
        ("def dependency(session: Session):\n    return Report(session)\n", "dependency"),
        ("def dependency(session: Plain):\n    return Report(session)\n", "dependency"),
    ],
)
def test_what_kwik_does_not_ask_of_a_dependency(tmp_path: Path, source: str, name: str) -> None:
    """What does not get the session itself, and what FastAPI does not call, stays as it is without a word."""
    result = convert_(tmp_path, source)
    assert (is_async(result, name), result.entries) == (False, [])


@pytest.mark.parametrize(
    "other",
    [
        "def outer(session: Session):\n    return dependency(session)\n",
        "async def outer(session: Session):\n    return dependency(session)\n",
        "TABLE = {'a': dependency}\n",
        "def outer():\n    made(dependency)\n",
        "def outer():\n    return dependency\n",
    ],
)
def test_a_dependency_that_code_uses_as_well(tmp_path: Path, other: str) -> None:
    """It stays as it is for that code, and one entry says that the application does not start with it."""
    for number, parameter in enumerate(("session: Session", "session: AuthSessions")):
        source = f"def dependency({parameter}):\n    return Report(session)\n{USED}{other}"
        result = convert_(tmp_path / str(number), source)
        assert (is_async(result), said(result.entries)) == (False, [("CV021", "edit")])
        [entry] = result.entries
        assert f"`app.deps.dependency` {GETS}" in entry.message
        assert STOPS in entry.message
        assert (entry.fix or "").startswith("make it `async def`, also when it only hands on what it gets")
        assert ("`app.deps.outer`" in (entry.fix or "")) == ("outer" in other)


ROUTES = {
    "by a decorator": "@router.get('/')\ndef route({}):\n    return made()\n",
    "for several methods": "@router.api_route('/', methods=['GET'])\ndef route({}):\n    return made()\n",
    "by a call": "def route({}):\n    return made()\nrouter.add_api_route('/', route)\n",
    "by a keyword": "def route({}):\n    return made()\nrouter.add_api_route('/', endpoint=route)\n",
    "by a decorator that is called": "def route({}):\n    return made()\nrouter.get('/')(route)\n",
    "as an object": "def route({}):\n    return made()\nROUTES = [APIRoute('/', route)]\n",
    "in an application factory": (
        "def create_app():\n    app = FastAPI()\n    @app.get('/')\n    def route({}):\n        return made()\n"
        "    return app\napp = create_app()\nmade(app)\n"
    ),
}
"""The ways to register a route."""
IMPORTS = "from fastapi import FastAPI\nfrom fastapi.routing import APIRoute\n"


@pytest.mark.parametrize("where", ROUTES)
def test_a_route_that_gets_the_session(tmp_path: Path, where: str) -> None:
    """The error of kwik names it too, and FastAPI awaits it wherever it is; one that gets no such thing is left."""
    for number, parameter in enumerate(("session: Session", "n: int, context: UserContext", "store: AuthSessions")):
        result = convert_(tmp_path / str(number), IMPORTS + ROUTES[where].format(parameter))
        assert (is_async(result, "route"), result.entries) == (True, [])
    result = convert_(tmp_path / "plain", IMPORTS + ROUTES[where].format("n: int"))
    assert (is_async(result, "route"), result.entries) == (False, [])


@pytest.mark.parametrize(
    "other",
    [
        "def outer(session: Session):\n    return route(session)\n",
        "TABLE = {'a': route}\n",
        "def outer():\n    made(route)\n",
    ],
)
def test_a_route_that_code_uses_as_well(tmp_path: Path, other: str) -> None:
    """It stays as it is for that code, as a dependency does."""
    result = convert_(tmp_path, f"{ROUTE.format('session: Session')}{other}")
    assert (is_async(result, "route"), said(result.entries)) == (False, [("CV021", "edit")])
    assert f"`app.deps.route` {GETS}" in result.entries[0].message


def test_a_route_with_something_around_it(tmp_path: Path) -> None:
    """An unknown decorator may call it without an ``await``."""
    result = convert_(tmp_path, "@router.get('/')\n@deco\ndef route(session: Session):\n    return 1\n")
    assert (is_async(result, "route"), said(result.entries)) == (False, [("CV021", "edit")])


def test_a_route_that_blocks(tmp_path: Path) -> None:
    """It no longer has a thread of its own, and the call in it has its entry."""
    result = convert_(tmp_path, "@router.get('/')\ndef route(context: UserContext):\n    time.sleep(1)\n")
    assert (is_async(result, "route"), said(result.entries)) == (True, [("CV070", "edit")])


def test_a_dependency_that_a_test_calls(tmp_path: Path) -> None:
    """The test would miss an ``await``; what it only puts in the place of the dependency is right."""
    source = f"def dependency(session: Session):\n    return Report(session)\n{USED}"
    header = "from app.deps import dependency\n"
    called = f"{header}def test_it():\n    assert dependency(None).session is None\n"
    result = convert_(tmp_path / "a", source, tests__test_deps=called)
    assert (is_async(result), said(result.entries)) == (False, [("CV021", "edit")])


@pytest.mark.parametrize(
    "use",
    [
        "assert MARKED.dependency(None).session is None",
        "check = MARKED.dependency\n    assert check(None).session is None",
        "pytest.raises(ValueError, MARKED.dependency, None)",
        "threading.Thread(target=MARKED.dependency, args=(None,)).start()",
    ],
)
def test_a_dependency_that_a_test_takes_out_of_its_marker(tmp_path: Path, use: str) -> None:
    """It is one that a test calls, or gives to something that does, as with the function itself."""
    source = (
        "def dependency(session: Session):\n    return Report(session)\nMARKED = Depends(dependency)\n"
        f"{ROUTE.format('got = MARKED')}"
    )
    test = f"import threading\nimport pytest\nfrom app.deps import MARKED\ndef test_it():\n    {use}\n"
    result = convert_(tmp_path, source, tests__test_deps=test)
    assert (is_async(result), said(result.entries)) == (False, [("CV021", "edit")])


@pytest.mark.parametrize(
    "use",
    [
        "app.dependency_overrides[dependency] = lambda: None",
        "app.dependency_overrides.pop(dependency, None)",
        "monkeypatch.setitem(app.dependency_overrides, dependency, lambda: None)",
        "with patch.dict(app.dependency_overrides, {dependency: lambda: None}):\n        pass",
        "overrides = {dependency: lambda: None}\n    app.dependency_overrides.update(overrides)",
        "app.dependency_overrides = {dependency: fake}",
    ],
)
def test_a_dependency_that_a_test_overrides(tmp_path: Path, use: str) -> None:
    """The dictionary has it as a key, and what takes its place there is no dependency that kwik asks about."""
    source = f"def dependency(session: Session):\n    return Report(session)\n{USED}"
    test = (
        "from unittest.mock import patch\nfrom kwik.dependencies import Session\nfrom app.deps import dependency\n"
        f"def fake(session: Session):\n    return print(session)\ndef test_it(app, monkeypatch):\n    {use}\n"
    )
    result = convert_(tmp_path, source, tests__test_deps=test)
    assert (is_async(result), result.entries) == (True, [])
    assert "\ndef fake(" in result.files["tests/test_deps.py"]


@pytest.mark.parametrize(
    "source",
    [
        f"@deco\ndef dependency(session: Session):\n    return Report(session)\n{USED}",
        (
            "def dependency(n, session: Session):\n    return Report(session)\n"
            f"{ROUTE.format('got = Depends(functools.partial(dependency, 1))')}"
        ),
    ],
)
def test_a_dependency_with_something_around_it(tmp_path: Path, source: str) -> None:
    """What calls it is not all in sight, and kwik looks through ``functools.wraps`` and ``partial``."""
    result = convert_(tmp_path, source)
    assert (is_async(result), said(result.entries)) == (False, [("CV021", "edit")])


def test_a_dependency_that_the_settings_keep_sync(tmp_path: Path) -> None:
    """It stays so, and the entry says what comes of it."""
    settings = '[tool.kwik-migrate]\nkeep_sync = ["app.deps:dependency"]\n'
    source = f"def dependency(session: Session):\n    return Report(session)\n{USED}"
    result = convert_files(tmp_path, {"pyproject.toml": settings, "src/app/deps.py": HEADER + source})
    assert (is_async(result), said(result.entries)) == (False, [("CV021", "edit")])


def test_a_dependency_that_blocks(tmp_path: Path) -> None:
    """In the event loop it holds up everything else, which has an entry as in any other coroutine."""
    source = (
        "def wait():\n    time.sleep(1)\n"
        f"def dependency(session: Session):\n    time.sleep(1)\n    wait()\n    return Report(session)\n{USED}"
    )
    result = convert_(tmp_path, source)
    assert (is_async(result), {entry.code for entry in result.entries}) == (True, {"CV070"})


OLD = (
    "from contextlib import contextmanager\nfrom kwik.concurrency import run_blocking\n"
    "from kwik.dependencies import current_user\nfrom sqlalchemy import create_engine\n"
    "from sqlalchemy.orm import sessionmaker\nengine = create_engine('x')\nOldSession = sessionmaker(engine)\n"
    "def get_old():\n    with OldSession() as session:\n        yield session\n"
    "Old = Annotated[Plain, Depends(get_old)]\n"
    "@contextmanager\ndef old_scope():\n    with OldSession() as session:\n        yield session\n"
    "class Books:\n    def __init__(self, session: Plain):\n        self.session = session\n"
    "    def count(self):\n        return self.session.scalar(1)\n"
    "def get_books(old: Old):\n    return Books(old)\n"
    "def count(session: Plain):\n    return session.scalar(1)\n"
    "def count_all():\n    with engine.connect() as connection:\n        return connection.scalar(1)\n"
    "def twice(function):\n    @functools.wraps(function)\n    def wrapper():\n        return function() + function()\n"
    "    return wrapper\n@twice\ndef count_twice():\n    return count_all()\n"
)
"""A second database, with an engine that stays sync, and what works on it."""


@pytest.mark.parametrize(
    ("parameter", "body", "work"),
    [
        ("old: Annotated[Plain, Depends(get_old)]", "return old.scalar(1)", "`old.scalar`"),
        ("old: Old", "return old.scalar(1)", "`old.scalar`"),
        ("old: Plain = Depends(get_old)", "return old.scalar(1)", "`old.scalar`"),
        ("n: int", "with old_scope() as old:\n        return old.scalar(1)", "`old.scalar`"),
        ("n: int", "with old_scope() as old:\n        yield Books(old)", "`OldSession` in `app.deps.old_scope`"),
        ("n: int", "with engine.connect() as old:\n        return old.scalar(1)", "`engine.connect`"),
        ("n: int", "with OldSession() as old:\n        return old.scalar(1)", "`OldSession`"),
        ("old: Old", "return count(old)", "`count`"),
        ("n: int", "return count_all()", "`engine.connect` in `app.deps.count_all`"),
        ("n: int", "return count_twice()", "`engine.connect` in `app.deps.count_all`"),
        ("old: Old", "return Books(old).count()", "`Books(old).count`"),
        ("books: Annotated[Books, Depends(get_books)]", "return books.count()", "`books.count`"),
        ("old: Old", "return other(old)", "`other`"),
    ],
)
def test_what_works_on_a_second_database(tmp_path: Path, parameter: str, body: str, work: str) -> None:
    """It would block the event loop and stays in its thread; its entry says what works, for a route as well."""
    function = f"(context: UserContext, {parameter}):\n    {body}\n"
    code = {"dependency": f"def dependency{function}{USED}", "route": f"@router.get('/')\ndef route{function}"}
    for name in ("dependency",) if "yield" in body else code:
        result = convert_(tmp_path / name, f"{OLD}{code[name]}")
        assert not is_async(result, name)
        [entry] = [one for one in result.entries if one.message.startswith(f"`app.deps.{name}` ")]
        assert said([entry]) == [("CV021", "edit")]
        assert f"as in {work}, which would block the event loop: {STOPS}" in entry.message
        assert (entry.fix or "").startswith("keep it `def`, and give it neither the session nor a context of kwik")
        assert "or make it `async def`, and `await run_blocking(...)`" in (entry.fix or "")


@pytest.mark.parametrize(
    "function",
    [
        "(context: UserContext, old: Old):\n    return Report(old)\n",
        "(context: UserContext, old: Old):\n    return old, context.user\n",
        "(context: UserContext, n: Annotated[int, Depends(get_books)]):\n    return n\n",
        "(context: UserContext, tasks: BackgroundTasks):\n    tasks.add_task(count_all)\n",
        "(context: UserContext):\n    threading.Thread(target=count_all).start()\n",
        "(context: UserContext):\n    return other(context.session)\n",
    ],
)
def test_what_leaves_a_second_database_to_others(tmp_path: Path, function: str) -> None:
    """It blocks nothing, and becomes a coroutine function as any other does."""
    imports = "import threading\nfrom fastapi import BackgroundTasks\n"
    result = convert_(tmp_path, f"{imports}{OLD}@router.get('/')\ndef route{function}")
    assert is_async(result, "route")
    assert not [entry for entry in result.entries if entry.message.startswith("`app.deps.route` ")]


def test_a_second_database_in_what_code_calls_as_well(tmp_path: Path) -> None:
    """As a coroutine function, it has to be awaited there too."""
    called = "def dependency(session: Session, old: Old):\n    return old.scalar(1)\ndef outer(session, old):\n"
    result = convert_(tmp_path, f"{OLD}{called}    return dependency(session, old)\n{USED}")
    [entry] = [one for one in result.entries if one.message.startswith("`app.deps.dependency` ")]
    assert "and await each call of it, as that in `app.deps.outer`, line" in (entry.fix or "")
    assert "and `await run_blocking(...)`" in (entry.fix or "")


RIGHT = {
    "awaited": "async def right(context):\n    await other_one(context)\n",
    "awaited later": "async def right(context):\n    job = other_one(context)\n    return await job\n",
    "awaited with others": "async def right(context):\n    await asyncio.gather(other_one(context))\n",
    "run": "def right(context):\n    asyncio.run(other_one(context))\n",
}
"""Calls that need no change once the function is a coroutine function."""
WRONG = {
    "called": (
        "def wrong(context):\n    allowed(context)\n",
        "await each call of it, as that in `app.deps.wrong`, line",
    ),
    "called in a thread": (
        "async def wrong(context):\n    await asyncio.to_thread(allowed, context)\n",
        "await a call of it in the place of each thread, as in `app.deps.wrong`, line",
    ),
    "given": ("def wrong():\n    made(allowed)\n", "once what gets it in `app.deps`, line"),
    "nothing": ("", "make it `async def`, also when it only hands on what it gets"),
}
"""What has to change for that, with what the entry says of it."""


@pytest.mark.parametrize("right", RIGHT)
@pytest.mark.parametrize("wrong", WRONG)
def test_the_call_that_the_entry_names(tmp_path: Path, right: str, wrong: str) -> None:
    """Of the calls of the functions that one factory makes, it is the first that nothing awaits yet, if any."""
    made, (code, says) = "allowed = allow('a')\nother_one = allow('b')\n", WRONG[wrong]
    result = convert_(tmp_path, f"{ALLOW}{made}{RIGHT[right]}{code}{ROUTE.format('a = Depends(allowed)')}")
    [entry] = [one for one in result.entries if one.code == "CV021"]
    fix = entry.fix or ""
    assert (says in fix, "line" in fix, "app.deps.right" in fix) == (True, wrong != "nothing", False)


@pytest.mark.parametrize("order", [("called", "called in a thread"), ("called in a thread", "called")])
def test_a_function_that_is_called_and_run_in_a_thread(tmp_path: Path, order: tuple[str, str]) -> None:
    """Each of the two has to change in its own way, and the entry names the first of each, whichever comes first."""
    code = "".join(WRONG[one][0].replace("wrong", f"wrong_{number}") for number, one in enumerate(order))
    made = f"allowed = allow('a')\nother_one = allow('b')\n{RIGHT['awaited']}"
    source = f"{ALLOW}{made}{code}{code.replace('wrong', 'later')}{ROUTE.format('a = Depends(allowed)')}"
    result = convert_(tmp_path, source)
    [entry] = [one for one in result.entries if one.code == "CV021"]
    fix = entry.fix or ""
    assert all(WRONG[one][1].replace("wrong", f"wrong_{order.index(one)}") in fix for one in order)
    assert fix.count(", line ") == len(order)


SEVERAL = (
    "def guard(subject):\n    if subject == 'address':\n        {}\n"
    "    def by_user(request, context: UserContext): ...\n    return by_user\n"
    "def limit(subject):\n    return Depends(guard(subject))\n"
    "limited = guard('address')\n"
)
"""A factory that gives one of several functions, and what it gives."""
OTHERS = {
    "def by_address(request): ...\n        return by_address": "`app.deps.guard.<locals>.by_address`",
    "return lambda request: None": "a lambda",
    "return other": "`vendor.other`",
    "return subject": "something else",
}
FIRST_OF_EITHER = "that of `limited` in `app.deps.wrong`, line"
GIVES_IT = "is one only if `app.deps.guard` gives it there, which may also give"


@pytest.mark.parametrize("given", OTHERS)
@pytest.mark.parametrize(
    ("code", "says"),
    [
        ("def wrong(request):\n    limited(request)\n", "and await each call of it (that of"),
        (
            "async def wrong(request):\n    await asyncio.to_thread(limited, request)\n",
            "and await a call of it in the place of each thread (that of",
        ),
    ],
)
def test_a_call_of_one_of_several_functions(tmp_path: Path, given: str, code: str, says: str) -> None:
    """Only a call of this one is to be awaited, so the entry says what else it may be, and what decides that."""
    result = convert_(tmp_path, f"{SEVERAL.format(given)}{code}{ROUTE.format('a=limit(1)')}")
    [entry] = [one for one in result.entries if one.code == "CV021"]
    fix = entry.fix or ""
    assert "`app.deps.guard.<locals>.by_user` gets the session" in entry.message
    assert (says in fix, FIRST_OF_EITHER in fix) == (True, True)
    assert f"{GIVES_IT} {OTHERS[given]})" in fix


@pytest.mark.parametrize(
    "given", ["def by_address(request): ...\n        return by_address", "return lambda request: None"]
)
def test_a_test_that_calls_one_of_several_functions(tmp_path: Path, given: str) -> None:
    """What a test takes out of the marker is of the factory too."""
    source = f"{SEVERAL.format(given)}limits = limit('address').dependency\n{ROUTE.format('a=limit(1)')}"
    test = "from app.deps import limits\ndef test_address(request):\n    limits(request)\n"
    [entry] = [one for one in convert_(tmp_path, source, tests__test_a=test).entries if one.code == "CV021"]
    says = f"and await each call of it (that of `limits` in `tests.test_a.test_address`, line 3, {GIVES_IT}"
    assert f"{says} {OTHERS[given]})" in (entry.fix or "")


def test_a_call_that_is_certain_beside_one_of_several_functions(tmp_path: Path) -> None:
    """The first is named as one to await, wherever it is, and the other one with what decides."""
    guard = SEVERAL.format("return other")
    other = "def by_name(request, context: UserContext): ...\ndef pick(n):\n    return by_name if n else made\n"
    calls = "picked = pick(1)\ndef wrong(request):\n    picked(request)\ndef certain(request):\n    by_name(request)\n"
    source = f"{guard}{other}{calls}{ROUTE.format('a=Depends(by_name), b=Depends(picked)')}"
    [entry] = [one for one in convert_(tmp_path, source).entries if "by_name" in one.message]
    fix = entry.fix or ""
    assert "and await each call of it, as that in `app.deps.certain`, line" in fix
    assert "(that of `picked` in `app.deps.wrong`, line" in fix
    assert "is one only if `app.deps.pick` gives it there, which may also give `vendor.made`)" in fix


def test_several_functions_of_one_name(tmp_path: Path) -> None:
    """Which of them a call runs is not known, so each has to be a coroutine function; then each call is awaited."""
    checks = "def check(request, context: UserContext): ...", "def check(request, context=None): ..."
    source = (
        "def guard(kind):\n    if kind == 'user':\n        {}\n    else:\n        {}\n    return check\n"
        "limited = guard('address')\ndef wrong(request):\n    limited(request)\n" + ROUTE.format("a=Depends(limited)")
    )
    result = convert_(tmp_path / "first", source.format(*checks))
    [entry] = [one for one in result.entries if one.code == "CV021"]
    first = result.files["src/app/deps.py"].splitlines().index(f"        {checks[0]}") + 1
    says = f"in each of its definitions (lines {first} and {first + 2}), and await each call of it, as that in"
    assert says in (entry.fix or "")
    corrected = convert_(tmp_path / "second", source.format(*(f"async {check}" for check in checks)))
    [entry] = corrected.entries
    assert (entry.code, "`limited` in `app.deps.wrong`" in entry.message) == ("CV010", True)


def test_a_variable_with_one_of_several_functions(tmp_path: Path) -> None:
    """No factory decides then, but the value of the variable."""
    made = "def by_name(context: UserContext): ...\nused = by_name if other else made\n"
    source = f"{made}def wrong(context):\n    used(context)\n{ROUTE.format('a=Depends(by_name)')}"
    [entry] = [one for one in convert_(tmp_path, source).entries if one.code == "CV021"]
    assert "is one only if `used` is it there, which may also be `vendor.made`)" in (entry.fix or "")


def test_what_gets_one_of_several_functions(tmp_path: Path) -> None:
    """It has to await only this one."""
    guard = SEVERAL.format("def by_address(request): ...\n        return by_address")
    source = f"{guard}made(guard('address'))\n{ROUTE.format('a=limit(1)')}"
    [entry] = [one for one in convert_(tmp_path, source).entries if one.code == "CV021"]
    says = "awaits it (`guard('address')` is it only if `app.deps.guard` gives it there, which may also give"
    assert says in (entry.fix or "")


@pytest.mark.parametrize(
    "function",
    [
        "async def route(context: UserContext, old: Old):\n    return await run_blocking(old.scalar, 1)\n",
        "async def route(context: UserContext):\n    return await run_blocking(count_all)\n",
        "def route(user: current_user, old: Old):\n    return count(old)\n",
    ],
)
def test_a_second_database_that_is_right(tmp_path: Path, function: str) -> None:
    """What the entry says works, and has no entry then."""
    result = convert_(tmp_path, f"{OLD}@router.get('/')\n{function}")
    assert result.files["src/app/deps.py"].endswith(function)
    assert not [one for one in result.entries if one.message.startswith("`app.deps.route` ") and "kwik" in one.message]


NOTIFY = "async def notify(name):\n    return name\n"


@pytest.mark.parametrize(
    ("before", "body", "code"),
    [
        ("from asgiref.sync import async_to_sync\nsend = async_to_sync(notify)\n", "return send(1)", "CV022"),
        ("", "with asyncio.Runner() as runner:\n        return runner.run(notify(1))", "CV022"),
        ("from anyio import from_thread\n", "return from_thread.run(made(), notify)", "CV022"),
        ("", "return 1", "CV051"),
    ],
)
def test_an_edit_in_one_that_awaits_nothing(tmp_path: Path, before: str, body: str, code: str) -> None:
    """A second run says it again while the code is as it was, although nothing in the function shows a conversion."""
    test = (
        "from app import deps\ndef test_it(monkeypatch):\n    monkeypatch.setattr(deps, 'dependency', lambda it: 1)\n"
    )
    files = {"tests__test_deps": test} if code == "CV051" else {}
    source = f"{NOTIFY}{before}def dependency(context: UserContext):\n    {body}\n{USED}"
    first = convert_(tmp_path, source, **files)
    second = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    assert (is_async(first), said(first.entries), said(second.entries)) == (True, [(code, "edit")], [(code, "edit")])


SAFE = (
    "def safe(function):\n    @functools.wraps(function)\n    {}def wrapper(*args):\n        try:\n"
    "            return {}function(*args)\n        except ValueError:\n            return 1\n    return wrapper\n"
)
"""A decorator of the project that handles an error."""
BY_HAND = "async def dependency(context: UserContext):\n    return context.user.name\n"


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (f"{SAFE.format('', '')}@safe\n{BY_HAND}{USED}", "CV010"),
        (f"{BY_HAND}{USED}def outer(context: UserContext):\n    return list(map(dependency, [context]))\n", "CV010"),
        (f"{BY_HAND}{USED}TABLE = {{1: dependency}}\ndef outer(context):\n    TABLE[1](context)\n", "CV022"),
        (f"{SAFE.format('async ', 'await ')}@safe\n{BY_HAND}{USED}", None),
        (f"{BY_HAND}{USED}async def outer(context):\n    job = dependency(context)\n    return await job\n", None),
        (f"{BY_HAND}{USED}TABLE = {{1: dependency}}\nasync def outer(context):\n    await TABLE[1](context)\n", None),
    ],
)
def test_one_that_somebody_made_a_coroutine_function(tmp_path: Path, source: str, code: str | None) -> None:
    """The next run leads to what calls it without an ``await``, and says nothing of what is right."""
    result = convert_(tmp_path, source)
    assert said(result.entries) == ([] if code is None else [(code, "edit")])
