"""
What the endpoints do with an update that a client has sent, before they hand it to a CRUD class.

They decide by what would be written, which is what `values_from` gives, and not by the attributes of the schema: one of
an application may take a field under another name, or write it in another way than it was sent.
"""

from copy import copy
from typing import TYPE_CHECKING, Final

from sqlalchemy import inspect

from kwik._access import administers_access
from kwik.crud._values import names_of, values_from
from kwik.exceptions import AccessDeniedError

from ._lookups import options_to_look_up

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from pydantic import BaseModel

    from kwik.crud import UserCtx
    from kwik.models import Base
    from kwik.schemas import UserProfileUpdate, UserSelfUpdate

__all__ = [
    "changes_of_oneself",
    "is_stored",
    "options_to_compare",
    "refuse_own_columns",
    "switched_to",
    "without_name",
    "without_unchanged_columns",
]

# The field of a self update that `update_myself` reads, and nobody writes.
_PASSWORD: Final = "current_password"  # noqa: S105 - the name of a field


def _without[Update: BaseModel](update: Update, names: Collection[str]) -> Update:
    """Return `update` as if nobody had set the fields `names`, without a validation."""
    kept = copy(update)
    for name in names:
        kept.model_fields_set.discard(name)
        field = type(update).model_fields[name]
        if field.is_required():
            del vars(kept)[name]
        else:
            vars(kept)[name] = field.get_default(call_default_factory=True, validated_data=vars(kept))
    return kept


def without_name[Update: BaseModel](update: Update) -> Update:
    """
    Return `update` without its ``name``, so that the stored one stays as it is.

    The schemas strip the name of a role or a permission and put it in lower case, on the way in and on the way out,
    while a row may have been written with another spelling. An update that sends back the name that it was shown does
    not change it.
    """
    return _without(update, ("name",))


def _refuse_lost_fields(user_in: UserSelfUpdate, update_schema: type[UserProfileUpdate]) -> None:
    """
    Refuse a self update that `build_api_router` refuses too, for a route of an application that hands one on.

    Raises:
        TypeError: If it declares ``is_active``, or a field that `update_schema` does not have

    """
    declared = type(user_in).model_fields.keys() - {_PASSWORD}
    name = type(user_in).__name__
    if "is_active" in declared:
        msg = f"{name} declares 'is_active', and no account switches itself on or off: leave it out of the schema"
        raise TypeError(msg)
    if lost := sorted(declared - update_schema.model_fields.keys()):
        msg = (
            f"{name} declares {', '.join(map(repr, lost))}, which {update_schema.__name__} does not: give "
            "update_myself your schema for an update that has each of these, as update_schema=AppUpdate"
        )
        raise TypeError(msg)


def changes_of_oneself[Update: UserProfileUpdate](
    user_in: UserSelfUpdate, update_schema: type[Update], model: type[Base]
) -> tuple[Update, dict[str, object]]:
    """
    Return the update for `crud_users` that a self update asks for, and the values that this will write.

    The update has the values that were sent and nothing else, and no validation of its own runs.

    Raises:
        TypeError: If `user_in` declares a field that is not for it, or one that `update_schema` does not have

    """
    _refuse_lost_fields(user_in, update_schema)
    sent = values_from(user_in, model, exclude_unset=True, apart_from={_PASSWORD})
    # As the client has sent them, so that a serializer which both schemas have runs once, in the update.
    changes = _made(update_schema, {name: getattr(user_in, name) for name in sent})
    written = values_from(changes, model, exclude_unset=True)
    if written != sent:
        # A serializer that only the self update has, or another one.
        changes = _made(update_schema, sent)
        written = values_from(changes, model, exclude_unset=True)
    return changes, written


def _made[Update: BaseModel](schema: type[Update], values: dict[str, object]) -> Update:
    """Return an object of `schema` in which the fields of `values` are set, without a validation."""
    # `model_construct` goes by the aliases, and one may be the name of another field. So it does not get the values.
    made = schema.model_construct(_fields_set=set(values))
    vars(made).update(values)
    return made


def switched_to(update: BaseModel, written: Mapping[str, object]) -> bool | None:
    """
    Return whether `update` switches a user or a role on or off, or None when it does neither.

    `written` is what `values_from` gives for it. A serializer may write a 1 or a 0, which are true and false for the
    database too. None switches off, where the column of an application takes it: nothing counts such a role or user as
    active. Anything else that is no `bool`, as a text, Python and a database may read differently.

    Raises:
        TypeError: If there is such a value

    """
    if "is_active" not in written:
        return None
    value = written["is_active"]
    if value not in (True, False, None):  # a 1 and a 0 are equal to the first two
        msg = (
            f"{type(update).__name__} writes a value of type {type(value).__name__} for 'is_active', and not True or "
            "False: look at its serializer"
        )
        raise TypeError(msg)
    return bool(value)


async def refuse_own_columns(sent: Mapping[str, object], *, model: type[Base], context: UserCtx) -> None:
    """
    Refuse to set a column of the application on a role or a permission, unless the caller administers access.

    Such a column may decide about what somebody may do, as a level does when `permission_names` reads it. So it takes
    what a change of the permissions of a role takes.

    Raises:
        AccessDeniedError: If one is among the values that the client has sent, and the caller lacks `role_update` or
            `permission_update`

    """
    given = sent.keys() & names_of(model).added
    if given and not await administers_access(context.user, context):
        raise _needs_both(given)


def _needs_both(names: Collection[str]) -> AccessDeniedError:
    """Return the error for columns of the application that the caller may not set."""
    return AccessDeniedError(detail=f"{', '.join(sorted(names))}: this needs role_update and permission_update")


def is_stored(row: Base, name: str, value: object) -> bool:
    """
    Return whether the column `name` of `row` has this value already.

    Only if it is loaded and Python says so: an error of the comparison, or another answer than a `bool`, is no yes.
    """
    try:
        # A column that is not loaded is not in there, which is an error too. The attribute would try to load it.
        return (inspect(row).dict[name] == value) is True
    except Exception:  # noqa: BLE001 - a type of the application may raise anything
        return False


def options_to_compare(sent: Mapping[str, object], model: type[Base]) -> tuple[()] | None:
    """
    Return the ``options`` for the lookup of the row that an update of a role or a permission is compared with.

    `sent` are the values that the client has sent. They are those of `options_to_look_up`, unless one of the values is
    for a column of the application. The mapping may defer that one, and the `select_options` load it, without which
    `without_unchanged_columns` would take it for changed: then they count.
    """
    return None if sent.keys() & names_of(model).added else options_to_look_up()


async def without_unchanged_columns[Update: BaseModel](
    update: Update, row: Base, *, model: type[Base], context: UserCtx
) -> Update:
    """
    Return `update` of a role or a permission as the caller may make it, for what `refuse_own_columns` is about.

    A form sends back all that it was shown. So a column of the application that has the value of `row` needs nothing
    more, and is taken out: written, it would put the old value back after somebody else has changed it meanwhile. For
    a caller who administers access the update stays as it is.

    Raises:
        AccessDeniedError: If the update changes such a column, and the caller lacks `role_update` or
            `permission_update`

    """
    sent = values_from(update, model, exclude_unset=True)
    given = sent.keys() & names_of(model).added
    if not given or await administers_access(context.user, context):
        return update
    if changed := {name for name in given if not is_stored(row, name, sent[name])}:
        raise _needs_both(changed)
    return _without(update, given)
