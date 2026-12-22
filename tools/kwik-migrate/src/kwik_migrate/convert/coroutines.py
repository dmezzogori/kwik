"""
What becomes of a coroutine that a call gives and does not await, when a conversion has made the function ``async def``.

A conversion that did not know an object leaves calls of which the coroutine is lost. The code may also keep it, or
give it back to its callers, and await it in another place. It counts as lost unless every way out leads to one.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Literal

import libcst
from libcst import matchers
from libcst.helpers import get_full_name_for_node
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.callers import called_by_name, given_away
from kwik_migrate.convert.wrappers import run_by

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.called import Called
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

    Parents = Mapping[libcst.CSTNode, libcst.CSTNode]
    Place = tuple[libcst.CSTNode, str, str]
    """An expression, its module, and the function, class or module whose code it is in."""

Fate = Literal["used", "lost", "returned"]
"""``used``: something awaits or runs it. ``lost``: nothing in sight does. ``returned``: its function gives it back."""

ADDING = names.CONTAINER_METHODS | {"add", "appendleft"}
"""The methods that put what they are given in an object."""

AWAIT_WHAT_IT_GIVES = {names.AFTER_COMMIT: 1, f"{names.ASYNC_RUNNER}.run": 0}
"""The functions of kwik that call a function and await its result, with the position of that function."""

ASKING = frozenset({"asyncio.iscoroutine", "inspect.isawaitable", "inspect.iscoroutine"})
"""The functions with which code asks whether it has got a coroutine: it knows what to do with one."""

JOINING = frozenset({"asyncio.gather", "asyncio.wait", "asyncio.wait_for"})
"""The functions that code awaits together with the coroutines that it gives them."""

_Holder = (
    libcst.BaseElement
    | libcst.BaseDictElement
    | libcst.List
    | libcst.Tuple
    | libcst.Set
    | libcst.Dict
    | libcst.BaseComp
    | libcst.IfExp
    | libcst.BooleanOperation
    | libcst.NamedExpr
    | libcst.Lambda
)
"""What has a coroutine in it, or gives one, when a part of it is one."""


class _Fates:
    """Tells what the functions of a project do with the coroutines that are made in them."""

    def __init__(self, symbols: SymbolIndex, used: Iterable[libcst.CSTNode], *, with_loops: bool = False) -> None:
        """Take what is awaited or run, in ``used``; ``with_loops``, what ``async for`` reads is used too."""
        self._symbols, self._used, self._with_loops = symbols, set(used), with_loops
        self._parents: dict[str, Parents] = {}
        self._names: dict[libcst.CSTNode, set[tuple[str | None, bool]]] = {}
        """What holds something used in a function or class, and whether that is what a call of it gives."""

    def of(self, node: libcst.CSTNode, module: str, caller: str) -> Fate:
        """Return what ``caller`` does with the coroutine that an expression in it gives."""
        if node in self._used:
            return "used"
        return self._of(node, self._parents_in(module), self._symbols.scope_named(caller, module))

    def of_partial(self, node: libcst.CSTNode, module: str, caller: str) -> Fate:
        """Return what ``caller`` does with the coroutine that a call of a ``partial`` in it gives."""
        parents = self._parents_in(module)
        match parents[node]:
            case libcst.Call() as call:
                return self.of(call, module, caller)
            case libcst.Assign(targets=targets) if any(self._keeps(t.target, parents, is_called=True) for t in targets):
                return "used"
        return "lost"

    def call_of(self, node: libcst.CSTNode, module: str) -> libcst.Call | None:
        """Return the call of what an expression gives, when it is called in its place."""
        parent = self._parents_in(module)[node]
        return parent if isinstance(parent, libcst.Call) else None

    def _parents_in(self, module: str) -> Parents:
        if module not in self._parents:
            parents = self._parents[module] = self._symbols.index.modules[module].wrapper.resolve(ParentNodeProvider)
            if self._with_loops:
                loops = [node for node in parents if isinstance(node, libcst.For | libcst.CompFor)]
                self._used |= {loop.iter for loop in loops if loop.asynchronous is not None}
        return self._parents[module]

    def _of(self, node: libcst.CSTNode, parents: Parents, scope: Scope) -> Fate:  # noqa: C901, PLR0911
        while node not in self._used:
            parent = parents[node]
            match parent:
                case libcst.IfExp(test=test) if test is node:
                    return "lost"
                case libcst.Attribute(attr=libcst.Name(value="__await__")):
                    return "used"
                case libcst.NamedExpr(target=target) | libcst.AnnAssign(target=target) if self._keeps(target, parents):
                    return "used"
                case libcst.Assign(targets=targets) if any(self._keeps(one.target, parents) for one in targets):
                    return "used"
                case libcst.Arg() if isinstance(call := parents[parent], libcst.Call):
                    func = call.func
                    if isinstance(func, libcst.Attribute) and func.attr.value in ADDING:
                        return "used" if self._keeps(func.value, parents) else "lost"
                    if self._symbols.resolve(func, scope) not in names.CONTAINERS:
                        return "lost"
                    parent = call
                case libcst.Return():
                    return "returned"
                case _ if not isinstance(parent, _Holder):
                    return "lost"
            node = parent
        return "used"

    def _keeps(self, target: libcst.BaseExpression, parents: Parents, *, is_called: bool = False) -> bool:
        """
        Tell whether what a variable, or an attribute of the object of a method, holds is awaited or run later.

        When it ``is_called``, that is what a call of it gives.
        """
        if (name := _name_of(target)) is None:
            return False
        around: libcst.CSTNode = target
        is_shared = name.startswith(("self.", "cls."))
        while not isinstance(around, libcst.Module | libcst.ClassDef) and (
            is_shared or not isinstance(around, libcst.FunctionDef)
        ):
            around = parents[around]
        if around not in self._names:
            used = matchers.findall(around, matchers.MatchIfTrue(self._used.__contains__))
            self._names[around] = {(_name_of(node), False) for node in used}
            self._names[around] |= {(_name_of(node.func), True) for node in used if isinstance(node, libcst.Call)}
        return (name, is_called) in self._names[around]


class Conversions:
    """
    Finds the functions that are ``async def`` because of a conversion, or may be.

    They name what only 2.0 has, or await a coroutine of kwik, a method of an async session, or another function like
    them. Or they take the place of a method that kwik awaits only there. The others were coroutines before, and code
    that works awaits what they give.
    """

    def __init__(self, facts: Facts) -> None:
        """Find those that the code of a project shows."""
        self._facts = facts
        joined = (node for node, runner in _run_by(facts).items() if runner in JOINING)
        self._fates = _Fates(facts.symbols, {*facts.graph.code.awaited, *joined}, with_loops=True)
        self._calls = _calls_by_callee(facts)
        uses = [use for use in facts.uses.uses if use.kind in {"kwik", "session"}]
        self._shown = {use.holder for use in uses if self._awaits(use.code.node, use.code.module, use.holder)}
        self._shown |= {name for name in facts.asynchronous if _is_awaited_by_kwik(name, facts)}
        self._shown |= {name for name in facts.asynchronous - self.with_corrected(()) if _names_async(name, facts)}

    def with_corrected(self, corrected: Iterable[str]) -> frozenset[str]:
        """Return these functions; those in ``corrected`` are some of them."""
        pending = [*self._shown, *corrected]
        found: set[str] = set()
        while pending:
            name = pending.pop()
            if name not in found:
                found.add(name)
                pending += [call[-1] for call in self._calls.get(name, ()) if self._awaits(*call)]
                pending += self._facts.families.of(name)
        return self._facts.asynchronous & found

    def is_awaited(self, called: Called) -> bool:
        """Tell whether the function around a call awaits what it gives, or reads it with ``async for``."""
        site = called.outer
        fate = self._fates.of_partial if called.runs == "later" else self._fates.of
        return called.runs not in {"offload", "thread"} and fate(site.node, site.module, site.caller) == "used"

    def _awaits(self, node: libcst.CSTNode, module: str, caller: str) -> bool:
        return caller in self._facts.asynchronous and self._fates.of(node, module, caller) == "used"


def _run_by(facts: Facts) -> dict[libcst.CSTNode, str]:
    """
    Return what runs the coroutine that an expression gives, or with ``*`` the many that are in what it gives.

    Of a lambda, that is what calls it and awaits its result.
    """
    symbols, found = facts.symbols, {}
    for site in facts.graph.code.calls:
        name = symbols.resolve(site.node.func, site.scope) or ""
        given = [arg.value for arg in run_by(site.node, site.scope, symbols) if arg.star == "*"]
        if (place := AWAIT_WHAT_IT_GIVES.get(name)) is not None:
            given += [arg.value for arg in site.node.args[place : place + 1] if isinstance(arg.value, libcst.Lambda)]
        found |= dict.fromkeys(given, name)
    return found | dict(facts.uses.run_by)


def _asked(facts: Facts) -> set[libcst.BaseExpression]:
    """Return the variables of which the code asks whether they hold a coroutine."""
    asking = (
        site.node for site in facts.graph.code.calls if facts.symbols.resolve(site.node.func, site.scope) in ASKING
    )
    return {arg.value for call in asking for arg in call.args if isinstance(arg.value, libcst.Name)}


def _calls_by_callee(facts: Facts) -> dict[str, list[Place]]:
    """Return the calls of each function."""
    calls: dict[str, list[Place]] = {}
    for edge in facts.graph.edges:
        calls.setdefault(edge.callee, []).append((edge.node, edge.module, edge.caller))
    return calls


def _is_awaited_by_kwik(function: str, facts: Facts) -> bool:
    """Tell whether a function is a method in the place of a coroutine of kwik."""
    owner, _, method = function.rpartition(".")
    bases = facts.symbols.mro(owner)[1:] if owner in facts.symbols.classes else ()
    return any(facts.manifest.is_coroutine(f"{base}.{method}") for base in bases)


def _names_async(function: str, facts: Facts) -> bool:
    """Tell whether a function names what only 2.0 has: something new of kwik, or what SQLAlchemy has for async code."""
    info, symbols, known = facts.symbols.functions[function], facts.symbols, facts.manifest.symbols
    nodes = matchers.findall(info.node, matchers.Name() | matchers.Attribute())
    # The types show what is quoted or has another name in the project.
    found = {symbols.resolve(node, info.scope) for node in nodes} | {one.type for one in info.parameters}
    new = [name for name in found if name in known and known[name].fate == "new"]
    # The project may be kwik itself.
    is_new = any(name not in symbols.functions and name not in symbols.classes for name in new)
    return is_new or not names.ASYNC_ONLY.isdisjoint(found)


class Coroutines:
    """Tells what becomes of the coroutines of a project that are not awaited where they are made."""

    def __init__(self, analysis: Analysis) -> None:
        """Answer for the calls of a project."""
        facts = analysis.facts
        self._families = facts.families
        used = {*facts.graph.code.awaited, *_run_by(facts), *_asked(facts)}
        self._fates = _Fates(facts.symbols, used)
        by_name = called_by_name(facts, facts.symbols.functions, without=used)
        self._open = given_away(facts) | by_name | facts.asynchronous | analysis.to_async
        """The functions that something else may call, or that give a coroutine of their own around what they return."""
        self._calls = _calls_by_callee(facts)

    def may_be_used(self, partial: Site[libcst.Call]) -> bool:
        """Tell whether the coroutine that a call of a ``partial`` gives may be awaited, wherever it is called."""
        call = self._fates.call_of(partial.node, partial.module)
        return call is None or self.is_used(replace(partial, node=call))

    def is_used(self, site: Site[libcst.Call]) -> bool:
        """Tell whether the coroutine of a call is awaited or run, also by all that call the function around it."""
        pending: list[Place] = [(site.node, site.module, site.caller)]
        seen: set[str] = set()
        while pending:
            node, module, caller = pending.pop()
            fate = self._fates.of(node, module, caller)
            if fate == "returned" and caller not in seen:
                seen.add(caller)
                calls = [call for name in self._families.of(caller) for call in self._calls.get(name, ())]
                if not calls or caller in self._open:
                    return False
                pending += calls
            elif fate == "lost":
                return False
        return True


def _name_of(node: libcst.CSTNode) -> str | None:
    """Return the dotted name of a variable or attribute, also for an item of it or for what a container has in it."""
    while True:
        match node:
            case libcst.Subscript(value=inner):
                node = inner
            case libcst.Call(func=libcst.Attribute(value=inner, attr=attr)) if attr.value in names.CONTAINER_METHODS:
                node = inner
            case libcst.Name() | libcst.Attribute():
                return get_full_name_for_node(node)
            case _:
                return None
