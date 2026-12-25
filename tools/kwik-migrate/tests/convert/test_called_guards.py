"""Tests for the guards that a factory of the application makes and its own code calls: ``limit(1).dependency(...)``."""

import asyncio
from pathlib import Path
from textwrap import indent
from types import SimpleNamespace

import pytest
from kwik_migrate.report import Entry

from .snippets import convert_files, imported

INNER = """    def check(request: Request, session: Session) -> None:
        if session.scalar(scope) is None:
            raise PermissionError(scope)
"""
GUARDS = f"""import functools
from fastapi import Depends, Request, Security, params
from sqlalchemy.orm import Session
def limit(scope):
{INNER}    return Depends(check)
def typed(scope) -> params.Depends:
{INNER}    marker = Security(dependency=check, scopes=[])
    return marker
def through(scope): return limit(scope)
def bare(scope):
{INNER}    return check
def plain(scope, request: Request, session: Session) -> None:
    session.scalar(scope)
def filled(scope): return Depends(functools.partial(plain, scope))
def yielded(scope):
    def check_yielded(request: Request, session: Session):
        yield session.scalar(scope)
    return Depends(check_yielded)
def free(scope):
    def check_free(request: Request, session: Session) -> None:
        return None
    return Depends(check_free)
def either(scope): return limit(scope) if scope else free(scope)
class Maker:
    def limit(self, scope):
{indent(INNER, "    ")}        return Depends(check)
USER = limit("user")
CHECK = limit("user").dependency
BARE = bare("user")
GUARDS = {{"a": limit("user")}}
CHECKS = {{"a": bare("user")}}
"""
PLAIN = """def plain_one(scope):
    def check(request: Request) -> None:
        return None
    return Depends(check)
FREE = Annotated[None, plain_one(1)]
"""
ROUTES = """import functools
import threading
from contextlib import contextmanager
from typing import Annotated, get_args
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session
from app import guards
from app.guards import BARE, CHECK, CHECKS, GUARDS, USER
from app.guards import Maker, bare, either, filled, free, limit, plain, through, typed, yielded
from vendor import wrap
router = APIRouter()
Guarded = Annotated[None, limit("user")]
@router.post("/", dependencies=[limit(1), typed(1), either(1), filled(1), free(1), Maker().limit(1), Depends(bare(1))])
def create(session: Session): return session.scalar(1)
"""
CALL = "(request, session)"
ELSEWHERE = f"def elsewhere{CALL}:\n    "
CHECK_OF = "app.guards.{}.<locals>.check"
UNPROVEN = "it is called in a way that does not prove that its coroutine comes back"
CLASS = """class Service:
    {}
    def run(self, request: Request, session: Session): self.{}(request, session)
"""
USED = f"@router.get('/')\ndef read(request: Request, session: Session): return Service().run{CALL}\n"


def converted(tmp_path: Path, source: str, *, guards: str = GUARDS, **files: str) -> tuple[str, list[Entry]]:
    """Convert an application with guards; return what comes after the first route of its module, and its entries."""
    sources = {"src/app/__init__.py": "", "src/app/guards.py": guards, "src/app/m.py": f"{ROUTES}{source}"} | files
    found = convert_files(tmp_path, sources)
    text = found.files["src/app/m.py"].partition("def create(")[2].partition("\n")[2]
    return text, [entry for entry in found.entries if entry.path.name == "m.py"]


def with_lines(tmp_path: Path, lines: str) -> tuple[str, list[Entry]]:
    """Convert the same with a function that has some lines and that a route calls."""
    function = f"def elsewhere(request: Request, session: Session):\n{indent(lines, '    ')}\n"
    return converted(tmp_path, f"{function}@router.get('/')\ndef read{CALL}: return elsewhere{CALL}\n")


