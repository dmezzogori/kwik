"""
Tests for the kwik 2.0 API table: its coverage of the public API and its rendering in the handbook.

The table is data (`kwik_2_0.toml`, shipped with `kwik-migrate`); the handbook page `migration-2.0.md` renders it.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import pkgutil
import re
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy.ext.asyncio
from _pytest.fixtures import FixtureFunctionDefinition
from fastapi.dependencies.utils import get_dependant
from fastapi.params import Depends
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

import kwik.dependencies
from kwik.api import build_api_router
from kwik.auth import AuthSessionStore, open_session
from kwik.crud.autocrud import AutoCRUD
from kwik.crud.permissions import CRUDPermission
from kwik.crud.roles import CRUDRole
from kwik.crud.users import _CRUDUsers

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

    from fastapi.dependencies.models import Dependant

ROOT = Path(__file__).resolve().parents[1]
TOOL_ROOT = ROOT / "tools" / "kwik-migrate"
TABLE_PATH = TOOL_ROOT / "src" / "kwik_migrate" / "data" / "kwik_2_0.toml"
RENDER_SCRIPT = TOOL_ROOT / "scripts" / "render_api_table.py"
SCAN_SCRIPT = TOOL_ROOT / "scripts" / "scan_kwik_imports.py"
HANDBOOK_PAGE = ROOT / "docs" / "handbook" / "docs" / "migration-2.0.md"
SOURCE_ROOT = ROOT / "src" / "kwik"

if not TOOL_ROOT.is_dir():
    pytest.skip("kwik-migrate is not part of this source distribution", allow_module_level=True)

FIXTURES_MODULE = "kwik.testing.fixtures"
FATES = frozenset({"coroutine", "unchanged", "renamed", "retyped", "removed", "new"})
KINDS = frozenset({"function", "method", "class", "instance", "attribute", "module", "fixture"})
FIXTURE_SCOPES = frozenset({"function", "class", "module", "package", "session"})

# The modules of `kwik.testing` hold internals too: what is public there is in the `__all__` of its two packages.
TESTING_PACKAGES = ("kwik.testing", "kwik.testing.fixtures")
# Names that no `__all__` lists and that the module does not define itself, or that are no function or class.
SECURITY_NAMES = (
    "ALGORITHM",
    "SECONDS_PER_MINUTE",
    "authenticate_from_token",
    "burn_password_check",
    "configure_password_policy",
    "create_refresh_token",
    "create_token",
    "decode_token",
    "generate_password_reset_token",
    "get_password_hash",
    "password_fingerprint",
    "password_min_length",
    "verify_password",
    "verify_password_reset_token",
)
EXPLICIT_NAMES = {"kwik.security": SECURITY_NAMES, "kwik.core": ("BCRYPT_MAX_PASSWORD_BYTES",)}
CRUD_CLASSES = (AutoCRUD, _CRUDUsers, CRUDRole, CRUDPermission)
SESSION_OWNERS = (AsyncSession, AsyncEngine, AsyncConnection)
KIND_CHECKS: dict[str, Callable[[object], bool]] = {
    "function": inspect.isfunction,
    "method": lambda obj: inspect.isfunction(underlying(obj)),
    "class": inspect.isclass,
    "module": inspect.ismodule,
    "fixture": lambda obj: isinstance(obj, FixtureFunctionDefinition),
    "instance": lambda obj: not (inspect.isclass(obj) or inspect.isfunction(obj) or inspect.ismodule(obj)),
    "attribute": lambda _obj: True,
}
# The 1.x modules whose kept names 2.0 has only in the package. A path below one is the alias of a row, never its name.
DELETED_MODULES = ("kwik.testing.fixtures.worker_client",)
APP_STATE_PATTERN = re.compile(r"\bapp\.state\.([A-Za-z_]\w*)\s*=")
RENDERED_KWIK_PATH = re.compile(r"`(kwik(?:\.\w+)+)`")


def load_table() -> dict[str, Any]:
    """Read the API table."""
    with TABLE_PATH.open("rb") as handle:
        return tomllib.load(handle)


def all_names(table: dict[str, Any]) -> set[str]:
    """Return every dotted name the symbol and protocol rows cover, with the re-export paths of each."""
    names: set[str] = set()
    for symbol in table["symbol"]:
        names.add(symbol["name"])
        names.update(symbol["aliases"])
    names.update(protocol["name"] for protocol in table["protocol"])
    return names


def load_script(path: Path) -> ModuleType:
    """Import a script by path."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[path.stem]
    return module


