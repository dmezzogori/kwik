"""
The functions that a task of Celery passes on together with its session.

What gets both may give one the other, as ``with_retry(put, db, name)`` does. No call in the source says so, so nothing
converts ``put`` because of it. When nothing else does either, it stays sync and gets the async session of the split
task: nothing awaits what it does with it, and what it writes is lost without an error. Such a task is left after all.

A function that is converted has a finding where it is passed on, and a call of an ``async def`` function is taken as
it is. Which functions are converted is only known at the end, so the analysis starts again when it finds such a task.
Each time leaves at least one more, so it ends.
"""

from __future__ import annotations

from dataclasses import astuple
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.runners import values_behind
from kwik_migrate.convert.scopes import LOCALS, parameters_of
from kwik_migrate.convert.sites import TABLES
from kwik_migrate.convert.task_shapes import BY_HAND, Problem, site_of
from kwik_migrate.convert.uses import CallSite, given_to
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import Scope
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

    ``converted`` has the functions that become coroutine functions, and ``reported`` the places with a finding, each
    with the function that it is about.
    """
    found: dict[str, Problem] = {}
    for site in facts.graph.code.calls:
        task = site.caller.partition(f".{LOCALS}.")[0]
        if task not in facts.split_tasks or task in found or not _has_session(site, facts):
            continue
        callees = facts.symbols.definitions_behind(site.node.func, site.scope)
        is_plain = any(raw.node.asynchronous is None for raw in callees)
        if not is_plain and not facts.symbols.classes_named(site.node.func, site.scope):
            continue  # what is not of the project gives a function no session, or the task is left already
        what = next(_beside(site, facts, converted, reported), None)
        if what is not None:
            callee = libcst.Module([]).code_for_node(site.node.func)
            place = site_of(site.node, site.module, facts.symbols)
            found[task] = Problem("CV042", place, BESIDE.format(callee, what), BESIDE_FIX.format(callee))
    return found


def _has_session(call: Site[libcst.Call], facts: Facts) -> bool:
    """Tell whether a call passes an async session, or an object with one, or is made on such an object."""
    origins, type_of = facts.symbols.origins, facts.symbols.type_of
    return any(
        value.state == State.ASYNC
        for node in given_to(call.node)
        for _, value in origins.sessions_in(origins.value(node, call.scope), type_of(node, call.scope))
    )


def _beside(
    call: Site[libcst.Call], facts: Facts, converted: AbstractSet[str], reported: Collection[tuple[CallSite, str]]
) -> Iterator[str]:
    """
    Yield what a call is given that may use a session and has no finding: functions, lambdas and classes.

    They may also be in a list, or in the object whose method it calls. A task has a session of its own.
    """
    symbols = facts.symbols
    passed = _with_items([arg.value for arg in call.node.args], call.scope, symbols)
    given = _with_items(given_to(call.node), call.scope, symbols)
    places = [site_of(node, scope.module, symbols) for node, scope in given]
    for reference in facts.graph.references:
        name, place = reference.function, CallSite(reference.module, *astuple(reference.span))
        if name in facts.tasks or (place, name) in reported or not any(one.has(place) for one in places):
            continue
        known = facts.references.given_to(reference)
        if (known is None or known.handling != "awaited") and _may_use_session(name, facts):
            yield f"`{name}`"
    for node, scope in passed:
        if isinstance(node, libcst.Lambda):
            own = {param.name.value for _, param in parameters_of(node.params)}
            if any(_is_of_session(one.node, own, facts) for one in facts.graph.code.calls if node in one.within):
                yield "a lambda"
        for cls in symbols.classes_named(node, scope) if isinstance(node, libcst.Name | libcst.Attribute) else ():
            bases = [symbols.classes[one] for one in symbols.order_behind(cls) if one in symbols.classes]
            methods = {f"{base.name}.{name}" for base in bases for name in base.scope.bindings} - converted
            if any(_may_use_session(name, facts) for name in sorted(methods & symbols.functions.keys())):
                yield f"`{cls}`"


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
        if facts.uses_given_session(name) or any(
            _is_of_session(call, own, facts) and symbols.type_of(call.func.value, info.scope) is None  # type: ignore[attr-defined]
            for call in symbols.raw_functions[info.scope].calls
        ):
            return True
    return False


def _is_of_session(call: libcst.Call, parameters: Collection[str], facts: Facts) -> bool:
    """
    Tell whether a call is that of a method that a session makes a coroutine, on a parameter or an attribute of one.

    Only the name of the method says so. A dictionary has a ``get`` too, but no session gets anything by a text.
    """
    node = call.func
    if not isinstance(node, libcst.Attribute) or (call.args and isinstance(call.args[0].value, libcst.SimpleString)):
        return False
    method = facts.symbols.manifest.session_methods.get(("AsyncSession", node.attr.value))
    while isinstance(node, libcst.Attribute):
        node = node.value
    is_given = isinstance(node, libcst.Name) and node.value in parameters
    return is_given and method is not None and (method.awaitable or method.context_manager)
