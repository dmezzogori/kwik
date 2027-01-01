"""
Tests for the kwik API table: its coverage of the public API and what the handbook says of it.

The table is data shipped with `kwik-migrate`: `kwik_2_0.toml`, which the handbook page `migration-2.0.md` renders, and
`kwik_3_0.toml`, whose rows are laid over it. The page `migration-3.0.md` lists what 3.0 removes.
"""

import importlib
import importlib.util
import inspect
import pkgutil
import re
import shutil
import sys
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
from kwik.auth import AuthSessionStore
from kwik.crud import AutoCRUD, CRUDPermissions, CRUDRoles, CRUDUsers
from kwik.dependencies import has_permission
from tests.api_table import (
    ROOT,
    TABLE_2_0,
    TABLE_3_0,
    TOOL_ROOT,
    load_table,
    moved,
    overlay,
    read_table,
    replaced_classes,
)
from tests.app_models import OWN_MODELS

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from types import ModuleType

    from fastapi.dependencies.models import Dependant

RENDER_SCRIPT = TOOL_ROOT / "scripts" / "render_api_table.py"
SCAN_SCRIPT = TOOL_ROOT / "scripts" / "scan_kwik_imports.py"
HANDBOOK_PAGE = ROOT / "docs" / "handbook" / "docs" / "migration-2.0.md"
PAGE_3_0 = HANDBOOK_PAGE.with_name("migration-3.0.md")
REMOVED_HEADING = "\n## Removed names {#removed-names}\n"
REMOVED_COLUMNS = ["| Name | Use |", "|---|---|"]
SOURCE_ROOT = ROOT / "src" / "kwik"

if not TOOL_ROOT.is_dir():
    pytest.skip("kwik-migrate is not part of this source distribution", allow_module_level=True)

FIXTURES_MODULE = "kwik.testing.fixtures"
PLAIN_MODELS = "kwik.models.plain."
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
CRUD_CLASSES = (AutoCRUD, CRUDUsers, CRUDRoles, CRUDPermissions)
SESSION_OWNERS = (AsyncSession, AsyncEngine, AsyncConnection)
# The methods of these that came with a release of SQLAlchemy after the oldest one that kwik allows: 2.1.10.
NEWER_METHODS = {
    ("AsyncConnection", method)
    for method in ("begin_twophase", "recover_twophase", "rollback_prepared", "commit_prepared")
}
KIND_CHECKS: dict[str, Callable[[object], bool]] = {
    "function": inspect.isfunction,
    "method": lambda obj: inspect.isfunction(underlying(obj)),
    "class": inspect.isclass,
    "module": inspect.ismodule,
    "fixture": lambda obj: isinstance(obj, FixtureFunctionDefinition),
    "instance": lambda obj: not (inspect.isclass(obj) or inspect.isfunction(obj) or inspect.ismodule(obj)),
    "attribute": lambda _obj: True,
}
# What the error for a removed name says, which is an `ImportError`; tests/test_removed_names.py checks all of it.
REMOVED = re.compile(r"was removed in kwik [23]\.0")
APP_STATE = "app.state."
# The part of a path that says that the name is local to a function.
LOCALS = ".<locals>."
APP_STATE_PATTERN = re.compile(r"\bapp\.state\.([A-Za-z_]\w*)\s*=")
RENDERED_KWIK_PATH = re.compile(r"`(kwik(?:\.\w+)+)`")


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


def is_importable(name: str) -> bool:
    """
    Return whether the name of a row is a path that an import can reach.

    Three kinds are not: an attribute of `app.state` is set on each application, a closure is made by each call of the
    function around it, and one of kwik's plain models would be a second class for its table when the suite runs with
    those of an application.
    """
    return not name.startswith(APP_STATE) and LOCALS not in name and not (OWN_MODELS and name.startswith(PLAIN_MODELS))


def resolves(name: str) -> bool:
    """Return whether kwik has a name. An import that fails for another reason than the removal of it is an error."""
    try:
        resolve_defined(name)
    except LookupError, AttributeError:
        return False
    except ImportError as error:
        if not REMOVED.search(str(error)):
            raise
        return False
    return True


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
    # Pydantic before 2.14 puts each `Paginated[UserProfile]` into the module of `Paginated`.
    return [name for name in listed if not name.startswith("_") and "[" not in name]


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
    assert sorted(public - names) == [], f"public names without a row: add them to {TABLE_3_0.name}"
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


def is_async_generator(obj: object) -> bool:
    """Return whether an object is an async generator function, also behind a decorator that makes a context manager."""
    return inspect.isasyncgenfunction(inspect.unwrap(underlying(obj)))  # type: ignore[arg-type]


