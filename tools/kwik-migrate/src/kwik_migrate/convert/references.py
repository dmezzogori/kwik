"""
What is done with a function that is named and not called.

Once the function is a coroutine, it matters who calls it from there. That can be read when it takes the place of
another function in a test, when a function of the project gets it, and when it is kept in a table or an object that
code in sight calls it from (``tables``). What a library does with it is not known here; ``contexts`` has a list.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.resolve import Resolved, is_transparent, resolve_call
from kwik_migrate.convert.scopes import Assigned
from kwik_migrate.convert.tables import Tables, parameter_of
from kwik_migrate.convert.wrappers import calls_function, calls_of, doings, run_in, without_await

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph, ValueReference
    from kwik_migrate.convert.origins import Given as Values
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

Handling = Literal["awaited", "called", "threaded", "unknown", "read"]
"""
What a function of the project does with one that it is given.

``awaited``: it awaits it. ``called``: it calls it without awaiting. ``threaded``: it runs it in a thread, where nothing
awaits it. ``read``: it does not call it, and reads an attribute of it or the like.
"""
RIGHT = frozenset({"awaited", "read"})
"""The ways that are right for a coroutine function."""
FIRST: tuple[Handling, ...] = ("threaded", "called", "unknown", "awaited", "read")
"""Of several ways, the one that counts comes first."""


@dataclass(frozen=True)
class Given:
    """A function of the project that is given another one, with what it does with it."""

    receiver: str
    handling: Handling


KeptHandling = Literal["awaited", "called", "threaded", "given", "passed", "unknown", "alone"]


@dataclass(frozen=True)
class Kept:
    """
    What is done with a function that is kept in a table, an object or a variable.

    ``awaited``: each call of it from there is awaited, or its function asks whether it has a coroutine function.
    ``called``: that at ``node`` is not, or what gets it there calls it. ``threaded``: a thread gets it at ``node``.
    ``given``: the calls are awaited, and it also goes to code that is not in sight at ``node``. ``passed``: what the
    call at ``node`` gives goes to such code, which ``coroutines`` tells, and not this module. ``unknown``: ``node``
    uses the ``attribute`` of an object of which nothing says what it is, and that may be the function. ``alone``: no
    call of it is in sight.

    ``holder`` is the function around ``node``, or its module.
    """

    handling: KeptHandling
    holder: str = ""
    module: str = ""
    node: libcst.BaseExpression | None = None
    attribute: str = ""
    is_dropped: bool = False
    """With ``unknown``: what uses the attribute calls it there, and does not await that."""
    more: tuple[Site[libcst.Call], ...] = ()
    """
    With ``called``: the other calls from there that are not awaited, in the order of the source.

    An ``unknown`` one that ``is_dropped`` has them as well.
    """


class References:
    """Reads what the functions that are named are used for."""

    def __init__(
        self,
        symbols: SymbolIndex,
        graph: CallGraph,
        others: Sequence[ValueReference] = (),
        unsure: Sequence[ValueReference] = (),
    ) -> None:
        """
        Read the references of ``graph``, and ``others`` to functions that are not of the project.

        Those that are ``unsure`` name a method of an object of which nothing says what it is.
        """
        self._symbols = symbols
        self._graph = graph
        self._more = others
        self._unsure = unsure
        self._handled: dict[tuple[RawFunction, str], Handling] = {}
        self._others: dict[tuple[str, str | None], list[RawFunction]] = {}
        self._sites: dict[tuple[libcst.BaseExpression, ...], list[Site[libcst.Call]]] = {}

    def _scope(self, reference: ValueReference) -> Scope:
        return self._symbols.scope_named(reference.holder, reference.module, reference.span)

    # -- in the place of another function ----------------------------------------------------------------------

    def replaces(self, reference: ValueReference) -> list[str]:
        """
        Return the functions of the project or of kwik that a test puts a function in the place of.

        That is what ``monkeypatch.setattr(target, "name", function)`` and ``patch.object(target, "name", function)``
        do, also with the function in ``partial``, or as the ``side_effect`` of a mock or what that ``wraps``.
        """
        place = self.place_taken(reference)
        if isinstance(place, libcst.SimpleString):
            return self._at_path(str(place.evaluated_value))
        return [] if place is None else self._behind(place, reference.module, self._scope(reference))

    def place_taken(self, reference: ValueReference) -> libcst.Attribute | libcst.SimpleString | None:
        """Return what a test puts a function in the place of, as ``session.commit`` or as a path in quotes."""
        call, scope = reference.receiver, self._scope(reference)
        if call is not None and not self._is_replacing(call, scope):  # it may be a mock with the function
            is_called = _keyword(call, reference.node) in names.CALLED_BY_MOCKS
            call = self._given_mock(call, scope) if is_called else None
        if call is None or not self._is_replacing(call, scope):
            return None
        target, name = argument(call, 0, "target"), argument(call, 1, "name", "attribute")
        if isinstance(target, libcst.SimpleString):
            return target
        if target is None or not isinstance(name, libcst.SimpleString):
            return None
        return libcst.Attribute(target, libcst.Name(str(name.evaluated_value)))

    def _given_mock(self, mock: libcst.Call, scope: Scope) -> libcst.Call | None:
        """Return the call that gets a mock where it is made, or by the name of a variable of the same function."""
        if (receiver := self._graph.code.receivers.get(mock)) is not None:
            return receiver
        named = {
            name
            for name, bindings in scope.bindings.items()
            if any(isinstance(one, Assigned) and one.value is mock for one in bindings)
        }
        calls = (site.node for site in self._graph.code.calls if named and site.scope is scope)
        return next((call for call in calls if self._is_replacing(call, scope) and named & _names_given(call)), None)

    def _is_replacing(self, call: libcst.Call, scope: Scope) -> bool:
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        return method in names.REPLACING_METHODS or self._symbols.resolve(call.func, scope) in names.REPLACING_FUNCTIONS

    def _behind(self, expression: libcst.Attribute, module: str, scope: Scope) -> list[str]:
        owner = self._symbols.function_of.get(scope)
        found = resolve_call(
            libcst.Call(expression),
            module=module,
            function=owner,
            symbols=self._symbols,
            manifest=self._symbols.manifest,
        )
        if isinstance(found, Resolved) and found.kind in {"kwik", "project"}:
            return [found.target]
        return [info.name for info in self._symbols.functions_behind(expression, scope)]

    def _at_path(self, path: str) -> list[str]:
        """Return the functions at a dotted path in quotes, which starts with the name of a module."""
        module, _, rest = self._symbols.own_name(path).rpartition(".")
        while module and module not in self._symbols.module_scopes:
            module, _, last = module.rpartition(".")
            rest = f"{last}.{rest}"
        if not module or not all(part.isidentifier() for part in rest.split(".")):
            return []
        expression = libcst.parse_expression(rest)
        scope = self._symbols.module_scopes[module]
        if isinstance(expression, libcst.Attribute):
            return self._behind(expression, module, scope)
        name = self._symbols.resolve(expression, scope)
        return [] if name is None else [name]

    # -- given to a function of the project ----------------------------------------------------------------------

    def given_to(self, reference: ValueReference) -> Given | None:
        """
        Return the function of the project that is given one, also inside ``partial``; None for anything else.

        Of a method and those that take its place, it is the one that leaves the most to do.
        """
        node, call = self.passing(reference)
        return None if call is None else self._given(call, node, self._scope(reference))

    def passing(self, reference: ValueReference) -> tuple[libcst.BaseExpression, libcst.Call | None]:
        """Return the call that gets a function, with the argument that is the function or its ``partial``."""
        scope, node, call = self._scope(reference), reference.node, reference.call
        while call is not None and self._symbols.resolve(call.func, scope) == names.PARTIAL:
            node, call = call, self._graph.code.receivers.get(call)
        return node, call

    def given_back_by(self, reference: ValueReference) -> libcst.Call | None:
        """
        Return the call that gives back what a call of a function gives, as ``retry(load, 1)`` may.

        None when a function of the project that gets it is a coroutine itself, or does something around the call.
        """
        node, call = self.passing(reference)
        return call if call is not None and self._gives_back(call, node, self._scope(reference)) else None

    def _gives_back(self, call: libcst.Call, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell the same of a call of a function of the project and the argument that is the function."""
        for receiver in self._receivers(call.func, scope):
            name = parameter_of(receiver, call, node, is_bound=self._is_bound(receiver, call.func, scope))
            is_around = name is None or (calls_of(receiver, name) and doings(receiver, name))
            if receiver.node.asynchronous is not None or is_around:
                return False
        return True

    def receiving(self, reference: ValueReference) -> Iterator[tuple[RawFunction, str]]:
        """Yield the functions of the project that are given one, each with the parameter that it is certain to be."""
        scope, node, call = self._scope(reference), reference.node, reference.call
        while call is not None and self._symbols.resolve(call.func, scope) == names.PARTIAL:
            node, call = call, self._graph.code.receivers.get(call)
        for receiver in () if call is None else self._receivers(call.func, scope):
            is_bound = self._is_bound(receiver, call.func, scope)  # type: ignore[union-attr]
            parameter = parameter_of(receiver, call, node, is_bound=is_bound)  # type: ignore[arg-type]
            if parameter is not None:
                yield receiver, parameter

    def given_lambda(
        self, node: libcst.BaseExpression
    ) -> tuple[Given, RawFunction, str | None, libcst.Call | None] | None:
        """
        Return the function of the project that gets a lambda, the parameter, and its first call that nothing awaits.

        None stands for a lambda that is no argument of one.
        """
        site = self._lambdas.get(node)
        given = None if site is None else self._given(site.node, node, site.scope)
        if site is None or given is None:
            return None
        receiver = next(one for one in self._receivers(site.node.func, site.scope) if one.name == given.receiver)
        is_bound = self._is_bound(receiver, site.node.func, site.scope)
        parameter = parameter_of(receiver, site.node, node, is_bound=is_bound)
        lost = () if parameter is None else without_await(receiver, parameter, self._symbols)
        return given, receiver, parameter, next(iter(lost), None)

    def awaiting_lambdas(self) -> dict[libcst.CSTNode, str]:
        """Return what each lambda gives that a function of the project gets and awaits, with that function."""
        given = ((node, self.given_lambda(node)) for node in self._lambdas if isinstance(node, libcst.Lambda))
        return {node.body: one[1].name for node, one in given if one is not None and one[0].handling == "awaited"}

    @cached_property
    def _lambdas(self) -> dict[libcst.BaseExpression, Site[libcst.Call]]:
        """The calls that lambdas are arguments of."""
        calls = [site for site in self._graph.code.calls if not site.is_quoted]
        return {arg.value: site for site in calls for arg in site.node.args if isinstance(arg.value, libcst.Lambda)}

    def _given(self, call: libcst.Call, node: libcst.BaseExpression, scope: Scope) -> Given | None:
        """Return what the function of the project that ``call`` runs does with ``node``, one of its arguments."""
        found = []
        for receiver in self._receivers(call.func, scope):
            parameter = parameter_of(receiver, call, node, is_bound=self._is_bound(receiver, call.func, scope))
            handling = "unknown" if parameter is None else self._handling(receiver, parameter)
            found.append(Given(receiver.name, handling))
        return min(found, key=lambda given: FIRST.index(given.handling)) if found else None

    def _receivers(self, func: libcst.BaseExpression, scope: Scope) -> Sequence[RawFunction]:
        """Return the function that is called, with those that the class of the object may have in its place."""
        symbols, found = self._symbols, self._symbols.definitions_behind(func, scope)
        if len(found) != 1:
            return ()  # which of its definitions runs is not known
        if not isinstance(func, libcst.Attribute):
            return found if found[0].scope.owner is None else ()  # a method under another name has its object already
        holder = func.value
        if symbols.reads_class(holder, scope) or symbols.origins.value(holder, scope).given is not None:
            return found  # for a class, ``super()`` and an object that is made in sight, no other class counts
        return [*found, *self._in_place_of(found[0], symbols.type_of(holder, scope))]

    def _in_place_of(self, method: RawFunction, cls: str | None) -> list[RawFunction]:
        """Return the methods that an object known to be a ``cls`` may have in the place of ``method``."""
        if (method.name, cls) not in self._others:
            symbols, others = self._symbols, self._graph.overrides.get(method.name, ())
            own = {symbols.find_method(one, method.node.name.value) for one in symbols.family(cls or "")}
            kept = others if None in own else [name for name in others if name in own]
            found = [raw for name in kept for raw in symbols.definitions_of(name, rebound=True)]
            self._others[method.name, cls] = found
        return self._others[method.name, cls]

    def _is_bound(self, function: RawFunction, func: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether Python passes the object of a method, or its class."""
        if function.scope.owner is None or not isinstance(func, libcst.Attribute):
            return False
        is_read = self._symbols.reads_class(func.value, scope) and self._symbols.super_class(func.value, scope) is None
        return function.scope.receiver != "instance" or not is_read

    def _handled_by(self, call: libcst.Call, node: libcst.BaseExpression, scope: Scope) -> Handling | None:
        given = self._given(call, node, scope)
        return None if given is None else given.handling

    def runs(self, function: RawFunction, parameter: str) -> bool:
        """Tell whether a function certainly calls the one that it gets as ``parameter`` without awaiting it."""
        return self._handling(function, parameter) in {"called", "threaded"}

    def _handling(self, function: RawFunction, parameter: str) -> Handling:
        key = (function, parameter)
        if key not in self._handled:
            self._handled[key] = "read"  # a function that only gives it to itself does nothing else with it
            self._handled[key] = self._read_handling(function, parameter)
        return self._handled[key]

    def _read_handling(self, function: RawFunction, parameter: str) -> Handling:
        """Return what a function does with the function that it gets as ``parameter``, also under other names."""
        decorators = self._symbols.function_of[function.scope].decorators
        if not all(is_transparent(decorator, self._symbols) for decorator in decorators) or is_stub(
            function, self._symbols
        ):
            return "unknown"
        found: set[Handling] = {"read"}
        run = run_in(function, self._symbols)
        for name, uses in self._names_in(function, parameter):
            if uses.is_open or uses.is_in_closure:
                return "unknown"
            lost = [call for call in without_await(function, name, self._symbols) if call not in uses.in_lambda]
            found |= {"called"} if lost else {"awaited"} if calls_of(function, name) else set()
            for call, node in uses.given:
                if not self._asks(call, function.scope):
                    handling = self._handling_of(call, node, function.scope)
                    if handling == "called" and call in run:  # as ``gather(*map(function, items))`` does
                        is_own = self._given(call, node, function.scope) is not None
                        gives_on = self._symbols.resolve(call.func, function.scope) in names.GIVE_IT_ON
                        is_right = self._gives_back(call, node, function.scope) if is_own else gives_on
                        handling = "awaited" if is_right else "called"
                    found.add(handling)
                elif len(lost) < len(calls_of(function, name)):
                    return "awaited"  # there is another way for one that is none
        return next(handling for handling in FIRST if handling in found)

    def _names_in(self, function: RawFunction, parameter: str) -> Iterator[tuple[str, _Uses]]:
        """Yield the names that a parameter has in its function, each with what is done with it there."""
        named, seen = [parameter], {parameter}
        while named:
            name = named.pop()
            uses = _Uses(name, function.scope)
            function.node.body.visit(uses)
            yield name, uses
            named += uses.others - seen
            seen |= uses.others

    def calls_from(self, reference: ValueReference) -> Iterator[libcst.Call]:
        """Yield the calls in sight of a function from where it is given or kept, also those further on."""
        for receiver, name, _ in self._named_from(reference):
            yield from calls_of(receiver, name)
        yield from (site.node for site in self._calls_of([reference.node]))

    def given_from(self, reference: ValueReference) -> Iterator[libcst.Call]:
        """Yield the calls that get a function from where it is given or kept, as those of a thread do."""
        yield from (call for _, _, uses in self._named_from(reference) for call, _ in uses.given)
        yield from (call for call, _ in self.tables.given_to(reference.node))

    def calls_in(
        self, call: libcst.Call, node: libcst.BaseExpression, scope: Scope
    ) -> Iterator[tuple[RawFunction, libcst.Call, Values]]:
        """
        Yield the calls of ``node``, an argument of a call, that the functions which get it make.

        Each comes with its function, and with what that is given when ``call`` leads to it.
        """
        known: dict[Scope, Values] = {}
        for receiver, name, _, (giver, at) in self._named_in([(call, node, scope)]):
            known[receiver.scope] = self._symbols.origins.passed(receiver, giver, at, known.get(at, ()))
            yield from ((receiver, found, known[receiver.scope]) for found in calls_of(receiver, name))

    def given_in(self, call: libcst.Call, node: libcst.BaseExpression, scope: Scope) -> set[Scope]:
        """Return the scopes of the functions that get ``node``, an argument of a call, also from each other."""
        return {receiver.scope for receiver, *_ in self._named_in([(call, node, scope)])}

    def _named_from(self, reference: ValueReference) -> Iterator[tuple[RawFunction, str, _Uses]]:
        """Yield the functions that get one, also from each other, with each name that it has there and its uses."""
        node, given = self.passing(reference)
        found = self._named_in([] if given is None else [(given, node, self._scope(reference))])
        yield from ((receiver, name, uses) for receiver, name, uses, _ in found)

    def _named_in(
        self, pending: list[tuple[libcst.Call, libcst.BaseExpression, Scope]]
    ) -> Iterator[tuple[RawFunction, str, _Uses, tuple[libcst.Call, Scope]]]:
        """Yield the same for the arguments of some calls, each with the call that gives it, and the scope of that."""
        seen: set[tuple[RawFunction, str | None]] = set()
        while pending:
            call, node, scope = pending.pop()
            for receiver in self._receivers(call.func, scope):
                name = parameter_of(receiver, call, node, is_bound=self._is_bound(receiver, call.func, scope))
                if name is None or (receiver, name) in seen:
                    continue
                seen.add((receiver, name))
                for own, uses in self._names_in(receiver, name):
                    yield receiver, own, uses, (call, scope)
                    pending += [(call, node, receiver.scope) for call, node in uses.given]

    def given_on(
        self, site: Site[libcst.Call], node: libcst.BaseExpression
    ) -> list[tuple[libcst.Call, libcst.BaseExpression]]:
        """
        Return the calls to which a function of the project gives ``node``, an argument of a call of it.

        Each comes with the name that it has there. There are none when more is done with it, as in ``partial``.
        """
        call, found = site.node, list[tuple[libcst.Call, libcst.BaseExpression]]()
        for receiver in self._receivers(call.func, site.scope):
            name = parameter_of(receiver, call, node, is_bound=self._is_bound(receiver, call.func, site.scope))
            if name is None:
                return []
            for own, uses in self._names_in(receiver, name):
                is_changed = any(not isinstance(given, libcst.Name) for _, given in uses.given)
                if uses.is_open or uses.is_in_closure or is_changed or calls_of(receiver, own):
                    return []
                found += uses.given
        return found

    def _asks(self, call: libcst.Call | None, scope: Scope) -> bool:
        """Tell whether a call asks if its argument is a coroutine function, also about what it is a wrapper of."""
        name = None if call is None else self._symbols.resolve(call.func, scope)
        if call is not None and name == names.UNWRAP:
            return self._asks(self._graph.code.receivers.get(call), scope)
        return name in names.ASKS_FOR_COROUTINE

    def _handling_of(self, call: libcst.Call, node: libcst.BaseExpression, scope: Scope) -> Handling:
        """Return what a call does with a function that is one of its arguments."""
        name = self._symbols.resolve(call.func, scope) or ""
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        if name in names.THREAD_OFFLOADS | names.THREAD_CONSUMERS or method in names.THREAD_CONSUMER_METHODS:
            return "threaded"
        if name in names.SYNC_CONSUMERS or method in names.SYNC_CONSUMER_METHODS:
            return "called"
        if name in names.ONLY_READ:
            return "read"
        given = self._given(call, node, scope)
        return "unknown" if given is None else given.handling

    # -- kept in a table or an object ------------------------------------------------------------------------------

    @cached_property
    def tables(self) -> Tables:
        """What the tables and objects of the project are used for."""
        return Tables(self._symbols, self._graph, self._handled_by, self._more, self._unsure)

    def kept(self, reference: ValueReference, is_run: Callable[[Site[libcst.Call]], bool]) -> Kept:
        """
        Return what is done with a function where the source keeps it.

        ``is_run`` tells whether a call is awaited, or its coroutine given to something that runs it. One that is not
        may be the way for a plain function, where its own function asks and awaits another one; so may a thread.
        """
        own, call = set(), reference.call
        while call is not None:  # what a function of the project does with it here is read by ``given_to``
            own.add(call)
            call = self._graph.code.receivers.get(call)
        return self._kept_in_all([reference.node], is_run, own)

    def kept_by(self, node: libcst.BaseExpression, is_run: Callable[[Site[libcst.Call]], bool]) -> Kept:
        """Return the same for the functions that some code puts in a table: ``alone`` when it is not known where."""
        nodes = self.tables.put_in(node)
        return self._kept_in_all(nodes, is_run) if nodes else Kept("alone")

    def _kept_in_all(
        self,
        nodes: Sequence[libcst.BaseExpression],
        is_run: Callable[[Site[libcst.Call]], bool],
        own: AbstractSet[libcst.Call] = frozenset(),
    ) -> Kept:
        """Return the same, also for the attributes of objects that are not known: these may have the functions."""
        found = self._kept(nodes, is_run, own)
        attributes = dict.fromkeys(name for node in nodes for name in self.tables.attributes_with(node))
        for attribute in attributes if found.handling in {"awaited", "alone"} else ():
            # ``self.commit = session.commit`` reads another object where it names the function.
            reads = [read for read in self.tables.unknown_reads(attribute) if read not in nodes]
            other = self._kept(reads, is_run)
            if other.node is not None and not other.handling == found.handling == "awaited":
                is_dropped = other.handling in {"called", "threaded"}
                return replace(other, handling="unknown", attribute=attribute, is_dropped=is_dropped)
        return found

    def _kept(
        self,
        nodes: Sequence[libcst.BaseExpression],
        is_run: Callable[[Site[libcst.Call]], bool],
        own: AbstractSet[libcst.Call] = frozenset(),
    ) -> Kept:
        """Return the same for one place that names a function, or for the reads of an attribute that may have it."""
        sites = self._calls_of(nodes)
        asking = {name for node in nodes for name in self.tables.asked_by(node)}
        in_way = {site.caller for site in sites if is_run(site)} & asking if asking else asking
        lost = [site for site in sites if not is_run(site) and site.caller not in in_way]
        if lost:
            return Kept("called", lost[0].caller, lost[0].module, lost[0].node, more=(*lost[1:],))
        first = next(iter(sites), None)
        gone = min(
            (gone for node in nodes if (gone := self.tables.given_away(node, without=in_way)) is not None),
            key=lambda gone: self._place(gone.scope.module, gone.node),
            default=None,
        )
        given = next((place for node in nodes if (place := self.tables.awaited_at(node)) is not None), None)
        if gone is None and (first is not None or given is not None):
            # An object may be read, or given away, where the table that it has is not followed.
            other = next((place for node in nodes if (place := self.tables.read_elsewhere(node)) is not None), None)
            if other is not None:
                place, attribute = other
                handling = "unknown" if attribute else "given"
                return Kept(handling, place.scope.name, place.scope.module, place.node, attribute)
            if first is not None:
                return Kept("awaited", first.caller, first.module, first.node)
        if gone is None and given is not None:
            return Kept("awaited", given.scope.name, given.scope.module, given.node)
        if gone is None:
            return Kept("alone")
        handling: KeptHandling = "alone" if first is None and given is None else "given"
        if (
            gone.call is not None
            and gone.call not in own
            and any(self.tables.gives(gone.node, gone.scope, node) for node in nodes)
        ):
            found = self._handling_of(gone.call, gone.node, gone.scope)
            handling = found if found in {"called", "threaded"} else handling  # type: ignore[assignment]
        return Kept(handling, gone.scope.name, gone.scope.module, gone.node)

    def _calls_of(self, nodes: Sequence[libcst.BaseExpression]) -> Sequence[Site[libcst.Call]]:
        """Return the calls from these places in the order of the source."""
        key = tuple(nodes)
        if key not in self._sites:
            sites = [site for node in nodes for site in self.tables.calls_of(node)]
            self._sites[key] = sorted(sites, key=lambda site: self._place(site.module, site.node))
        return self._sites[key]

    def _place(self, module: str, node: libcst.CSTNode | None) -> tuple[str, int, int]:
        span = self._symbols.span_of(module, node)  # type: ignore[arg-type]
        return module, span.line, span.column


def _names_given(call: libcst.Call) -> set[str]:
    """Return the names that are arguments of a call."""
    return {arg.value.value for arg in call.args if isinstance(arg.value, libcst.Name)}


def _keyword(call: libcst.Call, node: libcst.BaseExpression) -> str | None:
    """Return the name of the parameter that a call gives an argument to, if it says it."""
    return next((arg.keyword.value for arg in call.args if arg.value is node and arg.keyword is not None), None)


def is_stub(function: RawFunction, symbols: SymbolIndex) -> bool:
    """Tell whether a method is only there for others to take its place."""
    if function.enclosing.kind != "class":
        return False
    decorators = symbols.function_of[function.scope].decorators
    is_abstract = names.ABSTRACT in decorators or symbols.is_protocol(function.enclosing.name)
    lines: list[libcst.CSTNode] = []
    for statement in function.node.body.body:
        lines += statement.body if isinstance(statement, libcst.SimpleStatementLine) else [statement]
    return is_abstract or all(map(_does_nothing, lines))


def _does_nothing(line: libcst.CSTNode) -> bool:
    """Tell whether a statement is ``...``, ``pass``, a docstring or ``raise NotImplementedError``."""
    match line:
        case libcst.Pass() | libcst.Expr(value=libcst.Ellipsis() | libcst.SimpleString() | libcst.ConcatenatedString()):
            return True
        case libcst.Raise(exc=libcst.Name(value=name) | libcst.Call(func=libcst.Name(value=name))):
            return name == "NotImplementedError"
    return False


class _Uses(libcst.CSTVisitor):
    """
    Collects what a function does with a function that has a name in it, besides calling it.

    ``partial(function, ...)`` and a lambda that returns a call of it stand for the function.
    """

    def __init__(self, name: str, scope: Scope) -> None:
        super().__init__()
        self.given: list[tuple[libcst.Call, libcst.BaseExpression]] = []
        self.others: set[str] = set()
        """The other names that it gets."""
        self.in_lambda: set[libcst.CSTNode] = set()
        """The calls of it in such a lambda, which are made by what gets the lambda."""
        self.is_open = False
        """It is returned, kept, bound again or used in some other way."""
        self.is_in_closure = False
        self._name = name
        self._scope = scope
        self._settled: set[libcst.CSTNode] = set()
        self._depth = 0

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:  # noqa: ARG002
        self._depth += 1

    def leave_FunctionDef(self, original_node: libcst.FunctionDef) -> None:  # noqa: ARG002
        self._depth -= 1

    def visit_Lambda(self, node: libcst.Lambda) -> None:
        self._depth += node not in self._settled

    def leave_Lambda(self, original_node: libcst.Lambda) -> None:
        self._depth -= original_node not in self._settled

    def _settle(self, node: libcst.BaseExpression) -> None:
        """Take a callee for read, down to the name in it."""
        self._settled.add(node)
        match node:
            case libcst.Attribute(value=inner) | libcst.Call(args=[libcst.Arg(value=inner), *_]):
                self._settle(inner)

    def _stands_for_it(self, node: libcst.BaseExpression) -> bool:
        """Tell whether an expression is the function or stands for it, and take it for read then."""
        if isinstance(node, libcst.Lambda) and isinstance(node.body, libcst.Call):
            is_it = calls_function(node.body.func, self._name)
            if is_it:
                self._settled.add(node)
                self.in_lambda.add(node.body)
            return is_it
        is_it = calls_function(node, self._name)
        if is_it:
            self._settle(node)
        return is_it

    def visit_Call(self, node: libcst.Call) -> None:
        if calls_function(node.func, self._name):
            self._settle(node.func)
        for place, arg in enumerate(node.args):
            is_taken = node in self._settled and place == 0  # ``partial(function)`` that stands for it
            if not is_taken and not calls_function(node, self._name) and self._stands_for_it(arg.value):
                self.given.append((node, arg.value))
            if arg.keyword is not None:
                self._settled.add(arg.keyword)

    def visit_Assign(self, node: libcst.Assign) -> None:
        match node.targets:
            case [libcst.AssignTarget(target=libcst.Name(value=name) as target)]:
                is_own = name == self._name
                is_single = len(self._scope.bindings.get(name, ())) == 1
                if is_own and is_single:
                    self._settled.add(target)  # where it gets the function
                elif self._depth == 0 and (is_own or is_single) and self._stands_for_it(node.value):
                    self._settled.add(target)
                    self.others |= set() if is_own else {name}

    def visit_Attribute(self, node: libcst.Attribute) -> None:
        self._settled.add(node.attr)
        if node.attr.value != "__call__":
            self._settled.add(node.value)

    def visit_Comparison(self, node: libcst.Comparison) -> None:
        self._settled |= {node.left, *(target.comparator for target in node.comparisons)}

    def visit_Name(self, node: libcst.Name) -> None:
        if node.value == self._name:
            self.is_in_closure = self.is_in_closure or self._depth > 0
            self.is_open = self.is_open or node not in self._settled
