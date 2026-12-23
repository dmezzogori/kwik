"""Shared helpers for the convert tests."""

import ast
import json
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import astuple, dataclass
from pathlib import Path
from textwrap import dedent
from typing import override

import libcst
import libcst.matchers as m
import pytest
from kwik_migrate.convert import names, pipeline
from kwik_migrate.convert.analysis import Analysis, CallSite, analyse
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.resolve import Resolved, Unresolved, method_of, resolve_call, run_sync_callback
from kwik_migrate.convert.roots import ALREADY_ASYNC, BACKGROUND_TASK, Roots, find_roots
from kwik_migrate.convert.scopes import Scope
from kwik_migrate.convert.sites import Site
from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
from kwik_migrate.convert.tests_graph import FixtureGraph
from kwik_migrate.convert.uses import given_to
from kwik_migrate.convert.values import ANYTHING, State, Value
from kwik_migrate.index import ProjectIndex
from kwik_migrate.report import Entry

from tests.conftest import write

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PROBE_HEADER = (
    "from kwik.crud import crud_users\n"
    "from kwik.crud import crud_users as cu\n"
    "from kwik.database import create_session\n"
    "from app import crud\n"
)


def symbol_row(name: str, **changes: object) -> str:
    """Return the TOML of a ``[[symbol]]`` row: a coroutine function, with the given keys changed; None drops a key."""
    row: dict[str, object] = {
        "name": name,
        "kind": "function",
        "fate": "coroutine",
        "aliases": [],
        "instance_of": "",
        "bases": [],
        "added_params": [],
        "replacement": "",
        "context_manager": False,
        "blocking": False,
        "note": "",
    } | changes
    # JSON writes the strings, booleans and string lists of a row the way TOML does.
    lines = [f"{key} = {json.dumps(value)}" for key, value in row.items() if value is not None]
    return "\n".join(["[[symbol]]", *lines, ""])


def build(path: Path) -> SymbolIndex:
    """Return the symbols of the project at ``path``: its sources, and its tests when it has some."""
    config = Config.load(path)
    index = pipeline.index_of(path, config)
    assert index.parse_errors == []
    manifest = Manifest.load(overlays=config.manifest_overlays)
    return SymbolIndex.build(index, manifest, tests_path=config.tests_path)


def write_files(tmp_path: Path, files: dict[str, str]) -> None:
    """Write ``files``; the packages below ``src`` get an empty ``__init__.py``."""
    for name, text in files.items():
        path = write(tmp_path / name, text)
        for parent in path.relative_to(tmp_path).parents:
            if parent.parts[:1] == ("src",) and len(parent.parts) > 1 and f"{parent}/__init__.py" not in files:
                (tmp_path / parent / "__init__.py").touch()


def project(tmp_path: Path, files: dict[str, str]) -> SymbolIndex:
    """Write ``files`` as ``write_files`` does and return their symbols."""
    write_files(tmp_path, files)
    return build(tmp_path)


