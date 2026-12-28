"""
The authentication dependencies and security helpers keep the identities the API table lists.

Applications import these callables by module and name, compare them with the dependencies of a route, read their
closure variables, and replace the class of ``crud_users``; each name keeps its module, its qualified name and, for a
dependency callable, is a coroutine function. The table is data shipped with ``kwik-migrate``; the tests that read it
are skipped where that tool is absent, as in a source distribution.
"""

from __future__ import annotations

import importlib
import inspect
import tomllib
from pathlib import Path
from typing import get_args

import pytest
from fastapi.params import Depends
from fastapi.security import HTTPBearer

from kwik import dependencies, security
from kwik.crud import crud_users
from kwik.dependencies import api_key, context, permissions, token, users

PACKAGE = "kwik"
MODULES = (
    "dependencies.api_key",
    "dependencies.context",
    "dependencies.permissions",
    "dependencies.token",
    "dependencies.users",
    "security",
)
# The module that defines the token and password helpers `security` re-exports.
SHARED_MODULE = "kwik._security_core"
SECURITY_COROUTINES = {
    "_assert_acting_account_active",
    "authenticate_from_payload",
    "authenticate_from_token",
    "verify_password_reset_token",
}
CHECK_PERMISSIONS = "has_permission.<locals>.check_permissions"

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "pyproject.toml").is_file())
TOOL_ROOT = ROOT / "tools" / "kwik-migrate"
TABLE_PATH = TOOL_ROOT / "src" / "kwik_migrate" / "data" / "kwik_2_0.toml"


def listed_coroutines() -> list[tuple[str, str]]:
    """
    Return (module under the package, qualified name) of every coroutine function the table lists in `MODULES`.

    A new function counts too, unless its note says that it is not awaited. Without the tool there is no table and
    the list is empty.
    """
    if not TOOL_ROOT.is_dir():
        return []
    with TABLE_PATH.open("rb") as handle:
        symbols = tomllib.load(handle)["symbol"]
    return [
        (module, symbol["name"].removeprefix(f"{PACKAGE}.{module}."))
        for symbol in symbols
        for module in MODULES
        if symbol["name"].startswith(f"{PACKAGE}.{module}.")
        and symbol["kind"] == "function"
        and symbol["fate"] in {"coroutine", "new"}
        and not symbol["note"].startswith("Not awaited")
    ]


LISTED = listed_coroutines()
# A closure cannot be imported by name; `check_permissions`, the only one, has a test of its own.
COROUTINES = [(module, qualname) for module, qualname in LISTED if "<locals>" not in qualname]

needs_table = pytest.mark.skipif(not TOOL_ROOT.is_dir(), reason="kwik-migrate is not part of this source distribution")

# Each annotated dependency, and the callable its `Depends` names.
ANNOTATED = [
    (token.AuthSessions, token._get_auth_session_store),
    (token.current_token, token.get_token),
    (users.current_user, users._get_current_user),
    (users.resolved_user, users._resolve_current_user),
    (api_key.ApiKeyContext, api_key._verify_api_key),
    (context.NoUserContext, context._get_no_user_context),
    (context.UserContext, context._get_user_context),
]

PUBLIC_NAMES = {
    "ApiKeyContext",
    "AuthSessions",
    "Filters",
    "ListQuery",
    "NoUserContext",
    "Pagination",
    "PaginationParameters",
    "ParsedSortingQuery",
    "Search",
    "Session",
    "Settings",
    "Sorting",
    "UserContext",
    "bounded_pagination",
    "current_token",
    "current_user",
    "declares_access",
    "forbid_privilege_escalation",
    "get_settings",
    "has_any_permission",
    "has_permission",
    "resolved_user",
    "signed_in_only",
    "verify_api_key",
}

REQUIRED_PERMISSION = "kwik-test-permission"


def depends_target(annotated: object) -> object:
    """Return the callable that the `Depends` of an annotated dependency names."""
    markers = [marker for marker in get_args(annotated)[1:] if isinstance(marker, Depends)]
    assert len(markers) == 1
    return markers[0].dependency


