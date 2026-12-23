"""
What becomes of a coroutine that a call gives and does not await, when a conversion has made the function ``async def``.

A conversion that did not know an object leaves calls of which the coroutine is lost. The code may also keep it, or
give it back to its callers, and await it in another place. It counts as used when every way out leads to one, and as
lost when one ends in sight without it.
"""

from __future__ import annotations

from dataclasses import replace
from functools import cached_property, partial
from typing import TYPE_CHECKING, Literal

import libcst
from libcst import matchers
from libcst.helpers import get_full_name_for_node
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert import names, signatures
from kwik_migrate.convert.arguments import call_in_started_thread
from kwik_migrate.convert.callers import Callers, called_by_name, given_away
from kwik_migrate.convert.inference import UNKNOWN, is_none
from kwik_migrate.convert.receivers import SESSION_NAMES, ReceiverReader
from kwik_migrate.convert.resolve import is_transparent
from kwik_migrate.convert.wrappers import run_by

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping

    from kwik_migrate.convert.called import Called
    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

    Parents = Mapping[libcst.CSTNode, libcst.CSTNode]
    Place = tuple[libcst.CSTNode, str, str]
    """An expression, its module, and the function, class or module whose code it is in."""

Fate = Literal["used", "lost", "returned", "unknown"]
"""
``used``: something awaits or runs it. ``lost``: nothing does. ``returned``: its function gives it back. ``unknown``: it
goes to code that is not in sight, or into something that is not followed.
"""

WORST: tuple[Fate, ...] = ("lost", "unknown", "returned", "used")
"""Of several, the one that counts comes first."""

ADDING = names.CONTAINER_METHODS | {"add", "appendleft"}
"""The methods that put what they are given in an object."""

AWAIT_WHAT_IT_GIVES = {names.AFTER_COMMIT: 1, f"{names.ASYNC_RUNNER}.run": 0}
"""The functions of kwik that call a function and await its result, with the position of that function."""

JOINING = frozenset({"asyncio.gather", "asyncio.wait", "asyncio.wait_for"})
"""The functions that code awaits together with the coroutines that it gives them."""

