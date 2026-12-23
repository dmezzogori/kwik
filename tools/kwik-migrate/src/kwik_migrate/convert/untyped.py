"""
What functions do with an async session, engine or connection that only a call shows them to have.

``def load(db): return db.scalar(1)`` says nothing of ``db``. When a call in async code passes a session, the method is
a coroutine there; other callers may pass something else, so the call is reported and not awaited. A function is read
once for each kind of values that calls pass to it, also through other functions, variables, attributes of objects and
items of containers. What a function is given where it is passed on to something that calls it counts as well, and so
does what a call gives it that finds it in a table, a registry or a parameter, or as a method of an object there.

No edge leads to a class out of a table, as in ``TABLE[key](session).run()``: the objects that such calls make are
noted, and what their methods do with them is asked in a second reading. Not seen: a class that is found any other way,
as in ``find(key)(session)``, or that a decorator puts in the table.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING, override

import libcst

from kwik_migrate.convert import arguments, names
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.resolve import CONVERTED_OWNERS, Resolved, Unresolved, method_of, resolve_call
from kwik_migrate.convert.scopes import Entered
from kwik_migrate.convert.sync_objects import SyncNeed, listened, may_be_inside, sync_need, value_behind
from kwik_migrate.convert.uses import CallSite, call_in_thread, given_to, handed_to, is_mixed
from kwik_migrate.convert.values import ANYTHING, ASYNC, LITERAL_NONE, PLAIN, SYNC, UNPROVEN, Handed, State, pack
from kwik_migrate.convert.values import Site as FactorySite

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph, ValueReference
    from kwik_migrate.convert.origins import Given
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.uses import Uses
    from kwik_migrate.convert.values import Value

ENTERED = (names.SESSION, names.CONNECTION)
BY_PLACE = frozenset({"positional_only", "positional"})
"""The kinds of parameters that an unpacked argument fills."""
MAX_READINGS = 32
"""How many kinds of values a function is read for."""
MAX_ROUNDS = 5
"""How many times what functions give each other is followed around a circle of calls."""


@dataclass(frozen=True, eq=False)
class UntypedUse:
    """
    A method of an async object that is called, or an async object that ``with`` enters, where no type shows it.

    With ``is_mixed``, one source of the object is certainly sync, and others become async. ``need`` says what a call
    of a library needs a sync object for, when it is one that gets the async one, and ``listened`` is the object that a
    listener is put on. With ``is_managed``, a context manager that the function is given gives the object.
    A ``missing`` method is one that the async object does not have.
    """

    site: CallSite
    code: Site[libcst.BaseExpression]
    target: str
    is_mixed: bool
    need: SyncNeed | None = None
    listened: libcst.BaseExpression | None = None
    missing: Resolved | None = None
    is_managed: bool = False


def awaitable_name(method: str, kind: str | None, symbols: SymbolIndex, *, is_entered: bool) -> str | None:
    """
    Return the name of a method that is awaited, or entered with ``async with``, on an object of ``kind``.

    Without a known kind, it may be that of a session, an engine or a connection. When it may be ``ANYTHING``, it is
    one only by the name of a method that nothing else has.
    """
    if kind == ANYTHING and method not in names.ONLY_OF_ENGINES:
        return None
    owner = CONVERTED_OWNERS.get(kind or "")
    for candidate in CONVERTED_OWNERS.values() if owner is None else (owner,):
        known = method_of(candidate, method, symbols.manifest)
        if known is not None and (known.context_manager if is_entered else known.awaitable):
            return f"{candidate}.{method}" if owner is not None else method
    return None


def missing_method(method: str, kind: str | None, symbols: SymbolIndex) -> Resolved | None:
    """
    Return a method that an object of ``kind`` has only while it is sync, None for others and those of Python.

    One that a class of the project adds to it is none either: nothing shows of which class the object is. The function
    may also get another of these objects, which has the method.
    """
    owner = CONVERTED_OWNERS.get(kind or "")
    if kind is None or owner is None or method.startswith("__") or method in names.STARTS:
        return None
    if any(method_of(one, method, symbols.manifest) is not None for one in CONVERTED_OWNERS.values()):
        return None
    own = (cls for base in (kind, names.ASYNC_CLASSES.get(kind, kind)) for cls in symbols.subclasses(base))
    if any(symbols.find_method(cls, method) in symbols.functions for cls in own):
        return None
    return Resolved(method, "session_unknown", owner)


def given_to_wrapper(
    wrapper: RawFunction, calls: Iterable[libcst.Call], function: FunctionInfo, symbols: SymbolIndex
) -> Given:
    """
    Return the parameters of a wrapper that it passes on, in ``calls``, as the async objects of ``function``.

    They are its sessions, engines and connections, and the objects that have one, as ``self`` may.
    """
    own = {param.name.value for _, param in wrapper.parameters}
    values = [_declared(function, position, symbols) for position in range(len(function.parameters))]
    found: dict[str, Value] = {}
    for call in calls:
        for position, parameter in enumerate(function.parameters):
            passed = argument(call, None if parameter.kind == "keyword_only" else position, parameter.name)
            if values[position] != PLAIN and isinstance(passed, libcst.Name) and passed.value in own:
                found[passed.value] = values[position]
        for position, arg in enumerate(call.args):
            if arg.star == "*" and isinstance(arg.value, libcst.Name) and arg.value.value in own:
                given = [value for value, one in zip(values, function.parameters, strict=True) if one.kind in BY_PLACE]
                if any(value != PLAIN for value in given[position:]):
                    found[arg.value.value] = pack(given[position:])
                break
    return tuple(sorted(found.items()))


def _declared(function: FunctionInfo, position: int, symbols: SymbolIndex) -> Value:
    """Return what the definition of a function says of a parameter: an async object, one that has some, or neither."""
    parameter = function.parameters[position]
    if parameter.annotation in CONVERTED_OWNERS:
        return ASYNC.of_kind(parameter.annotation)
    is_self = position == 0 and function.scope.self_name is not None and function.scope.receiver == "instance"
    cls = function.class_name if is_self else parameter.type
    return symbols.origins.object_of(cls) if cls is not None and symbols.origins.may_have_session(cls) else PLAIN


def _settled(value: Value, bare: Value) -> Value:
    """Return ``bare`` for a value in an object, or a sync one for what nothing rewrites, whatever its annotation is."""
    return SYNC.of_kind(value.kind) if bare == PLAIN and value.state in {State.ASYNC, State.SYNC} else bare


class UntypedReader:
    """Follows the async objects that calls pass."""

    FOLLOWED = State.ASYNC
    """The state of these objects."""

    def __init__(  # noqa: PLR0913, PLR0915
        self,
        symbols: SymbolIndex,
        graph: CallGraph,
        uses: Uses,
        rewritten: AbstractSet[CallSite],
        pinned: AbstractSet[str],
        *,
        converted: AbstractSet[str] = frozenset(),
        reported: AbstractSet[CallSite] = frozenset(),
        handlers: Iterable[str] = (),
        elsewhere: Mapping[libcst.CSTNode, Mapping[str, libcst.Call]] = MappingProxyType({}),
        makers: Mapping[Site[libcst.Call], Iterable[str]] = MappingProxyType({}),
    ) -> None:
        """
        Follow the calls of ``graph``.

        An object is async when the factories it comes from are ``rewritten``, unless a closure of a ``pinned``
        function takes it from there. The call of a session factory is none that is rewritten: what it gives is async
        when the session factory is. The functions that are ``converted`` become coroutine functions. The calls that are
        ``reported`` have a finding, which covers what is done with it.
        SQLAlchemy calls the event ``handlers``: one that is defined in a function sees the variables of it.
        ``elsewhere`` has the functions that calls find where they are kept, as ``Facts.called_elsewhere`` says it, and
        ``makers`` the classes that calls find so, as ``Tables.made_elsewhere`` does.
        """
        self._symbols = symbols
        self._rewritten, self._reported, self._pinned, self._converted = rewritten, reported, pinned, converted
        self._uses = uses
        self._code = graph.code
        self._overrides = graph.overrides
        self._wrappers, self._elsewhere, self._makers = graph.wrappers, elsewhere, makers
        self.made: dict[Site[libcst.Call], dict[str, set[Value]]] = {}
        """The objects with something async that the ``makers`` make, by their classes; their methods are not read."""
        self._callees: dict[libcst.CSTNode, list[str]] = {}
        for edge in graph.edges:
            if edge.kind in {"call", "unproven", "thread"}:
                self._callees.setdefault(edge.node, []).append(edge.callee)
        properties = {edge.node: edge.callee for edge in graph.edges if edge.kind == "implicit"}
        self._reads: dict[Scope, list[tuple[Site[libcst.Attribute], str]]] = {}
        for read in graph.code.reads:
            if read.node in properties:
                self._reads.setdefault(read.scope, []).append((read, properties[read.node]))
        self._calls: dict[Scope, list[Site[libcst.Call]]] = {}
        for site in graph.code.calls:
            if not site.is_quoted:
                self._calls.setdefault(site.scope, []).append(site)
        self._handed: dict[Scope, list[Site[libcst.Call]]] = {}
        handed = {call.reference for call in uses.handed}
        for call in uses.handed:
            self._handed.setdefault(call.site.scope, []).append(call.site)
            self._callees[call.site.node] = [call.edge.callee]
        self._entered: dict[Scope, list[Site[libcst.BaseExpression]]] = {}
        for item in graph.code.entered:
            self._entered.setdefault(item.scope, []).append(item)
            self._read_with(item)
        self._read_own_threads()
        self.given_away: set[str] = set()
        """The methods that are named and not called."""
        self.opening: set[str] = set()
        """The methods that make a session with an async factory of their object, or of another one in reach."""
        self._read_given_methods(graph.references, handed)
        self._methods: dict[Scope, list[ValueReference]] = {}
        for reference in uses.unsure:
            scope = symbols.scope_named(reference.holder, reference.module, reference.span)
            self._methods.setdefault(scope, []).append(reference)
        self.named: dict[libcst.CSTNode, ValueReference] = {}
        """The methods of async objects that are named and not called, each as a reference to that of the object."""
        self._known = {(use.code.node, use.form) for use in (*uses.uses, *uses.listeners)}
        self._named = {reference.function for reference in graph.references if reference not in handed}
        self._named |= {name for found in elsewhere.values() for name in found}
        self._settled = graph.code.awaited
        self._needs: dict[libcst.Call, SyncNeed | None] = {}
        self._handlers = dict.fromkeys(handlers)
        self._factories = {factory.code.node: site for site, factory in uses.factories.items() if site not in rewritten}
        self.stale: set[CallSite] = set()
        """The factories that are not rewritten and make something of an async object, among those in what is read."""
        self.made_async: set[CallSite] = set()
        """The same for the calls of session factories that are async ones, which only their own rewrite changes."""
        self.in_handlers: dict[str, str] = {}
        """The functions that get an async object from an event handler, directly or not, each with the handler."""
        self.elsewhere: set[str] = set()
        """Those that get one from other code."""
        self.found_for: dict[str, str] = {}
        """The methods that a handler calls of an object whose class only its value says, each with the handler."""
        self.async_uses: set[libcst.CSTNode] = set()
        """The calls in what handlers run that are of an async object, by what the code is given or its annotations."""
        self.giving: set[libcst.CSTNode] = set()
        """The calls in the code of handlers that pass on an async session, or make an object with one."""

    def _read_own_threads(self) -> None:
        """Note the ``run`` of each object of the project that is a thread: its ``start`` calls that."""
        for site in (one for calls in self._calls.values() for one in calls):
            cls = self._symbols.resolve(site.node.func, site.scope)
            if cls in self._symbols.classes and self._symbols.is_subclass(cls or "", names.THREAD_CLASS):
                self._note_call_of(site, cls, "run")

    def _read_given_methods(self, references: Iterable[ValueReference], handed: Collection[ValueReference]) -> None:
        """Note a call of each method that is given away as a function: it has its object, whatever calls it."""
        places = {site.node: site for calls in self._calls.values() for site in calls}
        for reference in references:
            site, node = places.get(reference.receiver or reference.call), reference.node
            info = self._symbols.functions[reference.function]
            if site is not None and isinstance(node, libcst.Attribute) and info.scope.receiver == "instance":
                self.given_away.add(reference.function)
                if reference not in handed:  # that call is known, with its arguments
                    self._note_call_of(replace(site, node=node.value), info.class_name, node.attr.value)

    def _read_with(self, item: Site[libcst.BaseExpression]) -> None:
        """Note what a plain ``with`` calls of an object of the project, which gives these methods the object."""
        cls = None if item.node in self._code.awaited else self._symbols.type_of(item.node, item.scope)
        for name in (end.removeprefix(".") for end in names.PLAIN_WITH if cls is not None):
            self._note_call_of(item, cls, name)

    def _note_call_of(self, made: Site[libcst.BaseExpression], cls: str | None, name: str) -> None:
        """Note a call of a method of the object that some code gives, which the source does not have."""
        if (method := self._symbols.find_method(cls or "", name)) in self._symbols.functions:
            call = libcst.Call(libcst.Attribute(made.node, libcst.Name(name)))
            self._handed.setdefault(made.scope, []).append(replace(made, node=call))
            self._callees[call] = [method]

    def read(self, starts: Iterable[Scope], given: Iterable[tuple[RawFunction, Given]] = ()) -> list[UntypedUse]:
        """
        Return what is reached from the calls in the functions ``starts``, which have async objects.

        ``given`` has functions with async objects that no call in sight gives them.
        """
        found: dict[tuple[CallSite, str, bool], UntypedUse] = {}
        read: dict[tuple[RawFunction, bool], set[Given]] = {}
        pending: list[tuple[RawFunction, Given, str | None]] = [(function, values, None) for function, values in given]
        pending += [reached for scope in starts for reached in self._reached_from(scope, (), None)]
        while pending:
            function, given_here, handler = pending.pop()
            values = self._with_event(function.scope, given_here)
            readings = read.setdefault((function, handler is None), set())
            if values in readings or len(readings) == MAX_READINGS:
                continue
            readings.add(values)
            if handler is None:
                self.elsewhere.add(function.name)
            else:
                self.in_handlers.setdefault(function.name, handler)
                self.async_uses.update(self._async_calls(function.scope, values))
            self._read_named(function.scope, values)
            for use in self._uses_in(function.scope, values):
                found.setdefault((use.site, use.target, not use.is_mixed), use)
            pending += self._reached_from(function.scope, values, handler)
        return [found[key] for key in sorted(found)]

    @cached_property
    def _handlers_in(self) -> dict[Scope, list[RawFunction]]:
        """The event handlers that are defined in a function, by the scope of that."""
        found: dict[Scope, list[RawFunction]] = {}
        for function in (one for name in self._handlers for one in self._symbols.definitions_of(name, rebound=True)):
            if function.enclosing.kind == "function":
                found.setdefault(function.enclosing, []).append(function)
        return found

    def _reached_from(
        self, scope: Scope, given: Given, handler: str | None
    ) -> Iterator[tuple[RawFunction, Given, str | None]]:
        """
        Yield the functions that code gives async objects to, and the event handlers that see its variables.

        Each comes with the event handler that runs it, which is ``handler`` for what the code calls.
        """
        for site, function, values in self._passed(scope, given, handler=handler):
            if handler is not None and self._gives_session(site, given):
                self.giving.add(site.node)
            yield function, values, function.name if function.name in self._handlers else handler
        for inner in self._handlers_in.get(scope, ()):
            seen = [libcst.Name(name) for name in scope.bindings if name not in inner.scope.bindings]
            seen = [name for name in seen if not may_be_inside(name, scope, self._symbols)]
            values = ((name.value, self._value(name, scope, given)) for name in seen)
            yield inner, tuple((name, value) for name, value in values if value != PLAIN), inner.name

    def _with_event(self, scope: Scope, given: Given) -> Given:
        """Return what a function is given: an event handler gets what is sync, but for what ``partial`` gives it."""
        function = self._symbols.raw_functions.get(scope) if scope.name in self._handlers else None
        own = [] if function is None else [param.name.value for _, param in function.parameters]
        known = dict(given)
        return (*given, *((name, SYNC) for name in own if name != scope.self_name and name not in known))

    def _gives_session(self, site: Site[libcst.CSTNode], given: Given) -> bool:
        """Tell whether a call passes on a session or a context, or is of an object that the same code makes of one."""
        call = site.node
        args = list(call.args) if isinstance(call, libcst.Call) else []
        if isinstance(call, libcst.Call) and isinstance(call.func, libcst.Attribute):
            maker = value_behind(call.func.value, site.scope, self._symbols)
            args += maker.args if isinstance(maker, libcst.Call) else ()
        values = [self._value(arg.value, site.scope, given) for arg in args]
        return any(
            value.state == State.ASYNC or self._symbols.is_subclass(value.cls or "", names.CONTEXT) for value in values
        )

    def _async_calls(self, scope: Scope, given: Given) -> Iterator[libcst.Call]:
        """Yield the calls of a method of an async object."""
        for site in self._calls.get(scope, ()):
            func = site.node.func
            if isinstance(func, libcst.Attribute) and self._value(func.value, scope, given).state == State.ASYNC:
                yield site.node

    def _found_by_value(self, call: libcst.Call, scope: Scope, given: Given, handler: str) -> Iterator[str]:
        """Yield the method that a call in the code of an event handler runs, when only the value of its object says."""
        if isinstance(call.func, libcst.Attribute):
            holder = self._value(call.func.value, scope, given)
            method = self._symbols.find_method(holder.cls or "", call.func.attr.value)
            if method in self._symbols.functions:
                self.found_for.setdefault(method, handler)
                yield method

    def _passed(
        self,
        scope: Scope,
        given: Given,
        *,
        only: AbstractSet[libcst.CSTNode] | None = None,
        handler: str | None = None,
    ) -> Iterator[tuple[Site[libcst.CSTNode], RawFunction, Given]]:
        """
        Yield the functions that the code of a function gives async objects to, where, and what they are given.

        With ``only``, no other calls are read. In what an event ``handler`` runs, the value of an object says which
        method is called when nothing else does, and what is sync is given too: a function may choose between that and
        the async one of its object.
        """
        for read, name in self._reads.get(scope, ()):
            holder = self._bare(self._symbols.origins.value_for(read.node.value, scope, given), scope)
            for function in self._symbols.definitions_of(name, rebound=True) if holder != PLAIN else ():
                if function.scope.self_name is not None:
                    yield read, function, ((function.scope.self_name, holder),)
        for site in (*self._calls.get(scope, ()), *self._handed.get(scope, ())):
            if site in self._makers:
                self._note_made(site, given)
            if only is None or site.node in only:
                yield from ((site, *one) for one in self._handler_of(site.node, scope, given))
                yield from ((site, *one) for one in self.passed_by(site, given, handler=handler))

    def _note_made(self, site: Site[libcst.Call], given: Given) -> None:
        """Note the async objects that a call makes of classes out of a table, with what its function is ``given``."""
        origins, scope, known = self._symbols.origins, site.scope, dict(given)
        # Of a parameter that is an object, as a context, only its type may say that it has a session.
        own = [arg.value for arg in site.node.args if isinstance(arg.value, libcst.Name)]
        types = {name.value: self._symbols.type_of(name, scope) or "" for name in own if name.value not in known}
        objects = [(name, origins.object_of(type_)) for name, type_ in types.items() if origins.may_have_session(type_)]
        for cls in self._makers[site]:
            made = self._bare(origins.made_by(site.node, cls, scope, (*given, *objects)), scope)
            if made != PLAIN:
                self.made.setdefault(site, {}).setdefault(cls, set()).add(made)

    def passed_by(
        self, site: Site[libcst.Call], given: Given = (), *, handler: str | None = None
    ) -> Iterator[tuple[RawFunction, Given]]:
        """Yield the functions that a call gives async objects to, with what they are given."""
        scope = site.scope
        call = call_in_thread(site.node, scope, self._symbols) or site.node
        callees = self._callees.get(site.node) or ()
        if handler is not None and not callees:
            callees = tuple(self._found_by_value(site.node, scope, given, handler))
        for function, passing in (*self._run_by(call, callees), *self._run_from(site.node)):
            values = self._symbols.origins.passed(function, passing, scope, given)
            bare = ((name, self._bare(value, scope)) for name, value in values)
            kept = tuple((name, value) for name, value in bare if value != PLAIN)
            known = {name for name, _ in kept}
            settled = [(name, replace(value, conditions=frozenset())) for name, value in values if value.is_sync]
            others = () if handler is None else [(name, value) for name, value in settled if name not in known]
            # A function in this one sees its variables, whatever it is given.
            if kept or function.enclosing is scope:
                yield function, (*kept, *others)

    def _handler_of(self, call: libcst.Call, scope: Scope, given: Given) -> Iterator[tuple[RawFunction, Given]]:
        """Yield the method ``x.write`` in ``event.listen(target, "...", x.write)``, with ``x`` as its object."""
        is_listener = self._symbols.resolve(call.func, scope) == names.EVENT_LISTEN
        handler = argument(call, 2, "fn") if is_listener else None
        if isinstance(handler, libcst.Attribute):
            holder = self._bare(self._symbols.origins.value_for(handler.value, scope, given), scope)
            own = self._symbols.definitions_of(self._symbols.find_method(holder.cls or "", handler.attr.value) or "")
            for function in (own or self._symbols.definitions_behind(handler, scope)) if holder != PLAIN else ():
                if function.scope.self_name is not None:
                    yield function, ((function.scope.self_name, holder),)

    def _run_by(self, call: libcst.Call, callees: Iterable[str]) -> Iterator[tuple[RawFunction, libcst.Call]]:
        """
        Yield the functions that a call may run, each with the call as that function gets it.

        The object may be of a class that overrides the method, and a decorator may have a wrapper in its place, which
        gets the object as its first argument. The one for plain functions does not run around a coroutine function.
        """
        for name in dict.fromkeys(name for one in callees for name in (one, *self._overrides.get(one, ()))):
            for function in self._symbols.definitions_of(name, rebound=True):
                yield function, call
            info = self._symbols.functions[name]
            is_method = info.scope.receiver == "instance" and isinstance(call.func, libcst.Attribute)
            first = [libcst.Arg(call.func.value)] if is_method and isinstance(call.func, libcst.Attribute) else []
            wrappers = self._wrappers.get(name, ())
            is_coroutine = info.is_async or name in self._converted
            left_out = self._uses.decorators.of(info).left_out if wrappers and is_coroutine else ()
            for wrapper in wrappers:
                for function in self._symbols.definitions_of(wrapper, rebound=True):
                    if function not in left_out:
                        yield function, call.with_changes(args=[*first, *call.args]) if first else call

    def _run_from(self, call: libcst.CSTNode) -> Iterator[tuple[RawFunction, libcst.Call]]:
        """Yield the functions that a call finds where they are kept, in the same way."""
        for name, passing in self._elsewhere.get(call, {}).items():
            yield from self._run_by(passing, [name])

    def _bare(self, value: Value, scope: Scope) -> Value:
        """
        Return a value without the factories it comes from, and as a plain one when nothing in it is async.

        One that may be a sync object keeps saying so. Of an object that is given nothing async, its class may say it.
        """
        if value.state == State.ASYNC or is_mixed(value):
            sites = self._factories_of(value)
            is_async = bool(sites) or handed_to(value, scope.name).isdisjoint(self._pinned)
            found = replace(value, conditions=frozenset(), cls=None, given=None, item=None)
            return found if is_async and sites <= self._rewritten else PLAIN
        given = [(name, item, self._bare(item, scope)) for name, item in value.given or ()]
        inner = tuple((name, item if item == LITERAL_NONE else _settled(item, bare)) for name, item, bare in given)
        item = None if value.item is None else self._bare(value.item, scope)
        if all(bare == PLAIN for *_, bare in given) and item in {None, PLAIN}:
            origins = self._symbols.origins
            if value.is_sync or not self._factories_of(value) <= self._rewritten:
                # What it is made with says more than its class: a factory that nothing rewrites makes sync sessions.
                parts = [part for _, part in origins.sessions_in(value) if part != value]
                if all(self._bare(part, scope) == PLAIN for part in parts):
                    return PLAIN
            elif value.cls is None or not origins.may_have_session(value.cls):
                return PLAIN
            else:
                return origins.object_of(value.cls)
        return replace(value, conditions=frozenset(), given=inner or None, item=item)

    def _factories_of(self, value: Value) -> frozenset[CallSite]:
        """Return the factories a value comes from, but for the calls of session factories, which change with these."""
        made = frozenset(
            need for need in value.conditions if isinstance(need, FactorySite) and need.factory == names.SESSIONMAKER
        )
        return self._uses.sites_of(value) - (self._uses.sites_of(replace(value, conditions=made)) - self._reported)

    def _read_named(self, scope: Scope, given: Given) -> None:
        """Note the coroutines of async objects that the code of a function names, for something else to call."""
        for reference in self._methods.get(scope, ()):
            func = libcst.ensure_type(reference.node, libcst.Attribute)
            holder = self._value(func.value, scope, given)
            method = awaitable_name(func.attr.value, holder.kind, self._symbols, is_entered=False)
            if method is not None and (holder.state == State.ASYNC or is_mixed(holder)):
                self.named[func] = replace(reference, function=method)

    def _uses_in(self, scope: Scope, given: Given) -> Iterator[UntypedUse]:  # noqa: C901, PLR0912
        for site in self._calls.get(scope, ()):
            # A call of a factory is replaced, so what kwik does in its own is of no matter.
            if site.node in self._factories and scope.name not in names.FACTORY_RESULTS:
                values = (self._symbols.origins.value_for(arg.value, scope, given) for arg in site.node.args)
                if any(self._bare(value, scope).state == self.FOLLOWED for value in values):
                    self.stale.add(self._factories[site.node])
                if self._value(site.node.func, scope, given).state == self.FOLLOWED:
                    self.made_async.add(self._factories[site.node])
            if scope.self_name is not None and isinstance(site.node.func, libcst.Attribute):
                factory = self._value(site.node.func, scope, given)
                if factory.kind == names.SESSIONMAKER and factory.state == self.FOLLOWED:
                    self.opening.add(scope.name)
            # What a thread calls is awaited as well.
            call = arguments.run_elsewhere(site.node, lambda node: self._symbols.resolve(node, scope)) or site.node
            func = call.func
            if not {(site.node, "await"), (func, "await")}.isdisjoint(self._known):
                continue
            yield from self._needs_in(site, scope, given)
            if not isinstance(func, libcst.Attribute):
                continue
            if (site.node, "enter") in self._known or call in self._settled:
                continue
            holder = self._value(func.value, scope, given)
            is_entered = any(item.node is site.node for item in self._entered.get(scope, ()))
            if (holder.state == State.ASYNC or is_mixed(holder)) and self._is_unproven(replace(site, node=call)):
                target = awaitable_name(func.attr.value, holder.kind, self._symbols, is_entered=is_entered)
                # A transaction that is begun and dropped, or that ``with`` begins and ends.
                if target is None and (site.node in self._code.statements or self._is_begun_by_with(site)):
                    target = awaitable_name(func.attr.value, holder.kind, self._symbols, is_entered=True)
                missing = missing_method(func.attr.value, holder.kind, self._symbols) if call is site.node else None
                if target is not None:
                    self.named.pop(func, None)  # a thread runs it, as this one says
                    is_managed = self._is_managed(func.value, scope, given)
                    yield UntypedUse(self._at(site), site, target, is_mixed(holder), is_managed=is_managed)
                elif missing is not None and not self._is_asked_for(func.value, scope):
                    name = f"{missing.owner}.{missing.target}"
                    yield UntypedUse(self._at(site), site, name, is_mixed(holder), missing=missing)
        for item in self._entered.get(scope, ()):
            if (item.node, "enter") in self._known or item.node in self._settled:
                continue
            if item.node in self._uses.settled:
                continue  # an annotation allows a context manager too, and the calls in sight all give one
            is_call = isinstance(item.node, libcst.Call)
            if is_call and self._value(item.node.func, scope, given).kind != names.SESSIONMAKER:
                continue  # what a method gives is read with the calls, and a function may give a context manager
            value = self._value(item.node, scope, given)
            if (value.state == State.ASYNC or is_mixed(value)) and value.kind in ENTERED and None in value.entered:
                target = (value.kind or "").rpartition(".")[2]
                yield UntypedUse(self._at(item), item, target, is_mixed(value))

    def _is_managed(self, node: libcst.BaseExpression, scope: Scope, given: Given) -> bool:
        """Tell whether a variable has what a plain ``with`` gives for a context manager, and not for a session."""
        if not isinstance(node, libcst.Name):
            return False
        _, bindings = self._symbols.possible_bindings(node.value, scope)
        contexts = [(one.context, one.scope) for one in bindings if isinstance(one, Entered)]
        return bool(contexts) and all(None not in self._value(one, at, given).entered for one, at in contexts)

    def _is_asked_for(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a function asks what an object is, as with ``isinstance(db, AsyncSession)``, and may branch."""
        return any(
            site.node.args
            and site.node.args[0].value.deep_equals(node)
            and self._symbols.resolve(site.node.func, scope) in names.ASKS_WHAT_IT_IS
            for site in self._calls.get(scope, ())
        )

    def _is_begun_by_with(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a method that ``with`` calls makes a transaction and keeps it, for the other one to end it."""
        return site.caller.endswith(names.PLAIN_WITH) and self._uses.manager_of(site) == "used"

    def _needs_in(self, site: Site[libcst.Call], scope: Scope, given: Given) -> Iterator[UntypedUse]:
        """Yield a call that needs a sync engine, connection or session, when it gets an async one."""
        if site.node not in self._needs:
            self._needs[site.node] = sync_need(site.node, scope, self._symbols)
        # A call of a factory is replaced, so what kwik does in its own is of no matter.
        need = None if scope.name in {**names.FACTORY_RESULTS, **names.SESSION_CONTEXTS} else self._needs[site.node]
        nodes = () if need is None else [node for node in need.given if not self._code.is_bound(node)]
        values = [self._value(node, scope, given) for node in nodes]
        found = [value for value in values if value.state == State.ASYNC or is_mixed(value)]
        if need is not None and found:
            yield UntypedUse(self._at(site), site, need.target, any(map(is_mixed, found)), need)
        target = listened(site.node, scope, self._symbols)
        value = PLAIN if target is None or self._code.is_bound(target) else self._value(target, scope, given)
        if value.state == State.ASYNC or is_mixed(value):
            cls = names.ASYNC_CLASSES.get(value.kind or "", "").rpartition(".")[2]
            yield UntypedUse(self._at(site), site, cls, is_mixed(value), listened=target)

    @cached_property
    def _callers(self) -> dict[RawFunction, list[tuple[Scope, libcst.Call]]]:
        """The calls in sight that may run each function, as it gets them, with the scope of their code."""
        found: dict[RawFunction, list[tuple[Scope, libcst.Call]]] = {}
        for scope, site in [
            (s, one) for table in (self._calls, self._handed) for s, sites in table.items() for one in sites
        ]:
            call = call_in_thread(site.node, scope, self._symbols) or site.node
            for function, passing in (
                *self._run_by(call, self._callees.get(site.node, ())),
                *self._run_from(site.node),
            ):
                found.setdefault(function, []).append((scope, passing))
        return found

    def is_always_async(self, use: UntypedUse, starts: Collection[Scope], roots: Collection[str]) -> bool:
        """
        Tell whether the object of a listener is async whichever call in sight leads to the function around it.

        ``starts`` are the functions that run in the event loop, and other code calls the ``roots``.
        """
        function = self._symbols.raw_functions[use.code.scope]
        found = [
            value
            for given in (self._given_by_all(function, starts, roots) if use.listened is not None else ())
            if (value := self._symbols.origins.value_for(use.listened, function.scope, given)).state != State.NONE
        ]
        values = [self._bare(value, function.scope) for value in found]
        owners = {CONVERTED_OWNERS.get(value.kind or "") if value.state == State.ASYNC else None for value in values}
        return owners == {use.target}

    def _given_by_all(
        self, function: RawFunction, starts: Collection[Scope], roots: Collection[str]
    ) -> Collection[Given]:
        """
        Return what the calls in sight give a function, each kind of values once.

        Of functions that call each other in a circle, what one gives on is followed around it until nothing changes,
        or ``MAX_ROUNDS`` times, or till there are many kinds of values: there may be no end of what they make of it.
        """
        leading = [*self._leading_to(function, set())]
        found: dict[RawFunction, Collection[Given]] = dict.fromkeys(leading, ())
        # Those that only call each other are called by code that is not in sight.
        for outside in ((), ((),)):
            for one in leading:
                found[one] = found[one] or outside
            for _ in range(MAX_ROUNDS):
                before = dict(found)
                for one in leading:
                    found[one] = dict.fromkeys(self._given_by_calls(one, found, starts, roots))
                if found == before or sum(map(len, found.values())) > MAX_READINGS * len(leading):
                    break
            if all(found.values()):
                break
        return found[function]

    def _leading_to(self, function: RawFunction, seen: set[RawFunction]) -> Iterator[RawFunction]:
        """Yield the functions that lead to one, each after those that call it, and at last the function itself."""
        seen.add(function)
        for scope, _ in self._callers.get(function, ()):
            caller = self._symbols.raw_functions.get(scope)
            if caller is not None and caller not in seen:
                yield from self._leading_to(caller, seen)
        yield function

    def _given_by_calls(
        self,
        function: RawFunction,
        known: Mapping[RawFunction, Collection[Given]],
        starts: Collection[Scope],
        roots: Collection[str],
    ) -> Iterator[Given]:
        """Yield what each call of a function gives it, and nothing at all for one that is not in sight."""
        calls = self._callers.get(function, ())
        if not calls or function.name in self._named or function.name in roots:
            yield ()
        for scope, call in calls:
            caller = self._symbols.raw_functions.get(scope)
            for given in [()] if caller is None else known[caller]:
                values = self._symbols.origins.passed(function, call, scope, given)
                yield tuple(
                    (name, self._received(function, name, self._given_there(value, scope, starts)))
                    for name, value in values
                )

    def _received(self, function: RawFunction, name: str, value: Value) -> Value:
        """
        Return what a function gets for a parameter.

        Its annotation says the async class after a conversion, so it does not settle what a call leaves open.
        """
        is_open = value == PLAIN and self._value(libcst.Name(name), function.scope, ()) != PLAIN
        return UNPROVEN if is_open else value

    def _given_there(self, value: Value, scope: Scope, starts: Collection[Scope]) -> Value:
        """Return a value that some code passes on: what its callers give is not async outside the event loop."""
        if value.state == State.NONE:
            return value
        is_async = scope in starts or Handed(scope.name) not in value.conditions
        return self._bare(value, scope) if is_async else PLAIN

    def _value(self, node: libcst.BaseExpression, scope: Scope, given: Given) -> Value:
        return self._bare(self._symbols.origins.value_for(node, scope, given), scope)

    def _is_unproven(self, site: Site[libcst.Call]) -> bool:
        found = resolve_call(
            site.node,
            module=site.module,
            function=site.owner,
            symbols=self._symbols,
            manifest=self._symbols.manifest,
        )
        return isinstance(found, Unresolved)

    def _at(self, site: Site[libcst.BaseExpression]) -> CallSite:
        return CallSite(site.module, *astuple(self._symbols.span_of(site.module, site.node)))


class SyncReader(UntypedReader):
    """Follows the objects that calls pass and that are sync for certain, or have one that is, to factories of kwik."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, uses: Uses) -> None:
        """Follow the calls of ``graph``."""
        super().__init__(symbols, graph, uses, frozenset(), frozenset())
        self._sync_calls = uses.sync_calls
        self.reached: set[str] = set()
        """The functions that calls give a sync object, also through others."""
        self._made: dict[Scope, list[tuple[CallSite, libcst.Call]]] = {}
        for site, factory in uses.factories.items():
            if isinstance(factory.code.node, libcst.Call):
                self._made.setdefault(factory.code.scope, []).append((site, factory.code.node))

    def given_sync(self, starts: Iterable[Scope]) -> dict[CallSite, list[Site[libcst.CSTNode]]]:
        """Return the factories that calls in ``starts`` give a sync object through other functions, with the calls."""
        found: dict[CallSite, list[Site[libcst.CSTNode]]] = {}
        for scope in starts:
            pending, seen = list(self._passed(scope, (), only=self._sync_calls)), set()
            for first, function, given in pending:  # it grows
                if (first, function, given) in seen or len(seen) == MAX_READINGS:
                    continue
                seen.add((first, function, given))
                self.reached.add(function.name)
                for site, call in self._made.get(function.scope, ()):
                    values = [self._symbols.origins.value_for(arg.value, function.scope, given) for arg in call.args]
                    if any(value.state == State.SYNC for value in values):
                        found.setdefault(site, []).append(first)
                pending += [(first, *passed) for _, *passed in self._passed(function.scope, given)]
        return found

    def _bare(self, value: Value, scope: Scope) -> Value:  # noqa: ARG002
        """Return a value that is sync or has a sync object, and any other as a plain one."""
        return replace(value, conditions=frozenset()) if value.is_sync else PLAIN


OBJECT = libcst.Arg(libcst.Name("None"))
"""An argument in the calls that are made here, for an object that is not known."""


class LeftReader(UntypedReader):
    """
    Follows what stays sync instead, to the factories that make an async object of it, and to where one is needed.

    That is what is sync for certain, and what the factories in ``rewritten`` make, which are here those that stay as
    they are. What the callers of a function give, or an object of unknown making has, may be async, and does not count.
    """

    FOLLOWED = State.SYNC

    def __init__(  # noqa: PLR0913
        self,
        symbols: SymbolIndex,
        graph: CallGraph,
        uses: Uses,
        rewritten: AbstractSet[CallSite],
        *,
        stuck: AbstractSet[str],
        kept: Mapping[Site[libcst.Call], Sequence[str]],
    ) -> None:
        """
        Follow the calls of ``graph``, and those in ``kept`` of functions that are values, with these.

        Of those in ``stuck``, which async code runs and which would have to await but cannot, one that says what it
        gets is not read: it has findings of its own.
        """
        super().__init__(symbols, graph, uses, rewritten, frozenset())
        self._kept = {site.node for site in kept}
        for site, functions in kept.items():
            self._callees[site.node] = [*self._callees.get(site.node, ()), *functions]
        today = [
            site
            for site in graph.code.calls
            if not site.is_quoted and symbols.resolve(site.node.func, site.scope) in names.NEED_ASYNC
        ]
        self.async_today = {self._at(site): site.caller for site in today}
        """The calls that make an async object of another one before this run, each with the code around it."""
        self._factories |= {site.node: self._at(site) for site in today}
        self._stuck = stuck
        self._all_wrappers = {name for wrappers in graph.wrappers.values() for name in wrappers}
        self.typed: set[tuple[Site[libcst.Call], str]] = set()
        """The calls in what is read that give one to a function which says that it gets an async one, with that."""

    def gives_something(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call passes something that stays sync, whatever it calls."""
        origins, scope = self._symbols.origins, site.scope
        return any(self._bare(origins.value(node, scope), scope) != PLAIN for node in given_to(site.node))

    def passed_by(
        self, site: Site[libcst.Call], given: Given = (), *, handler: str | None = None
    ) -> Iterator[tuple[RawFunction, Given]]:
        """Note the calls whose function says that it gets another kind; that of a wrapper is what it is around."""
        for function, values in super().passed_by(site, given, handler=handler):
            name = function.scope.name
            is_typed = name not in self._all_wrappers and any(
                self._has(value, State.SYNC) and self._is_typed(function, parameter) for parameter, value in values
            )
            if is_typed:
                self.typed.add((site, name))
            if not is_typed or name not in self._stuck:
                yield function, values

    @override
    def _run_by(self, call: libcst.Call, callees: Iterable[str]) -> Iterator[tuple[RawFunction, libcst.Call]]:
        """Give a method that is a value, as in ``fn(session)`` for ``Job().run``, an object that is not known."""
        for function, passing in super()._run_by(call, callees):
            is_direct = isinstance(call.func, libcst.Attribute) and call.func.attr.value == function.node.name.value
            is_value = call in self._kept and function.scope.receiver == "instance" and not is_direct
            yield function, passing.with_changes(args=[OBJECT, *passing.args]) if is_value else passing

    def _has(self, value: Value, state: State, type_: str | None = None) -> bool:
        return any(part.state == state for _, part in self._symbols.origins.sessions_in(value, type_))

    def _is_typed(self, function: RawFunction, name: str) -> bool:
        """Tell whether a parameter is or has an async session or the like, whoever calls the function."""
        info = self._symbols.function_of[function.scope]
        types = {parameter.name: parameter.type for parameter in info.parameters}
        type_ = info.class_name if name == function.scope.self_name else types.get(name)
        own = self._symbols.origins.value(libcst.Name(name), function.scope)
        return self._has(own, State.ASYNC, type_)

    def _bare(self, value: Value, scope: Scope) -> Value:
        # What a session factory gives is as that is, so its own call says nothing.
        made = {one for one in value.conditions if isinstance(one, FactorySite) and one.factory != names.SESSIONMAKER}
        sites = self._uses.sites_of(replace(value, conditions=frozenset(made)))
        is_left = value.state == State.ASYNC and bool(sites) and sites <= self._rewritten
        if value.state == State.SYNC or is_left:
            return SYNC.of_kind(value.kind)
        is_known = value.state != State.ASYNC and (value.given is not None or value.item is not None)
        return super()._bare(value, scope) if is_known else PLAIN