@pytest.mark.parametrize(
    ("before", "call"),
    [
        ("", "limit('user').dependency"),
        ("", "guards.limit('user').dependency"),
        ("", "typed('user').dependency"),
        ("", "through('user').dependency"),
        ("", "Maker().limit('user').dependency"),
        ("", "filled('user').dependency"),
        ("", "Guarded.__metadata__[0].dependency"),
        ("", "get_args(Annotated[int, 'a user', limit('user')])[-1].dependency"),
        ("", "(limit('a') if request else limit('b')).dependency"),
        ("", "USER.dependency"),
        ("", "guards.USER.dependency"),
        ("", "CHECK"),
        ("", "guards.CHECK"),
        ("", "Depends(plain).dependency"),
        ("", "getattr(limit('user'), 'dependency')"),
        ("guard = limit('user')\n", "guard.dependency"),
        ("check = limit('user').dependency\n", "check"),
        ("guard = None\nif request: guard = limit('user')\n", "guard.dependency"),
        ("run = functools.partial(limit('user').dependency)\n", "run"),
    ],
)
def test_a_guard_that_the_application_calls(tmp_path: Path, before: str, call: str) -> None:
    """The call is awaited, whatever holds what the factory gives, and so is that of the function around it."""
    text, entries = with_lines(tmp_path, f"{before}{call}{CALL}")
    assert f"    await {call}{CALL}\n" in text
    assert "async def elsewhere(" in text
    assert f"return await elsewhere{CALL}\n" in text
    assert entries == []


@pytest.mark.parametrize(
    ("body", "read"),
    [
        ("guard = limit('user')", "guard.dependency"),
        ("def __init__(self): self.guard = limit('user')", "guard.dependency"),
        ("def __init__(self): self.check = limit('user').dependency", "check"),
        ("def guard(self): return limit('user')", "guard().dependency"),
    ],
)
def test_a_guard_that_an_object_keeps(tmp_path: Path, body: str, read: str) -> None:
    """The methods of the class await it, when nothing in sight puts another one in its place."""
    text, entries = converted(tmp_path, f"{CLASS.format(body, read)}{USED}")
    assert f"async def run(self, request: Request, session: AsyncSession): await self.{read}{CALL}\n" in text
    assert (f"return await Service().run{CALL}\n" in text, entries) == (True, [])


@pytest.mark.parametrize("given", ["limit('user')", "[limit('user')][0]"])
def test_a_guard_that_a_function_gets(tmp_path: Path, given: str) -> None:
    """What the calls in sight pass decides."""
    helper = f"def run(guard, request: Request, session: Session):\n    guard.dependency{CALL}\n"
    text, entries = converted(tmp_path, f"{helper}@router.get('/')\ndef read{CALL}: run({given}, request, session)\n")
    assert (f"    await guard.dependency{CALL}\n" in text, entries == []) == (
        (True, True) if "[" not in given else (False, False)
    )


def test_a_guard_whose_function_is_passed(tmp_path: Path) -> None:
    """The function that gets it awaits it: no entry asks what the parameter does with the session."""
    helper = f"def run(check, request: Request, session: Session):\n    check{CALL}\n"
    use = "run(limit('user').dependency, request, session)"
    text, entries = converted(tmp_path, f"{helper}@router.get('/')\ndef read{CALL}: {use}\n")
    assert (f"    await check{CALL}\n" in text, f"await {use}\n" in text, entries) == (True, True, [])


def test_a_guard_that_runs_once_it_is_converted(tmp_path: Path) -> None:
    """The guard refuses a request that code of the application asks it about, as it did before."""
    module = "from sqlalchemy.orm import Session\nfrom app.guards import limit\n"
    module += f"def elsewhere(request, session: Session):\n    limit('user').dependency{CALL}\n    return 'passed'\n"
    convert_files(tmp_path, {"src/app/__init__.py": "", "src/app/guards.py": GUARDS, "src/app/m.py": module})
    allowed = dict[object, bool]()

    async def scalar(statement: object) -> object:
        return allowed.get(statement)

    session = SimpleNamespace(scalar=scalar)
    with imported(tmp_path) as app:
        with pytest.raises(PermissionError, match="user"):
            asyncio.run(app.elsewhere(None, session))
        allowed["user"] = True
        assert asyncio.run(app.elsewhere(None, session)) == "passed"


