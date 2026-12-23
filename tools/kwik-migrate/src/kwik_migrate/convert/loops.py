"""
The ways in which sync code runs a coroutine to its end, which fail where an event loop runs already.

A function that is converted awaits the coroutine in the place of such a call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.arguments import argument, direct_call, keeps_order
from kwik_migrate.convert.brackets import primary
from kwik_migrate.convert.scopes import Assigned, Entered

if TYPE_CHECKING:
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex

RUNNER_RUN = "asyncio.Runner.run"
KEPT_RUNNER = "asyncio.Runner"
"""Stands for the ``run`` of a runner that a variable has, or ``with`` enters: it cannot be left out by itself."""
THREADSAFE = "asyncio.run_coroutine_threadsafe"
CALL_FUNCTIONS = frozenset({"anyio.run", "anyio.from_thread.run"})
"""Those that are given a function, with its arguments."""
FOR_THE_LOOP = frozenset({"backend", "backend_options"})
"""The arguments of these that are not for the function."""
TO_SYNC = "asgiref.sync.async_to_sync"


def started_loop(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> str | None:
    """Return what a call runs a coroutine with, None for any other call; a variable may have what it is called on."""
    func, name = call.func, symbols.resolve(call.func, scope)
    if name in {names.ASYNCIO_RUN, *CALL_FUNCTIONS}:
        return name
    if TO_SYNC in _made_by(func, scope, symbols):
        return TO_SYNC
    match func:
        case libcst.Attribute(value=future, attr=libcst.Name(value="result")):
            return THREADSAFE if THREADSAFE in _made_by(future, scope, symbols) else None
        case libcst.Attribute(value=holder, attr=libcst.Name(value="run")):
            is_kept = not isinstance(holder, libcst.Call)
            return (KEPT_RUNNER if is_kept else RUNNER_RUN) if KEPT_RUNNER in _made_by(holder, scope, symbols) else None
        case libcst.Attribute(attr=libcst.Name(value=names.RUN_UNTIL_COMPLETE)):
            return None if symbols.definitions_behind(func, scope) else names.RUN_UNTIL_COMPLETE
    return None


def _made_by(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> set[str | None]:
    """Return the names of what is called to make an object: by the expression, or for the variable that it is."""
    if isinstance(node, libcst.Call):
        return {symbols.resolve(node.func, scope)}
    if not isinstance(node, libcst.Name):
        return set()
    _, bindings = symbols.possible_bindings(node.value, scope)
    made = [
        (binding.context if isinstance(binding, Entered) else binding.value, binding.scope)
        for binding in bindings
        if isinstance(binding, Entered | Assigned)
    ]
    return {symbols.resolve(value.func, at) for value, at in made if isinstance(value, libcst.Call)}


def in_its_place(
    original: libcst.Call, updated: libcst.Call, scope: Scope, symbols: SymbolIndex
) -> libcst.BaseExpression | None:
    """
    Return what a converted function awaits in the place of such a call, as a part of ``updated``.

    It is None when the call does not show the coroutine, or when more than the call would have to change.
    """
    name = started_loop(original, scope, symbols)
    if name in CALL_FUNCTIONS:
        given = argument(original, 0, "func")
        if isinstance(given, libcst.Call):  # of ``partial``, or of what makes the function, which nothing shows
            given = argument(given, 0) if symbols.resolve(given.func, scope) == names.PARTIAL else None
        is_shown = given is not None and keeps_order(original, lambda node: symbols.resolve(node, scope))
        return direct_call(original, updated, FOR_THE_LOOP) if is_shown else None
    if name == TO_SYNC:
        is_shown = isinstance(original.func, libcst.Call)
        return _with_argument(original.func, updated.func, updated) if is_shown else None
    if name == THREADSAFE:
        inner, changed = original.func.value, updated.func.value  # type: ignore[attr-defined]
        return _argument_of(inner, changed) if isinstance(inner, libcst.Call) and not original.args else None
    if name == KEPT_RUNNER:
        return None  # the runner itself fails when it is closed
    return _argument_of(original, updated)


def _argument_of(original: libcst.Call, updated: libcst.Call) -> libcst.BaseExpression | None:
    """Return the coroutine that is given to a call."""
    given = argument(original, 0, *names.COROUTINE_ARGUMENTS)
    return next((new.value for arg, new in zip(original.args, updated.args, strict=True) if arg.value is given), None)


def _with_argument(original: libcst.Call, updated: libcst.Call, call: libcst.Call) -> libcst.Call | None:
    """Return the ``call`` that is made of the result of another one, as a call of what that one is given."""
    given = argument(original, 0, "awaitable")
    found = [new.value for arg, new in zip(original.args, updated.args, strict=True) if arg.value is given]
    return call.with_changes(func=primary(found[0])) if found else None