WRITTEN_OUT = matchers.OneOf(
    *(matchers.SimpleString(), matchers.ConcatenatedString(), matchers.FormattedString()),
    *(matchers.Integer(), matchers.Float(), matchers.Imaginary(), matchers.Name("True"), matchers.Name("False")),
    *(matchers.List(), matchers.Tuple(), matchers.Set(), matchers.Dict()),
    *(matchers.ListComp(), matchers.SetComp(), matchers.DictComp()),
    *(matchers.Comparison(), matchers.UnaryOperation(operator=matchers.Not())),
)
"""The expressions that show by themselves that they give nothing to await."""
OF_NAMES = frozenset({"__name__", "__qualname__"})
"""The attributes that a coroutine shares with functions and classes."""
OF_COROUTINES = frozenset(
    {
        *("close", "send", "throw", "__await__", *OF_NAMES),
        *("cr_await", "cr_code", "cr_frame", "cr_origin", "cr_running", "cr_suspended"),
    }
)
"""The attributes that a coroutine has."""
AS_VALUE = matchers.OneOf(
    *(matchers.Expr(), matchers.FormattedStringExpression(), matchers.Comparison(), matchers.ComparisonTarget()),
    *(matchers.BinaryOperation(), matchers.UnaryOperation(), matchers.Subscript()),
    *(matchers.If(), matchers.While(), matchers.CompIf(), matchers.Assert(), matchers.AugAssign(), matchers.Match()),
)
"""What an expression is in when code uses it as no coroutine can be used, or drops it."""
TAKE_VALUES = frozenset(
    {
        *(f"builtins.{name}" for name in ("abs", "float", "int", "round", "str")),
        "decimal.Decimal",
        "json.dumps",
        "json.loads",
    }
)
"""Functions that make another value of what they are given."""
AWAIT_METHOD = matchers.SimpleString("'__await__'") | matchers.SimpleString('"__await__"')
NAMES_AWAIT = matchers.Call(args=[matchers.DoNotCare(), matchers.Arg(AWAIT_METHOD)])
ASSERTS_TYPE = matchers.Attribute(attr=matchers.Name("assertIsInstance"))
RAISES = matchers.Raise() | matchers.SimpleStatementLine([matchers.ZeroOrMore(), matchers.Raise()])
"""The last statement of a function that gives nothing back, when it has no ``return``."""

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
        return self._of(node, self._parents_in(module), self._scope_of(node, module, caller))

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

    def is_read_as_sync(self, node: libcst.CSTNode, module: str, caller: str) -> bool:
        """Tell whether ``caller`` reads an async generator as a sync one, in its place or from a variable."""
        parents, scope = self._parents_in(module), self._scope_of(node, module, caller)
        nodes: list[libcst.CSTNode] = [node]
        match parents[node]:
            case libcst.NamedExpr(target=target) as named:
                nodes = [named, *self._reads_of(target, parents, scope)]
            case libcst.Assign(targets=[libcst.AssignTarget(target=libcst.Name() | libcst.Attribute() as target)]):
                nodes = self._reads_of(target, parents, scope)
        return any(self._is_reader(parents[one], one, parents, scope) for one in nodes)

    def is_read_as_value(self, node: libcst.CSTNode, module: str, caller: str) -> bool:
        """Tell whether ``caller`` drops what an expression gives, or uses it as a plain value in its place."""
        parents, scope = self._parents_in(module), self._scope_of(node, module, caller)
        return self._is_value(parents[node], node, parents, scope)

    def places_of(
        self, node: libcst.CSTNode, module: str, caller: str, *, of_several: bool = False
    ) -> list[libcst.CSTNode]:
        """
        Return where ``caller`` has what an expression gives: in its place, or where it reads the variable of it.

        One that gets another value too has no such places, unless they are asked for with ``of_several``.
        """
        parents, scope = self._parents_in(module), self._scope_of(node, module, caller)
        match parents[node]:
            case libcst.NamedExpr(target=target) as named:
                return [named, *self._reads_of(target, parents, scope, of_several=of_several)]
            case (
                libcst.Assign(targets=[libcst.AssignTarget(target=libcst.Name() as target)])
                | libcst.AnnAssign(target=libcst.Name() as target)
            ):
                return self._reads_of(target, parents, scope, of_several=of_several)
        return [node]

    def is_only_named(self, places: list[libcst.CSTNode], module: str) -> bool:
        """Tell whether code reads the name of something in all these ``places``, and does nothing else with it."""
        parents = self._parents_in(module)
        reads = [parents[one] for one in places if getattr(parents[one], "target", None) is not one]
        return bool(reads) and all(isinstance(one, libcst.Attribute) and one.attr.value in OF_NAMES for one in reads)

    def is_given_back(self, node: libcst.CSTNode, place: libcst.CSTNode, module: str, caller: str) -> bool:
        """Tell whether ``caller`` gives back at a ``place`` what ``node`` gives, and not a function that is in it."""
        parents = self._parents_in(module)
        is_own = self._function_around(place, parents) is self._function_around(node, parents)
        return is_own and self.of(place, module, caller) == "returned"

    def is_only_given_back(self, node: libcst.CSTNode, module: str, caller: str) -> bool:
        """Tell whether that is all that ``caller`` does with what ``node`` gives, also where it reads it later."""
        parents = self._parents_in(module)
        places = self.places_of(node, module, caller)
        reads = [one for one in places if getattr(parents[one], "target", None) is not one]
        return bool(reads) and all(self.is_given_back(node, one, module, caller) for one in reads)

    def is_refused(self, site: Site[libcst.Call]) -> bool:
        """
        Tell whether a call has the wrong arguments for its function, in a ``with`` that asks for the ``TypeError``.

        The parameters tell it of a function that is called by its name, when no decorator may add an argument.
        """
        symbols, parents = self._symbols, self._parents_in(site.module)
        info = symbols.functions.get(symbols.resolve(site.node.func, site.scope) or "")
        if info is None or info.class_name or not all(is_transparent(one, symbols) for one in info.decorators):
            return False
        node: libcst.CSTNode = site.node
        while not isinstance(node, libcst.With | libcst.FunctionDef | libcst.ClassDef | libcst.Module):
            node = parents[node]
        calls = [item.item for item in getattr(node, "items", ()) if isinstance(item.item, libcst.Call)]
        asked = [one for call in calls for arg in call.args for one in _each_of(arg.value)]
        if "builtins.TypeError" not in {symbols.resolve(one, site.scope) for one in asked}:
            return False
        # Python looks at no annotation.
        return not signatures.fits(site.node, tuple(replace(one, annotation=None) for one in info.parameters))

    def _is_value(self, parent: libcst.CSTNode, node: libcst.CSTNode, parents: Parents, scope: Scope) -> bool:
        match parent:
            case libcst.IfExp(test=tested) | libcst.BooleanOperation(left=tested):
                return tested is node
            case libcst.Attribute(attr=libcst.Name(value=name)):
                return name not in OF_COROUTINES
            case libcst.Arg() if isinstance(call := parents[parent], libcst.Call):
                is_checked = isinstance(call.func, libcst.Attribute) and call.func.attr.value.startswith("assert")
                # ``assertIsInstance(x, Coroutine)`` asks for one.
                types = [one for arg in call.args[1:2] for one in _each_of(arg.value)]
                asked = {self._symbols.resolve(one, scope) or "" for one in types}
                is_checked = is_checked and names.AWAITABLES.isdisjoint(asked)
                name = self._symbols.resolve(call.func, scope) or ""
                made = (name, *self._symbols.order_behind(name))
                if is_checked or name in TAKE_VALUES or not names.TAKE_RESULTS.isdisjoint(made):
                    return True
        return matchers.matches(parent, AS_VALUE) or self._is_reader(parent, node, parents, scope)

    def await_of(self, node: libcst.CSTNode, module: str) -> libcst.Await | None:
        """Return the ``await`` of a call, None when it has none in its place."""
        parent = self._parents_in(module)[node]
        return parent if isinstance(parent, libcst.Await) else None

    def is_whole_result(self, node: libcst.CSTNode, module: str) -> bool:
        """Tell whether a function returns what an expression in it gives, and nothing around it."""
        return isinstance(self._parents_in(module)[node], libcst.Return)

    def _reads_of(
        self, target: libcst.BaseExpression, parents: Parents, scope: Scope, *, of_several: bool = False
    ) -> list[libcst.CSTNode]:
        """Return the places with a variable or attribute that has one value; ``of_several``, some may have another."""
        name, around = _name_of(target) or "", self._reach_of(target, parents)
        named = matchers.findall(around, matchers.Name() | matchers.Attribute())
        found = [node for node in named if get_full_name_for_node(node) == name]
        bound = [node for node in found if isinstance(parents[node], libcst.AssignTarget)]
        return found if of_several or len(scope.bindings.get(name, bound)) == 1 else []

    def _is_reader(self, parent: libcst.CSTNode, node: libcst.CSTNode, parents: Parents, scope: Scope) -> bool:
        match parent:
            case libcst.For(iter=source, asynchronous=None) | libcst.CompFor(iter=source, asynchronous=None):
                return source is node
            case (
                libcst.From() | libcst.StarredElement() | libcst.ComparisonTarget(operator=libcst.In() | libcst.NotIn())
            ):
                return True
            case libcst.Assign(targets=targets):
                return any(isinstance(one.target, libcst.Tuple | libcst.List) for one in targets)
            case libcst.Attribute(value=value, attr=attr):
                return value is node and attr.value in names.SYNC_GENERATOR_METHODS
            case libcst.Arg(star=star) if isinstance(call := parents[parent], libcst.Call):
                name = self._symbols.resolve(call.func, scope) or ""
                is_method = isinstance(call.func, libcst.Attribute) and call.func.attr.value in names.ITERATING_METHODS
                return star == "*" or is_method or name in names.ITERATORS or name.startswith("itertools.")
        return False

    def _scope_of(self, node: libcst.CSTNode, module: str, caller: str) -> Scope:
        """Return the scope of ``caller``, or of the definition of that name with ``node``."""
        return self._symbols.scope_named(caller, module, self._symbols.span_of(module, node))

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
                    name = self._symbols.resolve(func, scope)
                    if _asks_for_awaitable(call, name) and isinstance(parents[call], libcst.Assert):
                        return "used"  # this is all that a test wants to know of it
                    if name not in names.CONTAINERS:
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
        around = self._reach_of(target, parents)
        if around not in self._names:
            used = matchers.findall(around, matchers.MatchIfTrue(self._used.__contains__))
            self._names[around] = {(_name_of(node), False) for node in used}
            self._names[around] |= {(_name_of(node.func), True) for node in used if isinstance(node, libcst.Call)}
        return (name, is_called) in self._names[around]

    def _reach_of(self, target: libcst.BaseExpression, parents: Parents) -> libcst.CSTNode:
        """Return the function that has a variable, or the class of the object that has an attribute."""
        is_shared = (_name_of(target) or "").startswith(("self.", "cls."))
        return self._function_around(target, parents, or_class=is_shared)

    def _function_around(self, node: libcst.CSTNode, parents: Parents, *, or_class: bool = False) -> libcst.CSTNode:
        """Return the function, class or module that has some code: with ``or_class``, not a function."""
        kinds = (libcst.Module, libcst.ClassDef, *(() if or_class else (libcst.FunctionDef,)))
        while not isinstance(node, kinds):
            node = parents[node]
        return node