@pytest.mark.parametrize(
    ("lines", "function"),
    [
        (f"either('user').dependency{CALL}", "limit"),
        (f"guard = limit(1)\nif request: guard = free(1)\nguard.dependency{CALL}", "limit"),
        (f"GUARDS['a'].dependency{CALL}", "limit"),
        (f"GUARDS.get('a').dependency{CALL}", "limit"),
        (f"for guard in [limit(1), typed(1)]: guard.dependency{CALL}", "limit"),
        (f"[guard.dependency{CALL} for guard in (limit(1), limit(2))]", "limit"),
        (f"CHECKS['a']{CALL}", "bare"),
        (f"for check in [bare(1), bare(2)]: check{CALL}", "bare"),
        (f"bare('user'){CALL}", "bare"),
        (f"check = bare('user')\ncheck{CALL}", "bare"),
        (f"BARE{CALL}", "bare"),
        (f"guards.BARE{CALL}", "bare"),
    ],
)
def test_a_call_that_may_run_a_guard(tmp_path: Path, lines: str, function: str) -> None:
    """It stays as it is, and has an entry: out of a table, one of several, or what a factory gives itself."""
    text, [entry] = with_lines(tmp_path, lines)
    assert "await" not in text
    assert (entry.code, entry.severity) == ("CV022", "edit")
    assert f"`app.m.elsewhere` uses `{CHECK_OF.format(function)}`" in entry.message
    assert entry.message.endswith(f"without awaiting: {UNPROVEN}")
    assert (entry.fix or "").startswith("await the call")
    before = f"{ROUTES}def elsewhere(request: Request, session: Session):\n{lines}"
    assert entry.line == len(before.splitlines())


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (f"GUARDS['a'].dependency{CALL}", f"GUARDS['b'].dependency{CALL}"),
        (f"first, second = limit(1), typed(1)\nfirst.dependency{CALL}", f"second.dependency{CALL}"),
        (f"CHECKS['a']{CALL}", f"CHECKS['b']{CALL}"),
        (f"next(yielded(1).dependency{CALL})", f"next(yielded(2).dependency{CALL})"),
        ("wrapped = contextmanager(yielded(1).dependency)", "wrapped = contextmanager(yielded(2).dependency)"),
    ],
)
def test_each_call_that_may_run_a_guard(tmp_path: Path, first: str, second: str) -> None:
    """Two in one function have an entry each, with their lines: who corrects one has not seen the other."""
    text, entries = with_lines(tmp_path, f"{first}\n{second}")
    assert "await" not in text
    assert [entry.code for entry in entries] == ["CV022", "CV022"]
    assert entries[1].line - entries[0].line == 1


def test_each_guard_that_a_module_calls(tmp_path: Path) -> None:
    """Nothing can await there, and each call has its entry."""
    source = "limit(1).dependency(None, None)\nlimit(2).dependency(None, None)\n"
    text, entries = converted(tmp_path, source)
    assert text == source
    assert [entry.code for entry in entries] == ["CV022", "CV022"]
    assert entries[1].line - entries[0].line == 1


@pytest.mark.parametrize(
    ("body", "read", "after"),
    [
        ("guard = limit(1)", "guard.dependency", "class Other(Service):\n    guard = free(1)\n"),
        ("guard = limit(1)", "guard.dependency", "def change(one: Service): one.guard = free(1)\n"),
        (
            "def guard(self): return limit(1)",
            "guard().dependency",
            "class Other(Service):\n    def guard(self): return free(1)\n",
        ),
        ("check = staticmethod(bare(1))", "check", ""),
        ("def __init__(self): self.check = bare(1)", "check", ""),
    ],
)
def test_a_guard_that_an_object_may_have(tmp_path: Path, body: str, read: str, after: str) -> None:
    """A derived class, or an assignment from outside, may put another one there."""
    text, [entry] = converted(tmp_path, f"{CLASS.format(body, read)}{after}{USED}")
    assert "await" not in text
    assert (entry.code, "`app.m.Service.run` uses `app.guards." in entry.message) == ("CV022", True)