def test_generators_are_not_coroutines() -> None:
    """No caller awaits an async generator, so the row of one is not a coroutine."""
    generators = [
        symbol
        for symbol in load_table()["symbol"]
        if symbol["kind"] in {"function", "method"}
        and symbol["fate"] != "removed"
        and is_importable(symbol["name"])
        and is_async_generator(resolve_defined(symbol["name"]))
    ]
    assert generators
    for symbol in generators:
        assert symbol["fate"] != "coroutine", symbol["name"]


def check_removed_row(symbol: dict[str, Any]) -> None:
    """Check that kwik has the name of a removed row at none of its paths."""
    for path in (symbol["name"], *symbol["aliases"]):
        assert not resolves(path), f"{path} still exists"


def check_kept_row(symbol: dict[str, Any]) -> None:
    """Check that kwik has what a row names, new names too, by its name and every alias, as the row describes it."""
    name = symbol["name"]
    obj = resolve_defined(name)
    for alias in symbol["aliases"]:
        assert underlying(resolve_public(alias)) is underlying(obj), alias
    if symbol["instance_of"]:
        assert isinstance(obj, resolve_public(symbol["instance_of"])), name
    if symbol["kind"] == "class":
        assert inspect.isclass(obj), name
        # A later version may add bases; the ones the row lists stay.
        assert set(symbol["bases"]) <= {f"{base.__module__}.{base.__qualname__}" for base in obj.__bases__}, name
    assert KIND_CHECKS[symbol["kind"]](obj), name
    if symbol["context_manager"]:
        assert is_async_generator(obj), name
    elif symbol["fate"] == "coroutine":
        assert inspect.iscoroutinefunction(underlying(obj)), name


def test_rows_resolve_against_the_code() -> None:
    """Each path of a row that is not removed leads to what kwik has, as described, and none of a removed one does."""
    for symbol in load_table()["symbol"]:
        if symbol["replacement"] and is_importable(symbol["replacement"]):
            resolve_public(symbol["replacement"])
        if symbol["fate"] == "removed":
            check_removed_row(symbol)
        elif is_importable(symbol["name"]):
            check_kept_row(symbol)


def test_a_removed_row_whose_name_exists_is_found() -> None:
    """The check of a removed row fails for a name that kwik has, by its first path or by an alias."""
    gone, there = "kwik.crud.autocrud._sort_query", "kwik.crud.autocrud.sort_query"

    check_removed_row({"name": gone, "aliases": []})
    for symbol in ({"name": there, "aliases": []}, {"name": gone, "aliases": [there]}):
        with pytest.raises(AssertionError, match=f"{there} still exists"):
            check_removed_row(symbol)


def test_names_that_cannot_be_imported() -> None:
    """The rows left out are those of `app.state` and one closure, which is a coroutine; none of them has an alias."""
    symbols = [symbol for symbol in load_table()["symbol"] if not symbol["name"].startswith(PLAIN_MODELS)]
    left_out = [symbol for symbol in symbols if not is_importable(symbol["name"])]
    assert not any(symbol["aliases"] for symbol in left_out)
    (closure,) = [symbol for symbol in left_out if not symbol["name"].startswith(APP_STATE)]

    check = has_permission("users:read").dependency
    assert row_name(check) == closure["name"]
    assert closure["fate"] == "coroutine"
    assert inspect.iscoroutinefunction(check)


def test_resolve_defined_reports_only_its_own_missing_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """A module the imported code needs but lacks is an error, not a name that is absent."""

    def import_module(_path: str) -> object:
        msg = "No module named 'a_dependency_kwik_needs'"
        raise ModuleNotFoundError(msg, name="a_dependency_kwik_needs")

    monkeypatch.setattr(importlib, "import_module", import_module)
    with pytest.raises(ModuleNotFoundError, match="a_dependency_kwik_needs"):
        resolve_defined("kwik.crud.users.crud_users")


def has_its_method(row: dict[str, Any], owner: type) -> bool:
    """Return whether the installed SQLAlchemy should have the method of a row: one may be newer than it."""
    return hasattr(owner, row["method"]) or (row["owner"], row["method"]) not in NEWER_METHODS


