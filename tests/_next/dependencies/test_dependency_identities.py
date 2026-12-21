"""
The authentication dependencies and security helpers keep the identities the API table lists.

Applications import these callables by module and name, compare them with the dependencies of a route, read their
closure variables, and replace the class of ``crud_users``; each name below keeps its module, its qualified name and,
for a dependency callable, is a coroutine function.
"""

from __future__ import annotations

import importlib
import inspect
from typing import get_args

import pytest
from fastapi.params import Depends
from fastapi.security import HTTPBearer

from kwik._next import dependencies, security
from kwik._next.crud import crud_users
from kwik._next.dependencies import api_key, context, permissions, token, users

PACKAGE = "kwik._next"

# (module under the package, qualified name) of every function the table lists as a coroutine.
COROUTINES = [
    ("dependencies.api_key", "_verify_api_key"),
    ("dependencies.context", "_get_no_user_context"),
    ("dependencies.context", "_get_user_context"),
    ("dependencies.permissions", "forbid_privilege_escalation"),
    ("dependencies.token", "_bearer_payload"),
    ("dependencies.token", "_bearer_token"),
    ("dependencies.token", "_get_auth_session_store"),
    ("dependencies.token", "get_token"),
    ("dependencies.users", "_bearer_user"),
    ("dependencies.users", "_get_current_user"),
    ("dependencies.users", "_resolve_current_user"),
    ("security", "_assert_acting_account_active"),
    ("security", "authenticate_from_token"),
    ("security", "verify_password_reset_token"),
]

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
    "Session",
    "Settings",
    "Sorting",
    "UserContext",
    "current_token",
    "current_user",
    "forbid_privilege_escalation",
    "has_permission",
    "resolved_user",
    "verify_api_key",
}

REQUIRED_PERMISSION = "kwik-test-permission"


def depends_target(annotated: object) -> object:
    """Return the callable that the `Depends` of an annotated dependency names."""
    markers = [marker for marker in get_args(annotated)[1:] if isinstance(marker, Depends)]
    assert len(markers) == 1
    return markers[0].dependency


@pytest.mark.parametrize(("module", "qualname"), COROUTINES)
def test_listed_coroutines_keep_their_identity(module: str, qualname: str) -> None:
    """Each listed function exists under its module and qualified name and is a coroutine function."""
    loaded = importlib.import_module(f"{PACKAGE}.{module}")
    function = getattr(loaded, qualname)
    assert function.__module__ == loaded.__name__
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
    assert check.__qualname__ == "has_permission.<locals>.check_permissions"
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
    """The package exports the same names as the 1.x package."""
    assert set(dependencies.__all__) == PUBLIC_NAMES
    for name in PUBLIC_NAMES:
        assert hasattr(dependencies, name)


def test_security_reexports_the_shared_helpers() -> None:
    """The security module lists the token and password helpers of the shared module among its names."""
    shared = importlib.import_module("kwik._security_core")
    for name in ("ALGORITHM", "SECONDS_PER_MINUTE", "create_token", "decode_token", "hash_password"):
        assert name in security.__all__
        assert getattr(security, name) is getattr(shared, name)