def dependency_calls(dependant: Dependant) -> set[Callable[..., Any]]:
    """Return every callable reachable through the dependencies of `dependant`, recursively."""
    calls: set[Callable[..., Any]] = set()
    for sub in dependant.dependencies:
        if sub.call is not None:
            calls.add(sub.call)
        calls |= dependency_calls(sub)
    return calls


def depends_targets(obj: object) -> list[Callable[..., Any]]:
    """Return the callables an exported name stands for: the `Depends` targets of an `Annotated` alias, else itself."""
    metadata = getattr(obj, "__metadata__", None)
    if metadata is None:
        return [obj]  # type: ignore[list-item]
    return [item.dependency for item in metadata if isinstance(item, Depends) and item.dependency is not None]


def is_kwik_module(name: str) -> bool:
    """Return whether a module name is `kwik` or under it."""
    return name == "kwik" or name.startswith("kwik.")


def row_name(call: object) -> str | None:
    """
    Name a dependency callable the way the table does, or return None when kwik does not define it.

    A function, closure or class is named `<module>.<__qualname__>`. Any other callable, an instance, is named by the
    first loaded `kwik` module attribute that holds it, so a third-party class that a kwik module imports is not
    named through that module.
    """
    if inspect.isfunction(call) or inspect.isclass(call):
        module = call.__module__
        return f"{module}.{call.__qualname__}" if is_kwik_module(module) else None
    for module_name, module in list(sys.modules.items()):
        if not is_kwik_module(module_name):
            continue
        for attribute, value in list(vars(module).items()):
            if value is call:
                return f"{module_name}.{attribute}"
    return None


def is_listed_base(base: type) -> bool:
    """Return whether a base class appears in a row's `bases`: not `object` and not a `typing` construct."""
    return base is not object and base.__module__ != "typing"


def resolve_defined(name: str) -> object:
    """
    Resolve a name in its defining module: the longest importable prefix, then attributes.

    A prefix that is not a module is skipped only when the missing module is that prefix or one of its parents; a
    module that the imported code itself lacks is an error.
    """
    parts = name.split(".")
    for end in range(len(parts), 0, -1):
        tried = ".".join(parts[:end])
        try:
            obj: object = importlib.import_module(tried)
        except ModuleNotFoundError as error:
            if error.name is None or not (tried == error.name or tried.startswith(f"{error.name}.")):
                raise
            continue
        for part in parts[end:]:
            obj = getattr(obj, part)
        return obj
    raise LookupError(name)


def resolve_public(name: str) -> object:
    """Resolve a public path the way an import statement and attribute access would: attributes first."""
    parts = name.split(".")
    obj: object = importlib.import_module(parts[0])
    for index, part in enumerate(parts[1:], start=1):
        try:
            obj = getattr(obj, part)
        except AttributeError:
            obj = importlib.import_module(".".join(parts[: index + 1]))
    return obj


def underlying(obj: object) -> object:
    """Return the function behind a bound method, else the object."""
    return getattr(obj, "__func__", obj)


def tree_is_swapped() -> bool:
    """Return whether this is the 2.0 tree: kwik's own auth service is asynchronous."""
    return inspect.iscoroutinefunction(open_session)


def expected_presence(symbol: dict[str, Any], *, swapped: bool) -> bool | None:
    """
    Return whether the tree must have the name a row gives: True, False, or None when the row is not checked.

    Names that were removed exist until the tree is swapped and are gone after it. New names are not checked: the
    rows of internals that only some later code defines would fail here. `app.state` slots and closures are not
    importable.
    """
    name = symbol["name"]
    if name.startswith("app.state.") or "<locals>" in name or symbol["fate"] == "new":
        return None
    return not (symbol["fate"] == "removed" and swapped)


def missing(name: str) -> object:
    """Stand in for `resolve_defined` in a tree that lacks the name."""
    raise AttributeError(name)


def resolves(name: str) -> bool:
    """Return whether a defined name exists in the tree."""
    try:
        resolve_defined(name)
    except (LookupError, AttributeError):
        return False
    return True


def in_deleted_module(name: str) -> bool:
    """Return whether a dotted name is below one of `DELETED_MODULES`."""
    return name.startswith(tuple(f"{module}." for module in DELETED_MODULES))