@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("run_in_threadpool(limit(1).dependency, request, session)", "CV011"),
        (f"threading.Thread(target=limit(1).dependency, args={CALL}).start()", "CV030"),
        ("request.state.check = limit(1).dependency", "CV011"),
        ("wrap(functools.partial(limit(1).dependency, request))", "CV011"),
        (f"run = lambda: limit(1).dependency{CALL}", "CV030"),
        (f"any(limit(one).dependency{CALL} for one in (1, 2))", "CV034"),
        ("wrap(GUARDS['a'].dependency)", "CV011"),
        ("wrap([GUARDS.get('a').dependency])", "CV011"),
        ("request.state.check = GUARDS['a'].dependency", "CV011"),
        ("for guard in GUARDS.values(): wrap(guard.dependency, request, session)", "CV011"),
        ("for guard in (limit(1), limit(2)): request.state.check = guard.dependency", "CV011"),
        ("wrap([guard.dependency for guard in GUARDS.values()])", "CV011"),
        ("wrap({name: guard.dependency for name, guard in GUARDS.items()})", "CV011"),
        (f"threading.Thread(target=GUARDS['a'].dependency, args={CALL}).start()", "CV030"),
    ],
)
def test_a_guard_that_goes_elsewhere(tmp_path: Path, line: str, code: str) -> None:
    """What gets the function, or cannot await it, has the entry of any other coroutine there."""
    text, [entry] = with_lines(tmp_path, line)
    assert (f"    {line}\n" in text, entry.code) == (True, code)
    assert f"`{CHECK_OF.format('limit')}`" in entry.message
    assert "in the test" not in (entry.fix or "")


@pytest.mark.parametrize(
    ("line", "given"),
    [
        ("wrap(guard.dependency)", "GUARDS['a']"),
        ("wrap(guard)", "GUARDS['a'].dependency"),
        ("wrap(guard.dependency)", "limit(1)), hands(GUARDS['a']"),
        ("wrap(guard) if guard else hands(guard)", "GUARDS['a'].dependency"),
    ],
)
def test_a_guard_that_a_function_gets_and_gives_away(tmp_path: Path, line: str, given: str) -> None:
    """The entry is where it leaves the code in sight, wherever it came from."""
    text, [entry] = converted(tmp_path, f"def hands(guard):\n    {line}\ndef gives(): hands({given})\n")
    assert (f"    {line}\n" in text, entry.code) == (True, "CV011")
    assert f"`{CHECK_OF.format('limit')}` becomes a coroutine, and in `app.m.hands`" in entry.message


@pytest.mark.parametrize(
    ("body", "given", "read"),
    [
        ("check = GUARDS['a'].dependency", "", "check"),
        ("def __init__(self): self.check = GUARDS['a'].dependency", "", "check"),
        ("def __init__(self, check): self.check = check", "GUARDS['a'].dependency", "check"),
        ("def __init__(self, guard): self.guard = guard", "GUARDS['a']", "guard.dependency"),
    ],
)
def test_a_guard_out_of_a_table_that_an_object_keeps(tmp_path: Path, body: str, given: str, read: str) -> None:
    """The methods of the class are in sight, so the entry is where one of them gives it away."""
    source = f"class Service:\n    {body}\n    def run(self): wrap(self.{read})\nService({given})\n"
    text, [entry] = converted(tmp_path, source)
    assert (text, entry.code) == (source, "CV011")
    assert f"`{CHECK_OF.format('limit')}` becomes a coroutine, and in `app.m.Service.run`" in entry.message


@pytest.mark.parametrize("decorator", ["property", "functools.cached_property"])
def test_a_guard_of_a_property(tmp_path: Path, decorator: str) -> None:
    """A read of the property gives what its function gives: the call is awaited, and the place reported."""
    body = f"@{decorator}\n    def guard(self): return limit(1)"
    given = "def gives(service: Service): wrap(service.guard.dependency)\n"
    text, [entry] = converted(tmp_path, f"{CLASS.format(body, 'guard.dependency')}{given}{USED}")
    assert f"await self.guard.dependency{CALL}" in text
    assert (entry.code, "`app.m.gives`" in entry.message) == ("CV011", True)


