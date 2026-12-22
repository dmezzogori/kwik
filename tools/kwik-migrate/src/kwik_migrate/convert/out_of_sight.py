"""
Where code gives an async session to something that is not known, once the project is converted.

A function that stays sync may be behind it: one that is given to other code or kept in a table, a method of an object
of which nothing says what it is, or a function that its decorator gives away. ``OutOfSight.reasons`` finds the call for
each of them. The other way round, a parameter that is called with an async session has to be a coroutine function, and
the call an ``await``: ``OutOfSight.parameters``.

A method counts by its name, and by a class of the project that has it. Not seen: a function that is given on through a
second one, and one that something else calls with a session that it makes itself.
"""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import findings, names
from kwik_migrate.convert.callables import UNTYPED, CallableReader
from kwik_migrate.convert.inference import without_subscript
from kwik_migrate.convert.registries import Registries
from kwik_migrate.convert.scopes import Received
from kwik_migrate.convert.uses import given_to, handed_to
from kwik_migrate.convert.values import State
from kwik_migrate.convert.wrappers import calls_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo
    from kwik_migrate.convert.uses import CallSite

NAMES_OF_CLASSES = ("cls", "class", "klass", "model", "type")
"""How the names of parameters end that are given a class: a call of one makes an object."""


class OutOfSight:
    """Reads the calls of a project that is analysed for the async sessions they give to what is not known."""

    def __init__(
        self,
        facts: Facts,
        rewritten: AbstractSet[CallSite],
        runs_async: Callable[[FunctionInfo | ClassInfo | None], bool],
    ) -> None:
        """
        Read the calls of the project of ``facts``.

        ``rewritten`` has the factories that become async, and ``runs_async`` tells whether the callers of a function
        give it async sessions.
        """
        self._facts = facts
        self._symbols = facts.symbols
        self._code = facts.graph.code
        self._rewritten = rewritten
        self._runs_async = runs_async
        self._given: dict[libcst.Call, bool] = {}
        self._registries = Registries(facts.symbols, facts.uses.decorators, facts.references.runs)

    def gives_async(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call passes an async session, or an object that has one, or is made on one."""
        if site.node not in self._given:
            self._given[site.node] = any(self._is_async(node, site) for node in given_to(site.node))
        return self._given[site.node]

    def _is_async(self, node: libcst.BaseExpression, site: Site[libcst.Call]) -> bool:
        origins, type_ = self._symbols.origins, self._symbols.type_of(node, site.scope)
        for _, value in origins.sessions_in(origins.value(node, site.scope), type_):
            factories = self._facts.uses.sites_of(value)
            is_given = not factories and handed_to(value, site.caller).isdisjoint(self._facts.pinned)
            if value.state != State.ASYNC or value.kind != names.SESSION:
                continue
            if factories <= self._rewritten if factories else is_given and self._runs_async(site.owner):
                return True
        return False

    # -- the functions that may be called with one ---------------------------------------------------------------

    def reasons(self, functions: Iterable[str]) -> dict[str, str]:
        """Return where those of some ``functions`` that may be given an async session are, as the end of a sentence."""
        found = {}
        for name in functions:
            site = next(filter(self.gives_async, self._may_call(name)), None)
            if site is not None:
                line = self._symbols.span_of(site.module, site.node).line
                found[name] = findings.MAY_BE_GIVEN.format(site.caller, line, self._of(site.module, name))
            elif (place := self._given_by_decorator(name)) is not None:
                module, node = place
                line = self._symbols.span_of(module, node).line
                found[name] = findings.GIVEN_BY_DECORATOR.format(line, self._of(module, name))
        return found

    def _of(self, module: str, function: str) -> str:
        """Return the end that names a module, when a place is in another one than a function."""
        return "" if module == self._symbols.functions[function].module else f" of `{module}`"

    def _may_call(self, function: str) -> Iterator[Site[libcst.Call]]:
        """Yield the calls that may run a function, or give it to what does, in the order they are found."""
        for reference in self._references.get(function, ()):
            yield from self._calls_with(reference)
        info = self._symbols.functions[function]
        if info.class_name is None:
            return
        # An object may have the session that it was made with.
        own = [site for cls in self._symbols.family(info.class_name) for site in self._made.get(cls, ())]
        is_made_with_one = any(map(self.gives_async, own))
        for site in self._by_method.get(info.node.name.value, ()):
            if is_made_with_one:
                self._given[site.node] = True
            yield site

    def _calls_with(self, reference: ValueReference) -> Iterator[Site[libcst.Call]]:
        """Yield the calls that get a function where it is named, and those of what has it from there."""
        call = reference.call
        while call is not None:
            if call in self._sites:
                yield self._sites[call]
            call = self._code.receivers.get(call)
        yield from self._facts.references.tables.calls_of(reference.node)
        for function, parameter in self._facts.references.receiving(reference):
            yield from (self._sites[call] for call in calls_of(function, parameter) if call in self._sites)

    def _given_by_decorator(self, function: str) -> tuple[str, libcst.CSTNode] | None:
        """Return where a decorator gives a function to other code, None when none does."""
        if (place := self._registries.place_of(function)) is not None:
            return place.scope.module, place.node
        unknown = self._facts.uses.decorators.of(self._symbols.functions[function]).unknown
        return (unknown[0].module, unknown[0].node) if unknown else None

    @cached_property
    def _sites(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        return {site.node: site for site in self._code.calls if not site.is_quoted}

    @cached_property
    def _references(self) -> dict[str, list[ValueReference]]:
        found: dict[str, list[ValueReference]] = {}
        for reference in self._facts.graph.references:
            found.setdefault(reference.function, []).append(reference)
        return found

    @cached_property
    def _made(self) -> dict[str, list[Site[libcst.Call]]]:
        """The calls that make an object of each class of the project."""
        found: dict[str, list[Site[libcst.Call]]] = {}
        for site in self._sites.values():
            cls = self._symbols.resolve(without_subscript(site.node.func), site.scope)
            if cls in self._symbols.classes:
                found.setdefault(cls or "", []).append(site)
        return found

    @cached_property
    def _by_method(self) -> dict[str, list[Site[libcst.Call]]]:
        """The calls of methods that lead to no function of the project, or to a protocol, by the name of the method."""
        symbols, led = self._symbols, set()
        for edge in self._facts.graph.edges:
            cls = symbols.functions[edge.callee].class_name
            if cls is None or not symbols.is_protocol(cls):
                led.add(edge.node)
        found: dict[str, list[Site[libcst.Call]]] = {}
        for site in self._sites.values():
            func = site.node.func
            if not isinstance(func, libcst.Attribute) or site.node in led:
                continue
            holder = symbols.type_of(func.value, site.scope) or ""
            is_protocol = holder in symbols.classes and symbols.is_protocol(holder)
            if is_protocol or self._facts.references.tables.is_unknown(func.value, site.scope):
                found.setdefault(func.attr.value, []).append(site)
        return found

    # -- the parameters that are called with one -----------------------------------------------------------------

    def parameters(self) -> Iterator[tuple[Site[libcst.Call], str]]:
        """
        Yield the calls of parameters that give an async session away and do not await it, each with the parameter.

        One that only functions or classes in sight are given is left out: each function has its own finding, and a
        class makes an object.
        """
        reader = CallableReader(self._symbols, self._code, self._facts.graph.callers)
        settled = self._code.awaited | self._facts.uses.run_by.keys() | {site.node for site in self._code.entered}
        for site in self._sites.values():
            func = site.node.func
            if site.node in settled or not isinstance(func, libcst.Name) or not self._is_callable(func, site.scope):
                continue
            if site.caller in self._asking or not self._runs_async(site.owner) or not self.gives_async(site):
                continue
            if {thing.kind for thing in reader.read(func, site.scope)} - {"function", "class"}:
                yield site, func.value

    def _is_callable(self, func: libcst.Name, scope: Scope) -> bool:
        """Tell whether a name is a parameter, of its function or one around it, that may be given a function."""
        _, bindings = self._symbols.possible_bindings(func.value, scope)
        if self._code.is_bound(func) or not bindings or func.value.lower().endswith(NAMES_OF_CLASSES):
            return False
        return all(isinstance(binding, Received) and self._takes_a_function(binding) for binding in bindings)

    def _takes_a_function(self, binding: Received) -> bool:
        kind, param = binding.function.parameters[binding.position]
        if kind.startswith("var_") or param.annotation is None:
            return not kind.startswith("var_")
        annotation, scope = param.annotation.annotation, binding.function.outer
        name = self._symbols.resolve(without_subscript(annotation), scope) or ""
        type_ = self._symbols.annotated_type(annotation, scope)
        return name.rpartition(".")[2] not in {"type", "Type"} and (type_ is None or type_ in UNTYPED)

    @cached_property
    def _asking(self) -> set[str]:
        """The functions that ask whether something is a coroutine, or a function that gives one."""
        return {
            site.caller
            for site in self._sites.values()
            if self._symbols.resolve(site.node.func, site.scope) in names.ASKS_FOR_COROUTINE | names.ASKS_FOR_AWAITABLE
        }