def is_public_module(name: str) -> bool:
    """Return whether the names of the module are public: no part of its path is private, nor is it a testing module."""
    if any(part.startswith("_") for part in name.split(".")):
        return False
    return name in TESTING_PACKAGES or not name.startswith(f"{TESTING_PACKAGES[0]}.")


def public_modules() -> list[ModuleType]:
    """Import and return every public module of the package."""
    found = [info.name for info in pkgutil.walk_packages(kwik.__path__, f"{kwik.__name__}.")]
    return [kwik, *(importlib.import_module(name) for name in found if is_public_module(name))]


def public_names(module: ModuleType) -> list[str]:
    """Return what the `__all__` of a module lists, or else the functions and classes it defines; no private name."""
    listed = getattr(module, "__all__", None)
    if listed is None:
        listed = [
            name
            for name, member in vars(module).items()
            if (inspect.isfunction(member) or inspect.isclass(member)) and member.__module__ == module.__name__
        ]
    return [name for name in listed if not name.startswith("_")]


def test_public_modules_are_found() -> None:
    """The walk reaches packages, their modules and the testing packages, and leaves out what is private."""
    names = {module.__name__ for module in public_modules()}

    assert {"kwik", "kwik.api.endpoints", "kwik.core.enum", "kwik.database", "kwik.logging"} <= names
    assert {name for name in names if name.startswith("kwik.testing")} == set(TESTING_PACKAGES)
    assert not [name for name in names if "._" in name]


def test_every_public_name_has_a_row() -> None:
    """Every public name of every public module, and those in the explicit lists, have a row."""
    names = all_names(load_table())
    public = {f"{module.__name__}.{name}" for module in public_modules() for name in public_names(module)}
    assert sorted(public - names) == []
    for module_name, explicit in EXPLICIT_NAMES.items():
        for name in explicit:
            assert f"{module_name}.{name}" in names, f"{module_name}.{name}"


def test_explicit_names_exist() -> None:
    """The explicit lists name attributes the modules have."""
    for module_name, explicit in EXPLICIT_NAMES.items():
        module = importlib.import_module(module_name)
        for name in explicit:
            assert hasattr(module, name), f"{module_name}.{name}"


def test_crud_methods_have_rows() -> None:
    """Every public method a CRUD class defines has a row."""
    names = all_names(load_table())
    for cls in CRUD_CLASSES:
        for name, member in vars(cls).items():
            func = member.__func__ if isinstance(member, (classmethod, staticmethod)) else member
            if inspect.isfunction(func) and not name.startswith("_"):
                assert f"{cls.__module__}.{cls.__qualname__}.{name}" in names, f"{cls.__qualname__}.{name}"


def test_app_state_attributes_have_rows() -> None:
    """Every attribute kwik sets on `app.state` has a row."""
    names = all_names(load_table())
    found = {
        match for path in SOURCE_ROOT.rglob("*.py") for match in APP_STATE_PATTERN.findall(path.read_text("utf-8"))
    }
    assert found
    for attribute in found:
        assert f"app.state.{attribute}" in names, f"app.state.{attribute}"


def test_fixtures_have_rows() -> None:
    """Every fixture the testing plugin defines has a row."""
    rows = {fixture["name"] for fixture in load_table()["fixture"]}
    package = importlib.import_module(FIXTURES_MODULE)
    defined = {
        name
        for info in pkgutil.iter_modules(package.__path__)
        for name, member in vars(importlib.import_module(f"{FIXTURES_MODULE}.{info.name}")).items()
        if isinstance(member, FixtureFunctionDefinition)
    }
    assert defined
    assert defined <= rows, sorted(defined - rows)


def test_fixture_rows_match_fixture_symbols() -> None:
    """Each fixture row has exactly one fixture symbol reachable as `kwik.testing.fixtures.<name>`, with its fate."""
    table = load_table()
    fixture_names = [fixture["name"] for fixture in table["fixture"]]
    assert len(fixture_names) == len(set(fixture_names))
    symbols = [symbol for symbol in table["symbol"] if symbol["kind"] == "fixture"]
    for fixture in table["fixture"]:
        public = f"{FIXTURES_MODULE}.{fixture['name']}"
        matching = [symbol for symbol in symbols if public in (symbol["name"], *symbol["aliases"])]
        assert len(matching) == 1, public
        assert matching[0]["fate"] == fixture["fate"], public
    for symbol in symbols:
        assert symbol["name"].rsplit(".", 1)[1] in fixture_names, symbol["name"]


