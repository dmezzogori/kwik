"""Tests for the functions that code takes out of the dependencies of kwik: ``has_permission("a").dependency(user)``."""

import ast
from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert import names, signatures
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.report import Entry

from .snippets import convert_files

KWIK = Path(__file__).parents[4] / "src/kwik/dependencies"
"""The source of kwik 2.0, in the repository that has the tool."""
HEADER = """import threading
from typing import Annotated, get_args
from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from kwik import dependencies
from kwik.dependencies import (
    ApiKeyContext, AuthSessions, Filters, ListQuery, NoUserContext, Pagination, Session, Settings, Sorting, UserContext,
    current_token, current_user, has_permission, resolved_user, verify_api_key
)
from kwik.routers import ApiKeyRouter
router = APIRouter()
"""
ADMIN = "ADMIN = has_permission('admin')\n"
CHECK = "kwik.dependencies.permissions.has_permission.<locals>.check_permissions"
KEY = "(request=request, session=session)"
CLASS = """class Service:
    {}
    def run(self, user): self.{}(user)
def use(user): Service().run(user)
"""


def converted(tmp_path: Path, source: str, header: str = HEADER, **files: str) -> tuple[str, list[Entry]]:
    """Convert a module with some imports of kwik, and return what comes after them, and its entries."""
    found = convert_files(tmp_path, {"src/app/m.py": f"{header}{source}"} | files)
    text = found.files["src/app/m.py"].partition("router = APIRouter()\n")[2]
    return text, [entry for entry in found.entries if entry.path.name == "m.py"]


def with_lines(tmp_path: Path, lines: str, above: str = "") -> tuple[str, list[Entry]]:
    """Convert the same with a function that has some lines."""
    source = f"{above}def use(request: Request, user, session, given):\n{indent(lines, '    ')}\n"
    text, entries = converted(tmp_path, f"{source}@router.get('/')\ndef read(user: current_user, s: Settings): ...\n")
    return text.removeprefix(above).partition("@router")[0], entries


def said(entries: list[Entry]) -> list[tuple[str, str]]:
    """Return the codes and severities of some entries."""
    return [(entry.code, entry.severity) for entry in entries]


@pytest.mark.parametrize(
    ("above", "before", "call"),
    [
        ("", "", "has_permission('a').dependency"),
        ("", "", "dependencies.has_permission('a').dependency"),
        ("", "guard = has_permission('a')\n", "guard.dependency"),
        ("", "check = has_permission('a').dependency\n", "check"),
        (ADMIN, "", "ADMIN.dependency"),
        ("def admin(): return has_permission('admin')\n", "", "admin().dependency"),
        ("Admin = Annotated[None, has_permission('admin')]\n", "", "Admin.__metadata__[0].dependency"),
        ("", "", "(has_permission('a') if user else has_permission('b')).dependency"),
    ],
)
def test_a_guard_of_kwik_that_the_application_calls(tmp_path: Path, above: str, before: str, call: str) -> None:
    """It is awaited, and has an entry when it lacks what the function takes in 2.0."""
    text, [entry] = with_lines(tmp_path / "a", f"{before}{call}(user)", above)
    assert f"    await {call}(user)\n" in text
    assert text.startswith("async def use(")
    assert said([entry]) == [("CV023", "edit")]
    assert entry.message == f"`{CHECK}` takes `session` in 2.0, which this call does not give"
    assert entry.line == len(f"{HEADER}{above}def use():\n{before}".splitlines()) + 1
    text, entries = with_lines(tmp_path / "b", f"{before}{call}(user, session)", above)
    assert (f"    await {call}(user, session)\n" in text, entries) == (True, [])


@pytest.mark.parametrize(
    ("body", "read"),
    [
        ("guard = has_permission('a')", "guard.dependency"),
        ("def __init__(self): self.guard = has_permission('a')", "guard.dependency"),
    ],
)
def test_a_guard_of_kwik_that_an_object_keeps(tmp_path: Path, body: str, read: str) -> None:
    """The methods of the class await it, and so does what calls them."""
    text, entries = converted(tmp_path, CLASS.format(body, read))
    assert f"    async def run(self, user): await self.{read}(user)\n" in text
    assert ("async def use(user): await Service().run(user)\n" in text, said(entries)) == (True, [("CV023", "edit")])


def test_a_guard_of_kwik_that_a_function_gets(tmp_path: Path) -> None:
    """What the calls in sight pass decides."""
    source = "def run(guard, user): guard.dependency(user)\ndef use(user): run(has_permission('a'), user)\n"
    text, entries = converted(tmp_path, source)
    assert "async def run(guard, user): await guard.dependency(user)\n" in text
    assert "async def use(user): await run(has_permission('a'), user)\n" in text
    assert said(entries) == [("CV023", "edit")]


