"""
Whether a call can be one of a function, by its arguments alone.

The parameters are those of kwik 1.x and of the sync session, for which the source that is converted was written:
``data/parameters.toml`` has them.
"""

from __future__ import annotations

import inspect
import tomllib
from functools import cache
from itertools import takewhile
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.inference import Parameter
from kwik_migrate.convert.manifest import PACKAGED_TABLE
from kwik_migrate.convert.scopes import parameters_of

if TYPE_CHECKING:
    from kwik_migrate.convert.symbols import FunctionInfo

KINDS = {
    "positional_only": inspect.Parameter.POSITIONAL_ONLY,
    "positional": inspect.Parameter.POSITIONAL_OR_KEYWORD,
    "var_positional": inspect.Parameter.VAR_POSITIONAL,
    "keyword_only": inspect.Parameter.KEYWORD_ONLY,
    "var_keyword": inspect.Parameter.VAR_KEYWORD,
}
VARIABLE = {"var_positional", "var_keyword"}
ANY = libcst.Name("_")
"""Stands for an argument of which nothing is known."""
NUMBERS = frozenset(
    {
        *("builtins.int", "builtins.float", "builtins.bytes", "decimal.Decimal", "uuid.UUID"),
        *("datetime.date", "datetime.datetime", "datetime.time", "datetime.timedelta"),
    }
)
"""The classes of parameters that are never given a text that is written in place."""

_WRITTEN = tomllib.loads(PACKAGED_TABLE.with_name("parameters.toml").read_text(encoding="utf-8"))
KWIK: dict[str, str] = _WRITTEN["kwik"]
"""The parameters of each function and method of kwik that becomes a coroutine, which the API table does not have."""
SESSION: dict[str, str] = _WRITTEN["session"]
"""Those of each method of a sync session that is a coroutine of ``AsyncSession``."""

LOOKUPS = frozenset({"get", "get_one"})
"""Those that other objects have too, with a default in the place of the key."""
EMPTY = frozenset({"dict", "frozenset", "list", "set", "tuple"})
"""What makes an empty container when it is called without arguments."""


@cache
def read(parameters: str) -> tuple[Parameter, ...]:
    """Return the parameters written as in a ``def``."""
    function = libcst.ensure_type(libcst.parse_statement(f"def _({parameters}): ..."), libcst.FunctionDef)
    return tuple(
        Parameter(param.name.value, kind, None, None, has_default=param.default is not None)
        for kind, param in parameters_of(function.params)
    )


def of_kwik(name: str) -> tuple[Parameter, ...] | None:
    """Return the parameters of a coroutine of kwik, None when they are not known."""
    return read(KWIK[name]) if name in KWIK else None


def of_session(method: str) -> tuple[Parameter, ...] | None:
    """Return the parameters of a method of a sync session that becomes a coroutine, None for any other method."""
    return read(SESSION[method]) if method in SESSION else None


def of_function(info: FunctionInfo) -> tuple[Parameter, ...]:
    """Return the parameters of a function of the project, without the object that a call of a method passes."""
    is_passed = info.scope.self_name is not None
    return info.parameters[1:] if is_passed else info.parameters


@cache
def _signature(parameters: tuple[Parameter, ...]) -> inspect.Signature:
    return inspect.Signature([inspect.Parameter(one.name, KINDS[one.kind]) for one in parameters])


def fits(call: libcst.Call, parameters: tuple[Parameter, ...]) -> bool:
    """
    Tell whether Python can bind the arguments of a call; those that are unpacked may be any.

    A text that is written in place is no number.
    """
    named = {arg.keyword.value: arg.value for arg in call.args if arg.keyword is not None}
    before = list(takewhile(lambda arg: arg.star != "*", call.args))
    stars = {arg.star for arg in call.args}
    for count in range(len(parameters) + 1 if "*" in stars else 1):  # how many ``*x`` has
        after = [ANY] * count + [arg.value for arg in call.args[len(before) :] if arg.keyword is None and not arg.star]
        given = [arg.value for arg in before if arg.keyword is None and not arg.star]
        try:
            bound = _signature(parameters).bind_partial(*given, *after, **named).arguments
        except TypeError:
            continue
        rest = {one.kind for one in parameters if one.name not in bound and not one.has_default} - VARIABLE
        is_whole = not rest or ("**" in stars and "positional_only" not in rest)
        if is_whole and not any(one.annotation in NUMBERS and is_text(bound.get(one.name)) for one in parameters):
            return True
    return False


def is_text(node: object) -> bool:
    """Tell whether an expression is a text that is written in place."""
    return isinstance(node, libcst.BaseString)


def is_default(node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is a constant or an empty container: what a lookup gives when it finds nothing."""
    match node:
        case libcst.Name(value="None" | "True" | "False") | libcst.BaseNumber() | libcst.BaseString():
            return True
        case libcst.Ellipsis() | libcst.Dict(elements=[]):
            return True
        case libcst.UnaryOperation(expression=inner):
            return is_default(inner)
        case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
            return all(is_default(element.value) for element in elements)
        case libcst.Call(func=libcst.Name(value=name), args=args):  # also ``float("inf")``
            return all(is_text(arg.value) for arg in args) if name == "float" else name in EMPTY and not args
    return False
