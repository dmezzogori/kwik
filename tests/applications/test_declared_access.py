"""
What each route asks of its caller, as `route_access` lists it, and the start that is refused where a route is open.

A gate is a dependency of kwik that says who may call a route. It counts wherever FastAPI finds it: on the route, on its
router, where the router is included, on the application, or below a dependency.
"""

from __future__ import annotations

import re
from functools import wraps
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated

import pytest
from fastapi import APIRouter, Depends, FastAPI, WebSocket
from fastapi.responses import PlainTextResponse

from kwik.api import build_api_router
from kwik.applications import Kwik
from kwik.dependencies import (
    ApiKeyContext,
    Session,
    UserContext,
    current_token,
    current_user,
    declares_access,
    has_any_permission,
    has_permission,
    resolved_user,
    signed_in_only,
)
from kwik.exceptions import AccessDeniedError
from kwik.routers import ApiKeyRouter, AuthenticatedRouter, RouteAccess, route_access
from kwik.testing.client import KwikClient
from tests.support import admin_headers_for, running

if TYPE_CHECKING:
    from starlette.requests import Request

    from kwik.models import User
    from kwik.settings import BaseKwikSettings

PATH = "/loans"
READ, WRITE, EXPORT = "loan_read", "loan_write", "loan_export"
BUDGET = 100
BUILT_IN_ROUTES = 44
PUBLIC_BUILT_IN_PATHS = ["/login/access-token", "/login/refresh", "/login/logout", "/login/reset-password"]
UNDECLARED_ERROR = "ask who is calling and do not say who may call them"


async def endpoint() -> None:
    """Answer nothing."""


async def plain(_request: Request) -> PlainTextResponse:
    """Answer without a dependency."""
    return PlainTextResponse("")


async def socket(websocket: WebSocket) -> None:
    """Accept the socket."""
    await websocket.accept()


async def within_budget() -> int:
    """Return the budget, as a check of the application would."""
    return BUDGET


async def refuse_everyone() -> None:
    """Refuse every caller."""
    raise AccessDeniedError


async def readers(_gate: Annotated[None, has_permission(READ)]) -> None:
    """Depend on a gate of kwik."""


def rows_for(*routers: APIRouter) -> list[tuple[str, tuple[str, ...]]]:
    """Return what `route_access` says about the routes of `routers`, without their methods and paths."""
    app = FastAPI(openapi_url=None)
    for router in routers:
        app.include_router(router)
    return [(row.requires, row.permissions) for row in route_access(app)]


def guarded_by(*gates: Depends, router: APIRouter | None = None) -> APIRouter:
    """Return a router with one route, which has `gates`. Without `router` it asks for a signed-in user."""
    router = AuthenticatedRouter(prefix="") if router is None else router
    router.get(PATH, dependencies=gates)(endpoint)
    return router