@pytest.mark.parametrize(
    ("alias", "arguments", "lacking"),
    [
        ("ApiKeyContext", KEY, None),
        ("NoUserContext", "(session)", None),
        ("UserContext", "(session, user)", None),
        ("Filters", "('name', 'a')", None),
        ("ListQuery", "(given, given, given)", None),
        ("Pagination", "(request, skip=0)", None),
        ("Settings", "(request)", None),
        ("Sorting", "('name')", None),
        ("AuthSessions", "(request)", "`session` and `settings`"),
        ("current_token", "(given, given, given)", "`payload`"),
        ("current_user", "(given, session)", "`user`"),
        ("resolved_user", "(request, given, given, session, given)", "`user`"),
    ],
)
@pytest.mark.parametrize(
    ("before", "marker"),
    [("", "{}.__metadata__[0]"), ("", "get_args({})[1]"), ("_, marker = get_args({})\n", "marker")],
)
def test_what_an_annotated_name_of_kwik_has(  # noqa: PLR0913, PLR0917
    tmp_path: Path, before: str, marker: str, alias: str, arguments: str, lacking: str | None
) -> None:
    """The function that code takes out of it is awaited, as one that it calls by its name."""
    call = f"{marker.format(alias)}.dependency{arguments}"
    text, entries = with_lines(tmp_path, f"{before.format(alias)}return {call}")
    assert f"    return await {call}\n" in text
    if lacking is None:
        assert entries == []
    else:
        [entry] = entries
        assert (entry.code, f" takes {lacking} in 2.0, " in entry.message) == ("CV023", True)
        assert entry.fix is not None


def test_arguments_that_are_unpacked(tmp_path: Path) -> None:
    """What fills a mapping was written before the parameter was there; one that is named beside it is given."""
    lines = "has_permission('a').dependency(**given)\nhas_permission('a').dependency(session=session, **given)"
    text, [entry] = with_lines(tmp_path, lines)
    assert text.count("    await has_permission('a').dependency(") == len(lines.splitlines())
    assert (entry.code, "`session`" in entry.message) == ("CV023", True)


def test_the_key_of_a_request(tmp_path: Path) -> None:
    """The function of kwik is also one that an application gives to ``Depends`` itself."""
    text, entries = with_lines(tmp_path, f"Depends(verify_api_key).dependency{KEY}")
    assert (f"    await Depends(verify_api_key).dependency{KEY}\n" in text, entries) == (True, [])


def test_the_session_of_a_request(tmp_path: Path) -> None:
    """Its function is an async generator in 2.0, for which an ``await`` is not enough."""
    line = "session = next(Session.__metadata__[0].dependency(request))"
    text, [entry] = with_lines(tmp_path, line)
    assert f"    {line}\n" in text
    assert (entry.code, entry.severity, "async generator" in entry.message) == ("CV022", "edit", True)
    assert "`async for`" in (entry.fix or "")


GUARDS = (
    "GUARDS = {'a': has_permission('a')}\ndef limit(n):\n    def check(user): return None\n    return Depends(check)\n"
)


@pytest.mark.parametrize(
    "lines",
    [
        "GUARDS['a'].dependency(user)",
        "for guard in [has_permission('a'), has_permission('b')]: guard.dependency(user)",
        "(limit(1) if request else has_permission('a')).dependency(user)",
        "(given or has_permission('a')).dependency(user)",
    ],
)
def test_a_call_that_may_run_a_guard_of_kwik(tmp_path: Path, lines: str) -> None:
    """It stays as it is, and has one entry."""
    text, entries = with_lines(tmp_path, lines, GUARDS)
    [entry] = [one for one in entries if one.code != "CV001"]
    assert (f"    {lines}\n" in text, "await" in text) == (True, False)
    assert (entry.code, entry.severity, f"`{CHECK}`" in entry.message) == ("CV022", "edit", True)
    assert (entry.fix or "").startswith("await the call")
    assert (entry.fix or "").endswith("that of kwik takes other arguments in 2.0: pass the session after the user")


def test_each_call_that_may_run_a_guard_of_kwik(tmp_path: Path) -> None:
    """Two in one function have an entry each."""
    _, entries = with_lines(tmp_path, "GUARDS['a'].dependency(user)\nGUARDS['b'].dependency(user)", GUARDS)
    first, second = [one for one in entries if one.code != "CV001"]
    assert (first.code, second.code, second.line - first.line) == ("CV022", "CV022", 1)