def test_asyncsession_rows_are_unique_and_exist() -> None:
    """The async-class rows are unique and name public callables SQLAlchemy defines."""
    rows = load_table()["asyncsession"]
    keys = [(row["owner"], row["method"]) for row in rows]
    assert len(keys) == len(set(keys))
    owners = {owner.__name__: owner for owner in SESSION_OWNERS}
    for row in rows:
        owner, method = row["owner"], row["method"]
        if has_its_method(row, owners[owner]):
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
        if has_its_method(row, owners[row["owner"]])
        and row["context_manager"] != enters_a_context(underlying(getattr(owners[row["owner"]], row["method"])))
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
            if not inspect.isroutine(target):  # the type of what a dependency gives
                continue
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
    """The generated section of the page of 2.0 is what the renderer produces from the table of 2.0 alone."""
    render = load_script(RENDER_SCRIPT)
    assert render.render(read_table(TABLE_2_0)) == render.extract(HANDBOOK_PAGE)


def symbol_row(name: str, fate: str, *aliases: str, replacement: str = "", **further: object) -> dict[str, Any]:
    """Make a symbol row with what these tests and `overlay` read of one: of a function, unless `further` has a kind."""
    row = {"name": name, "fate": fate, "aliases": list(aliases), "replacement": replacement}
    return row | {"kind": "function", "instance_of": "", "bases": []} | further


def test_rows_of_3_0_replace_those_of_2_0() -> None:
    """A row of 3.0 replaces the whole row of the same name, a new one is added, and the other rows stay."""
    stays = symbol_row("kwik.a.stays", "unchanged")
    old = symbol_row("kwik.a.gone", "unchanged", "kwik.gone")
    gone = symbol_row("kwik.a.gone", "removed", replacement="kwik.a.stays")
    new = symbol_row("kwik.a.new", "new")
    methods = [{"owner": "AsyncSession", "method": "add"}]
    table_2_0 = {"symbol": [stays, old], "protocol": [], "asyncsession": methods}
    before = {"symbol": [stays, old], "protocol": [], "asyncsession": methods}

    table = overlay(table_2_0, {"symbol": [gone, new]})

    assert table == {"symbol": [stays, gone, new], "protocol": [], "asyncsession": methods}
    assert table_2_0 == before
    assert overlay(table_2_0, {}) == before
    assert lost_paths(table_2_0, table) == ["kwik.gone"]


@pytest.mark.parametrize("twice_in", ["the table", "the later table"])
@pytest.mark.parametrize(
    ("section", "row"),
    [("symbol", symbol_row("kwik.a.gone", "removed")), ("asyncsession", {"owner": "AsyncSession", "method": "add"})],
)
def test_two_rows_of_one_name_in_one_table_are_an_error(twice_in: str, section: str, row: dict[str, Any]) -> None:
    """Laying one table over another never drops one of two rows of the same table without a word."""
    once = {section: [row]}
    twice = {section: [row, row]}
    table, later = (twice, once) if twice_in == "the table" else (once, twice)

    with pytest.raises(ValueError, match=f"two rows of {section}"):
        overlay(table, later)


# A class of 2.0 with two methods, an instance and a class derived from it, and the class that 3.0 has in its place.
OLD_CLASS = "kwik.a.b.Old"
METHOD = symbol_row(f"{OLD_CLASS}.get", "coroutine", "kwik.a.thing.get", kind="method", note="Awaited")
OTHER_METHOD = symbol_row(f"{OLD_CLASS}.put", "coroutine", kind="method")
INSTANCE = symbol_row("kwik.a.b.thing", "unchanged", "kwik.a.thing", kind="instance", instance_of=OLD_CLASS)
DERIVED = symbol_row("kwik.a.b.Derived", "unchanged", kind="class", bases=["kwik.a.Base", OLD_CLASS])
SAME_START = symbol_row(f"{OLD_CLASS}er.get", "coroutine", kind="method")
WITH_A_CLASS = {
    "symbol": [symbol_row(OLD_CLASS, "unchanged", kind="class"), METHOD, OTHER_METHOD, INSTANCE, DERIVED, SAME_START],
    "protocol": [],
}
GONE_CLASS = symbol_row(OLD_CLASS, "removed", replacement="kwik.a.New", kind="class")
NEW_CLASS = symbol_row("kwik.a.New", "new", "kwik.a.b.New", kind="class")


def test_a_class_that_3_0_replaces_takes_its_rows_along() -> None:
    """Its methods have the name of the new class in the module that defines it, and rows that name it follow."""
    rows = overlay(WITH_A_CLASS, {"symbol": [GONE_CLASS, NEW_CLASS]})

    assert rows["symbol"] == [
        GONE_CLASS,
        METHOD | {"name": "kwik.a.b.New.get"},
        OTHER_METHOD | {"name": "kwik.a.b.New.put"},
        INSTANCE | {"instance_of": "kwik.a.b.New"},
        DERIVED | {"bases": ["kwik.a.Base", "kwik.a.b.New"]},
        SAME_START,
        NEW_CLASS,
    ]
    assert lost_paths(WITH_A_CLASS, rows) == []


