"""
The routes that `build_api_router` makes again for the schemas of an application, beside kwik's own.

A route is made from its public attributes. So each of these is compared, also one that a later FastAPI adds: whatever
gets lost on the way, as a dependency that refuses a caller, is found here.
"""

import inspect
import json
from annotationlib import Format, get_annotations
from dataclasses import fields, is_dataclass
from types import FunctionType
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from kwik.api import PermissionSchemas, RoleSchemas, UserSchemas, api_router, build_api_router
from kwik.api.endpoints import users
from kwik.dependencies import has_permission
from kwik.schemas import (
    Paginated,
    PermissionDefinition,
    PermissionProfile,
    PermissionUpdate,
    RoleDefinition,
    RoleProfile,
    RoleUpdate,
    UserProfile,
    UserProfileUpdate,
    UserRegistration,
    UserSelfUpdate,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import APIRouter

ROUTE_COUNT = 44
# What FastAPI makes anew for each route. `described` takes it apart.
MADE_ANEW = {"app", "dependant", "body_field", "response_field"}


def described(value: object) -> Any:  # noqa: ANN401, PLR0911 - whatever can be compared, each kind in its way
    """Return what two objects that FastAPI has made from the same arguments have in common, in place of `value`."""
    if isinstance(value, FunctionType):
        # The application of a route is a function in a function, and has what it works with in its closure.
        cells = {name: cell.cell_contents for name, cell in zip(_free(value), value.__closure__ or (), strict=True)}
        return (value.__code__, {name: described(each) for name, each in cells.items()})
    if isinstance(value, type) and issubclass(value, BaseModel):
        return (value.__name__, value.model_json_schema())
    if isinstance(value, FieldInfo):
        return (type(value), repr(value), described(value.annotation))
    if is_dataclass(value) and not isinstance(value, type):
        return (type(value), {field.name: described(getattr(value, field.name)) for field in fields(value)})
    if isinstance(value, list | tuple):
        return [described(each) for each in value]
    if inspect.ismethod(value):
        return (value.__func__, type(value.__self__))
    return value


def _free(function: FunctionType) -> tuple[str, ...]:
    return function.__code__.co_freevars


def public(route: object) -> dict[str, object]:
    """Return the attributes of a route whose names have no underscore in front."""
    return {name: value for name, value in vars(route).items() if not name.startswith("_")}


def document(router: APIRouter) -> str:
    """Return the OpenAPI document of an application with the router, in which the order counts too."""
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return json.dumps(app.openapi())


def pairs(router: APIRouter) -> Iterator[tuple[APIRoute, APIRoute]]:
    """Return each route of kwik with the one of `router` that is in its place."""
    for own, made in zip(api_router.routes, router.routes, strict=True):
        assert isinstance(own, APIRoute)
        assert isinstance(made, APIRoute)
        yield own, made


def same_class(schema: type[BaseModel]) -> type[Any]:
    """Return a class of an application that adds nothing, and says the same in the document."""
    return type(schema.__name__, (schema,), {"__doc__": schema.__doc__, "__module__": __name__})


EMPTY = {
    "user_schemas": UserSchemas(
        registration=same_class(UserRegistration),
        update=same_class(UserProfileUpdate),
        self_update=same_class(UserSelfUpdate),
        profile=same_class(UserProfile),
    ),
    "role_schemas": RoleSchemas(
        definition=same_class(RoleDefinition), update=same_class(RoleUpdate), profile=same_class(RoleProfile)
    ),
    "permission_schemas": PermissionSchemas(
        definition=same_class(PermissionDefinition),
        update=same_class(PermissionUpdate),
        profile=same_class(PermissionProfile),
    ),
}


@pytest.mark.parametrize(
    "given", [{"user_schemas": UserSchemas()}, {"role_schemas": RoleSchemas()}, {"permission_schemas": None}]
)
def test_a_rebuilt_route_is_the_same_route(given: dict[str, Any]) -> None:
    """With kwik's own schemas each public attribute is as it was, and so is the document. Without any, the route is."""
    built = build_api_router(**given)
    compared = 0

    for own, made in pairs(built):
        assert (own is made) is (given == {"permission_schemas": None})
        assert type(own) is type(made)
        before, after = public(own), public(made)
        assert before.keys() == after.keys()
        assert before.keys() >= MADE_ANEW | {"path", "methods", "endpoint", "dependencies", "responses", "status_code"}
        for name, value in before.items():
            if name in MADE_ANEW:
                assert described(after[name]) == described(value), (own.path, name)
            else:
                assert after[name] == value, (own.path, name)
        compared += 1

    assert compared == ROUTE_COUNT
    assert document(built) == document(api_router)


def test_a_route_with_the_schemas_of_an_application_keeps_everything_else() -> None:
    """Also where the function is a copy: its name, its text, its defaults and every dependency."""
    built = build_api_router(**EMPTY)
    copies = set()

    for own, made in pairs(built):
        before, after = public(own), public(made)
        for name in before.keys() - MADE_ANEW - {"endpoint", "response_model"}:
            assert after[name] == before[name], (own.path, name)
        calls = [each.call for each in own.dependant.dependencies]
        calls_after = [each.call for each in made.dependant.dependencies]
        if own.endpoint is users.update_myself:
            assert calls.pop() is not calls_after.pop()
        assert calls_after == calls
        if made.endpoint is own.endpoint:
            continue
        copies.add(own.endpoint.__name__)
        for name in ("__code__", "__defaults__", "__kwdefaults__", "__doc__", "__qualname__", "__module__", "__dict__"):
            assert getattr(made.endpoint, name) == getattr(own.endpoint, name), (own.path, name)

    assert document(built) == document(api_router)
    assert copies == {
        "create_user",
        "update_myself",
        "update_user",
        "create_role",
        "update_role",
        "create_permission",
        "update_permission",
    }


def test_no_schema_of_kwik_is_left_where_the_application_has_one() -> None:
    """In a body, in an answer, and in the answers that are lists or pages, in all four routers."""
    kwiks = {UserRegistration, UserProfileUpdate, UserSelfUpdate, UserProfile}
    kwiks |= {RoleDefinition, RoleUpdate, RoleProfile, PermissionDefinition, PermissionUpdate, PermissionProfile}

    def schemas_of(route: APIRoute) -> set[object]:
        model = route.response_model
        generic = getattr(model, "__pydantic_generic_metadata__", {"args": ()})
        bodies = {each.field_info.annotation for each in route.dependant.body_params}
        return {model, *generic["args"], *getattr(model, "__args__", ()), *bodies} & kwiks

    swapped = {}
    for own, made in pairs(build_api_router(**EMPTY)):
        assert schemas_of(made) == set(), own.path
        if schemas_of(own):
            swapped[(*own.methods, own.path)] = made.response_model
    given = EMPTY["user_schemas"].profile
    assert swapped["POST", "/login/test-token"] is given
    assert swapped["GET", "/roles/{role_id}/users"] == list[given]
    assert swapped["GET", "/users/"] is Paginated[given]


def test_the_functions_of_kwik_stay_as_they_are() -> None:
    """An application calls them from routes of its own. Nothing is kept from one call to the next either."""
    functions = [route.endpoint for route in api_router.routes]
    before = [(get_annotations(each, format=Format.FORWARDREF), dict(vars(each))) for each in functions]

    first, second = build_api_router(**EMPTY), build_api_router(**EMPTY)

    assert [(get_annotations(each, format=Format.FORWARDREF), vars(each)) for each in functions] == before
    assert [route.endpoint for route in build_api_router().routes] == functions
    assert all(one is not other for one, other in zip(first.routes, second.routes, strict=True))


@pytest.mark.parametrize("argument", ["exclude", "only"])
def test_the_routes_can_be_chosen_too(argument: str) -> None:
    """`exclude` and `only` go together with schemas, and a wrong name is the same error."""
    chosen = ("PUT", "/users/me")
    built = build_api_router(**EMPTY, **{argument: {chosen}})
    there = {(method, route.path) for route in built.routes for method in route.methods}

    assert len(built.routes) == (1 if argument == "only" else ROUTE_COUNT - 1)
    assert (chosen in there) is (argument == "only")
    with pytest.raises(ValueError, match="nope"):
        build_api_router(**EMPTY, **{argument: {("PUT", "/nope")}})


def test_a_permission_of_a_route_stays() -> None:
    """A rebuilt route asks for it as before."""
    (route,) = build_api_router(**EMPTY, only={("POST", "/users/")}).routes
    names = [each.call.__qualname__ for each in route.dependant.dependencies]

    assert f"{has_permission.__qualname__}.<locals>.check_permissions" in names
