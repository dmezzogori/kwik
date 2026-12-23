"""
The functions that a task of Celery passes on together with its session.

What gets both may give one the other, as ``with_retry(put, db, name)`` does. No call in the source says so, so nothing
converts ``put`` because of it. When nothing else does either, it stays sync and gets the async session of the split
task: nothing awaits what it does with it, and what it writes is lost without an error. Such a task is left after all.

A function that is converted, now or by an earlier run, has a finding where it is passed on. That is enough when it says
what calls the function there without awaiting it. When it only says that something may call it, the task is left, in
each run. An ``async def`` function may get both when it awaits what it calls. One that an earlier run made so does not,
and one that asks whether it has got a coroutine takes what stays sync for done. Which functions are converted is only
known at the end, so the analysis starts again when it finds such a task. Each time leaves at least one more, so it
ends.
"""

from __future__ import annotations

from dataclasses import astuple
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.references import RIGHT
from kwik_migrate.convert.runners import values_behind
from kwik_migrate.convert.scopes import LOCALS, parameters_of
from kwik_migrate.convert.sites import TABLES
from kwik_migrate.convert.task_shapes import BY_HAND, Problem, site_of
from kwik_migrate.convert.uses import CallSite, given_to
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

BESIDE = "is not split: it gives `{}` its session and {} in one call, and nothing awaits what that one may do with it"
BESIDE_FIX = (
    "call the function by its name in the task, or make the object there, with what `{}` does around it, as in"
    f" `put(db, name)` for `with_retry(put, db, name)`; then convert again, or {BY_HAND}"
)


def tasks_to_leave(
    facts: Facts, converted: AbstractSet[str], reported: Collection[tuple[CallSite, str]]
) -> dict[str, Problem]:
    """
    Return the tasks that are split and would lose what such a function does, each with the reason to leave it.

    ``converted`` has the functions that become coroutine functions, and ``reported`` the places with an edit to make,
    each with the function that it is about.
    """
    found: dict[str, Problem] = {}
    for site in facts.graph.code.calls:
        task = site.caller.partition(f".{LOCALS}.")[0]
        if task not in facts.split_tasks or task in found or not _has_session(given_to(site.node), site.scope, facts):
            continue
        callees = facts.symbols.definitions_behind(site.node.func, site.scope)
        if not callees and not facts.symbols.classes_named(site.node.func, site.scope):
            continue  # what is not of the project gives a function no session, or the task is left already
        given = _beside(site, callees, facts, converted, reported)
        what = next((one for one, is_certain in given if is_certain or not _await_what_they_have(callees, facts)), None)
        if what is not None:
            callee = libcst.Module([]).code_for_node(site.node.func)
            place = site_of(site.node, site.module, facts.symbols)
            found[task] = Problem("CV042", place, BESIDE.format(callee, what), BESIDE_FIX.format(callee))
    return found


def _has_session(nodes: Iterable[libcst.BaseExpression], scope: Scope, facts: Facts) -> bool:
    """Tell whether one of some expressions gives an async session, or an object with one."""
    origins, type_of = facts.symbols.origins, facts.symbols.type_of
    return any(
        value.state == State.ASYNC
        for node in nodes
        for _, value in origins.sessions_in(origins.value(node, scope), type_of(node, scope))
    )


def _await_what_they_have(callees: Sequence[RawFunction], facts: Facts) -> bool:
    """
    Tell whether ``async def`` functions, with all that they call, await the calls of what they do not know by name.

    That is what a parameter or another variable has, an item, an attribute of the object of a method, or one of another
    object that is given a session: the function that it has may come from the task.
    """
    if not callees or any(raw.node.asynchronous is None for raw in callees):
        return False
    symbols = facts.symbols
    for call, scope in ((call, raw.scope) for raw in _reached(callees, facts) for call in raw.calls):
        func = call.func
        if isinstance(func, libcst.Attribute):
            is_own = isinstance(func.value, libcst.Name) and func.value.value == scope.self_name
            is_given = symbols.resolve(func, scope) is None and _has_session([a.value for a in call.args], scope, facts)
            is_held = (is_own or is_given) and not symbols.definitions_behind(func, scope)
        else:
            is_held = symbols.resolve(func, scope) is None
        if is_held and call not in facts.graph.code.awaited and call not in facts.uses.run_by:
            return False
    return True


def _reached(callees: Sequence[RawFunction], facts: Facts) -> list[RawFunction]:
    """Return some functions with all that they call."""
    reached = nearest({raw.name: raw.name for raw in callees}, facts.called)
    return [raw for name in reached for raw in facts.symbols.definitions_of(name, rebound=True)]