def test_a_guard_of_a_property_that_a_class_replaces(tmp_path: Path) -> None:
    """The object may be of the derived class, whose guard is another one."""
    body = "@property\n    def guard(self): return limit(1)"
    other = "class Other(Service):\n    @property\n    def guard(self): return free(1)\n"
    text, [entry] = converted(tmp_path, f"{CLASS.format(body, 'guard.dependency')}{other}{USED}")
    assert "await" not in text
    assert (entry.code, "`app.m.Service.run` uses `app.guards." in entry.message) == ("CV022", True)


@pytest.mark.parametrize("guard", ["yielded(1)", "guards.YIELDED['a']"])
def test_a_guard_that_a_context_manager_enters(tmp_path: Path, guard: str) -> None:
    """There is one entry for the place, with what helps there."""
    source = f"{ELSEWHERE}with contextmanager({guard}.dependency){CALL}: ...\n"
    text, [entry] = converted(tmp_path, source, guards=f"{GUARDS}YIELDED = {{'a': yielded(1)}}\n")
    assert (text, entry.code) == (source, "CV022")
    assert entry.message.endswith("it becomes an async generator, which `contextmanager` cannot use")
    assert "`asynccontextmanager`" in (entry.fix or "")


@pytest.mark.parametrize("guard", ["limit(1)", "GUARDS['a']"])
def test_a_guard_that_takes_the_place_of_a_dependency(tmp_path: Path, guard: str) -> None:
    """FastAPI awaits it: there is only the question of the registration."""
    source = f"from vendor import app\napp.dependency_overrides[plain] = {guard}.dependency\n"
    text, [entry] = converted(tmp_path, source)
    assert (text, entry.code) == (source, "CV011")
    assert entry.message.startswith("dependency: registers something that is not known to be a function")


def test_each_place_that_gives_a_guard_away(tmp_path: Path) -> None:
    """Each has an entry of its own: any of them may drop the coroutine."""
    line = "run_in_threadpool(limit(1).dependency, request, session)"
    _, entries = with_lines(tmp_path, f"{line}\n{line}")
    first, second = entries
    assert (first.code, second.code, second.line - first.line) == ("CV011", "CV011", 1)


@pytest.mark.parametrize("marker", ["request.state.guard", "wrap(request)", "vars(request)['guard']"])
def test_a_marker_that_is_not_known(tmp_path: Path, marker: str) -> None:
    """The entry names the dependencies whose parameters fit the call, and asks to look."""
    text, [entry] = with_lines(tmp_path, f"{marker}.dependency{CALL}")
    assert f"    {marker}.dependency{CALL}\n" in text
    assert (entry.code, entry.severity) == ("CV010", "review")
    assert f"`{marker}.dependency` in `app.m.elsewhere` may be `app.guards.Maker.limit" in entry.message
    assert f"it is not known what `{marker}" in entry.message


@pytest.mark.parametrize(
    "other",
    [
        "enforce(request.state.guard, request, session)",
        "enforce(wrap(request), request, session)",
        "functools.partial(enforce, limit(1))(request, session)",
        "list(map(enforce, [limit(1)], [request], [session]))",
        "{'a': enforce}['a'](limit(1), request, session)",
        "for run in [enforce]: run(limit(1), request, session)",
        "enforce(*options)",
        "enforce(**options)",
        "wrap(enforce)",
    ],
)
def test_a_guard_that_only_one_call_shows(tmp_path: Path, other: str) -> None:
    """It stays ``def``, which says nothing of the one that another call may give."""
    enforce = f"def enforce(guard, request, session):\n    guard.dependency{CALL}\n"
    source = f"{enforce}def gives(request, session, options):\n    enforce(free(1), request, session)\n    {other}\n"
    text, entries = converted(tmp_path, source)
    [entry] = [one for one in entries if one.code == "CV010" and "`guard.dependency` in" in one.message]
    assert (text, entry.severity) == (source, "review")
    assert "`guard.dependency` in `app.m.enforce` may be `app.guards.Maker.limit" in entry.message


