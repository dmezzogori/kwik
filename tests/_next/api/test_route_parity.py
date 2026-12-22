r"""
kwik's built-in routes are those of 1.18, and nothing they run blocks the event loop.

``data/routes_1_18.json`` is the route table of kwik 1.18, in registration order: for each route its path, methods and
name (which the operation id of the OpenAPI document is made of), its response model and status code, the qualified
names of its dependencies, and the permissions that its ``has_permission`` checks ask for. It is frozen: what differs on
purpose is in `ADDED_DEPENDENCIES`. It was written once, with the ``api_router`` of 1.18 and `route_table`:

    import json
    from pathlib import Path

    from kwik.api import api_router

    entries = [json.dumps(entry) for entry in route_table(api_router.routes)]
    print("[", ",\n".join(entries), "]", sep="\n", file=Path("routes_1_18.json").open("w"))
"""

from __future__ import annotations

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
from kwik._next.api.api import api_router
from kwik._next.applications import Kwik
from kwik._next.dependencies.session import _commit_session, _get_session
from kwik._next.dependencies.token import _bearer_payload, bearer_scheme
from kwik._next.testing.client import KwikClient

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from fastapi.dependencies.models import Dependant
    from starlette.routing import BaseRoute

    from kwik.settings import BaseKwikSettings

ROUTES_1_18 = json.loads((Path(__file__).parent / "data" / "routes_1_18.json").read_text("utf-8"))
ROUTE_COUNT = 44
# The dependencies that a route has besides those of 1.18. The permissions and roles of a user were attributes of the
# user; now they are read through the CRUD context.
ADDED_DEPENDENCIES = {
    "/users/me/permissions": ["_get_user_context"],
    "/users/me/roles": ["_get_user_context"],
}
LOGIN_AND_USERS = ("/login", "/users")
ROLES_AND_PERMISSIONS = ("/roles", "/permissions")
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


def expected_table() -> list[dict[str, object]]:
    """Return the table of 1.18 with `ADDED_DEPENDENCIES`."""
    return [
        {**entry, "dependencies": [*entry["dependencies"], *ADDED_DEPENDENCIES.get(entry["path"], [])]}
        for entry in ROUTES_1_18
    ]


def under(prefixes: tuple[str, ...], table: list[dict[str, object]]) -> list[dict[str, object]]:
    """Return the entries of `table` whose path starts with one of `prefixes`."""
    return [entry for entry in table if str(entry["path"]).startswith(prefixes)]


def callables_of(dependant: Dependant) -> Iterator[object]:
    """Yield what FastAPI calls to solve `dependant`: every dependency below it, at any depth."""
    for dependency in dependant.dependencies:
        yield from callables_of(dependency)
        yield dependency.call


@pytest.mark.parametrize(
    "prefixes",
    [
        LOGIN_AND_USERS,
        pytest.param(
            ROLES_AND_PERMISSIONS,
            marks=pytest.mark.xfail(strict=True, reason="until the roles and permissions endpoints are there"),
        ),
    ],
    ids=["login-and-users", "roles-and-permissions"],
)
def test_routes_are_those_of_1_18(prefixes: tuple[str, ...]) -> None:
    """The routes, their order, models, dependencies and permissions are the ones applications know."""
    expected = under(prefixes, expected_table())
    assert expected
    assert under(prefixes, route_table(api_router.routes)) == expected


def test_no_route_is_outside_the_table() -> None:
    """The table has every route of 1.18, and kwik has no built-in route that the table lacks."""
    expected = expected_table()
    assert len(expected) == ROUTE_COUNT
    assert [entry for entry in route_table(api_router.routes) if entry not in expected] == []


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
