r"""
kwik's built-in routes are those of 1.18, and nothing they run blocks the event loop.

``data/routes_1_18.json`` is the route table of kwik 1.18, in registration order: for each route its path, methods and
name (which the operation id of the OpenAPI document is made of), its response model and status code, the qualified
names of its dependencies, and the permissions that its ``has_permission`` checks ask for. It is frozen: what differs on
purpose is in `dependencies_of`. It was written once, with kwik 1.18 installed, by the script below. It cannot import
from this module, which needs ``kwik``: copy `route_table`, `model_name`, `asked_permissions` and
`CHECK_PERMISSIONS` into it, with the imports they use.

    import json
    from pathlib import Path

    from kwik.api import api_router

    entries = [json.dumps(entry) for entry in route_table(api_router.routes)]
    print("[", ",\n".join(entries), "]", sep="\n", file=Path("routes_1_18.json").open("w"))
"""

import inspect
import json
from http import HTTPStatus
from pathlib import Path
from types import GenericAlias
from typing import TYPE_CHECKING

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.security import HTTPBearer, OAuth2PasswordRequestForm

from kwik._callables import describe_callable, is_async_generator_callable, is_coroutine_callable
from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.dependencies.session import _commit_session, _get_session
from kwik.dependencies.token import _bearer_payload, bearer_scheme
from kwik.testing.client import KwikClient

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from fastapi.dependencies.models import Dependant
    from starlette.routing import BaseRoute

    from kwik.settings import BaseKwikSettings

ROUTES_1_18 = json.loads((Path(__file__).parent / "data" / "routes_1_18.json").read_text("utf-8"))
ROUTE_COUNT = 44
# The dependencies that a route has besides those of 1.18. The permissions and roles of a user were attributes of the
# user; now they are read through the CRUD context, and so is what allowed an impersonation when it is refreshed. The
# settings say whether the privilege escalation guard is on, which also keeps the last administrator. The update of a
# user can end the user's sessions, and asks the token who is behind an impersonation. The change of one's own account
# says in a sign-in event in which session it was, and gets the schema for an update that the application has given.
ADDED_DEPENDENCIES = {
    ("POST", "/login/refresh"): ["_get_no_user_context"],
    ("PUT", "/users/me"): ["get_token", "_get_update_schema"],
    ("GET", "/users/me/permissions"): ["_get_user_context"],
    ("GET", "/users/me/roles"): ["_get_user_context"],
    ("PUT", "/users/{user_id}"): ["_get_auth_session_store", "get_token"],
    ("PUT", "/permissions/{permission_id}"): ["_get_settings"],
    ("DELETE", "/permissions/{permission_id}"): ["_get_settings"],
    ("DELETE", "/permissions/{permission_id}/roles"): ["_get_settings"],
    ("DELETE", "/roles/{role_id}/permissions"): ["_get_settings"],
    ("DELETE", "/roles/{role_id}/permissions/{permission_id}"): ["_get_settings"],
    ("DELETE", "/roles/{role_id}/users"): ["_get_settings"],
    ("DELETE", "/roles/{role_id}/users/{user_id}"): ["_get_settings"],
}
# The logout takes a refresh token too since 2.5, so it does not insist on an access token.
OTHER_DEPENDENCIES = {
    ("POST", "/login/logout"): [
        "_bearer_payload",
        "_get_auth_session_store",
        "_refresh_token_if_given",
        "_get_settings",
        "_get_session",
    ],
}
# The routes that say since 2.3 that every signed-in user may call them: with the user, or with the token alone, which a
# deactivated user can still end a session with.
OPEN_ROUTES = {
    ("POST", "/login/is_impersonating"): "_check_token",
    ("POST", "/login/stop_impersonating"): "_check_token",
    ("POST", "/login/test-token"): "_check_signed_in",
    ("GET", "/users/me"): "_check_signed_in",
    ("PUT", "/users/me"): "_check_signed_in",
    ("GET", "/users/me/permissions"): "_check_signed_in",
    ("GET", "/users/me/roles"): "_check_signed_in",
    ("PUT", "/users/me/password"): "_check_signed_in",
}
# The routes of kwik that are not on an `AuthenticatedRouter`.
LOGIN_PREFIX = "/login/"
CHECK_PERMISSIONS = "has_permission.<locals>.check_permissions"
# FastAPI's own classes: they are not async, so FastAPI makes the instance in a worker thread.
FASTAPI_CLASSES = {OAuth2PasswordRequestForm}


def model_name(model: object) -> str | None:
    """Return the name of a response model, with the name of what a list or other generic holds."""
    if isinstance(model, GenericAlias):
        return f"{model.__name__}[{', '.join(str(model_name(argument)) for argument in model.__args__)}]"
    return None if model is None else model.__name__


