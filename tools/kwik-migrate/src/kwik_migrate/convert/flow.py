"""
Where the values of a project come from, followed back through its code, and what becomes of its transactions.

A transaction that ``session.begin()`` gives may be entered, awaited or ended in another place than where it is made, so
each such place is followed back to all it may have there. ``Flow`` does that for values of any kind, and
``Transactions`` has the rules for these.
"""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import GIVEN_BACK
from kwik_migrate.convert.inference import ASYNC_MANAGER, argument
from kwik_migrate.convert.scopes import Assigned, Derived, Entered, Received

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Sequence

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex

    Placed = tuple[libcst.BaseExpression, Scope]
    """An expression with the scope that evaluates it."""

EnteredWith = Literal["async", "sync"]
END_OF_CONNECTIONS = "close"
"""A coroutine of the async transaction of a connection, and nothing that the one of a session has."""
ENDS = frozenset({"commit", "rollback", END_OF_CONNECTIONS, names.PLAIN_ENTER})
"""The methods of a sync transaction that an async one has as coroutines, or not at all."""


class Flow:
    """Follows the values of a project back to where they come from."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, to_async: Collection[str]) -> None:
        """Answer for the code of a project whose functions ``to_async`` become coroutine functions."""
        self.symbols, self.code, self.callers = symbols, graph.code, graph.callers
        self._to_async = to_async

    def behind(self, *starts: Placed) -> dict[Placed, Placed]:
        """
        Return expressions with all that their values may come from, each with the first of ``starts`` that leads to it.

        A value is followed through:

        - conditional expressions, ``or`` and ``and``, ``:=``, lambdas and ``partial``;
        - containers and comprehensions: an item may be any of those in its container, keys included;
        - variables, and what an assignment puts in an attribute or item. An attribute is the same one for the objects
          of a class, of its bases and of its subclasses, and for one variable whose class is not known; an item, for
          one variable or attribute that has the container;
        - functions of the project, called or only named: what they return. A coroutine function, also one that the
          conversion makes, gives it only where the call is awaited, by the source or by the conversion;
        - parameters: the default, what the callers in sight pass, and what a dependency or a fixture gives;
        - ``with ... as``, for a generator of the project: what it yields.

        It is not followed through anything else: other results of ``await``, ``with`` and loops over a generator, the
        functions of libraries, the methods of a container, such as ``append`` or ``pop``, ``setattr``, attributes set
        by unpacking, and what is passed by code that no call graph has. So what is not found may still be there, and
        what is found is possible and not certain: a variable has all its values at once, whatever their order. A name
        that is bound by unpacking has its own part where the source writes the parts out, and any part elsewhere.
        """
        found = {start: start for start in starts}
        pending = [*reversed(found)]
        while pending:
            placed = pending.pop()
            new = dict.fromkeys([source for source in self._sources(*placed) if source not in found], found[placed])
            found |= new
            pending += new
        return found

    def sync_sources(self, node: libcst.BaseExpression, scope: Scope) -> list[str]:
        """
        Return what gives the sync session, engine or factory that an expression may be, by its name in the project.

        That is a function which returns or yields it, the outermost one, as a dependency is. Without one, it is the
        factory or engine of the project that a call makes it with.
        """
        value, raws = self.symbols.origins.value, self.symbols.raw_functions
        found, givers = dict.fromkeys([(node, scope)]), dict[str, None]()
        pending = [*found]
        for placed in pending:  # it grows
            for source, at in (*self._sources(*placed), *self.entered_as(*placed), *self._iterated(*placed)):
                raw = raws.get(at)
                if raw is not None and source in (*raw.returned, *raw.yielded) and value(source, at).is_sync:
                    givers[at.name] = None
                elif (source, at) not in found:
                    found[source, at] = None
                    pending.append((source, at))
        calls = [(one.func, at, value(one, at)) for one, at in found if isinstance(one, libcst.Call)]
        makers = [(func, at) for func, at, made in calls if made.is_sync]
        # What has the method, as in ``Own.begin()`` and ``engine.connect()``.
        makers += [(func.value, at) for func, at, _ in calls if isinstance(func, libcst.Attribute)]
        named = dict.fromkeys(self.symbols.resolve(maker, at) or "" for maker, at in makers if value(maker, at).is_sync)
        return [*givers] or [name for name in named if self.symbols.variable_bindings(name)]

    def all_sync_sources(self, node: libcst.BaseExpression, scope: Scope) -> list[str]:
        """Return the same with what gives each of them its session, up to the factory or engine."""
        found = self.sync_sources(node, scope)
        for name in found:  # it grows
            for raw in self.symbols.definitions_of(name):
                given = _values((*raw.returned, *raw.yielded), raw.scope)
                found += [one for placed in given for one in self.sync_sources(*placed) if one not in found]
        return found

    def entered_as(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[Placed]:
        """Yield what a ``with`` enters that binds a variable: a session gives itself there."""
        _, bindings = self.symbols.possible_bindings(node.value, scope) if isinstance(node, libcst.Name) else ("", ())
        yield from ((one.context, one.scope) for one in bindings if isinstance(one, Entered))

    def _iterated(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[Placed]:
        """Yield what a generator of the project yields, for a call of ``next`` and the variable of a loop over it."""
        _, bindings = self.symbols.possible_bindings(node.value, scope) if isinstance(node, libcst.Name) else ("", ())
        read = [(one.source, one.scope) for one in bindings if isinstance(one, Derived) and one.path == (None,)]
        if isinstance(node, libcst.Call) and self.symbols.resolve(node.func, scope) == "builtins.next" and node.args:
            read.append((node.args[0].value, scope))
        for made, at in self.behind(*read):
            for info in self.symbols.functions_behind(made.func, at) if isinstance(made, libcst.Call) else ():
                yield from _values(self.symbols.raw_functions[info.scope].yielded, info.scope)

    def managers(self, node: libcst.BaseExpression, scope: Scope) -> list[tuple[EnteredWith, str]]:
        """Return what makes the context managers of the project behind an expression, with what can enter each."""
        return [found for placed in self.behind((node, scope)) if (found := self._manager(*placed)) is not None]

    def _manager(self, node: libcst.BaseExpression, scope: Scope) -> tuple[EnteredWith, str] | None:
        """Return the context manager that an expression names, or the method that enters its object."""
        symbols = self.symbols
        found, cls = symbols.functions_behind(node, scope), symbols.type_of(node, scope) or ""
        if found and all(ASYNC_MANAGER in info.decorators for info in found):
            return "async", found[0].name
        if found and all(names.CONTEXT_MANAGER in info.decorators for info in found):
            return "sync", found[0].name
        if cls and (entry := symbols.async_entry(cls)) is not None:
            return "async", entry
        return ("sync", plain) if cls and (plain := symbols.find_method(cls, names.PLAIN_ENTER)) else None

    def _sources(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[Placed]:
        """Yield what an expression takes its value from; for a function, what it returns."""
        match node:
            case (
                libcst.IfExp(body=left, orelse=right)
                | libcst.BooleanOperation(left=left, right=right)
                | libcst.DictComp(key=left, value=right)
            ):
                yield from ((left, scope), (right, scope))
            case libcst.NamedExpr(value=value) | libcst.Subscript(value=value) | libcst.Lambda(body=value):
                yield value, scope
            case libcst.ListComp(elt=value) | libcst.SetComp(elt=value) | libcst.GeneratorExp(elt=value):
                yield value, scope
            case libcst.Tuple() | libcst.List() | libcst.Set() | libcst.Dict():
                yield from _values((part.value for part in node.elements), scope)
                yield from _values((part.key for part in node.elements if isinstance(part, libcst.DictElement)), scope)
            case libcst.Call(func=func):
                if node not in self.code.awaited:  # the conversion puts ``await`` before a call of what it makes async
                    yield from self._returned(func, scope, lambda info: info.name in self._to_async)
                is_given_back = self.symbols.resolve(func, scope) in GIVEN_BACK
                yield (argument(node, 0) if is_given_back else None) or func, scope
            case libcst.Await(expression=libcst.Call(func=func)):
                yield from self._returned(func, scope, self._is_coroutine)
            case libcst.Name() | libcst.Attribute():
                yield from self._returned(node, scope, lambda info: not self._is_coroutine(info))
                yield from self._stored_in(node, scope)
                yield from self._assigned(node, scope)

    def _is_coroutine(self, info: FunctionInfo) -> bool:
        return info.is_async or info.name in self._to_async

    def _returned(
        self, function: libcst.BaseExpression, scope: Scope, counts: Callable[[FunctionInfo], bool]
    ) -> Iterator[Placed]:
        """Yield what the functions that an expression may name return, without those that do not count."""
        for info in self.symbols.functions_behind(function, scope):
            if counts(info):
                yield from _values(self.symbols.raw_functions[info.scope].returned, info.scope)

    # -- variables, attributes and items -----------------------------------------------------------------------

    def _assigned(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[Placed]:
        """Yield what a variable is bound to, or an attribute in the body of its class or module."""
        bindings = self.symbols.variable_bindings(self.symbols.resolve(node, scope))
        if not bindings and isinstance(node, libcst.Name):
            _, bindings = self.symbols.possible_bindings(node.value, scope)
        for binding in bindings:
            yield from self._bound(binding)

    def _bound(self, binding: Binding) -> Iterator[Placed]:
        """Yield what a binding gives to its name."""
        match binding:
            case Assigned(value=value, scope=scope) if value is not None:
                yield value, scope
            case Derived(source=source, scope=scope, path=path):
                yield from _values(_parts(source, path), scope)
            case Entered(context=libcst.Call(func=func), scope=scope):
                for info in self.symbols.functions_behind(func, scope):
                    yield from _values(self.symbols.raw_functions[info.scope].yielded, info.scope)
            case Received(function=function, position=position):
                yield from self._passed(function, position)
                yield from self.injected(function, function.parameters[position][1])

    def _stored_in(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[Placed]:
        """Yield what is assigned to an attribute, or to the items of a container."""
        for key in self._keys(node, scope):
            match key:
                case str(cls), name:
                    related = dict.fromkeys((*self.symbols.family(cls), *self.symbols.mro(cls)))
                    yield from (placed for one in related for placed in self._stored.get((one, name), ()))
                case _:
                    yield from self._stored.get(key, ())

    @cached_property
    def _stored(self) -> dict[object, list[Placed]]:
        """What is assigned to attributes and items, by the ``_keys`` of its place."""
        stored = [(target, site.scope, site.node) for target, site in self.code.stored]
        stored += [(site.node.target, site.scope, site.node.value) for site in self.code.declared if site.node.value]
        found: dict[object, list[Placed]] = {}
        for target, scope, value in stored:
            for key in self._keys(target, scope):
                found.setdefault(key, []).append((value, scope))
        return found

    def _keys(self, node: libcst.BaseExpression, scope: Scope) -> list[object]:
        """
        Return what tells a variable or attribute from the others, wherever it is named; an item has its container's.

        That of an attribute has the class of the object. For a variable without a type, it is that of what the variable
        is bound to, or of what the callers in sight pass; when there is none, the variable itself takes its place.
        """
        symbols = self.symbols
        match node:
            case libcst.Name(value=name):
                return [symbols.resolve(node, scope) or (symbols.possible_bindings(name, scope)[0], name)]
            case libcst.Attribute(value=holder, attr=libcst.Name(value=name)):
                classes = [symbols.type_of(holder, scope)]
                if classes == [None] and isinstance(holder, libcst.Name):
                    classes = [symbols.type_of(*placed) for placed in self._assigned(holder, scope)]
                return [(key, name) for key in [*filter(None, classes)] or self._keys(holder, scope)]
            case libcst.Subscript(value=container):
                return self._keys(container, scope)
        return []

    # -- parameters --------------------------------------------------------------------------------------------

    def _passed(self, function: RawFunction, position: int) -> Iterator[Placed]:
        """Yield the default of a parameter, and what the callers in sight pass."""
        kind, param = function.parameters[position]
        place = position if function.scope.owner is None else position - 1
        if param.default is not None:
            yield param.default, function.enclosing
        for passing in self.callers.get(function, ()):
            args = () if passing.call is None else passing.call.args
            if kind.startswith("var_") or any(arg.star for arg in args):
                yield from _values((arg.value for arg in args), passing.scope)
            elif passing.call and (given := argument(passing.call, place, param.name.value)) is not None:
                yield given, passing.scope

    def injected(self, function: RawFunction, param: libcst.Param) -> Iterator[Placed]:
        """Yield what pytest or FastAPI fills a parameter with: what a fixture or dependency returns or yields."""
        symbols = self.symbols
        is_requested = param.name.value in symbols.fixture_parameters(function)
        fixtures = symbols.fixtures_filling(function, param.name.value) if is_requested else []
        found = [one.function for one in fixtures if one is not None and one.function is not None]
        markers = [] if param.default is None else [(param.default, function.enclosing)]
        if param.annotation is not None:
            markers += symbols.annotation_metadata(param.annotation.annotation, function.outer)
        for marker, scope in markers:
            if isinstance(marker, libcst.Call) and symbols.resolve(marker.func, scope) in names.DEPENDENCY_MARKERS:
                target = argument(marker, 0, "dependency")
                infos = () if target is None else symbols.functions_behind(target, scope)
                found += [symbols.raw_functions[info.scope] for info in infos]
        for raw in found:
            yield from _values(raw.yielded if raw.is_generator else raw.returned, raw.scope)


def _values(expressions: Iterable[libcst.BaseExpression], scope: Scope) -> Iterable[Placed]:
    return ((value, scope) for value in expressions)


def _parts(node: libcst.BaseExpression, path: Sequence[int | None]) -> Iterator[libcst.BaseExpression]:
    """Yield the parts of an expression that ``path`` leads to, or all of it where it does not show its parts."""
    match node:
        case _ if not path:
            yield node
        case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
            stars = (place for place, element in enumerate(elements) if isinstance(element, libcst.StarredElement))
            if path[0] is not None and path[0] < next(stars, len(elements)):
                elements = elements[path[0] :][:1]
            for element in elements:
                is_starred = isinstance(element, libcst.StarredElement)  # its value has the items
                yield from _parts(element.value, (None, *path[1:]) if is_starred else path[1:])
        case libcst.ListComp(elt=elt) | libcst.SetComp(elt=elt) | libcst.GeneratorExp(elt=elt):
            yield from _parts(elt, path[1:])
        case _:
            yield node


class Transactions:
    """
    Tells which async context managers, such as transactions, nothing starts, and which are ended without ``await``.

    One is started when it is awaited, entered with ``async with`` or started by hand. What code out of sight gets may
    be started there: what is passed to it, what a generator yields, and what a function without a caller in sight
    returns. A call by the name of such a function, on an object that nothing shows to have it, is no caller. When it
    ends the transaction without ``await``, that ``commit()`` is a call that ``report_calls`` has; ``with x.begun()``
    has no entry.
    """

    def __init__(
        self, flow: Flow, awaits: Callable[[Site[libcst.Call]], bool], settles: Callable[[Site[libcst.Call]], bool]
    ) -> None:
        """
        Answer for the project whose values ``flow`` follows.

        ``awaits`` tells whether the conversion awaits a call, and ``settles`` whether it does so or reports it.
        """
        self.flow, self._awaits, self._settles = flow, awaits, settles
        self._symbols, self._code = flow.symbols, flow.code

    def is_left(self, node: libcst.BaseExpression) -> bool:
        """Tell whether nothing starts what an expression gives, or may do so, or a plain ``with`` enters it."""
        return node not in self.started and (node in self.entered or node not in self._passed_on)

    @cached_property
    def started(self) -> set[libcst.CSTNode]:
        """What is started, with all it may come from, and what the conversion begins with ``await`` in its place."""
        starts, begun = [(site.node, site.scope) for site in self._code.started], set()
        for site in self._code.calls:
            match site.node.func:
                case libcst.Attribute(value=value, attr=libcst.Name(value=method)) if method in names.STARTS:
                    starts.append((value, site.scope))
                case libcst.Attribute(attr=libcst.Name(value=method)) if method in names.BEGINS and self._awaits(site):
                    begun.add(site.node)
        return begun | {node for node, _ in self.flow.behind(*starts)}

    @cached_property
    def ended(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        """
        What is ended, or entered by hand, by a call that nothing awaits, with that call.

        Whatever starts it, that call does nothing in the source. What ``await`` gives of a transaction is the
        transaction. When there are several, a call that the conversion settles comes last.
        """
        calls: dict[Placed, Site[libcst.Call]] = {}
        for site in self._code.calls:
            match site.node.func:
                case libcst.Attribute(value=value, attr=libcst.Name(value=method)) if method in ENDS:
                    if method == names.PLAIN_ENTER or (
                        site.node not in self.started and site.node not in self._passed_on
                    ):
                        calls[value, site.scope] = site
        starts = sorted(calls, key=lambda start: self._settles(calls[start]))
        return {node: calls[start] for node, start in self.behind(*starts).items()}

    @cached_property
    def entered(self) -> dict[libcst.CSTNode, Placed]:
        """What any ``with`` enters, with all it may come from, and what is awaited on the way: each with the item."""
        return self.behind(*((site.node, site.scope) for site in self._code.entered))

    def behind(self, *starts: Placed) -> dict[libcst.CSTNode, Placed]:
        """Return what ``starts`` may come from, also through an ``await``: each with the one that leads to it."""
        found = self.flow.behind(*starts)
        awaited = {
            (node.expression, at): start for (node, at), start in found.items() if isinstance(node, libcst.Await)
        }
        found = {placed: awaited[start] for placed, start in self.flow.behind(*awaited).items()} | found
        return {node: start for (node, _), start in found.items()}

    def ends_in_vain(self, node: libcst.BaseExpression) -> bool:
        """Tell whether something ends what an expression gives without ``await``, or before anything starts it."""
        call = self.ended.get(node)
        return call is not None and not (node in self.started and self._settles(call))

    @cached_property
    def _known(self) -> dict[libcst.Call, list[RawFunction]]:
        """The functions of the project that each call leads to."""
        found: dict[libcst.Call, list[RawFunction]] = {}
        for raw, given in self.flow.callers.items():
            for passing in given:
                if passing.call is not None:
                    found.setdefault(passing.call, []).append(raw)
        return found

    @cached_property
    def _passed_on(self) -> set[libcst.CSTNode]:
        """What code out of sight gets, with all it may come from."""
        starts = [
            (arg.value, site.scope)
            for site in self._code.calls
            if site.node not in self._known and not self._starts_nothing(site.node.func, site.scope)
            for arg in site.node.args
        ]
        for raw in self._symbols.raw_functions.values():
            starts += _values(raw.yielded if raw in self.flow.callers else [*raw.yielded, *raw.returned], raw.scope)
        return {node for node, _ in self.flow.behind(*starts)}

    def _starts_nothing(self, func: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a function out of sight is taken not to start what it is given, nor to pass it on."""
        name = self._symbols.resolve(func, scope) or ""
        is_enter = isinstance(func, libcst.Attribute) and names.ENTERS.get(func.attr.value) == "entered"
        return is_enter or (name.startswith("builtins.") and name not in names.CONTAINERS)
