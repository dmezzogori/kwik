"""
The schemas of an application in kwik's built-in routes.

`schemas_to_swap` refuses what a schema may not do, when the router is built and with everything that is wrong with it.
That is the early error: `kwik.crud._values.values_from` is what nothing gets past when a request comes. `with_schemas`
makes a route again with the schemas of the application in the places of kwik's.
"""

from annotationlib import Format, get_annotations
from dataclasses import dataclass, fields, replace
from functools import update_wrapper
from inspect import signature
from types import FunctionType
from typing import TYPE_CHECKING, Annotated, Any, Final, cast, get_args, get_origin

from fastapi.params import Depends
from pydantic import AliasChoices, AliasPath, BaseModel
from sqlalchemy import inspect
from sqlalchemy.ext.hybrid import hybrid_property

from kwik.crud import crud_permissions, crud_roles, crud_users
from kwik.crud._values import names_of, names_of_the_hash
from kwik.schemas import (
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

from .endpoints.users import _get_update_schema

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from fastapi.routing import APIRoute
    from pydantic.fields import FieldInfo

    from kwik.crud._values import Names
    from kwik.models import Base

__all__ = ["PermissionSchemas", "RoleSchemas", "UserSchemas", "schemas_to_swap", "with_schemas"]


@dataclass(frozen=True, kw_only=True)
class UserSchemas:
    """
    The schemas of users in kwik's routes, for `build_api_router`. Each is derived from kwik's of its place, or is it.

    A field of one that writes is a column of your ``User``. What an account may change about itself is in
    ``self_update``, and each field of that in ``update`` too, with which an administrator changes any account.
    """

    registration: type[UserRegistration] = UserRegistration
    update: type[UserProfileUpdate] = UserProfileUpdate
    self_update: type[UserSelfUpdate] = UserSelfUpdate
    profile: type[UserProfile] = UserProfile


@dataclass(frozen=True, kw_only=True)
class RoleSchemas:
    """
    The schemas of roles in kwik's routes, for `build_api_router`. Each is derived from kwik's of its place, or is it.

    Whoever sets or changes a column of yours needs `role_update` together with `permission_update`.
    """

    definition: type[RoleDefinition] = RoleDefinition
    update: type[RoleUpdate] = RoleUpdate
    profile: type[RoleProfile] = RoleProfile


@dataclass(frozen=True, kw_only=True)
class PermissionSchemas:
    """
    The schemas of permissions in kwik's routes, for `build_api_router`, as `RoleSchemas` has those of roles.

    Whoever sets or changes a column of yours needs `role_update` together with `permission_update` here too.
    """

    definition: type[PermissionDefinition] = PermissionDefinition
    update: type[PermissionUpdate] = PermissionUpdate
    profile: type[PermissionProfile] = PermissionProfile


type _Schemas = UserSchemas | RoleSchemas | PermissionSchemas

# The one place whose schema is for an answer, and writes nothing.
_PROFILE: Final = "profile"
# The fields that kwik reads itself, by the place of their schema. They need no column.
_READ_BY_KWIK: Final = {"registration": {"password"}, "self_update": {"current_password"}}


def _by_place(schemas: _Schemas) -> dict[str, tuple[type[BaseModel], type[BaseModel]]]:
    """Return kwik's schema of each place, and the one that the application has given for it."""
    return {
        field.name: (cast("type[BaseModel]", field.default), getattr(schemas, field.name)) for field in fields(schemas)
    }


def _refuse_other_classes(schemas: _Schemas) -> None:
    """
    Refuse what is not derived from kwik's schema of its place.

    Raises:
        TypeError: With each of them

    """
    wrong = []
    for place, (kwiks, given) in _by_place(schemas).items():
        base = f"kwik.schemas.{kwiks.__name__}"
        if not isinstance(given, type):
            wrong.append(f"{place} is an object of {type(given).__name__}, and not a class derived from {base}")
        elif not issubclass(given, kwiks):
            wrong.append(f"{place}={given.__name__} is not derived from {base}")
    if wrong:
        msg = f"{type(schemas).__name__} takes classes that are derived from kwik's: {'; '.join(wrong)}"
        raise TypeError(msg)


def _wrong_fields(declared: set[str], model: type[Base], names: Names) -> Iterator[str]:
    """Say of each name that is no column of `model`, or none that a schema may write, what it is and what to write."""
    mapper = inspect(model)
    for name in sorted(declared - names.writable):
        if name in names.refused:
            yield (
                f"{name!r} is for the server alone: leave it out, and hand what the server decides to "
                "create_from_values or update_from_values"
            )
        elif name in names.indirect:
            yield f"{name!r} is {names.indirect[name]}: declare the column by the name of its attribute"
        elif name in mapper.relationships:
            yield f"{name!r} is a relationship of {model.__name__}: declare the column with its foreign key"
        elif name in mapper.synonyms or isinstance(mapper.all_orm_descriptors.get(name), hybrid_property):
            what = "a synonym" if name in mapper.synonyms else "a hybrid property"
            yield f"{name!r} is {what} that writes no column: leave it out"
        else:
            yield f"{name!r} is no column of {model.__name__}: leave it out, or add the column"


def _wrong_in_the_dump(schema: type[BaseModel]) -> Iterator[str]:
    """Say what gives a dump of `schema` a name that is none of its fields, and what to write."""
    for name, field in schema.model_fields.items():
        alias = field.serialization_alias
        if alias not in {None, name}:
            yield (
                f"{name!r} has the serialization alias {alias!r}: for the name that a client sends write "
                f"validation_alias={alias!r}, or an AliasGenerator with a validation_alias alone"
            )
    for name in schema.model_computed_fields:
        yield f"{name!r} is a computed field, which nobody sends: leave it out, or compute it in the profile"
    for name in schema.__pydantic_decorators__.model_serializers:
        yield f"the model_serializer {name!r} may write any name: use a field_serializer"
    if schema.model_config.get("extra") == "allow":
        yield "extra='allow' takes what nobody has declared: write extra='ignore' or extra='forbid'"


def _wrong_about_users(schemas: UserSchemas, place: str, columns: set[str], names: Names) -> Iterator[str]:
    """Say what is wrong with a schema of users only. `columns` are those that it declares."""
    if place == "self_update":
        if "is_active" in columns:
            yield "'is_active' is for an administrator: leave it out, since no account switches itself on or off"
        for name in sorted(columns - set(schemas.update.model_fields)):
            yield f"{name!r} is no field of {schemas.update.__name__}: declare it in the schema for update too"
    # The guard against privilege escalation reads `permission_names` before and after a write.
    added = columns & names.added
    replaced = not crud_users._is_kwiks_own("has_permissions")  # noqa: SLF001 - kwik's own
    if added and replaced and crud_users._is_kwiks_own("permission_names"):  # noqa: SLF001 - as above
        yield (
            f"{', '.join(map(repr, sorted(added)))} may decide about permissions, and "
            f"{crud_users.__class__.__name__} replaces has_permissions, "
            "which does not say what somebody holds: override permission_names in its place"
        )


def _keys_of(name: str, field: FieldInfo) -> set[str]:
    """Return the names of the attributes that a field of a profile may be read from."""
    given = field.validation_alias
    keys = given.choices if isinstance(given, AliasChoices) else [given or name]
    return {name, *(str(key.path[0] if isinstance(key, AliasPath) else key) for key in keys)}


def _refuse_what_shows_the_hash(schemas: _Schemas, model: type[Base]) -> None:
    """
    Refuse a profile with the hash of a password, under whatever name `model` has it.

    Raises:
        ValueError: With each of its fields that would show it

    """
    _, profile = _by_place(schemas)[_PROFILE]
    hidden = names_of_the_hash(model)
    shown = [name for name, field in profile.model_fields.items() if hidden & _keys_of(name, field)]
    if shown:
        msg = (
            f"{type(schemas).__name__}: {_PROFILE}={profile.__name__} would show {', '.join(map(repr, shown))} of "
            f"{model.__name__}, the hash of a password, which no answer has: leave it out"
        )
        raise ValueError(msg)


def _refuse_what_writes_too_much(schemas: _Schemas, model: type[Base]) -> None:
    """
    Refuse the first schema that could write something else than the columns of `model` that it declares.

    Raises:
        ValueError: With all that is wrong with it

    """
    names = names_of(model)
    for place, (_, schema) in _by_place(schemas).items():
        if place == _PROFILE:
            continue
        declared = set(schema.model_fields) - _READ_BY_KWIK.get(place, set())
        wrong = [*_wrong_fields(declared, model, names), *_wrong_in_the_dump(schema)]
        if isinstance(schemas, UserSchemas):
            wrong += _wrong_about_users(schemas, place, declared & names.writable, names)
        if wrong:
            msg = (
                f"{type(schemas).__name__}: {place}={schema.__name__} cannot write to {model.__name__}: "
                f"{'; '.join(wrong)}"
            )
            raise ValueError(msg)


def schemas_to_swap(
    user_schemas: UserSchemas | None, role_schemas: RoleSchemas | None, permission_schemas: PermissionSchemas | None
) -> dict[type[BaseModel], type[BaseModel]] | None:
    """
    Return each schema of kwik with the one to put in its place, or None when the application has given none.

    Raises:
        TypeError: If an argument is of another class, or if a schema is not derived from kwik's of its place
        ValueError: If a schema that writes could write something else than the columns that it declares, or if a
            profile shows the hash of a password

    """
    swap: dict[type[BaseModel], type[BaseModel]] = {}
    for name, schemas, kind, crud in (
        ("user_schemas", user_schemas, UserSchemas, crud_users),
        ("role_schemas", role_schemas, RoleSchemas, crud_roles),
        ("permission_schemas", permission_schemas, PermissionSchemas, crud_permissions),
    ):
        if schemas is None:
            continue
        if not isinstance(schemas, kind):
            got = (
                f"the class {schemas.__name__}"
                if isinstance(schemas, type)
                else f"an object of {type(schemas).__name__}"
            )
            msg = f"{name} takes {kind.__name__}(...), and got {got}"
            raise TypeError(msg)
        _refuse_other_classes(schemas)
        _refuse_what_writes_too_much(schemas, crud.model)
        _refuse_what_shows_the_hash(schemas, crud.model)
        swap |= dict(_by_place(schemas).values())
    return swap or None


def _swapped(annotation: Any, swap: Mapping[type[BaseModel], type[BaseModel]]) -> Any:  # noqa: ANN401 - any annotation
    """
    Return an annotation or a response model with the schemas of `swap` in it, also in a list or a `Paginated`.

    One without any is returned itself.
    """
    if isinstance(annotation, type) and annotation in swap:
        return swap[annotation]
    if get_origin(annotation) is Annotated:
        what, *further = get_args(annotation)
        made = [_swapped_dependency(each, swap) for each in further]
        return annotation if _are_the_same(made, further) else Annotated[what, *made]
    origin: Any
    if get_origin(annotation) is list:
        origin, arguments = list, get_args(annotation)
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        # Of a class like `Paginated[UserProfile]`; those without brackets have no arguments.
        generic = annotation.__pydantic_generic_metadata__
        origin, arguments = generic["origin"], generic["args"]
    else:
        return annotation
    swapped = tuple(_swapped(each, swap) for each in arguments)
    return annotation if _are_the_same(swapped, arguments) else origin[swapped]


def _are_the_same(ones: Sequence[object], others: Sequence[object]) -> bool:
    """Return whether the items of two sequences of one length are the same objects."""
    return all(one is other for one, other in zip(ones, others, strict=True))


def _swapped_dependency(metadata: object, swap: Mapping[type[BaseModel], type[BaseModel]]) -> object:
    """Return the dependency by which `update_myself` gets the schema for an update, with the one of this router."""
    schema = swap.get(UserProfileUpdate, UserProfileUpdate)
    if (
        schema is UserProfileUpdate
        or not isinstance(metadata, Depends)
        or metadata.dependency is not _get_update_schema
    ):
        return metadata

    async def _get_update_schema_of_router() -> type[BaseModel]:
        return schema

    return replace(metadata, dependency=_get_update_schema_of_router)


def _with_annotations(
    endpoint: Callable[..., Any], swap: Mapping[type[BaseModel], type[BaseModel]]
) -> Callable[..., Any]:
    """
    Return a copy of an endpoint function whose annotations have the schemas of `swap`, or the function when none has.

    The copy has the classes themselves as annotations. The function stays as it is, for applications that call it.
    """
    # What kwik imports for a type checker only, as the class that an endpoint returns, stays a `ForwardRef`.
    before = get_annotations(endpoint, format=Format.FORWARDREF)
    after = {name: _swapped(annotation, swap) for name, annotation in before.items()}
    if _are_the_same([*after.values()], [*before.values()]):
        return endpoint
    own = cast("FunctionType", endpoint)
    made = FunctionType(own.__code__, own.__globals__, own.__name__, own.__defaults__, own.__closure__)
    update_wrapper(made, endpoint, assigned=("__module__", "__qualname__", "__doc__", "__type_params__"))
    # `inspect.signature` would follow it to the annotations of kwik's function.
    del vars(made)["__wrapped__"]
    made.__kwdefaults__ = own.__kwdefaults__
    made.__annotations__ = after
    return made


def with_schemas(route: APIRoute, swap: Mapping[type[BaseModel], type[BaseModel]]) -> APIRoute:
    """
    Return `route` made again with the schemas of `swap`, and everything else as it is.

    FastAPI keeps each argument of a route as an attribute of the same name. One of a later version that it does not
    keep in this way is an `AttributeError` here, and not a route that lacks something.
    """
    kind = type(route)
    given = {name: getattr(route, name) for name in list(signature(kind.__init__).parameters)[1:]}
    given["endpoint"] = _with_annotations(route.endpoint, swap)
    given["response_model"] = _swapped(route.response_model, swap)
    return kind(**given)