def test_generators_are_not_coroutines() -> None:
    """A generator function becomes an async generator, which no caller awaits, so its row is not a coroutine."""
    for symbol in load_table()["symbol"]:
        if expected_presence(symbol, swapped=tree_is_swapped()) and inspect.isgeneratorfunction(
            resolve_defined(symbol["name"])
        ):
            assert symbol["fate"] != "coroutine", symbol["name"]


def check_row(symbol: dict[str, Any], *, swapped: bool) -> None:
    """Check a row against the package: present and as described, absent, or left alone, as the tree requires."""
    name = symbol["name"]
    presence = expected_presence(symbol, swapped=swapped)
    if presence is None:
        return
    if not presence:
        assert not resolves(name), f"{name} still exists"
        return
    obj = resolve_defined(name)
    for alias in symbol["aliases"]:
        if swapped and in_deleted_module(alias):
            assert not resolves(alias), f"{alias} still exists"
        else:
            assert underlying(resolve_public(alias)) is underlying(obj), alias
    if symbol["replacement"]:
        resolve_public(symbol["replacement"])
    if symbol["instance_of"]:
        assert isinstance(obj, resolve_public(symbol["instance_of"])), name
    if symbol["kind"] == "class":
        assert inspect.isclass(obj), name
        live_bases = {f"{base.__module__}.{base.__qualname__}" for base in obj.__bases__ if is_listed_base(base)}
        # 2.0 may add bases; the ones the row lists stay.
        assert set(symbol["bases"]) <= live_bases if swapped else set(symbol["bases"]) == live_bases, name
    assert KIND_CHECKS[symbol["kind"]](obj), name


def test_rows_resolve_against_the_package() -> None:
    """Every row names what the tree has: kept names resolve as described, removed names are gone once swapped."""
    swapped = tree_is_swapped()
    for symbol in load_table()["symbol"]:
        check_row(symbol, swapped=swapped)


@pytest.mark.parametrize(
    ("fate", "swapped", "expected"),
    [
        ("unchanged", False, True),
        ("unchanged", True, True),
        ("removed", False, True),
        ("removed", True, False),
        ("new", False, None),
        ("new", True, None),
    ],
)
def test_expected_presence(fate: str, swapped: bool, expected: bool | None) -> None:  # noqa: FBT001
    """A removed name exists until the tree is swapped; a new name is not checked."""
    symbol = {"name": "kwik.example.name", "fate": fate}
    assert expected_presence(symbol, swapped=swapped) is expected


def test_removed_rows_are_checked_as_absent_in_a_swapped_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the tree detected as swapped, a removed row passes only when its name no longer resolves."""
    removed = [symbol for symbol in load_table()["symbol"] if symbol["fate"] == "removed"]
    assert removed
    monkeypatch.setattr(sys.modules[__name__], "tree_is_swapped", lambda: True)
    assert tree_is_swapped()
    # The names are really there only until the swap.
    monkeypatch.setattr(sys.modules[__name__], "resolve_defined", lambda _name: object())
    for symbol in removed:
        with pytest.raises(AssertionError, match="still exists"):
            check_row(symbol, swapped=tree_is_swapped())
    monkeypatch.setattr(sys.modules[__name__], "resolve_defined", missing)
    for symbol in removed:
        check_row(symbol, swapped=tree_is_swapped())


def test_kept_rows_resolve_without_the_modules_2_0_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name that stays is named by a path that stays; its path in a deleted module is an alias, gone once swapped."""
    resolve = resolve_defined

    def resolve_without_deleted_modules(name: str) -> object:
        return missing(name) if in_deleted_module(name) else resolve(name)

    monkeypatch.setattr(sys.modules[__name__], "resolve_defined", resolve_without_deleted_modules)
    kept = [
        symbol
        for symbol in load_table()["symbol"]
        if symbol["fate"] != "removed" and any(in_deleted_module(path) for path in (symbol["name"], *symbol["aliases"]))
    ]
    assert kept
    for symbol in kept:
        check_row(symbol, swapped=True)