@pytest.mark.parametrize("name", [METHOD["name"], "kwik.a.b.New.get"])
def test_a_row_of_3_0_for_a_method_of_a_replaced_class_wins(name: str) -> None:
    """It is there once, whether it has the name of the old class or that of the new one."""
    own = symbol_row(name, "removed", kind="method")

    rows = overlay(WITH_A_CLASS, {"symbol": [GONE_CLASS, NEW_CLASS, own]})["symbol"]

    assert [row for row in rows if row["name"].endswith((".Old.get", ".New.get"))] == [own]


@pytest.mark.parametrize(
    "gone",
    [GONE_CLASS | {"replacement": ""}, GONE_CLASS | {"replacement": "kwik.a.make_new"}],
    ids=["nothing", "a function"],
)
def test_the_methods_of_a_class_without_a_class_in_its_place_stay(gone: dict[str, Any]) -> None:
    """Each of them needs a row of its own then, which says what has become of it."""
    rows = overlay(WITH_A_CLASS, {"symbol": [gone, symbol_row("kwik.a.make_new", "new")]})

    assert METHOD in rows["symbol"]
    assert INSTANCE in rows["symbol"]


def test_a_method_that_did_not_go_with_its_class_is_lost() -> None:
    """The old path of a method is only given up for the same method of the new class."""
    table = {"symbol": [GONE_CLASS, NEW_CLASS, METHOD | {"name": "kwik.a.b.New.get"}], "protocol": []}

    assert OTHER_METHOD["name"] in lost_paths(WITH_A_CLASS, table)
    assert METHOD["name"] not in lost_paths(WITH_A_CLASS, table)


def lost_paths(table_2_0: dict[str, Any], table: dict[str, Any]) -> list[str]:
    """
    Return the paths that the table of 2.0 has and that no row of `table` has.

    A method of a class that has another one in its place went with the class, so its old path is not lost.
    """
    names = all_names(table)
    classes = replaced_classes(table["symbol"])
    return sorted(path for path in all_names(table_2_0) if path not in names and moved(path, classes) not in names)


def test_no_path_of_2_0_is_lost() -> None:
    """A row of 3.0 names every alias of the row of 2.0 that it replaces, or the alias has a row of its own."""
    lost = lost_paths(read_table(TABLE_2_0), load_table())
    assert lost == [], f"paths of 2.0 without a row: add them to the aliases of their rows in {TABLE_3_0.name}"


def removed_lines(table: dict[str, Any]) -> list[str]:
    """Return the line that the page of 3.0 needs for each removed row of `table`, with every path of the name."""
    lines = []
    for symbol in table.get("symbol", []):
        if symbol["fate"] == "removed":
            paths = ", ".join(f"`{path}`" for path in (symbol["name"], *symbol["aliases"]))
            use = f"`{symbol['replacement']}`" if symbol["replacement"] else "nothing"
            lines.append(f"| {paths} | {use} |")
    return sorted(lines)


def listed_lines(page: str) -> list[str]:
    """Return the lines of the table under "Removed names" of a page, without its two lines of column names."""
    section = page.partition(REMOVED_HEADING)[2].partition("\n## ")[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    assert lines[: len(REMOVED_COLUMNS)] == REMOVED_COLUMNS
    return sorted(lines[len(REMOVED_COLUMNS) :])


def test_the_page_lists_what_3_0_removed() -> None:
    """The table under "Removed names" has one line for each removed row of the file of 3.0, and no other line."""
    assert listed_lines(PAGE_3_0.read_text("utf-8")) == removed_lines(read_table(TABLE_3_0))


def test_a_removed_row_asks_for_its_line_on_the_page() -> None:
    """A line has every path of the name and its replacement or the word for none; other sections do not count."""
    table = {
        "symbol": [
            symbol_row("kwik.a.gone", "removed", "kwik.gone", replacement="kwik.b.there"),
            symbol_row("kwik.a.dropped", "removed"),
            symbol_row("kwik.a.new", "new"),
        ]
    }
    lines = ["| `kwik.a.dropped` | nothing |", "| `kwik.a.gone`, `kwik.gone` | `kwik.b.there` |"]
    page = "\n".join(["# A page", REMOVED_HEADING, *REMOVED_COLUMNS, *reversed(lines), "", "## Next", "| a | b |", ""])

    assert removed_lines(table) == lines
    assert listed_lines(page) == lines
    assert removed_lines({}) == []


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