def _asks(callees: Sequence[RawFunction], facts: Facts) -> bool:
    """Tell whether functions, or what they call, ask if they have a coroutine, or a function that gives one."""
    asking, resolve = names.ASKS_FOR_COROUTINE | names.ASKS_FOR_AWAITABLE, facts.symbols.resolve
    return any(resolve(call.func, raw.scope) in asking for raw in _reached(callees, facts) for call in raw.calls)


def _beside(
    call: Site[libcst.Call],
    callees: Sequence[RawFunction],
    facts: Facts,
    converted: AbstractSet[str],
    reported: Collection[tuple[CallSite, str]],
) -> Iterator[tuple[str, bool]]:
    """
    Yield what a call is given that may use a session and has no finding: functions, lambdas and classes.

    They may also be in a list, or in the object whose method it calls. A task has a session of its own. Each comes with
    whether it is certain that nothing awaits it there, as when the source shows what is done with one function.
    """
    symbols, asks = facts.symbols, _asks(callees, facts)
    passed = _with_items([arg.value for arg in call.node.args], call.scope, symbols)
    given = _with_items(given_to(call.node), call.scope, symbols)
    places = [site_of(node, scope.module, symbols) for node, scope in given]
    for reference in facts.graph.references:
        name, place = reference.function, CallSite(reference.module, *astuple(reference.span))
        if name in facts.tasks or (place, name) in reported or not any(one.has(place) for one in places):
            continue
        known = facts.references.given_to(reference)
        handling = "unknown" if known is None else known.handling
        is_taken_for_done = asks and name not in converted and name not in facts.asynchronous
        if (handling not in RIGHT or is_taken_for_done) and _may_use_session(name, facts):
            yield f"`{name}`", handling != "unknown" or is_taken_for_done
    for node, scope in passed:
        if isinstance(node, libcst.Lambda):
            own = {param.name.value for _, param in parameters_of(node.params)}
            if any(_is_of_session(one.node, own, facts) for one in facts.graph.code.calls if node in one.within):
                yield "a lambda", False
        for cls in symbols.classes_named(node, scope) if isinstance(node, libcst.Name | libcst.Attribute) else ():
            bases = [symbols.classes[one] for one in symbols.order_behind(cls) if one in symbols.classes]
            methods = {f"{base.name}.{name}" for base in bases for name in base.scope.bindings}
            methods -= converted | facts.asynchronous
            if any(_may_use_session(name, facts) for name in sorted(methods & symbols.functions.keys())):
                yield f"`{cls}`", False


def _with_items(
    nodes: Iterable[libcst.BaseExpression], scope: Scope, symbols: SymbolIndex
) -> list[tuple[libcst.BaseExpression, Scope]]:
    """Return some expressions, what the variables among them are assigned, and the items of the tables among all."""
    found = [(node, scope) for node in nodes]
    found += [behind for node, _ in found for behind in values_behind(node, scope, symbols)]
    return found + [(one.value, at) for node, at in found if isinstance(node, TABLES) for one in node.elements]


def _may_use_session(function: str, facts: Facts) -> bool:
    """Tell whether a function, or one that it calls, awaits something on a session that it is given."""
    symbols = facts.symbols
    for name in nearest({function: function}, facts.called):
        info = symbols.functions[name]
        own = {parameter.name for parameter in info.parameters}
        # What an earlier run has converted awaits it already.
        is_awaited = any(use.is_done and use.is_of_session and not use.needs for use in facts.by_holder.get(name, ()))
        if (
            is_awaited
            or facts.uses_given_session(name)
            or any(
                _is_of_session(call, own, facts) and symbols.type_of(call.func.value, info.scope) is None  # type: ignore[attr-defined]
                for call in symbols.raw_functions[info.scope].calls
            )
        ):
            return True
    return False


def _is_of_session(call: libcst.Call, parameters: Collection[str], facts: Facts) -> bool:
    """
    Tell whether a call is that of a method that a session makes a coroutine, on a parameter or an attribute of one.

    Only the name of the method says so. A dictionary has a ``get`` too, but that of a session has two arguments, the
    first of them no text. ``close`` may be that of anything, and stores nothing.
    """
    node = call.func
    if not isinstance(node, libcst.Attribute) or (call.args and isinstance(call.args[0].value, libcst.SimpleString)):
        return False
    if node.attr.value == "close" or (node.attr.value == "get" and len(call.args) == 1):
        return False
    method = facts.symbols.manifest.session_methods.get(("AsyncSession", node.attr.value))
    while isinstance(node, libcst.Attribute):
        node = node.value
    is_given = isinstance(node, libcst.Name) and node.value in parameters
    return is_given and method is not None and (method.awaitable or method.context_manager)