@pytest.mark.parametrize(("body", "read"), [("self.guard = guard", "self.guard"), ("self.other = guard", "guard")])
def test_a_guard_that_only_one_call_shows_to_an_object(tmp_path: Path, body: str, read: str) -> None:
    """The same for what an object keeps, and for a method."""
    run = f"def run(self, guard, request, session): {read}.dependency{CALL}"
    calls = "\n".join(f"    Service({one}).run({one}, 1, 2)" for one in ("free(1)", "request.state.guard"))
    source = f"class Service:\n    def __init__(self, guard): {body}\n    {run}\ndef gives(request):\n{calls}\n"
    text, [entry] = converted(tmp_path, source)
    assert (text, entry.code) == (source, "CV010")
    assert f"`{read}.dependency` in `app.m.Service.run` may be `app.guards.Maker.limit" in entry.message


def test_a_guard_that_has_only_a_type(tmp_path: Path) -> None:
    """The type of a parameter says that it is a marker, and not which one."""
    enforce = f"def enforce(guard: params.Depends, request, session):\n    guard.dependency{CALL}\n"
    calls = "".join(f"    enforce({one}, 1, 2)\n" for one in ("free(1)", "request.state.guard"))
    text, [entry] = converted(tmp_path, f"from fastapi import params\n{enforce}def gives(request):\n{calls}")
    assert (f"    guard.dependency{CALL}\n" in text, entry.code) == (True, "CV010")


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("free(1)", "free(2)"),
        ("free(1)", "kept"),
        ("KNOWN['a']", "KNOWN.get('a')"),
        ("KNOWN['a']", "next(iter(KNOWN.values()))"),
    ],
)
def test_a_guard_that_every_call_shows(tmp_path: Path, one: str, two: str) -> None:
    """All of them stay ``def``, and there is nothing to look at."""
    enforce = f"KNOWN = {{'a': free(1)}}\ndef enforce(guard, request, session):\n    guard.dependency{CALL}\n"
    calls = f"    kept = free(3)\n    enforce({one}, 1, 2)\n    enforce({two}, 1, 2)\n"
    source = f"{enforce}def gives():\n{calls}"
    assert converted(tmp_path, source) == (source, [])


@pytest.mark.parametrize(("line", "code"), [(f"self.check{CALL}", "CV022"), ("wrap(self.check)", "CV011")])
def test_a_guard_out_of_a_table_beside_one_that_stays_sync(tmp_path: Path, line: str, code: str) -> None:
    """The entry names the one that becomes a coroutine, though a call shows the other one at once."""
    body = f"    def __init__(self, check): self.check = check\n    def run(self, request, session): {line}\n"
    source = f"class Service:\n{body}Service(free(1).dependency)\nService(GUARDS['a'].dependency)\n"
    text, [entry] = converted(tmp_path, source)
    assert (text, entry.code) == (source, code)
    assert f"`{CHECK_OF.format('limit')}`" in entry.message


@pytest.mark.parametrize(
    "line",
    [
        "request.state.guard.dependency(1, 2, 3, 4, 5)",
        f"Node(print).dependency{CALL}",
        "print(limit(1).dependency)",
        "request.app.dependency_overrides[limit(1).dependency] = lambda: None",
    ],
)
def test_what_is_no_call_of_a_coroutine(tmp_path: Path, line: str) -> None:
    """There is no entry and no change: for other objects, and for what only looks at the function of a marker."""
    source = f"class Node:\n    def __init__(self, dependency): self.dependency = dependency\n{ELSEWHERE}{line}\n"
    assert converted(tmp_path, source) == (source, [])


@pytest.mark.parametrize(
    "line",
    [
        "plain_one(1).dependency(request)",
        "[one.dependency(request) for one in (plain_one(1), plain_one(2))]",
        "wrap(plain_one(1).dependency)",
    ],
)
def test_a_guard_that_only_computes(tmp_path: Path, line: str) -> None:
    """It becomes ``async def`` when nothing else has it, and stays as it is for code that calls it itself."""
    text, [entry] = converted(tmp_path / "a", PLAIN)
    assert ("    async def check(request: Request)" in text, entry.code) == (True, "CV001")
    source = f"{PLAIN}{ELSEWHERE}{line}\n"
    assert converted(tmp_path / "b", source) == (source, [])