class TestRouteAccess:
    """`route_access` lists the routes of an application with what each asks of its caller."""

    @pytest.mark.parametrize(
        ("gates", "expected"),
        [
            pytest.param([], [("undeclared", ())], id="nothing"),
            pytest.param([signed_in_only()], [("signed_in", ())], id="signed-in"),
            pytest.param([has_permission(READ, WRITE)], [("all", (READ, WRITE))], id="all"),
            pytest.param([has_any_permission(READ, WRITE)], [("any", (READ, WRITE))], id="any"),
            pytest.param([declares_access(within_budget)], [("own", ())], id="own"),
            pytest.param([Depends(readers)], [("all", (READ,))], id="below-a-dependency"),
            pytest.param([Depends(within_budget)], [("undeclared", ())], id="check-that-does-not-say-so"),
        ],
    )
    def test_each_requirement(self, gates: list[Depends], expected: list[tuple[str, tuple[str, ...]]]) -> None:
        """A route of an `AuthenticatedRouter` has the requirement of its gate, and none without one."""
        assert rows_for(guarded_by(*gates)) == expected

    def test_a_route_without_a_credential_of_kwik_is_public(self) -> None:
        """A plain route and a WebSocket are public, and so is one of Starlette on a router that authenticates."""
        router = APIRouter()
        router.websocket(PATH)(socket)
        authenticated = AuthenticatedRouter(prefix="")
        authenticated.route(PATH)(plain)
        app = FastAPI(openapi_url=None)
        app.include_router(guarded_by(router=APIRouter()))
        app.include_router(router)
        app.include_router(authenticated)

        assert route_access(app) == [
            RouteAccess(method="GET", path=PATH, requires="public", permissions=()),
            RouteAccess(method="WEBSOCKET", path=PATH, requires="public", permissions=()),
            RouteAccess(method="GET", path=PATH, requires="public", permissions=()),
        ]

    def test_an_api_key_asks_who_is_calling(self) -> None:
        """A route behind an API key is as undeclared as one behind a token."""
        assert rows_for(guarded_by(router=ApiKeyRouter(prefix=""))) == [("undeclared", ())]

    @pytest.mark.parametrize("credential", [current_user, resolved_user, current_token, UserContext, ApiKeyContext])
    def test_a_parameter_asks_who_is_calling(self, credential: object) -> None:
        """A route of a plain router that gets the user, the token or a context is undeclared too."""
        router = APIRouter()

        async def with_credential(_credential: credential) -> None:
            """Get what a request without a credential does not have."""

        with_credential.__annotations__["_credential"] = credential
        router.get(PATH)(with_credential)

        assert rows_for(router) == [("undeclared", ())]

    def test_a_function_that_wraps_a_gate_is_no_gate(self) -> None:
        """`functools.wraps` copies the attributes of the gate, and the wrapper may not call it."""
        gate = has_permission(READ).dependency

        @wraps(gate)
        async def only_sometimes(user: resolved_user, session: Session) -> None:
            """Forget the gate."""

        assert rows_for(guarded_by(Depends(only_sometimes))) == [("undeclared", ())]
        assert rows_for(guarded_by(Depends(gate))) == [("all", (READ,))]

    def test_a_credential_that_kwik_does_not_know_does_not_count(self) -> None:
        """A route with a credential of the application's own is listed as public, unless it says that it has one."""
        router = APIRouter(dependencies=[Depends(within_budget)])

        assert rows_for(guarded_by(router=router)) == [("public", ())]
        assert rows_for(guarded_by(declares_access(within_budget), router=APIRouter())) == [("own", ())]

    def test_gates_for_all_give_one_union(self) -> None:
        """Several `has_permission` of a route count as one, which names each permission once, in their order."""
        router = AuthenticatedRouter(prefix="", dependencies=[has_permission(WRITE)])

        assert rows_for(guarded_by(has_permission(READ, WRITE), router=router)) == [("all", (WRITE, READ))]

    def test_requirements_of_other_kinds_have_a_row_each(self) -> None:
        """A route has one row for each requirement that has to be met, and is not listed as open besides."""
        gates = (
            signed_in_only(),
            has_any_permission(READ, WRITE),
            declares_access(within_budget),
            has_permission(EXPORT),
            has_any_permission(READ, EXPORT),
        )

        assert rows_for(guarded_by(*gates)) == [
            ("all", (EXPORT,)),
            ("any", (READ, WRITE)),
            ("any", (READ, EXPORT)),
            ("own", ()),
        ]

    def test_a_gate_counts_wherever_it_is(self) -> None:
        """It may be on the router, where the router is included, or on the application."""
        gate = has_permission(READ)
        on_router = guarded_by(router=AuthenticatedRouter(prefix="", dependencies=[gate]))
        where_included = FastAPI(openapi_url=None)
        where_included.include_router(guarded_by(), dependencies=[gate])
        on_application = FastAPI(openapi_url=None, dependencies=[gate])
        on_application.include_router(guarded_by())

        assert rows_for(on_router) == [("all", (READ,))]
        for app in (where_included, on_application):
            assert route_access(app) == [RouteAccess(method="GET", path=PATH, requires="all", permissions=(READ,))]

    def test_the_paths_are_those_that_a_client_calls(self) -> None:
        """They have the prefixes of routers and mounts, and an application that is mounted twice is listed twice."""
        beside = FastAPI(openapi_url=None)
        beside.include_router(guarded_by(signed_in_only()), prefix="/v1")
        deep = APIRouter()
        deep.mount("/deep", beside)
        app = FastAPI(openapi_url=None)
        app.mount("/one", beside)
        app.include_router(deep, prefix="/two")
        app.mount("/again", app)

        assert [row.path for row in route_access(app)] == ["/one/v1/loans", "/two/deep/v1/loans"]

    def test_a_route_has_a_row_for_each_method(self) -> None:
        """The methods come in the order of the alphabet, without the HEAD that Starlette adds to each GET."""
        router = APIRouter()
        router.api_route(PATH, methods=["POST", "DELETE"])(endpoint)
        router.route(PATH, methods=["GET"])(plain)
        app = FastAPI(openapi_url=None)
        app.include_router(router)

        assert [row.method for row in route_access(app)] == ["DELETE", "POST", "GET"]

    def test_the_routes_of_kwik_say_what_they_ask(self) -> None:
        """No built-in route is undeclared, and only the three that work without a token are public."""
        app = FastAPI(openapi_url=None)
        app.include_router(build_api_router())
        rows = route_access(app)

        assert len({(row.method, row.path) for row in rows}) == len(rows) == BUILT_IN_ROUTES
        assert [row.path for row in rows if row.requires == "public"] == PUBLIC_BUILT_IN_PATHS
        assert [row.path for row in rows if row.requires == "undeclared"] == []