@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("run_in_threadpool(has_permission('a').dependency, user)", "CV011"),
        ("threading.Thread(target=has_permission('a').dependency, args=(user,)).start()", "CV030"),
        ("request.state.check = has_permission('a').dependency", "CV011"),
        ("run = lambda: has_permission('a').dependency(user, session)", "CV030"),
    ],
)
def test_a_guard_of_kwik_that_goes_elsewhere(tmp_path: Path, line: str, code: str) -> None:
    """What gets the function, or cannot await it, has the entry of any other coroutine there."""
    text, [entry] = with_lines(tmp_path, line)
    assert (f"    {line}\n" in text, entry.code, f"`{CHECK}`" in entry.message) == (True, code, True)


@pytest.mark.parametrize(
    ("above", "line", "function"),
    [
        (ADMIN, "request.state.guard.dependency(user)", CHECK),
        ("", f"ApiKeyRouter('/a').dependencies[0].dependency{KEY}", "kwik.dependencies.api_key._verify_api_key"),
        ("", "next(iter(get_args(Settings)[1:])).dependency(request)", "kwik.dependencies.settings._get_settings"),
    ],
)
def test_a_marker_that_may_be_of_kwik(tmp_path: Path, above: str, line: str, function: str) -> None:
    """Where nothing shows what it is, those of kwik that the application has count as well as its own."""
    text, [entry] = with_lines(tmp_path, line, above)
    assert (f"    {line}\n" in text, said([entry])) == (True, [("CV010", "review")])
    assert f"may be `{function}`, a coroutine after the conversion" in entry.message


@pytest.mark.parametrize(
    "line",
    [
        "request.state.guard.dependency(user)",
        "request.state.guard.dependency(request)",
        "print(has_permission('a').dependency)",
        "request.app.dependency_overrides[has_permission('a').dependency] = lambda: None",
        "has_permission('a')",
        "print(current_user.__metadata__[0].use_cache)",
        "vars(given)['guard'].dependency(user)",
    ],
)
def test_what_is_no_call_of_a_guard_of_kwik(tmp_path: Path, line: str) -> None:
    """There is no entry for an object that nothing links to kwik, nor where code only looks at the function."""
    text, entries = with_lines(tmp_path, line)
    assert (text.partition("\n")[2], entries) == (f"    {line}\n", [])


def test_a_guard_of_kwik_that_a_test_calls(tmp_path: Path) -> None:
    """The tests get the same as the application."""
    test = (
        "from kwik.dependencies import has_permission\ndef test_a(regular_user):\n"
        "    has_permission('a').dependency(regular_user)\n"
    )
    found = convert_files(tmp_path, {"src/app/m.py": "", "tests/test_m.py": test})
    after = found.files["tests/test_m.py"]
    assert "async def test_a(regular_user):\n    await has_permission('a').dependency(regular_user)\n" in after
    assert found.codes == ["CV023"]


def _functions() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Return the functions in the source of kwik's dependencies, by their qualified names."""
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for path in KWIK.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                name = f"kwik.dependencies.{path.stem}.{node.name}"
                inner = [one for one in node.body if isinstance(one, ast.FunctionDef | ast.AsyncFunctionDef)]
                found |= {name: node} | {f"{name}.<locals>.{one.name}": one for one in inner}
    return found


def test_the_dependencies_of_kwik_are_those_in_its_source() -> None:
    """Each public ``Annotated`` name leads to the function in its ``Depends``. No application of 1.18 has a new one."""
    found, symbols = dict[str, str](), Manifest.load().symbols
    for path in KWIK.glob("*.py"):
        module = f"kwik.dependencies.{path.stem}"
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            match node:
                case ast.Assign(
                    targets=[ast.Name(id=name)],
                    value=ast.Subscript(
                        value=ast.Name(id="Annotated"),
                        slice=ast.Tuple(elts=[_, ast.Call(func=ast.Name(id="Depends"), args=[ast.Name(id=function)])]),
                    ),
                ) if not name.startswith("_") and symbols[f"{module}.{name}"].fate != "new":
                    found[f"{module}.{name}"] = f"{module}.{function}"
    assert found == names.MARKED_BY_KWIK
    assert _functions().keys() >= {*names.MARKED_BY_KWIK.values(), *names.GIVE_MARKERS.values()}


def test_the_parameters_that_changed_are_those_in_the_source() -> None:
    """The table has each dependency whose parameters are others than in 1.18, with those of now."""
    functions, now = _functions(), dict[str, str]()
    for name in sorted({*names.MARKED_BY_KWIK.values(), *names.GIVE_MARKERS.values()} - names.SESSION_GENERATORS):
        given = functions[name].args
        written = [one.arg for one in (*given.args, *given.kwonlyargs)]
        before = signatures.of_kwik(name)
        assert before is not None
        if written != [one.name for one in before]:
            now[name] = ", ".join(written)
    assert {name: parameters for name, (parameters, _) in names.OTHER_PARAMETERS.items()} == now