def defined_coroutines(module: str) -> set[str]:
    """Return the names of the coroutine functions a module of the package defines or re-exports from the shared one."""
    loaded = importlib.import_module(f"{PACKAGE}.{module}")
    return {
        value.__qualname__
        for value in vars(loaded).values()
        if inspect.iscoroutinefunction(value) and value.__module__ in {loaded.__name__, SHARED_MODULE}
    }


@needs_table
def test_table_lists_every_coroutine_of_the_modules() -> None:
    """The table and the modules agree on the coroutine functions, so the parametrized test below misses none."""
    for module in MODULES:
        defined = defined_coroutines(module)
        assert defined, module
        assert {qualname for listed, qualname in COROUTINES if listed == module} == defined, module
    assert set(LISTED) - set(COROUTINES) == {("dependencies.permissions", CHECK_PERMISSIONS)}


@needs_table
@pytest.mark.parametrize(("module", "qualname"), COROUTINES)
def test_listed_coroutines_keep_their_identity(module: str, qualname: str) -> None:
    """Each listed function exists under its module and qualified name and is a coroutine function."""
    loaded = importlib.import_module(f"{PACKAGE}.{module}")
    function = getattr(loaded, qualname)
    reexported = module == "security" and qualname not in SECURITY_COROUTINES
    assert function.__module__ == (SHARED_MODULE if reexported else loaded.__name__)
    assert function.__qualname__ == qualname
    assert inspect.iscoroutinefunction(function)


@pytest.mark.parametrize(("annotated", "target"), ANNOTATED)
def test_annotated_dependencies_name_their_callables(annotated: object, target: object) -> None:
    """Each annotated dependency depends on the listed callable."""
    assert depends_target(annotated) is target


def test_check_permissions_keeps_its_qualname_and_closure() -> None:
    """The dependency `has_permission` returns is a coroutine closing over the variable `permissions`."""
    marker = permissions.has_permission(REQUIRED_PERMISSION)
    check = marker.dependency
    assert check.__module__ == permissions.__name__
    assert check.__qualname__ == CHECK_PERMISSIONS
    assert inspect.iscoroutinefunction(check)
    assert "permissions" in check.__code__.co_freevars
    cell = check.__closure__[check.__code__.co_freevars.index("permissions")]
    assert cell.cell_contents == (REQUIRED_PERMISSION,)


def test_has_permission_stays_a_sync_factory() -> None:
    """`has_permission` itself is a plain function returning a `Depends`."""
    assert not inspect.iscoroutinefunction(permissions.has_permission)
    assert isinstance(permissions.has_permission(REQUIRED_PERMISSION), Depends)


def test_permissions_module_holds_crud_users() -> None:
    """`crud_users` is an attribute of the permissions module, the instance the CRUD package exports."""
    assert permissions.crud_users is crud_users


def test_verify_api_key_is_the_private_dependency() -> None:
    """`verify_api_key` is `_verify_api_key` under a public name."""
    assert api_key.verify_api_key is api_key._verify_api_key


def test_bearer_scheme_is_an_http_bearer_without_auto_error() -> None:
    """The bearer scheme is one `HTTPBearer` named ``bearer`` that leaves the missing-token answer to kwik."""
    assert isinstance(token.bearer_scheme, HTTPBearer)
    assert token.bearer_scheme.auto_error is False
    assert token.bearer_scheme.scheme_name == "bearer"


def test_package_exports_the_public_names() -> None:
    """The package exports the names it has exported since 1.x, and no others."""
    assert set(dependencies.__all__) == PUBLIC_NAMES
    for name in PUBLIC_NAMES:
        assert hasattr(dependencies, name)


def test_security_reexports_the_shared_helpers() -> None:
    """Every name the security module lists, except its own coroutines, is the shared module's object."""
    shared = importlib.import_module(SHARED_MODULE)
    reexported = set(security.__all__) - SECURITY_COROUTINES
    functions = {name: value for name, value in vars(shared).items() if inspect.isfunction(value)}
    helpers = {
        name for name, value in functions.items() if value.__module__ == SHARED_MODULE and not name.startswith("_")
    }
    assert helpers
    assert helpers | {"ALGORITHM", "SECONDS_PER_MINUTE"} <= reexported
    for name in reexported:
        assert getattr(security, name) is getattr(shared, name), name