class TestRequireDeclaredAccess:
    """`Kwik(require_declared_access=True)` does not start with a route that asks who is calling and not more."""

    async def test_each_open_route_is_named(self, settings: BaseKwikSettings) -> None:
        """The error has the method and the path of each, in the order of the routes, and no other route."""
        router = APIRouter()
        router.include_router(guarded_by())
        router.include_router(guarded_by(router=ApiKeyRouter(prefix="/keys")))
        router.include_router(guarded_by(signed_in_only(), router=AuthenticatedRouter(prefix="/declared")))
        router.include_router(guarded_by(router=APIRouter(prefix="/public")))
        app = Kwik(settings=settings, api_router=router, require_declared_access=True).app
        prefix = settings.API_V1_STR
        named = f"{UNDECLARED_ERROR}: GET {prefix}{PATH}, GET {prefix}/keys{PATH}. "

        with pytest.raises(TypeError, match=re.escape(named)):
            async with running(app):
                pass

        assert not hasattr(app.state, "settings")

    async def test_the_routes_of_kwik_start(self, settings: BaseKwikSettings) -> None:
        """An application with the built-in routes and declared ones of its own starts."""
        router = build_api_router()
        router.include_router(guarded_by(has_permission(READ)))

        async with running(Kwik(settings=settings, api_router=router, require_declared_access=True).app):
            pass

    async def test_without_it_nothing_is_refused(self, settings: BaseKwikSettings) -> None:
        """An application that does not ask for it starts with an open route, as before."""
        async with running(Kwik(settings=settings, api_router=guarded_by()).app):
            pass


class TestGates:
    """What the two new gates do in a request."""

    async def test_signed_in_only_authenticates_on_any_router(
        self, settings: BaseKwikSettings, admin_user: User
    ) -> None:
        """Also on a plain router, a request without a token is refused, and one of a user passes."""
        app = Kwik(settings=settings, api_router=guarded_by(signed_in_only(), router=APIRouter())).app
        async with running(app), KwikClient(app) as client:
            path = f"{settings.API_V1_STR}{PATH}"
            anonymous = await client.get(path)
            signed_in = await client.get(path, headers=await admin_headers_for(client, admin_user))

        assert (anonymous.status_code, signed_in.status_code) == (HTTPStatus.UNAUTHORIZED, HTTPStatus.OK)

    async def test_declares_access_runs_the_check(self) -> None:
        """What the check raises refuses the request, and what it returns goes to an endpoint that asks for it."""
        app = FastAPI()

        @app.get("/budget")
        async def read_budget(budget: Annotated[int, declares_access(within_budget)]) -> int:
            return budget

        app.get("/refused", dependencies=[declares_access(refuse_everyone)])(endpoint)

        async with KwikClient(app) as client:
            assert (await client.get("/budget")).json() == BUDGET
            with pytest.raises(AccessDeniedError):
                await client.get("/refused")

    async def test_an_override_replaces_a_declared_check(self) -> None:
        """`app.dependency_overrides` finds the check by its own function, as with `Depends`."""
        app = FastAPI()
        app.get(PATH, dependencies=[declares_access(refuse_everyone)])(endpoint)
        app.dependency_overrides[refuse_everyone] = within_budget

        async with KwikClient(app) as client:
            assert (await client.get(PATH)).status_code == HTTPStatus.OK