class Conversions:
    """
    Finds the functions that are ``async def`` because of a conversion, or may be.

    They name what only 2.0 has, or await a coroutine of kwik, a method of an async session, also of what only has the
    name of one, or another function like them, also one that they are given or take out of a table or an object, or
    that a lambda calls which they are given. Or they take the place of a method that kwik awaits only there, or in the
    tests of a function that kwik's own fixture gives. Or they are a dependency or a route that gets the session from
    kwik. Or, whatever they await, a call in sight drops what they give or uses it as a plain value: somebody made them
    ``async def``. The others were coroutines before, and code that works awaits what they give.
    """

    def __init__(self, facts: Facts) -> None:
        """Find those that the code of a project shows."""
        self._facts = facts
        run = _run_by(facts)
        joined = (node for node, runner in run.items() if runner in JOINING)
        self._fates = _Fates(facts.symbols, {*facts.graph.code.awaited, *joined}, with_loops=True)
        self._running = _Fates(facts.symbols, {*facts.graph.code.awaited, *run})
        """What becomes of a coroutine when all that something runs counts as used."""
        self._calls = _calls_by_callee(facts)
        self._elsewhere: dict[str, list[Place]] = {}
        """The calls of a function from where it is given or kept, for those that were asked for."""
        uses = [use for use in facts.uses.uses if use.kind in {"kwik", "session"}]
        self._from_lambdas = facts.references.awaiting_lambdas()
        """What a lambda gives, with the function that gets the lambda and awaits that."""
        self._shown = {use.holder for use in uses if self._awaits(use.code.node, use.code.module, use.holder)}
        self._shown |= {self._from_lambdas[use.code.node] for use in uses if use.code.node in self._from_lambdas}
        self._shown |= {name for name in facts.asynchronous if _is_awaited_by_kwik(name, facts)}
        # The project may be kwik itself, whose coroutines the API table names.
        self._shown |= {name for name in facts.asynchronous if facts.manifest.is_coroutine(name)}
        # What a test gives in the place of an async callable of kwik was a plain function in 1.x.
        self._shown |= facts.asynchronous & facts.fixtures.corrected
        # A dependency or a route that gets the session may have been converted for that alone, or by hand as told.
        self._shown |= facts.asynchronous & facts.session_dependencies.getting
        # What the settings name may have been a function that started an event loop, of which nothing is left.
        self._shown |= {name for name in facts.asynchronous if facts.config.names_async_root(name)}
        self._shown |= facts.asynchronous.intersection(_awaiting_untyped(facts))
        self._shown |= {name for name in facts.asynchronous - self.with_corrected(()) if _names_async(name, facts)}
        self._shown |= {name for name in facts.asynchronous - self.with_corrected(()) if self._is_taken_for_plain(name)}

    def _is_taken_for_plain(self, function: str) -> bool:
        """
        Tell whether a call in sight shows that code takes a coroutine function for a plain one.

        So does what is done with the result of another function, when that only gives back what it gets, and a function
        that gives it to the framework, which awaits no result.
        """
        facts, pending = self._facts, [function]
        for name in pending:  # it grows
            info = facts.symbols.functions[name]
            is_open = info.is_generator or not facts.uses.decorators.give_coroutine(info)
            is_open = is_open or _awaits_around(name, facts, self._running, or_awaited=False)
            for call, module, caller in () if is_open else self._calls.get(name, ()):
                # What a coroutine function gives back is there once it is awaited.
                is_inner = name != function and name in facts.asynchronous
                node = self._fates.await_of(call, module) if is_inner else call
                site = facts.calls_at.get(call)
                if site is None or node is None or self._fates.of(node, module, caller) == "used":
                    continue
                if self._fates.is_refused(site):
                    continue
                places = self._fates.places_of(node, module, caller)
                is_value = any(self._fates.is_read_as_value(place, module, caller) for place in places)
                if is_value or self._fates.is_only_named(places, module):
                    return True
                back = [place for place in places if self._fates.is_given_back(node, place, module, caller)]
                is_whole = any(self._fates.is_whole_result(place, module) for place in back)
                if back and facts.is_last(caller) and not (is_whole and _awaits_around(caller, facts, self._running)):
                    return True
                pending += {caller} - {*pending} if is_whole else ()
        return False

    def with_corrected(self, corrected: Iterable[str]) -> frozenset[str]:
        """Return these functions; those in ``corrected`` are some of them."""
        pending = [*self._shown, *corrected]
        found: set[str] = set()
        while pending:
            name = pending.pop()
            if name not in found:
                found.add(name)
                calls = (*self._calls.get(name, ()), *self._calls_elsewhere(name))
                # What gives the coroutine back leaves it to its callers to await it.
                pending += [call[-1] for call in calls if self._awaits(*call) or self._fates.of(*call) == "returned"]
                pending += [self._from_lambdas[call[0]] for call in calls if call[0] in self._from_lambdas]
                pending += self._facts.families.of(name)
        return self._facts.asynchronous & found

    def _calls_elsewhere(self, function: str) -> list[Place]:
        """Return the calls of a function from where it is given or kept, also by a decorator."""
        if function not in self._elsewhere:
            facts = self._facts
            named = self._references.get(function, ())
            sites = [site for reference in named for site in facts.calls_from(reference)]
            sites += [*facts.calls_from_registry(function), *facts.read_by_name.calls_of(function)]
            self._elsewhere[function] = [(site.node, site.module, site.caller) for site in sites]
        return self._elsewhere[function]

    @cached_property
    def _references(self) -> dict[str, list[ValueReference]]:
        found: dict[str, list[ValueReference]] = {}
        for reference in self._facts.graph.references:
            found.setdefault(reference.function, []).append(reference)
        return found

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
        found |= dict.fromkeys(_run_beside(site.node, site.scope, symbols), name)
    return found | dict(facts.uses.run_by)


