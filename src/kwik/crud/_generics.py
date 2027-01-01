"""
What a class says with the types in its brackets, as `class AppUsers(CRUDUsers[User])`, and the `model` that follows.

A class may name them itself, or leave some of them to a class that is derived from it. What nobody names is what a
type checker takes for it too: the default of the parameter, or else its bound.
"""

from types import get_original_bases
from typing import TYPE_CHECKING, Annotated, Any, NoDefault, TypeAliasType, TypeVar, TypeVarTuple, get_args, get_origin

from sqlalchemy import inspect

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["ModelAttribute", "resolved", "types_for", "types_given_to"]


def _is_open(annotation: object) -> bool:
    """Return whether there is a parameter in `annotation`, or whether it is one."""
    return isinstance(annotation, TypeVar) or (bool(get_args(annotation)) and bool(annotation.__parameters__))  # type: ignore[attr-defined]


def _filled_in(annotation: Any, known: dict[Any, Any]) -> Any:  # noqa: ANN401 - whatever stands in brackets
    """Return `annotation` with the types that are known in place of its parameters, also of those further inside."""
    if isinstance(annotation, TypeVar):
        return known.get(annotation, annotation)
    if not _is_open(annotation):
        return annotation
    given: list[Any] = []
    for parameter in annotation.__parameters__:
        if isinstance(parameter, TypeVarTuple):
            given.extend(known.get(parameter, parameter))
        else:
            given.append(known.get(parameter, parameter))
    return annotation[tuple(given)]


def _lined_up(annotation: Any, parameters: tuple[Any, ...]) -> dict[Any, Any]:  # noqa: ANN401 - as above
    """
    Return what `annotation` has in its brackets for each of the `parameters` of what stands before them.

    Raises:
        TypeError: If it has too few types, or too many, which Python lets pass for an alias

    """
    given = get_args(annotation)
    for position, parameter in enumerate(parameters):
        if isinstance(parameter, TypeVarTuple):  # It has whatever the others leave, and there is only one.
            end = len(given) - (len(parameters) - position - 1)
            given = (*given[:position], given[position:end], *given[end:])
    # Python fills in the defaults for a class, and not for an alias.
    given = (*given, *(parameter.__default__ for parameter in parameters[len(given) :]))
    if len(given) != len(parameters) or NoDefault in given:
        name = get_origin(annotation).__name__
        msg = f"{annotation!r} does not name every type that {name} needs, or names too many"
        raise TypeError(msg)
    known: dict[Any, Any] = {}
    for parameter, each in zip(parameters, given, strict=True):
        # A default may name a parameter before it: `[First, Second = First]`.
        is_default = _is_open(each) and not isinstance(parameter, TypeVarTuple) and each == parameter.__default__
        known[parameter] = _filled_in(each, known) if is_default else each
    return known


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
        known = _lined_up(each, parameters) if get_args(each) else {}
        if origin is generic:
            yield tuple(known.get(parameter, parameter) for parameter in parameters)
        else:
            bases = (base for base in get_original_bases(origin) if _is_from(generic, base))
            waiting.extend(_filled_in(base, known) for base in bases)


def resolved(annotation: Any) -> Any:  # noqa: ANN401 - as above
    """Return what stands behind the name of an alias, behind `Annotated`, or for a parameter that nobody filled in."""
    while True:
        origin = get_origin(annotation)
        if isinstance(annotation, TypeAliasType):
            annotation = annotation.__value__
        elif isinstance(origin, TypeAliasType):
            annotation = _filled_in(origin.__value__, _lined_up(annotation, origin.__type_params__))
        elif origin is Annotated:
            annotation = annotation.__origin__
        elif isinstance(annotation, TypeVar):
            annotation = annotation.__default__ if annotation.has_default() else annotation.__bound__
        else:
            return annotation


def _is_a_model(annotation: object) -> bool:
    """Return whether this is a mapped class, or the columns of one of kwik's tables, for which a class is noted."""
    return hasattr(annotation, "__kwik_table__") or inspect(annotation, raiseerr=False) is not None


def types_for(generic: type, annotation: Any, *, model_at: int, example: str) -> tuple[Any, ...]:  # noqa: ANN401 - as above
    """
    Return what a class, or one with types in brackets, gives the parameters of `generic`, with a class for the model.

    The model is the one at `model_at`. One that is named counts before one that only the default or the bound of a
    parameter has.

    Raises:
        ValueError: If nobody names a model, or if it is no class. The text ends with the `example`, which says what to
            write.

    """
    ways = list(types_given_to(generic, annotation))
    named = [given for given in ways if not isinstance(given[model_at], TypeVar)]
    for given in named or ways:
        model = resolved(given[model_at])
        if named and not isinstance(model, type):
            owner = annotation if get_args(annotation) else f"{annotation.__module__}.{annotation.__qualname__}"
            msg = (
                f"{owner} names {model!r} as its model, which is no class: write the class itself, not in quotes. "
                f"{example}"
            )
            raise ValueError(msg)
        if named or _is_a_model(model):
            return (*given[:model_at], model, *given[model_at + 1 :])
    raise ValueError(example)


class ModelAttribute:
    """
    The `model` of a CRUD object, which its `__init__` sets.

    `CRUDUsers[Reader]()` makes an object without a class that says `Reader`, and Python puts the brackets on it when
    `__init__` is over. So that object works with another class than a type checker takes it for. Every method that
    reads or writes rows of the model asks for it first, and here such an object is refused.
    """

    def __get__(self, crud: Any, owner: type) -> type:  # noqa: ANN401 - an object with `_model_from`
        """
        Return the model of the object.

        Raises:
            TypeError: If the object was made from brackets that it does not go by

        """
        held = {} if crud is None else vars(crud)
        if "model" not in held:
            msg = f"{owner.__name__!r} has no attribute 'model'"
            raise AttributeError(msg)
        brackets = held.get("__orig_class__")
        if brackets is not None and held.get("_brackets_seen") is not brackets:
            self._refuse_missed(crud, brackets, held["model"])
            held["_brackets_seen"] = brackets
        return held["model"]

    def __set__(self, crud: object, model: type) -> None:
        """Set the model."""
        vars(crud)["model"] = model

    def __delete__(self, crud: object) -> None:
        """Delete the model, as `monkeypatch` may do."""
        del vars(crud)["model"]

    @staticmethod
    def _refuse_missed(crud: Any, brackets: Any, model: type) -> None:  # noqa: ANN401 - as above
        """
        Raise if the brackets say something else than the class does without them.

        An `__init__` may have set another model than both, which is no reason to refuse them. They hold too when they
        name the model that it has set, or when the class says nothing without them.
        """
        cause = None
        named = None
        try:
            named = crud._model_from(brackets)  # noqa: SLF001 - of the class that has this attribute
        except (TypeError, ValueError) as error:
            cause = error
        if named is model:
            return
        try:
            if crud._model_from(type(crud)) is named:  # noqa: SLF001 - as above
                return
        except TypeError, ValueError:
            return
        name = brackets.__origin__.__name__
        inside = ", ".join(getattr(each, "__name__", repr(each)) for each in get_args(brackets))
        msg = (
            f"{brackets!r}() does not go by its brackets, which Python adds when the object is made, and would work "
            f"with {model.__module__}.{model.__qualname__}: write a class statement, "
            f"class App{name.removeprefix('CRUD')}({name}[{inside}]), and make an object of that"
        )
        raise TypeError(msg) from cause