def test_a_guard_that_only_hands_its_session_on(tmp_path: Path) -> None:
    """It has to be a coroutine function for kwik, and the call would miss its ``await``: the entry names it."""
    source = (
        "from kwik.dependencies import Session as OfRequest\nclass Kept:\n"
        "    def __init__(self, session): self.session = session\n"
        "def kept(scope):\n    def make(session: OfRequest): return Kept(session)\n    return Depends(make)\n"
        f"KEPT = kept(1)\n{ELSEWHERE}KEPT.dependency(session)\n"
    )
    text, [entry] = converted(tmp_path, source)
    assert (text, entry.code, entry.severity) == (source, "CV021", "edit")
    assert "await each call of it, as that in `app.m.elsewhere`" in (entry.fix or "")


def test_a_guard_that_was_converted_before(tmp_path: Path) -> None:
    """A call that a conversion has left without an ``await`` is one to correct, wherever it is followed to."""
    guards = GUARDS.replace("    def check(", "    async def check(").replace("if session", "if await session")
    guards = guards.replace("sqlalchemy.orm import Session", "sqlalchemy.ext.asyncio import AsyncSession as Session")
    source = f"async def elsewhere{CALL}:\n    limit('user').dependency{CALL}\n"
    text, [entry] = converted(tmp_path, source, guards=guards)
    assert (text, entry.code, entry.severity) == (source, "CV010", "edit")
    says = f"`limit('user').dependency` in `app.m.elsewhere` is `{CHECK_OF.format('limit')}`, a coroutine already"
    assert says in entry.message


def test_a_partial_of_a_guard_that_was_converted_before(tmp_path: Path) -> None:
    """The call of the ``partial`` is the one that drops the coroutine."""
    guards = GUARDS.replace("    def check(", "    async def check(").replace("if session", "if await session")
    guards = guards.replace("sqlalchemy.orm import Session", "sqlalchemy.ext.asyncio import AsyncSession as Session")
    source = "async def elsewhere(request, session):\n    functools.partial(limit(1).dependency, request)(session)\n"
    text, [entry] = converted(tmp_path, source, guards=guards)
    assert (text, entry.code, entry.severity) == (source, "CV010", "edit")
    assert f"is `{CHECK_OF.format('limit')}`, a coroutine already" in entry.message


@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("pool.submit(limit(name).dependency, None, None).result()", "CV030"),
        ("threading.Thread(target=limit(name).dependency).start()", "CV030"),
        ("wrap(limit(name).dependency)", "CV011"),
        ("wrap.check = limit(name).dependency", "CV011"),
    ],
)
def test_a_guard_that_a_task_gives_away(tmp_path: Path, line: str, code: str) -> None:
    """A task that nothing else changes has the entries of any other function: it has none of its own."""
    task = f"from celery import shared_task\n@shared_task\ndef nightly(name):\n    {line}\n"
    other = f"def by_hand(name):\n    {line}\n"
    source = f"from concurrent.futures import ThreadPoolExecutor\npool = ThreadPoolExecutor()\n{task}{other}"
    text, entries = converted(tmp_path, source)
    assert (text, [entry.code for entry in entries]) == (source, [code, code])
    assert ["app.m.nightly" in entries[0].message, "app.m.by_hand" in entries[1].message] == [True, True]