def _run_beside(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> Iterator[libcst.BaseExpression]:
    """Yield the coroutines that a call gives with what runs them, as ``Thread(target=asyncio.run, args=(load(),))``."""
    given = next((arg.value for arg in call.args if arg.keyword is not None and arg.keyword.value == "args"), None)
    named = [libcst.Arg(one.value) for one in getattr(given, "elements", ()) if isinstance(one, libcst.Element)]
    for place, arg in enumerate(call.args):
        if isinstance(arg.value, libcst.Name | libcst.Attribute):
            later = [] if arg.keyword is not None else [one for one in call.args[place + 1 :] if one.keyword is None]
            yield from (one.value for one in run_by(libcst.Call(arg.value, later or named), scope, symbols))
    if (started := call_in_started_thread(call, partial(symbols.resolve, scope=scope))) is not None:
        yield from (one.value for one in run_by(started, scope, symbols))


def _asked(facts: Facts) -> set[libcst.BaseExpression]:
    """
    Return the variables of which the code asks whether they hold a coroutine: it knows what to do with one.

    So it does with what it asks for by the type, as in ``isinstance(load(), Coroutine)``.
    """
    symbols, found = facts.symbols, set[libcst.BaseExpression]()
    for site in facts.graph.code.calls:
        values, name = [arg.value for arg in site.node.args], symbols.resolve(site.node.func, site.scope)
        if _asks_for_awaitable(site.node, name):
            found |= {value for value in values if isinstance(value, libcst.Name | libcst.NamedExpr)}
        elif name == "builtins.isinstance" or matchers.matches(site.node.func, ASSERTS_TYPE):
            types = (symbols.resolve(one, site.scope) for value in values[1:2] for one in _each_of(value))
            found |= {*values[:1]} if any(one in names.AWAITABLES for one in types) else set()
    return found


def _asks_for_awaitable(call: libcst.Call, name: str | None) -> bool:
    """Tell whether a call of the function ``name`` asks if code can await what it is given."""
    return name in names.ASKS_FOR_AWAITABLE or (name == "builtins.hasattr" and matchers.matches(call, NAMES_AWAIT))


def _calls_by_callee(facts: Facts) -> dict[str, list[Place]]:
    """Return the calls of each function."""
    calls: dict[str, list[Place]] = {}
    for edge in facts.graph.edges:
        calls.setdefault(edge.callee, []).append((edge.node, edge.module, edge.caller))
    return calls


def _awaits_around(function: str, facts: Facts, fates: _Fates, *, or_awaited: bool = True) -> bool:
    """
    Tell whether a decorator of the project awaits or runs the coroutine that a function gives.

    A coroutine function has one of its own, which is what a wrapper awaits then, also in one that asks for more with
    ``while isawaitable(found)``. Under a decorator that asks for a coroutine function, another wrapper may run. So
    neither counts, and code that awaits twice may have an entry. Without ``or_awaited``, the question is about the
    coroutine of the function itself, and only a plain wrapper counts: a call of the function gives no coroutine then.

    A thread that calls the function gives the coroutine back; that call is in no module. What is around a wrapper with
    a thread, or around an async one that does not await the coroutine, awaits the thread or that wrapper, and not what
    it gives. A wrapper that awaits the thread and then what it gave has an entry too, although it is right.
    """
    info = facts.symbols.functions.get(function)
    stack = None if info is None else facts.uses.decorators.of(info)
    if stack is None or (or_awaited and (stack.asks or function in facts.asynchronous)):
        return False

    def is_used(call: libcst.Call, raw: RawFunction) -> bool:
        return call in facts.calls_at and fates.of(call, raw.scope.module, raw.scope.name) == "used"

    for around in stack.wrappers[: stack.below_thread]:  # from the function outwards
        if (raw := around.wrapper) is None or (not or_awaited and raw.node.asynchronous is not None):
            continue
        if around.calls and all(is_used(call, raw) for call in around.calls):
            return True
        if raw.node.asynchronous is not None:
            return False
    return False


def _is_awaited_by_kwik(function: str, facts: Facts) -> bool:
    """Tell whether a function is a method in the place of a coroutine of kwik."""
    owner, _, method = function.rpartition(".")
    bases = facts.symbols.mro(owner)[1:] if owner in facts.symbols.classes else ()
    return any(facts.manifest.is_coroutine(f"{base}.{method}") for base in bases)


def gives_plain_value(function: str, facts: Facts) -> bool:
    """
    Tell whether it is certain that what a call of a function gives is nothing to await.

    Its annotation says so, or all that it returns is written out. One that always raises gives nothing at all.
    """
    symbols = facts.symbols
    if not all(is_transparent(decorator, symbols) for decorator in symbols.functions[function].decorators):
        return False
    for raw in symbols.definitions_of(function):
        returns = raw.node.returns
        is_open_ended = bool(raw.returned) or not matchers.matches(raw.node.body.body[-1], RAISES)
        if raw.node.asynchronous is not None or not is_open_ended:
            return False
        is_told = returns is not None and (
            is_none(returns.annotation)
            or _is_plain_class(symbols.annotated_type(returns.annotation, raw.outer), symbols)
        )
        if not is_told and not all(matchers.matches(value, WRITTEN_OUT) for value in facts.uses.held.returned(raw)):
            return False
    return True


def _is_plain_class(cls: str | None, symbols: SymbolIndex) -> bool:
    """Tell whether it is certain that no object of a class can be awaited."""
    if cls in symbols.classes and cls is not None:
        order = symbols.mro(cls)
        return (
            symbols.find_method(cls, "__await__") is None
            and names.AWAITABLES.isdisjoint(order)
            and UNKNOWN not in order
        )
    return cls is not None and cls.startswith("builtins.") and cls != "builtins.object"


def _awaiting_untyped(facts: Facts) -> Iterator[str]:
    """
    Yield the functions that await a method, or enter what it gives, of an object that only has the name of a session.

    Somebody made them ``async def``, as an entry says, and wrote no type.
    """
    symbols, code, awaited = facts.symbols, facts.graph.code, facts.graph.code.awaited
    reader = ReceiverReader(symbols, code, Callers(facts.graph.callers))
    for site in code.calls:
        match site.node.func:
            case libcst.Attribute(value=holder, attr=libcst.Name(value=method)) if site.node in awaited:
                known = facts.manifest.session_methods.get(("AsyncSession", method))
                is_named = (_name_of(holder) or "").replace("_", "").lower().endswith(SESSION_NAMES)
                if known is None or not is_named or not (known.awaitable or known.context_manager):
                    continue
                is_new = signatures.of_session(method) is None  # a sync session has none, or gives what is entered
                if is_new or reader.is_call_of_session(site.node, method, site.scope):
                    things = reader.read(holder, site.scope)
                    if not things or any(reader.may_be_session(thing, method) for thing in things):
                        yield site.caller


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

    def __init__(self, facts: Facts, converted: Collection[str]) -> None:
        """Answer for the calls of a project, with the functions that are ``converted`` now."""
        self._families = facts.families
        self._asked = _asked(facts)
        used = {*facts.graph.code.awaited, *_run_by(facts), *self._asked}
        self._fates = _Fates(facts.symbols, used)
        by_name = called_by_name(facts, facts.symbols.functions, without=used)
        self._open = given_away(facts) | by_name | facts.asynchronous | set(converted)
        """The functions that something else may call, or that give a coroutine of their own around what they return."""
        self._calls = _calls_by_callee(facts)
        self._facts = facts

    def may_be_used(self, partial: Site[libcst.Call]) -> bool:
        """Tell whether the coroutine that a call of a ``partial`` gives may be awaited, wherever it is called."""
        call = self._fates.call_of(partial.node, partial.module)
        return call is None or self.is_used(call, partial.module, partial.caller)

    def is_read_as_sync(self, call: libcst.CSTNode, module: str, caller: str) -> bool:
        """Tell whether the async generator that a call gives is read as a sync one, by ``caller`` or what calls it."""
        return self._is_anywhere(self._fates.is_read_as_sync, (call, module, caller))

    def is_asked_about(self, call: libcst.CSTNode, module: str, caller: str) -> bool:
        """
        Tell whether code asks if it can await what a call gives: it expects a plain function there as well.

        That is ``caller``, what calls it, or a function that one of these gives it to.
        """
        return self._is_anywhere(self._asks, (call, module, caller))

    def _asks(self, node: libcst.CSTNode, module: str, caller: str) -> bool:
        return not self._asked_about.isdisjoint(self._fates.places_of(node, module, caller, of_several=True))

    @cached_property
    def _asked_about(self) -> set[libcst.BaseExpression]:
        """What code asks about, also in the function of the project that it gives this to."""
        sites = self._facts.graph.code.calls
        asking = {site.caller for site in sites if not self._asked.isdisjoint(arg.value for arg in site.node.args)}
        given = [node for name in asking for node, _, _ in self._calls.get(name, ()) if isinstance(node, libcst.Call)]
        return self._asked | {arg.value for call in given for arg in call.args}

    def _is_anywhere(self, test: Callable[[libcst.CSTNode, str, str], bool], call: Place) -> bool:
        """Tell whether a ``test`` holds for what a call gives, where it is or where a function gives it back."""
        pending, seen = [call], set()
        while pending:
            place = pending.pop()
            if test(*place):
                return True
            if place[-1] not in seen and self._fates.of(*place) == "returned":
                seen.add(place[-1])
                pending += self._calls_of(place[-1])
        return False

    def _calls_of(self, function: str) -> list[Place]:
        """Return the calls of a function, and of those that may run in its place."""
        return [call for name in self._families.of(function) for call in self._calls.get(name, ())]

    def is_only_given_back(self, node: libcst.CSTNode, module: str, caller: str) -> bool:
        """Tell whether ``caller`` gives back what an expression gives, also from a variable, and does nothing else."""
        return self._fates.is_only_given_back(node, module, caller)

    def is_used(self, call: libcst.CSTNode, module: str, caller: str) -> bool:
        """Tell whether the coroutine of a call in ``caller`` is awaited or run, also by all that call that function."""
        return self.of(call, module, caller) == "used"

    def of(self, call: libcst.CSTNode, module: str, caller: str) -> Fate:
        """
        Return what becomes of the coroutine of a call in ``caller``: ``returned`` when others may call that.

        So it is when only functions call it that give it back to each other, as a method and the one in its place do.
        What calls one that takes the place of a coroutine function awaits what it gets.
        """
        found, seen, _ = self._followed((call, module, caller))
        if not found:
            is_known = any(not self._facts.asynchronous.isdisjoint(self._families.of(name)) for name in seen)
            return "used" if is_known else "returned"
        return next(fate for fate in WORST if fate in found)

    def given_back_by(self, call: libcst.CSTNode, module: str, caller: str) -> set[str]:
        """Return the functions that give the coroutine of a call to what is not in sight: it is ``returned`` there."""
        return self._followed((call, module, caller))[-1]

    def _followed(self, call: Place) -> tuple[set[Fate], set[str], set[str]]:
        """Return what becomes of a coroutine, the functions that give it back, and those that others may call."""
        pending = [call]
        seen: set[str] = set()
        found: set[Fate] = set()
        last: set[str] = set()
        while pending:
            place = pending.pop()
            fate, caller = self._of(*place), place[-1]
            if fate == "returned" and caller not in seen:
                seen.add(caller)
                places = self._fates.places_of(*place)
                is_whole = any(self._fates.is_whole_result(one, place[1]) for one in places)
                is_awaited = is_whole and _awaits_around(caller, self._facts, self._fates)
                # An async wrapper gives its callers a coroutine again, and a plain one the result.
                is_result = is_awaited and _awaits_around(caller, self._facts, self._fates, or_awaited=False)
                calls = [] if is_result else self._calls_of(caller)
                found |= {"used"} if is_awaited else set()
                last |= {caller} if not is_awaited and (not calls or caller in self._open) else set()
                pending += calls
            elif fate != "returned":
                found.add(fate)
        return found | ({"returned"} if last else set()), seen, last

    def _of(self, node: libcst.CSTNode, module: str, caller: str) -> Fate:
        """Return what ``caller`` does with a coroutine, also with one that it keeps, or gives to another function."""
        fate, site = self._fates.of(node, module, caller), self._facts.calls_at.get(node)
        if fate != "lost" or site is None:
            return fate
        if self._fates.is_refused(site):
            return "used"
        if site.scope not in self._facts.symbols.raw_functions:
            return fate
        fates, tables = self._facts.uses.held.fates(site, with_own=True), self._facts.references.tables
        # A log only looks at it, so what else is done with it counts.
        logs = {one for one in fates if isinstance(one.node, libcst.Call) and tables.is_looked_at(one.node, one.scope)}
        kinds = {one.kind for one in fates if one.kind != "lost" or one not in logs}
        if not kinds or "needed" in kinds:
            return "lost"
        return "unknown" if "lost" in kinds else "returned" if "back" in kinds else "used"


def _each_of(node: libcst.BaseExpression) -> list[libcst.BaseExpression]:
    """Return what a tuple has in it, as ``isinstance`` and ``raises`` take it, or the expression itself."""
    return [one.value for one in node.elements] if isinstance(node, libcst.Tuple) else [node]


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