class _Calls(libcst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[libcst.Call] = []

    @override
    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        return False

    @override
    def leave_Call(self, original_node: libcst.Call) -> None:
        self.found.append(original_node)


def calls_in(node: libcst.CSTNode) -> list[libcst.Call]:
    """Return the calls of ``node`` in the order they end, without those of the functions in it."""
    calls = _Calls()
    node.visit(calls)
    return calls.found


def last_call(node: libcst.CSTNode) -> libcst.Call:
    """Return the call of ``node`` that ends last, the outer one of a chain."""
    return calls_in(node)[-1]


def resolve_in(symbols: SymbolIndex, function: str, snippet: str | None = None) -> Resolved | Unresolved:
    """Resolve the call ``snippet`` as if it were in ``function``, or the last call of ``function``."""
    info = symbols.functions[function]
    call = last_call(info.node.body if snippet is None else libcst.parse_expression(snippet))
    return resolve_call(call, module=info.module, function=info, symbols=symbols, manifest=symbols.manifest)


def resolve_snippet(path: Path, snippet: str, where: str | None) -> Resolved | Unresolved:
    """Resolve ``snippet`` in the function ``where`` of a copy of a project; without it, in a function of its own."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(shutil.copytree(path, Path(directory) / path.name))
        if where is not None:
            return resolve_in(build(root), where, snippet)
        body = "".join(f"    {line}\n" for line in snippet.splitlines())
        write(root / "src/app/_probe.py", f"{PROBE_HEADER}def probe(ctx, context, engine, handler):\n{body}")
        return resolve_in(build(root), "app._probe.probe")


@pytest.fixture
def reports_may_fail() -> None:
    """Let a test have a report that fails, and see what a conversion does about it."""


@pytest.fixture(autouse=True)
def _reports_must_not_fail(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Raise the error of a report in any other test, where it would only be one more entry.

    The entries of a report have the codes that ``CODES_OF`` lists for it, which are those that it lacks when it fails.
    """

    def entries_of(report: Callable[[Analysis, Config], list[Entry]], *args: object) -> list[Entry]:
        entries = report(*args[:2])
        if report in pipeline.CODES_OF:
            assert {entry.code for entry in entries} - {*re.findall(r"CV\d+", pipeline.CODES_OF[report])} == set()
        return entries

    if "reports_may_fail" not in request.fixturenames:
        monkeypatch.setattr(pipeline, "_entries_of", entries_of)


@pytest.fixture
def convert_index() -> Path:
    """Return the fixture project with a package of CRUD objects, a store, a service and a keep-sync module."""
    return FIXTURES / "convert_index"


@pytest.fixture
def convert_roots() -> Path:
    """Return the fixture project with one function for each way the event loop or sync code reaches an application."""
    return FIXTURES / "convert_roots"


@pytest.fixture
def convert_basic(tmp_path: Path) -> Path:
    """Return a copy of the fixture project with a CRUD object, and dependencies that are pure and that block."""
    return Path(shutil.copytree(FIXTURES / "convert_basic", tmp_path / "convert_basic"))


@pytest.fixture
def convert_tests() -> Path:
    """Return the fixture project whose tests have fixtures, factories, a base class and overrides of kwik's own."""
    return FIXTURES / "convert_tests"


def convert_with_entries(path: Path) -> tuple[dict[str, str], list[Entry]]:
    """
    Convert a copy of the project at ``path``.

    Return the source of each module, changed or not, by its path below the project, and the entries.
    """
    with tempfile.TemporaryDirectory() as directory:
        root = Path(shutil.copytree(path, Path(directory).resolve() / path.name))
        config = Config.load(root)
        result = pipeline.convert(root, config, Manifest.load(overlays=config.manifest_overlays))
        sources = {file: file.read_text(encoding="utf-8") for file in sorted(root.rglob("*.py"))} | result.sources
        return {file.relative_to(root).as_posix(): source for file, source in sources.items()}, result.entries


def convert(path: Path) -> dict[str, str]:
    """Convert a copy of the project at ``path`` and return the source of each module, by its path."""
    return convert_with_entries(path)[0]


@pytest.fixture
def copy_of(tmp_path: Path) -> Callable[[str], Path]:
    """Return a function that copies the fixture project of a name below ``tmp_path`` and gives the copy."""
    return lambda name: Path(shutil.copytree(FIXTURES / name, tmp_path / name))


@dataclass(frozen=True)
class Converted:
    """What the conversion makes of a module: its imports, the rest, and the codes of the entries of the project."""

    header: str
    body: str
    codes: list[str]


def convert_snippet(header: str, body: str) -> Converted:
    """Convert ``header`` and ``body`` as the module ``app.probe``, all of it async, of a copy of ``convert_basic``."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(shutil.copytree(FIXTURES / "convert_basic", Path(directory).resolve() / "convert_basic"))
        path = write(root / "src/app/probe.py", header + body)
        config = Config.load(root)
        result = pipeline.convert(root, config, Manifest.load(overlays=config.manifest_overlays))
        source = result.sources.get(path, header + body)
        statements = libcst.parse_module(source).body
        imports = [m.matches(line, m.SimpleStatementLine([m.Import() | m.ImportFrom()])) for line in statements]
        count = imports.index(False) if False in imports else len(imports)
        block = libcst.Module(statements[:count]).code
        assert source.startswith(block)
        return Converted(block, source.removeprefix(block), [entry.code for entry in result.entries])


def roots_of(path: Path, symbols: SymbolIndex | None = None) -> Roots:
    """Return the roots of the project at ``path``."""
    symbols = build(path) if symbols is None else symbols
    return find_roots(symbols, Config.load(path), symbols.manifest)


def analyse_(path: Path, symbols: SymbolIndex | None = None) -> Analysis:
    """Return the analysis of the project at ``path`` with the graph of its fixtures, as the pipeline makes it."""
    symbols, config = build(path) if symbols is None else symbols, Config.load(path)
    fixtures = FixtureGraph.build(symbols, config, symbols.manifest)
    return analyse(symbols, roots_of(path, symbols), config, symbols.manifest, fixtures)


def analyse_backwards(path: Path) -> Analysis:
    """Return the analysis of the project at ``path`` when its files are indexed in the reverse order."""
    symbols = build(path)
    index = ProjectIndex(dict(reversed(symbols.index.modules.items())), root=symbols.index.root)
    tests_path = Config.load(path).tests_path
    return analyse_(path, SymbolIndex.build(index, symbols.manifest, tests_path=tests_path))


def _place(symbols: SymbolIndex, site: Site[libcst.CSTNode]) -> CallSite:
    return CallSite(site.module, *astuple(symbols.span_of(site.module, site.node)))


def _factories_of(symbols: SymbolIndex, value: Value) -> set[CallSite]:
    """Return the places of the factories of kwik that a value comes from."""
    return {CallSite(item.module, *astuple(item.span)) for item in symbols.origins.conditions_of(value)}


def check_invariants(a: Analysis) -> None:
    """
    Assert what the rewrite relies on, from the source and not from the facts of the analysis.

    It trusts what the analysis is built on, which has tests of its own: the places of the calls (``graph.code``), the
    names (``symbols``), ``resolve_call``, the roots, and the origins of a value with the factories it needs. It takes
    nothing from ``uses``, ``decorators``, ``untyped`` or ``fixpoint``, nor what the analysis says of the sides of a
    function: the factories, the lambdas of ``run_sync``, the methods that are awaited, what runs in the event loop with
    an async session, and what a wrapper does are found again here. Which variant of a decorator runs in a stack of
    them is not: the random projects, which are run, show that.
    """
    symbols, graph = a.facts.symbols, a.facts.graph
    places = {_place(symbols, s): s for s in (*graph.code.calls, *graph.code.entered) if s.anchor is s.node}
    # The body of a task that is split runs in an event loop, and its transaction gives it an async session.
    split = {name for name, task in a.tasks.items() if task.state == "split"}
    assert {task.shape.scope for task in a.tasks.values() if task.shape is not None} <= a.enter_sites.keys()
    # What awaits is in the body of a function that is or becomes async, and not awaited already. What ``async with``
    # enters is awaited first when a function that is converted gives it.
    entered = {s.node for s in graph.code.entered if s.node in graph.code.awaited}
    for table in (a.await_sites, a.enter_sites, a.loop_sites):
        for place in table:
            site = places[place]
            assert isinstance(site.owner, FunctionInfo), place
            assert site.owner.is_async or site.owner.name in a.to_async | split, place
            assert not any(isinstance(node, libcst.Lambda | libcst.GeneratorExp) for node in site.within), place
            assert site.node not in graph.code.awaited - entered, place
    # Each call of a coroutine is awaited, run by something else, or covered by one entry.
    rewritten = a.factory_sites.keys() | a.maker_calls.keys()
    causes = {item.site for item in a.blocked if item.cause is None}
    by_place: dict[CallSite, list[str | None]] = {}
    for item in a.blocked:
        by_place.setdefault(item.site, []).append(item.code)
        assert item.cause is None or item.cause in causes, item
        is_made_here = item.code in {"CV011", "CV020", "CV022", "CV031", "CV054"} and item.cause is None
        assert (item.entry in a.entries) == is_made_here, item
        is_in_task = item.holder.partition(".<locals>")[0] in a.tasks.keys() - split
        assert item.code is not None or item.holder in a.excluded or is_in_task
    for site in graph.code.calls:
        found = resolve_call(
            site.node, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest
        )
        if site.is_quoted or not isinstance(found, Resolved):
            continue
        place = _place(symbols, site)
        is_kwik = found.kind == "kwik" and symbols.manifest.is_coroutine(found.target)
        # What was ``async def`` before gives a coroutine too: code that is converted now did not await it. But an async
        # generator may be given to anything that reads one.
        is_new = site.caller in a.to_async
        before = {name for name in a.facts.asynchronous if not symbols.functions[name].is_generator}
        coroutines = a.to_async | (before if is_new else frozenset())
        if is_kwik or (found.kind == "project" and found.target in coroutines):
            is_awaited = site.node in graph.code.awaited and place not in a.await_sites
            tables = ({place} & a.await_sites.keys(), {place} & a.run_sites.keys())
            count = is_awaited + sum(map(len, tables)) + len(by_place.get(place, []))
            # One that is awaited already may give something that has to be awaited too.
            assert count == 1 or (is_awaited and by_place.get(place) == ["CV011"]), place
        elif place in a.await_sites or place in a.enter_sites:
            # The session of an ``await`` is async: the factories it comes from are rewritten.
            needs = {CallSite(item.module, *astuple(item.span)) for item in found.conditions}
            assert needs <= rewritten, place
    for place in rewritten:
        site = places[place]
        assert _factories_of(symbols, symbols.origins.value(site.node, site.scope)) <= rewritten, place
    _check_origins(a, {*a.await_sites, *a.enter_sites, *a.run_sites, *by_place}, rewritten)
    _check_decorated(a, {*a.await_sites, *a.run_sites, *by_place})
    # Methods that override each other are converted together.
    for method, others in graph.overrides.items():
        family = [name for name in (method, *others) if not symbols.functions[name].is_async]
        # One in the tests may stay sync, and is reported.
        left = {name for name in family if symbols.functions[name].module.partition(".")[0] == "tests"}
        assert len({name in a.to_async for name in family if name not in left - a.to_async}) <= 1, family
    # No function that has to be split, or that a library calls, has a second finding for the same reason.
    callers = {item.holder for item in a.blocked if item.code == "CV022" and item.target not in a.split_needed}
    assert not callers & a.split_needed.keys()
    # So has a test: what is found in it is one entry.
    assert [entry.code for entry in a.entries].count("CV054") == len(a.sync_tests)
    assert a.forced <= a.to_async
    assert not a.to_async & (a.pinned.keys() | a.sync_only.keys() | a.tasks.keys() | a.excluded)


def _passed(symbols: SymbolIndex, call: libcst.Call, scope: Scope) -> list[libcst.BaseExpression]:
    """Return what a call passes, also through ``partial``, and the object whose method it calls."""
    found = []
    for arg in given_to(call):
        is_partial = isinstance(arg, libcst.Call) and symbols.resolve(arg.func, scope) == names.PARTIAL
        found += _passed(symbols, arg, scope) if isinstance(arg, libcst.Call) and is_partial else [arg]
    return found


def _with_async_sessions(
    a: Analysis, in_run_sync: set[libcst.CSTNode], rewritten: set[CallSite], *, of_tests: bool
) -> set[str]:
    """
    Return the functions that async code leads to with an async session, whatever other code does.

    A call that passes a sync session, or an object that has one, leads there only when it passes an async one as well.
    What it takes from a function around it is async when that function gets one. What code of the tests leads to does
    not count for the application.
    """
    symbols, graph = a.facts.symbols, a.facts.graph
    calls: list[tuple[str, str, set[str]]] = [
        (name, other, set()) for name, o in graph.overrides.items() for other in o
    ]
    for edge in graph.edges:
        scope = symbols.scope_named(edge.caller, edge.module)
        args = _passed(symbols, edge.node, scope) if isinstance(edge.node, libcst.Call) else []
        is_sync = any(symbols.origins.holds_sync(arg, scope) for arg in args)
        found = [
            ".".join(name for name in path if not name.startswith("["))
            for arg in args
            for path, value in symbols.origins.sessions_in(
                symbols.origins.value(arg, scope), symbols.type_of(arg, scope)
            )
            if value.state == State.ASYNC and _factories_of(symbols, value) <= rewritten
        ]
        # What only an object has is of no matter next to a sync one, unless the function takes it out of that.
        is_async = any(not path or not is_sync or _takes_out(a, edge.callee, path) for path in found)
        if edge.kind != "run_sync" and in_run_sync.isdisjoint(edge.within) and (is_async or not is_sync):
            givers = {_binder(symbols, arg, scope) for arg in args} if is_async else set()
            calls.append((edge.caller, edge.callee, {giver for giver in givers if giver is not None}))
    # A background task runs with what it is added with, and a coroutine with what its callers in sight give.
    reasons = {name: set(found) for name, found in a.facts.roots.async_reasons.items()}
    added = {name for name, found in reasons.items() if BACKGROUND_TASK in found}
    for reference in graph.references:  # so does what ``anyio.run`` is given
        receiver, scope = reference.receiver, symbols.scope_named(reference.holder, reference.module)
        if receiver is not None and symbols.resolve(receiver.func, scope) in {"anyio.run", "anyio.from_thread.run"}:
            added.add(reference.function)
    awaited = {edge.callee for edge in graph.edges}
    for reference in graph.references:
        if reference.function in added and reference.receiver is not None:
            scope = symbols.scope_named(reference.holder, reference.module)
            args = [arg for arg in _passed(symbols, reference.receiver, scope) if arg is not reference.node]
            if not any(symbols.origins.holds_sync(arg, scope) for arg in args):
                calls.append((reference.holder, reference.function, set()))
    others = {name for name, found in reasons.items() if found - {BACKGROUND_TASK, ALREADY_ASYNC}}
    starts = others | {
        name for name, found in reasons.items() if ALREADY_ASYNC in found and name not in awaited | added
    }
    # What stays sync by its own nature may not be called by async code with a session of its own.
    left = {name for name in symbols.functions if name.partition(".<locals>")[0] in a.tasks}
    left |= a.facts.roots.sync_roots.keys() - a.to_async | a.excluded
    running = {
        name
        for name in (starts | a.to_async) - left
        if of_tests or not symbols.functions[name].module.startswith("tests")
    }
    while more := {callee for caller, callee, givers in calls if {caller, *givers} <= running} - running - left:
        running |= more
    return running


def _takes_out(a: Analysis, function: str, path: str) -> bool:
    """Tell whether the code of a function, or of what it leads to, names the last attribute on the way to a session."""
    symbols, graph = a.facts.symbols, a.facts.graph
    calls = [(edge.caller, edge.callee) for edge in graph.edges]
    calls += [(name, other) for name, others in graph.overrides.items() for other in others]
    reached = {function}
    while more := {callee for caller, callee in calls if caller in reached} - reached:
        reached |= more
    sources = (symbols.index.modules[symbols.functions[name].module].wrapper.module for name in sorted(reached))
    codes = [
        source.code_for_node(symbols.functions[name].node)
        for name, source in zip(sorted(reached), sources, strict=True)
    ]
    return any(f".{path.rpartition('.')[2]}" in code or "context=" in code for code in codes)


def _binder(symbols: SymbolIndex, node: libcst.BaseExpression, scope: Scope) -> str | None:
    """Return the function whose variable an expression starts from."""
    while isinstance(node, libcst.Attribute | libcst.Subscript):
        node = node.value
    binder, _ = symbols.possible_bindings(node.value, scope) if isinstance(node, libcst.Name) else (None, ())
    return binder.name if binder is not None and binder.kind == "function" else None


def _check_origins(a: Analysis, known: set[CallSite], rewritten: set[CallSite]) -> None:
    """Assert that nothing is silent about a method that is awaited, of an object that comes from an async one."""
    symbols, graph = a.facts.symbols, a.facts.graph
    owners = {names.SESSION: "AsyncSession", names.ENGINE: "AsyncEngine", names.CONNECTION: "AsyncConnection"}
    transactions = {names.SESSION_TRANSACTION, names.TRANSACTION}
    in_run_sync = {
        node
        for site in graph.code.calls
        if (found := run_sync_callback(site.node, module=site.module, function=site.owner, symbols=symbols))
        if isinstance(node := found.callback, libcst.Lambda)
    }
    running = {
        of_tests: _with_async_sessions(a, in_run_sync, rewritten, of_tests=of_tests) for of_tests in (True, False)
    }
    # ``async with`` enters the connection of an engine with options, in the place of the one that gets them.
    entered = a.enter_sites.keys() | {item.site for item in a.blocked}
    opened = {
        site.node.func.value
        for site in graph.code.entered
        if _place(symbols, site) in entered and m.matches(site.node, m.Call(func=m.Attribute()))
    }
    for site in graph.code.calls:
        func = site.node.func
        if site.is_quoted or site.node in graph.code.awaited or not isinstance(func, libcst.Attribute):
            continue
        if site.node in opened and func.attr.value == "connect":
            continue
        # Nor is one awaited that ``async with`` enters in another place: the random projects, which are run, show that.
        if func.attr.value == "connect" and a.facts.uses.managers.get(site.node) in {"started", "entered", "kept"}:
            continue
        value = symbols.origins.value(func.value, site.scope)
        if value.kind == ANYTHING:  # it may just as well be no session
            continue
        # Without a known kind, the object may be any of them.
        kinds = [owners[value.kind]] if value.kind in owners else [*owners.values()]
        methods = [method_of(kind, func.attr.value, symbols.manifest) for kind in kinds]
        is_awaited = any(method is not None and method.awaitable for method in methods)
        if value.kind in transactions:
            is_awaited = func.attr.value in {"commit", "rollback"}
        if value.state != State.ASYNC or not is_awaited or not in_run_sync.isdisjoint(site.within):
            continue
        needs = _factories_of(symbols, value)
        # What a closure takes from the function around it is what the callers of that one give.
        giver = _binder(symbols, func.value, site.scope) or site.caller
        is_async = needs <= rewritten if needs else {site.caller, giver} <= running[site.module.startswith("tests")]
        # A test that is left as it is has one finding, and none for each use of the session.
        is_left = a.facts.left_with(site.caller) in a.facts.left
        if is_async and site.caller not in a.excluded and not is_left:
            assert _place(symbols, site) in known


def _check_decorated(a: Analysis, known: set[CallSite]) -> None:
    """
    Assert that nothing is silent about a converted function under decorators of the project.

    Each call that can only lead to it is awaited or reported. When one is awaited, each plain wrapper around it gives
    its result back at once, or is reported, unless the decorator has another one for coroutine functions.
    """
    symbols, graph = a.facts.symbols, a.facts.graph
    reported = {item.holder for item in a.blocked}
    awaited = set()
    for site in graph.code.calls:
        behind = symbols.functions_behind(site.node.func, site.scope)
        if len(behind) != 1 or behind[0].name not in a.to_async or not behind[0].decorators:
            continue
        if site.is_quoted or graph.code.is_bound(site.node.func) or symbols.variable_bindings(behind[0].name):
            continue
        assert _place(symbols, site) in known or site.node in graph.code.awaited
        if _place(symbols, site) in a.await_sites:
            awaited.add(behind[0].name)
    for wrapper in {name for function in awaited for name in graph.wrappers.get(function, ())} - reported:
        outer = symbols.functions.get(wrapper.rpartition(".<locals>.")[0])
        code = symbols.index.modules[symbols.functions[wrapper].module].wrapper.module.code_for_node
        has_other = outer is not None and "iscoroutinefunction" in code(outer.node)
        is_async = symbols.functions[wrapper].is_async
        assert is_async or has_other or _gives_back(dedent(code(symbols.functions[wrapper].node))), wrapper


def _gives_back(source: str) -> bool:
    """Tell whether each way through a function ends in ``return f(...)``, or ``x = f(...)`` and ``return x``."""
    [function] = ast.parse(source).body
    assert isinstance(function, ast.FunctionDef)
    return all(map(_ends_in_a_call, _ways(function.body)))


def _ways(body: list[ast.stmt]) -> list[list[ast.stmt]]:
    """Return the statements on each way through a block, up to a ``return``."""
    ways: list[list[ast.stmt]] = [[]]
    for statement in body:
        inner = [[statement]]
        if isinstance(statement, ast.If):
            inner = [*_ways(statement.body), *_ways(statement.orelse)]
        elif isinstance(statement, ast.Match):
            inner = [way for case in statement.cases for way in _ways(case.body)]
        ways = [
            combined
            for way in ways
            for combined in ([way] if way and isinstance(way[-1], ast.Return) else [[*way, *more] for more in inner])
        ]
    return ways


def _ends_in_a_call(way: list[ast.stmt]) -> bool:
    *before, last = way
    if isinstance(last, ast.Return) and isinstance(last.value, ast.Name) and before:
        *before, last = before
    call = getattr(last, "value", None)
    if not isinstance(call, ast.Call):
        return False
    others = [node for one in before for node in ast.walk(one)]
    called = {ast.unparse(node.func) for node in others if isinstance(node, ast.Call)}
    return not any(isinstance(node, ast.Return) for node in others) and ast.unparse(call.func) not in called