def test_resolve_defined_reports_only_its_own_missing_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """A module the imported code needs but lacks is an error, not a name that is absent."""

    def import_module(_path: str) -> object:
        msg = "No module named 'a_dependency_kwik_needs'"
        raise ModuleNotFoundError(msg, name="a_dependency_kwik_needs")

    monkeypatch.setattr(importlib, "import_module", import_module)
    with pytest.raises(ModuleNotFoundError, match="a_dependency_kwik_needs"):
        resolve_defined("kwik.crud.users.crud_users")


def test_asyncsession_rows_are_unique_and_exist() -> None:
    """The async-class rows are unique and name public callables SQLAlchemy defines."""
    rows = load_table()["asyncsession"]
    keys = [(row["owner"], row["method"]) for row in rows]
    assert len(keys) == len(set(keys))
    owners = {owner.__name__: owner for owner in SESSION_OWNERS}
    for owner, method in keys:
        assert callable(getattr(owners[owner], method)), (owner, method)


def test_protocol_methods_match_the_protocol() -> None:
    """The protocol row lists the 1.x protocol's methods and `revoke_user`, the optional one."""
    protocols = load_table()["protocol"]
    assert [protocol["name"] for protocol in protocols] == ["kwik.auth.store.AuthSessionStore"]
    live = {name for name, member in vars(AuthSessionStore).items() if inspect.isfunction(member) and name[0] != "_"}
    assert protocols[0]["methods"]
    assert set(protocols[0]["methods"]) == live | {"revoke_user"}
    assert resolve_defined(protocols[0]["name"]) is AuthSessionStore


def test_asyncsession_rows_match_sqlalchemy() -> None:
    """Each method SQLAlchemy's async classes define has a row whose awaitable flag matches, unless set by hand."""
    rows = {(r["owner"], r["method"]): r for r in load_table()["asyncsession"]}
    for owner in SESSION_OWNERS:
        for name, member in vars(owner).items():
            func = member.__func__ if isinstance(member, (classmethod, staticmethod)) else member
            if inspect.isfunction(func) and not name.startswith("_"):
                assert (owner.__name__, name) in rows, (owner.__name__, name)
                row = rows[(owner.__name__, name)]
                assert row.get("hand") or row["awaitable"] == inspect.iscoroutinefunction(func), (owner.__name__, name)


def enters_a_context(function: Callable[..., Any]) -> bool:
    """
    Return whether `async with` can enter what a method of SQLAlchemy's async classes returns.

    It returns such an object itself, by its annotation, or a decorator makes one of an async generator function.
    """
    if inspect.isasyncgenfunction(inspect.unwrap(function)):
        return True
    returned = getattr(sqlalchemy.ext.asyncio, str(inspect.signature(function).return_annotation), None)
    return hasattr(returned, "__aenter__") and not inspect.iscoroutinefunction(function)


def test_asyncsession_rows_say_what_async_with_enters() -> None:
    """The `context_manager` flag of each row is what SQLAlchemy's method returns; no row is set by hand here."""
    owners = {owner.__name__: owner for owner in SESSION_OWNERS}
    wrong = [
        (row["owner"], row["method"])
        for row in load_table()["asyncsession"]
        if row["context_manager"] != enters_a_context(underlying(getattr(owners[row["owner"]], row["method"])))
    ]
    assert wrong == []


def test_dependency_trees_have_rows() -> None:
    """Every kwik callable in the built-in routes' dependency trees, and behind a dependency name, has a row."""
    names = all_names(load_table())
    calls: set[Callable[..., Any]] = set()
    for route in build_api_router().routes:
        if isinstance(route, APIRoute):
            calls |= dependency_calls(route.dependant)
    for exported in kwik.dependencies.__all__:
        for target in depends_targets(getattr(kwik.dependencies, exported)):
            calls.add(target)
            calls |= dependency_calls(get_dependant(path="/", call=target))
    for call in calls:
        name = row_name(call)
        if name is not None:
            assert name in names, name


def test_endpoints_have_rows() -> None:
    """Every function behind a built-in route has a row that says it becomes a coroutine: applications call them too."""
    fates = {symbol["name"]: symbol["fate"] for symbol in load_table()["symbol"]}
    endpoints = {row_name(route.endpoint) for route in build_api_router().routes if isinstance(route, APIRoute)}
    assert endpoints
    assert {name: fates.get(str(name)) for name in endpoints} == dict.fromkeys(endpoints, "coroutine")