@pytest.mark.parametrize(
    ("head", "line", "own"),
    [
        ("@shared_task(bind=True)\ndef nightly(self, name):\n", "with session_scope() as db: db.scalar(1)", "CV040"),
        ("@shared_task\ndef nightly(name):\n", "limit(name).dependency(None, made(name))", "CV042"),
    ],
)
def test_a_guard_that_a_task_with_an_entry_gives_away(tmp_path: Path, head: str, line: str, own: str) -> None:
    """The entry of the task says to move its body, and nothing of what the body gives away: that has its own."""
    given = {
        "wrap(limit(name).dependency)": "CV011",
        "wrap.check = limit(name).dependency": "CV011",
        "wrap(GUARDS[name].dependency)": "CV011",
        "threading.Thread(target=limit(name).dependency).start()": "CV030",
    }
    imports = "from celery import shared_task\nfrom kwik.database import session_scope\nfrom vendor import made\n"
    source = f"{imports}{head}{indent('\n'.join([line, *given]), '    ')}\n"
    text, entries = converted(tmp_path, source)
    assert (text, [entry.code for entry in entries]) == (source, [own, *given.values()])
    _, first, *others = entries
    assert [entry.line - first.line for entry in others] == [*range(1, len(given))]
    assert all(f"`{CHECK_OF.format('limit')}`" in entry.message for entry in (first, *others))


def test_a_task_that_calls_a_guard_with_its_session(tmp_path: Path) -> None:
    """It is split, as one that calls a function by its name: the call is known."""
    source = (
        "from celery import shared_task\nfrom kwik.database import create_engine, create_session, session_scope\n"
        "from app.settings import Settings\n@shared_task\ndef nightly():\n    engine = create_engine(Settings())\n"
        "    with session_scope(session=create_session(engine), commit=True) as session:\n"
        "        limit('user').dependency(None, session)\n    engine.dispose()\n"
    )
    runner = "from kwik.runner import AsyncRunner\nfrom app.settings import Settings\nrunner = AsyncRunner(Settings)\n"
    settings = "from kwik.settings import BaseKwikSettings\nclass Settings(BaseKwikSettings): ...\n"
    toml = '[tool.kwik-migrate]\nasync_roots = ["app.m"]\nrunner = "app.runner:runner"\n'
    files = {"src/app/runner.py": runner, "src/app/settings.py": settings, "pyproject.toml": toml}
    text, entries = converted(tmp_path, source, **files)
    assert "        await limit('user').dependency(None, session)\n" in text
    assert not [entry for entry in entries if entry.code == "CV042"]


def test_a_background_task_with_a_guard(tmp_path: Path) -> None:
    """Starlette awaits it: there is only the question of the registration."""
    line = "BackgroundTasks().add_task(limit(1).dependency, request, session)"
    source = f"from fastapi import BackgroundTasks\n{ELSEWHERE}{line}\n"
    text, [entry] = converted(tmp_path, source)
    assert (text, entry.code) == (source, "CV011")


def test_what_to_do_about_a_guard_that_is_a_coroutine_already(tmp_path: Path) -> None:
    """No annotation says what a ``Depends`` has: the entry asks for none."""
    check = "    async def check(request, session: Session): await session.scalar(1)\n"
    made = f"def made():\n{check}    return Depends(check)\n"
    source = f"{made}async def elsewhere{CALL}:\n    made().dependency{CALL}\n"
    _, [entry] = converted(tmp_path, source)
    assert (entry.code, entry.fix) == ("CV010", "await the call")


def test_a_guard_in_code_that_stays_sync(tmp_path: Path) -> None:
    """The function is needed on both sides, as any other that code of ``keep_sync`` calls."""
    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m"]\nkeep_sync = ["app.kept"]\n'
    kept = f"from app.guards import limit\ndef work{CALL}: limit('user').dependency{CALL}\n"
    files = {"src/app/guards.py": GUARDS, "src/app/m.py": ROUTES, "src/app/kept.py": kept, "pyproject.toml": settings}
    found = convert_files(tmp_path, files)
    assert found.files["src/app/kept.py"] == kept
    assert "CV020" in [entry.code for entry in found.entries if CHECK_OF.format("limit") in entry.message]


def test_a_guard_that_only_a_test_gives(tmp_path: Path) -> None:
    """What a test passes says nothing of the application."""
    helper = f"def run(guard, request, session):\n    guard.dependency{CALL}\n"
    test = "from app.guards import limit\nfrom app.m import run\ndef test_run(): run(limit(1), None, None)\n"
    text, [entry] = converted(tmp_path, helper, **{"tests/test_run.py": test})
    assert (text, entry.code) == (helper, "CV010")
