"""
What a class says with the types in its brackets, as `class AppUsers(CRUDUsers[User])`.

A class may name them itself, or leave some of them to a class that is derived from it. What nobody names is what a
type checker takes for it too: the default of the parameter, or else its bound.
"""

from types import get_original_bases
from typing import TYPE_CHECKING, Annotated, Any, TypeAliasType, TypeVar, get_args, get_origin

from sqlalchemy import inspect

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["resolved", "types_for", "types_given_to"]


def _filled_in(annotation: Any, known: dict[Any, Any]) -> Any:  # noqa: ANN401 - whatever stands in brackets
    """Return `annotation` with the types that are known in place of its parameters, also of those further inside."""
    if isinstance(annotation, TypeVar):
        return known.get(annotation, annotation)
    parameters = getattr(annotation, "__parameters__", ()) if get_args(annotation) else ()
    return annotation[tuple(known.get(each, each) for each in parameters)] if parameters else annotation


def _is_from(generic: type, annotation: object) -> bool:
    """Return whether this is `generic` or a class that is derived from it, with types in brackets or without."""
    origin = get_origin(annotation) or annotation
    return isinstance(origin, type) and issubclass(origin, generic)


def types_given_to(generic: type, annotation: object) -> Iterator[tuple[Any, ...]]:
    """
    Yield what a class, or one with types in brackets, gives the parameters of `generic`, by each way that leads there.

    A parameter that nobody has filled in is there itself, as a `TypeVar`.
    """
    waiting: list[Any] = [annotation] if _is_from(generic, annotation) else []
    for each in waiting:
        origin = get_origin(each) or each
        parameters = getattr(origin, "__parameters__", ())
        given = get_args(each) or parameters
        if origin is generic:
            yield given
        else:
            known = dict(zip(parameters, given, strict=False))
            bases = (base for base in get_original_bases(origin) if _is_from(generic, base))
            waiting.extend(_filled_in(base, known) for base in bases)


def resolved(annotation: Any) -> Any:  # noqa: ANN401 - as above
    """Return what stands behind the name of an alias, behind `Annotated`, or for a parameter that nobody filled in."""
    while True:
        origin = get_origin(annotation)
        if isinstance(annotation, TypeAliasType):
            annotation = annotation.__value__
        elif isinstance(origin, TypeAliasType):
            known = dict(zip(origin.__type_params__, get_args(annotation), strict=False))
            annotation = _filled_in(origin.__value__, known)
        elif origin is Annotated:
            annotation = annotation.__origin__
        elif isinstance(annotation, TypeVar):
            annotation = annotation.__default__ if annotation.has_default() else annotation.__bound__
        else:
            return annotation


def _is_a_model(annotation: object) -> bool:
    """Return whether this is a mapped class, or the columns of one of kwik's tables, for which a class is noted."""
    return hasattr(annotation, "__kwik_table__") or inspect(annotation, raiseerr=False) is not None


def types_for(generic: type, cls: type, *, model_at: int) -> tuple[Any, ...] | None:
    """
    Return what `cls` gives the parameters of `generic`, of which the one at `model_at` is a model, or None.

    A model that is named counts before one that only the default or the bound of a parameter has.
    """
    ways = list(types_given_to(generic, cls))
    for given in ways:
        if not isinstance(given[model_at], TypeVar):
            return given
    for given in ways:
        model = resolved(given[model_at])
        if _is_a_model(model):
            return (*given[:model_at], model, *given[model_at + 1 :])
    return None