def test_fates_valid() -> None:
    """Every row has a known fate and kind, and a renamed row names its replacement."""
    for symbol in load_table()["symbol"]:
        assert symbol["fate"] in FATES, symbol["name"]
        assert symbol["kind"] in KINDS, symbol["name"]
        assert symbol["fate"] != "renamed" or symbol["replacement"], symbol["name"]


def test_rows_are_unique() -> None:
    """No dotted name belongs to two rows."""
    table = load_table()
    seen: set[str] = set()
    for symbol in table["symbol"]:
        for name in (symbol["name"], *symbol["aliases"]):
            assert name not in seen, name
            seen.add(name)


def test_fixture_rows_valid() -> None:
    """Fixture rows have a known scope and fate."""
    for fixture in load_table()["fixture"]:
        assert fixture["scope"] in FIXTURE_SCOPES, fixture["name"]
        assert fixture["fate"] in FATES, fixture["name"]


def test_handbook_in_sync() -> None:
    """The generated section of the handbook page is what the renderer produces from the table."""
    render = load_script(RENDER_SCRIPT)
    assert render.render(load_table()) == render.extract(HANDBOOK_PAGE)


def private_module(name: str) -> str | None:
    """Return the first private module (a module whose name starts with `_`) on the dotted path `name`, or None."""
    parts = name.split(".")
    for end in range(2, len(parts) + 1):
        if not parts[end - 1].startswith("_") or parts[end - 1].startswith("__"):
            continue
        prefix = ".".join(parts[:end])
        try:
            spec = importlib.util.find_spec(prefix)
        except ModuleNotFoundError:
            # The parent is a module, not a package, or a class: nothing below it is a module.
            return None
        if spec is not None:
            return prefix
    return None


def test_private_module_finds_modules_only() -> None:
    """`private_module` names private modules and passes over private classes, functions and methods."""
    assert private_module("kwik.crud._query.sort_query") == "kwik.crud._query"
    assert private_module("kwik.crud.users._CRUDUsers.get_by_email") is None
    assert private_module("kwik.testing.fixtures.bcrypt_memo._kwik_bcrypt_memo") is None


def test_rendered_page_names_no_private_module() -> None:
    """The handbook shows public paths only: no rendered name, alias, base or replacement passes a private module."""
    render = load_script(RENDER_SCRIPT)
    paths = set(RENDERED_KWIK_PATH.findall(render.render(load_table())))
    assert paths
    assert sorted(path for path in paths if private_module(path) is not None) == []


def test_scan_prints_imported_kwik_names(tmp_path: Path) -> None:
    """The scanner prints the sorted, unique dotted names an application imports from kwik."""
    source = tmp_path / "app.py"
    source.write_text(
        "import kwik.security\n"
        "from kwik.crud import crud_users\n"
        "from kwik import crud\n"
        "from kwik.crud import crud_users as users\n"
        "from other import thing\n",
        encoding="utf-8",
    )
    scan = load_script(SCAN_SCRIPT)
    assert scan.scan([tmp_path]) == ["kwik.crud", "kwik.crud.crud_users", "kwik.security"]


def test_render_script_reports_no_drift() -> None:
    """`render_api_table.py --check` exits 0 on the committed page."""
    render = load_script(RENDER_SCRIPT)
    assert render.main(["--check"]) == 0


def test_render_script_check_reports_drift_and_rewrite_fixes_it(tmp_path: Path) -> None:
    """`--check` exits 1 on any difference from the writer's output, and a rewrite restores the page byte for byte."""
    render = load_script(RENDER_SCRIPT)
    page = tmp_path / "migration-2.0.md"
    shutil.copy(HANDBOOK_PAGE, page)
    original = page.read_text(encoding="utf-8")
    page_arguments = ["--page", str(page)]
    assert render.main(["--check", *page_arguments]) == 0

    head, marker, tail = original.partition(render.START_MARKER)
    drifted = [
        head + marker + tail.replace("| retyped |", "| unchanged |", 1),
        original.replace(f"{render.START_MARKER}\n\n", f"{render.START_MARKER}\n", 1),
    ]
    for text in drifted:
        page.write_text(text, encoding="utf-8")
        assert render.main(["--check", *page_arguments]) == 1
        assert page.read_text(encoding="utf-8") == text
        assert render.main(page_arguments) == 0
        assert page.read_text(encoding="utf-8") == original