def asked_permissions(dependant: Dependant) -> list[str]:
    """Return the names of the permissions that a check of ``has_permission`` asks for."""
    check = dependant.call
    names = check.__closure__[check.__code__.co_freevars.index("permissions")].cell_contents
    return [str(name) for name in names]


def route_table(routes: Iterable[BaseRoute]) -> list[dict[str, object]]:
    """Describe `routes` as the entries of the frozen table do."""
    table: list[dict[str, object]] = []
    for route in routes:
        assert isinstance(route, APIRoute)
        dependencies = route.dependant.dependencies
        table.append(
            {
                "path": route.path,
                "methods": sorted(route.methods),
                "name": route.name,
                "response_model": model_name(route.response_model),
                "status_code": route.status_code,
                "dependencies": [dependency.call.__qualname__ for dependency in dependencies],
                "permissions": [
                    asked_permissions(dependency)
                    for dependency in dependencies
                    if dependency.call.__qualname__ == CHECK_PERMISSIONS
                ],
            }
        )
    return table


def dependencies_of(entry: dict[str, object]) -> list[str]:
    """
    Return the dependencies of a route of 1.18 as they are now.

    An AuthenticatedRouter asks for the account too, and after that a route without a permission says that it has none.
    """
    route = (entry["methods"][0], entry["path"])
    declared = [OPEN_ROUTES[route]] if route in OPEN_ROUTES else []
    added = ADDED_DEPENDENCIES.get(route, [])
    if route in OTHER_DEPENDENCIES:
        return OTHER_DEPENDENCIES[route]
    if entry["path"].startswith(LOGIN_PREFIX):
        return [*declared, *entry["dependencies"], *added]
    first, *others = entry["dependencies"]
    return [first, "_get_current_user", *declared, *others, *added]


def expected_table() -> list[dict[str, object]]:
    """Return the table of 1.18 with the dependencies of `dependencies_of`."""
    return [{**entry, "dependencies": dependencies_of(entry)} for entry in ROUTES_1_18]


def callables_of(dependant: Dependant) -> Iterator[object]:
    """Yield what FastAPI calls to solve `dependant`: every dependency below it, at any depth."""
    for dependency in dependant.dependencies:
        yield from callables_of(dependency)
        yield dependency.call


def test_routes_are_those_of_1_18() -> None:
    """The routes, their order, models, dependencies and permissions are the ones applications know, and no other."""
    expected = expected_table()
    assert len(expected) == ROUTE_COUNT
    assert route_table(api_router.routes) == expected


def test_every_endpoint_is_async() -> None:
    """Every built-in endpoint is a coroutine function: a plain function would run in a worker thread."""
    assert api_router.routes
    assert [route.name for route in api_router.routes if not inspect.iscoroutinefunction(route.endpoint)] == []


def test_every_builtin_dependency_is_async(settings: BaseKwikSettings) -> None:
    """
    Everything below every route is async, at any depth: dependencies, security schemes and the application's own.

    FastAPI's form class is the exception.
    """
    app = Kwik(settings=settings, api_router=api_router).app
    called = {
        call
        for context in iter_route_contexts(app.routes)
        if isinstance(context.original_route, APIRoute)
        for call in callables_of(context.dependant)
    }

    # The walk reaches the application's dependencies, those below other dependencies, and the security scheme.
    assert isinstance(bearer_scheme, HTTPBearer)
    assert {_commit_session, _get_session, _bearer_payload, bearer_scheme, *FASTAPI_CLASSES} <= called
    blocking = [
        describe_callable(call)
        for call in called - FASTAPI_CLASSES
        if not (is_coroutine_callable(call) or is_async_generator_callable(call))
    ]
    assert blocking == []


@pytest.mark.parametrize("expose", [True, False])
async def test_document_has_every_route_where_the_docs_are_exposed(settings: BaseKwikSettings, *, expose: bool) -> None:
    """The OpenAPI document an application serves lists the built-in routes; EXPOSE_DOCS=False serves no document."""
    app = Kwik(settings=settings.model_copy(update={"EXPOSE_DOCS": expose}), api_router=api_router).app
    async with KwikClient(app) as client:
        document = await client.get(f"{settings.API_V1_STR}/openapi.json")
        pages = [await client.get(path) for path in ("/docs", "/redoc")]

    status = HTTPStatus.OK if expose else HTTPStatus.NOT_FOUND
    assert {response.status_code for response in (document, *pages)} == {status}
    if expose:
        listed = {
            (method.upper(), path) for path, operations in document.json()["paths"].items() for method in operations
        }
        assert listed == {
            (method, f"{settings.API_V1_STR}{route.path}") for route in api_router.routes for method in route.methods
        }
