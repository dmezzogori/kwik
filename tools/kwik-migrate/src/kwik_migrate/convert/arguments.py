"""The arguments of a call, and of the calls that a thread or an executor makes of a function that it is given."""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.brackets import NO_SPACE, primary

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    Resolve = Callable[[libcst.BaseExpression], str | None]
    """Returns the qualified name of what an expression stands for."""


def argument(call: libcst.Call, position: int | None, *keywords: str) -> libcst.BaseExpression | None:
    """Return the argument of a call at ``position`` or with one of ``keywords``, if it is certain which one it is."""
    for index, arg in enumerate(call.args):
        if arg.star == "*":
            position = None  # what follows may be anywhere
        elif not arg.star and (index == position if arg.keyword is None else arg.keyword.value in keywords):
            return arg.value
    return None


def call_in_thread(call: libcst.Call, resolve: Resolve) -> libcst.Call | None:
    """
    Return the call that a thread makes, None when ``call`` starts none or does not show what the thread runs.

    It has the arguments of ``partial``, when the function is in one, with those of ``call``.
    """
    given = argument(call, 0, "func") if resolve(call.func) in names.THREAD_OFFLOADS else None
    if given is None:
        return None
    return _call_of(given, [arg for arg in call.args if arg.value is not given], resolve)


def call_in_executor(call: libcst.Call, resolve: Resolve) -> libcst.Call | None:
    """Return the call that an executor makes of the function it is given, as in ``pool.submit(session.commit)``."""
    method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    place = names.PASSED_ARGUMENTS[method] if method in names.THREAD_CONSUMER_METHODS else None
    given = None if place is None else argument(call, place)
    return None if given is None else _call_of(given, call.args[place + 1 :], resolve)


def call_in_started_thread(call: libcst.Call, resolve: Resolve) -> libcst.Call | None:
    """Return the call that a ``Thread`` or ``Timer`` makes of its function, with the arguments that are written out."""
    name = resolve(call.func) or ""
    place = names.STARTED_THREADS.get(name)
    given = None if place is None else argument(call, place, "target", "function")
    if place is None or given is None:
        return None
    first = place + 1 if name.endswith("Timer") else place + 2  # a ``Thread`` has a name in between
    match argument(call, first, "args"):
        case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
            args = [
                libcst.Arg(one.value, star="*" if isinstance(one, libcst.StarredElement) else "") for one in elements
            ]
        case _:
            args = []
    named = argument(call, first + 1, "kwargs")
    for one in named.elements if isinstance(named, libcst.Dict) else ():
        match one:
            case libcst.DictElement(key=libcst.SimpleString(evaluated_value=str() as key), value=value):
                args.append(libcst.Arg(value, keyword=libcst.Name(key)))
    return _call_of(given, args, resolve)


def run_elsewhere(call: libcst.Call, resolve: Resolve) -> libcst.Call | None:
    """Return the call that a thread or an executor makes, None when ``call`` starts none."""
    return call_in_thread(call, resolve) or call_in_executor(call, resolve)


def _call_of(given: libcst.BaseExpression, args: Sequence[libcst.Arg], resolve: Resolve) -> libcst.Call | None:
    """Return the call of a function, which may be in ``partial``, with ``args``."""
    if isinstance(given, libcst.Call) and resolve(given.func) == names.PARTIAL:
        function = argument(given, 0)
        if function is None:
            return None
        return libcst.Call(function, joined_arguments([arg for arg in given.args if arg.value is not function], args))
    return libcst.Call(given, args)


def keeps_order(call: libcst.Call, resolve: Resolve) -> bool:
    """
    Tell whether the call that a thread makes evaluates its arguments in the same order when it is written out.

    That matters for those that call something: a named argument of ``partial`` comes after what is given later.
    """
    given = argument(call, 0, "func")
    if not isinstance(given, libcst.Call) or resolve(given.func) != names.PARTIAL:
        return True
    bound, late = given.args[1:], [arg for arg in call.args if arg.value is not given]
    before = [arg for arg in (*bound, *late) if m.findall(arg, m.Call() | m.NamedExpr())]
    after = [arg for arg in joined_arguments(bound, late) if arg in before]
    return len(before) == len(after) and all(one is other for one, other in zip(before, after, strict=True))


def joined_arguments(bound: Sequence[libcst.Arg], given: Sequence[libcst.Arg]) -> list[libcst.Arg]:
    """
    Return the arguments of the call that ``partial`` makes of those it has and those it is ``given``.

    What it has comes first, but for the named arguments, which come last and which it is given again.
    """
    again = {arg.keyword.value for arg in given if arg.keyword is not None}
    args = [*(arg for arg in bound if arg.keyword is None or arg.keyword.value not in again), *given]
    return sorted(args, key=lambda arg: arg.keyword is not None or arg.star == "**")


def direct_call(original: libcst.Call, updated: libcst.Call, extra: frozenset[str]) -> libcst.Call:
    """Return the call that the thread makes of its function, without the arguments ``extra``, which are for it."""
    given = argument(original, 0, "func")
    place = _place_of(original, given)
    function, bound = updated.args[place].value, []
    late = [arg for other, arg in enumerate(updated.args) if other != place and keyword_of(arg) not in extra]
    if isinstance(given, libcst.Call) and isinstance(function, libcst.Call):  # of ``partial``
        place = _place_of(given, argument(given, 0))
        bound = [arg for other, arg in enumerate(function.args) if other != place]
        function = function.args[place].value
    args = _on_one_line(joined_arguments(bound, late))
    return updated.with_changes(func=primary(function), args=args, whitespace_before_args=NO_SPACE)


def _place_of(call: libcst.Call, value: libcst.BaseExpression | None) -> int:
    return next(place for place, arg in enumerate(call.args) if arg.value is value)


def keyword_of(arg: libcst.Arg) -> str | None:
    """Return the name of the parameter that an argument is given to, if the call says it."""
    return None if arg.keyword is None else arg.keyword.value


def _on_one_line(args: Sequence[libcst.Arg]) -> list[libcst.Arg]:
    """Return arguments that come from several calls on one line."""
    comma = libcst.Comma(whitespace_after=libcst.SimpleWhitespace(" "))
    plain = [arg.with_changes(comma=comma, whitespace_after_arg=NO_SPACE) for arg in args]
    return [*plain[:-1], *(arg.with_changes(comma=libcst.MaybeSentinel.DEFAULT) for arg in plain[-1:])]
