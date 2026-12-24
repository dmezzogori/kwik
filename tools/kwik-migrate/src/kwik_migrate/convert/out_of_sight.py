"""
Where code gives an async session to something that is not known, once the project is converted.

A function that stays sync may be behind it: one that is given to other code or kept in a table, a method of an object
of which no type says what it is, or a function that its decorator keeps in a table. ``OutOfSight.reasons`` finds the
call for each of them. That a decorator gives a function to other code says less: ``OutOfSight.given_away``. The other
way round, a parameter that is called with an async session has to be a coroutine function, and the call an ``await``:
``OutOfSight.parameters``.

A method counts by its name, unless all that the object may be is known. A function that only passes its session on, to
one that uses it, counts in its place (``passing``).

Not seen: a function that is given on through a second one, one that passes its session on to a function without types,
and one that something else calls with a session of its own making.
"""

from __future__ import annotations

import sys
from functools import cached_property, reduce
from typing import TYPE_CHECKING, cast

import libcst

from kwik_migrate.convert import findings, names, signatures
from kwik_migrate.convert.callables import UNTYPED, LimitedReader
from kwik_migrate.convert.contexts import BRIDGED, EVENT_HANDLER, consumer_of
from kwik_migrate.convert.inference import without_subscript
from kwik_migrate.convert.resolve import run_sync_callback
from kwik_migrate.convert.scopes import LOCALS, Assigned, Derived, Received
from kwik_migrate.convert.tables import parameter_of, table_of
from kwik_migrate.convert.uses import given_to, handed_to, with_first
from kwik_migrate.convert.values import State
from kwik_migrate.convert.wrappers import calls_of

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Container, Iterable, Iterator
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.callables import Thing
    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.registries import Place
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo
    from kwik_migrate.convert.uses import CallSite


def _filling(function: RawFunction, kind: str, name: str, call: libcst.Call) -> Iterator[libcst.Arg]:
    """Yield the arguments of a call that a parameter may get: also those that are unpacked."""
    is_bound = function.scope.owner is not None and isinstance(call.func, libcst.Attribute)
    for arg in call.args:
        parameter = parameter_of(function, call, arg.value, is_bound=is_bound)
        others = "var_positional" if arg.keyword is None else "var_keyword"
        if arg.star or parameter == name or (parameter is None and kind == others):
            yield arg


def _is_of_python(name: str) -> bool:
    return name.partition(".")[0] in sys.stdlib_module_names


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
        self._reader = LimitedReader(
            facts.symbols, facts.graph.code, facts.graph.callers, is_open=lambda name: name in facts.open
        )
        self._lent: dict[libcst.BaseExpression, bool] = {}
        self._run: dict[libcst.Call, frozenset[str] | None] = {}
        """The methods that a call of one by its name may run, None when that may be any."""

    def gives_async(self, site: Site[libcst.Call]) -> bool:
        """
        Tell whether a call passes an async session, or an object that has one, or is made on one.

        An argument that is a parameter without a type is what the callers of its function give it, as in
        ``handler(*args)``. For the object of a method, it matters of which class each of them is.
        """
        call = site.node
        if call not in self._given:
            is_made = isinstance(call.func, libcst.Attribute) and self._is_async(call.func.value, site)
            self._given[call] = is_made or any(self._is_given(arg.value, site, set()) for arg in call.args)
        return self._given[call]

    def connection_given(self, site: Site[libcst.Call]) -> libcst.BaseExpression | None:
        """Return the async connection that a call passes, None when it passes none, and for one with a session."""
        given = [arg.value for arg in site.node.args if self._is_async(arg.value, site, names.CONNECTION)]
        return given[0] if given and not self.gives_async(site) else None

    def _is_given(self, node: libcst.BaseExpression, site: Site[libcst.Call], seen: set[object]) -> bool:
        """Tell the same for one argument; ``seen`` has the parameters that are being asked for already."""
        given = self._given_by_callers(node, site.scope, seen)
        return self._is_async(node, site) or any(self._is_given(*one, seen) for one in given)

    def _is_async(self, node: libcst.BaseExpression, site: Site[libcst.Call], kind: str = names.SESSION) -> bool:
        """Tell whether an expression is an async session or has one, by what is known of it in its function."""
        origins, type_ = self._symbols.origins, self._symbols.type_of(node, site.scope)
        for _, value in origins.sessions_in(origins.value(node, site.scope), type_):
            factories = self._facts.uses.sites_of(value)
            if value.state != State.ASYNC or value.kind != kind:
                continue
            around = handed_to(value, site.caller)
            is_given = not factories and around.isdisjoint(self._facts.pinned)
            owners = [site.owner, *(self._symbols.functions[name] for name in sorted(around))]
            if factories <= self._rewritten if factories else is_given and any(map(self._runs_async, owners)):
                return True
        return False

    def _given_by_callers(
        self, node: libcst.BaseExpression, scope: Scope, seen: set[object]
    ) -> Iterator[tuple[libcst.BaseExpression, Site[libcst.Call]]]:
        """
        Yield what callers give the parameter that ``node`` is, or is an attribute of, when it has no type.

        One of the sync side has the session that each of its callers gives it: async code may be one of them.
        """
        attributes: list[libcst.Name] = []
        while isinstance(node, libcst.Attribute):
            attributes.insert(0, node.attr)
            node = node.value
        if not isinstance(node, libcst.Name) or self._code.is_bound(node):
            return
        for binding in self._symbols.possible_bindings(node.value, scope)[1]:
            if not isinstance(binding, Received) or (binding.function, binding.position) in seen:
                continue
            function = binding.function
            seen.add((function, binding.position))
            kind, param = function.parameters[binding.position]
            if param.annotation is not None and not kind.startswith("var_"):
                type_ = self._symbols.annotated_type(param.annotation.annotation, function.outer)
                if type_ is not None and type_ not in UNTYPED and function.name not in self._facts.pinned:
                    continue
            for call, site in self._calls_of(function):
                for arg in _filling(function, kind, param.name.value, call):
                    yield reduce(libcst.Attribute, attributes, arg.value), site

    def _calls_of(self, function: RawFunction) -> Iterator[tuple[libcst.Call, Site[libcst.Call]]]:
        """Yield the calls of a function, also those that find it in a table or the like, each as it gets it."""
        for passing in self._facts.graph.callers.get(function, ()):
            if passing.call in self._sites:
                yield passing.call, self._sites[passing.call]  # type: ignore[misc]
        yield from self._elsewhere.get(function.name, ())

    @cached_property
    def _elsewhere(self) -> dict[str, list[tuple[libcst.Call, Site[libcst.Call]]]]:
        found: dict[str, list[tuple[libcst.Call, Site[libcst.Call]]]] = {}
        for node, functions in self._facts.called_elsewhere.items():
            for name, call in functions.items():
                found.setdefault(name, []).append((call, self._facts.calls_at[node]))
        return found

    # -- the functions that may be called with one ---------------------------------------------------------------

    def reasons(self, functions: Iterable[str], *, handlers: Collection[str]) -> dict[str, str]:
        """
        Return where those of some ``functions`` that may be given an async session are, as the end of a sentence.

        What ``handlers`` of events give is left out: there the session is wrong, and not the function.
        """
        found = {}
        for name in functions:
            site = next((site for site in self._giving(name) if site.caller not in handlers), None)
            if site is not None:
                line = self._symbols.span_of(site.module, site.node).line
                found[name] = findings.MAY_BE_GIVEN.format(site.caller, line, self._of(site.module, name))
        return found

    def _edges_with_session(self, without: Collection[str]) -> Iterator[tuple[str, str]]:
        """Yield each function that gives a session on, which it gets itself, with the one that it calls so."""
        symbols = self._symbols
        for edge in self._facts.graph.edges:
            if edge.caller in without or edge.callee in without or edge.caller not in symbols.functions:
                continue
            scope = symbols.scope_named(edge.caller, edge.module, edge.span)
            given = given_to(edge.node) if isinstance(edge.node, libcst.Call) else ()
            if any(map(self._has_own_session(scope), given)):
                yield edge.caller, edge.callee

    def _has_own_session(self, scope: Scope) -> Callable[[libcst.BaseExpression], bool]:
        """Return what tells whether an expression in a function has a session that the function gets itself."""
        symbols, origins = self._symbols, self._symbols.origins

        def has_one(node: libcst.BaseExpression) -> bool:
            found = origins.sessions_in(origins.value(node, scope), symbols.type_of(node, scope))
            return any(value.kind == names.SESSION and not self._facts.uses.sites_of(value) for _, value in found)

        return has_one

    def passing(self, functions: Iterable[str], *, without: Collection[str]) -> dict[str, tuple[str, ...]]:
        """
        Return the functions that pass a session on until one of ``functions`` uses it, each with what it calls so.

        Those ``without`` are known to have a session of one kind, and are not passed.
        """
        found: dict[str, list[str]] = {}
        callers: dict[str, list[str]] = {}
        for caller, callee in self._edges_with_session(without):
            callers.setdefault(callee, []).append(caller)
        pending, seen = [*functions], set[str]()
        for name in pending:  # it grows
            if name not in seen:
                seen.add(name)
                others = {*self._using_its_object(name), *self._returning(name)}
                callers.setdefault(name, []).extend(sorted(others - {*without}))
                pending += callers.get(name, ())
                for caller in callers.get(name, ()):
                    found.setdefault(caller, []).append(name)
        return {name: tuple(callees) for name, callees in found.items()}

    def _returning(self, function: str) -> Iterator[str]:
        """Yield those whose session a function has that they return: it is inside them, or in a ``partial`` there."""
        for use in self._facts.with_sessions.get(function, ()):
            yield from (name for name in use.takes if function.startswith(f"{name}.{LOCALS}."))
        for reference in self._references.get(function, ()):
            scope = self._symbols.scope_named(reference.holder, reference.module, reference.span)
            raw = self._symbols.raw_functions.get(scope)
            if raw is not None and reference.call is not None:
                is_returned = any(reference.call is one for one in raw.returned)
                if is_returned and any(map(self._has_own_session(scope), given_to(reference.call))):
                    yield raw.name

    def _using_its_object(self, method: str) -> Iterator[str]:
        """Yield the methods that find another one of their object in a table, or by a name, and not by an edge."""
        cls = self._symbols.functions[method].class_name
        nodes = [reference.node for reference in self._references.get(method, ())] if cls is not None else []
        sites = [site for node in nodes for site in self._facts.references.tables.calls_of(node)]
        if cls is not None and (site := self._facts.read_by_name.place_of(method)) is not None:
            sites.append(site)
        for site in sites:
            if site.caller != method and getattr(site.owner, "class_name", None) in self._symbols.family(cls or ""):
                yield site.caller

    def given_in(self, handlers: Collection[str], functions: Iterable[str]) -> Iterator[tuple[Site[libcst.Call], str]]:
        """Yield the calls in some event ``handlers`` that may give one of these functions an async session."""
        for name in functions if handlers else ():
            yield from ((site, name) for site in self._giving(name) if site.caller in handlers)

    def given_away(self, functions: Iterable[str]) -> dict[str, str]:
        """Return the same for those that a decorator gives to other code, which nothing shows to have a session."""
        found = {}
        for name in functions:
            if (place := self._given_by_decorator(name)) is not None:
                module, node = place
                line = self._symbols.span_of(module, node).line
                found[name] = findings.GIVEN_BY_DECORATOR.format(line, self._of(module, name))
        return found

    def _of(self, module: str, function: str) -> str:
        """Return the end that names a module, when a place is in another one than a function."""
        return "" if module == self._symbols.functions[function].module else f" of `{module}`"

    def _giving(self, function: str) -> Iterator[Site[libcst.Call]]:
        """Yield the calls with an async session that may run a function, or give it to what does."""
        info = self._symbols.functions[function]
        # An object may have the session that it was made with.
        family = () if info.class_name is None else self._symbols.family(info.class_name)
        is_made_with_one = any(self.gives_async(site) for cls in family for site in self.made.get(cls, ()))
        named = [site for reference in self._references.get(function, ()) for site in self._calls_with(reference)]
        kept = self._calls_from_places(self._facts.registries.places_of(function))
        for site in {site.node: site for site in (*named, *kept, *self._calls_from_registry(function))}.values():
            if is_made_with_one or self.gives_async(site):
                yield site
        by_name = self._facts.read_by_name.calls_of(function)
        yield from (site for site in by_name if is_made_with_one or self.gives_async(site))
        if info.class_name is None:
            return
        if info.node.name.value == "__init__":
            yield from (site for cls in family for site in self.made.get(cls, ()) if self.gives_async(site))
        # Of one that nothing in sight calls, what finds it is all there is.
        if is_made_with_one and not by_name and (site := self._facts.read_by_name.place_of(function)) is not None:
            yield site
        if info.node.name.value == "run" and self._symbols.is_subclass(info.class_name, names.THREAD_CLASS):
            made = (site for cls in family for site in self.made.get(cls, ()))
            yield from filter(self.gives_async, made)  # ``start`` of the object calls it
        if info.node.name.value == "__call__":
            objects = {site.node for cls in family for site in self.made.get(cls, ()) if self.gives_async(site)}
            yield from (site for site in self._sites.values() if site.node.func in objects)
        for site in self._by_method.get(info.node.name.value, ()):
            methods = self._methods_run(site)
            if (methods is None or function in methods) and (is_made_with_one or self.gives_async(site)):
                yield site

    @cached_property
    def methods_by_name(self) -> dict[libcst.CSTNode, dict[str, libcst.Call]]:
        """
        The methods that calls of the application may run by their names, in the form of ``called_elsewhere``.

        They are those of the classes that the object may be of, or all that fit the call when that is not known.
        """
        named: dict[str, list[FunctionInfo]] = {}
        for name, info in self._symbols.functions.items():
            if info.class_name is not None and info.scope.receiver == "instance" and not self._facts.is_test_code(name):
                named.setdefault(info.node.name.value, []).append(info)
        found = {}
        for site in (site for name, own in self._by_method.items() if name in named for site in own):
            known = self._methods_run(site) if site.module not in self._facts.test_modules else frozenset()
            func = libcst.ensure_type(site.node.func, libcst.Attribute)
            fitting = {
                info.name: with_first(site.node, func.value)
                for info in named[func.attr.value]
                if (signatures.fits(site.node, signatures.of_function(info)) if known is None else info.name in known)
            }
            found |= {site.node: fitting} if fitting else {}
        return found

    def _methods_run(self, site: Site[libcst.Call]) -> frozenset[str] | None:
        """Return the methods that a call may run, by all that its object may be; None when that is not known."""
        if site.node not in self._run:
            symbols, func = self._symbols, libcst.ensure_type(site.node.func, libcst.Attribute)
            classes = self._classes_of(func.value, site.scope)
            is_open = classes is None or any(cls in symbols.classes and symbols.is_protocol(cls) for cls in classes)
            # An object that an annotation says to be of a class may be of one that derives from it.
            every = [one for cls in classes or () for one in symbols.family(cls)]
            found = frozenset(symbols.find_method(cls, func.attr.value) or "" for cls in every)
            self._run[site.node] = None if is_open else found
        return self._run[site.node]

    def _classes_of(self, node: libcst.BaseExpression, scope: Scope) -> set[str] | None:
        """Return the classes of the project that an object may be of, None when it may be any."""
        symbols, things = self._symbols, self._reader.read(node, scope)
        if any(symbols.is_protocol(thing.name) for thing in things if thing.name in symbols.classes):
            things = self._reader.given(node, scope)
        # What Python itself gives, as ``services.get(name)`` does, may be any object.
        others = [thing for thing in things if thing.kind != "instance"]
        if all(one.kind in {"made", "outside"} and not _is_of_python(one.name) for one in others):
            return {thing.name for thing in things if thing.kind == "instance"}
        if isinstance(node, libcst.Name):
            match symbols.possible_bindings(node.value, scope)[1]:
                case [Assigned(value=libcst.BaseExpression() as value, scope=at)]:
                    node, scope = value, at
                case [Derived(source=source, scope=at, path=(None,))]:
                    is_view = isinstance(source, libcst.Call) and isinstance(source.func, libcst.Attribute)
                    holder = source.func.value if is_view and source.func.attr.value == "values" else source
                    return self._classes_in(holder, at)
        holder = table_of(node)
        found = None if holder is None else self._classes_in(holder, scope)
        # ``table.get(key, Plain())`` may give an object of one more class.
        others = self._reader.read(node.args[1].value, scope) if isinstance(node, libcst.Call) and node.args[1:] else []
        is_known = found is not None and all(thing.kind == "instance" for thing in others)
        return found | {thing.name for thing in others} if found is not None and is_known else None

    def _classes_in(
        self, holder: libcst.BaseExpression, scope: Scope, seen: frozenset[object] = frozenset()
    ) -> set[str] | None:
        """Return the classes of all objects in a table, also in one that all callers of a function give it."""
        bindings = self._symbols.possible_bindings(holder.value, scope)[1] if isinstance(holder, libcst.Name) else ()
        match bindings:
            case [Received(function=function, position=position)]:
                kind, param = function.parameters[position]
                passed = self._facts.graph.callers.get(function, ())
                given = [
                    (arg.value, passing.scope)
                    for passing in passed
                    if passing.call is not None
                    for arg in _filling(function, kind, param.name.value, passing.call)
                    if not arg.star
                ]
                is_known = len(given) == len(passed) and function.name not in self._facts.open
                if not is_known or kind.startswith("var_") or (function, position) in seen:
                    return None
                found = [self._classes_in(*one, seen | {(function, position)}) for one in given]
                return None if None in found else set[str]().union(*filter(None, found))
        return self._facts.references.tables.classes_in(holder, scope)

    def _calls_with(self, reference: ValueReference) -> Iterator[Site[libcst.Call]]:
        """
        Yield the calls of what has a function from where it is named, and those that get it there.

        SQLAlchemy gives a function that it gets for an event, or for ``run_sync``, the sync session, and the bridge of
        kwik what follows the function in the call.
        """
        references, tables = self._facts.references, self._facts.references.tables
        is_lent = consumer_of(reference, self._symbols) in {EVENT_HANDLER, BRIDGED}
        is_listening = reference.function in self._facts.listening and any(references.receiving(reference))
        if is_lent or is_listening or reference.receiver in self._in_run_sync:
            return
        yield from self._calls_from_table(reference.node)
        # An object that has the function may be one of which nothing says what it is.
        for attribute in tables.attributes_with(reference.node):
            for read in tables.unknown_reads(attribute):
                yield from self._calls_from_table(read)
        yield from self._around(reference.call, reference.node)
        for function, parameter in references.receiving(reference):
            yield from (self._sites[call] for call in calls_of(function, parameter) if call in self._sites)
        yield from self._calls_from_places(self._facts.kept_where_given(reference))

    def _around(self, call: libcst.Call | None, node: libcst.BaseExpression) -> list[Site[libcst.Call]]:
        """
        Return a call that gets a function as ``node``, those that get what it gives, and the calls of that.

        They end before the first one that gives the function the sync session: that is the one it has there.
        """
        found = []
        while call is not None:
            site = self._sites.get(call)
            if site is not None and self._lends_sync(site, node):
                break
            found += [site, self._results.get(call)]  # ``table.get(key, function)(session)``
            node, call = call, self._code.receivers.get(call)
        return [site for site in found if site is not None]

    def _lends_sync(self, site: Site[libcst.Call], node: libcst.BaseExpression) -> bool:
        """
        Tell whether a call gives a function, its argument ``node``, the sync session inside the async one that it gets.

        So does a function of the project that only gives it to such calls. What looks a listener up does not call it.
        """
        if node not in self._lent:
            self._lent[node] = False  # for a function that gives it to itself
            lending = names.LISTENER_FUNCTIONS | {names.BRIDGE_CALL}
            is_lent = self._symbols.resolve(site.node.func, site.scope) in lending or (
                run_sync_callback(site.node, module=site.module, function=site.owner, symbols=self._symbols) is not None
            )
            uses = [(self._sites[call], one) for call, one in self._facts.references.given_on(site, node)]
            self._lent[node] = is_lent or (bool(uses) and all(self._lends_sync(*use) for use in uses))
        return self._lent[node]

    def _calls_from_table(self, name: libcst.BaseExpression) -> Iterator[Site[libcst.Call]]:
        """Yield the calls of a function from where ``name`` puts it, and those that get it there, as of a thread."""
        tables = self._facts.references.tables
        yield from tables.calls_of(name)
        for call, node in tables.given_to(name):
            yield from self._around(call, node)

    def _calls_from_places(self, places: Iterable[Place]) -> Iterator[Site[libcst.Call]]:
        """Yield the same for a function that code keeps in some places."""
        for place in places:
            for name in self._facts.references.tables.put_in(place.node):
                yield from self._calls_from_table(name)

    def calls_of_kept(self, function: str, among: Container[libcst.CSTNode]) -> Iterator[Site[libcst.Call]]:
        """
        Yield those ``among`` some calls that certainly may run a function which is a value.

        They take it out of a table, a variable or an object, call the parameter that gets it, or a method of an object
        that is known to be of its class.
        """
        references, info = self._facts.references, self._symbols.functions[function]
        tables = references.tables
        found: list[Site[libcst.Call]] = []
        for reference in self._references.get(function, ()):
            found += tables.calls_of(reference.node)
            for receiver, parameter in (*references.receiving(reference), *self._given_later.get(reference.node, ())):
                found += [self._sites[call] for call in calls_of(receiver, parameter) if call in self._sites]
                for place in self._facts.registries.find(receiver, parameter):
                    found += [site for name in tables.put_in(place.node) for site in tables.calls_of(name)]
        found += self._calls_from_registry(function)
        yield from (site for site in found if site.node in among)
        for site in self._by_method.get(info.node.name.value, ()) if info.class_name is not None else ():
            if site.node in among and function in (self._methods_run(site) or ()):
                yield site

    def _calls_from_registry(self, function: str) -> Iterator[Site[libcst.Call]]:
        """Yield the calls from where a decorator keeps a function, or those of the function that registers it."""
        yield from self._facts.calls_from_registry(function)
        for site in self._facts.uses.decorators.of(self._symbols.functions[function]).unknown:
            node = site.node.func if isinstance(site.node, libcst.Call) else site.node
            if isinstance(node, libcst.Attribute) and node.attr.value == names.REGISTER:
                for info in self._symbols.functions_behind(node.value, site.scope):  # ``functools.singledispatch``
                    yield from self._calling.get(info.name, ())

    def _given_by_decorator(self, function: str) -> tuple[str, libcst.CSTNode] | None:
        """Return where a decorator gives a function to other code, None when none does."""
        for place in self._facts.registries.places_of(function):
            return place.scope.module, place.node
        unknown = self._facts.uses.decorators.of(self._symbols.functions[function]).unknown
        return (unknown[0].module, unknown[0].node) if unknown else None

    @cached_property
    def _results(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        """The calls of what another call gives, by that one."""
        return {site.node.func: site for site in self._sites.values() if isinstance(site.node.func, libcst.Call)}

    @cached_property
    def _in_run_sync(self) -> set[libcst.CSTNode | None]:
        """The calls that run a function with the sync session."""
        return {edge.node for edge in self._facts.graph.edges if edge.kind == "run_sync"}

    @cached_property
    def _sites(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        return {site.node: site for site in self._code.calls if not site.is_quoted}

    @cached_property
    def _given_later(self) -> dict[libcst.CSTNode, list[tuple[RawFunction, str]]]:
        """The parameters that get what a call gives with a function, as in ``pool.submit(call, load, session)``."""
        found: dict[libcst.CSTNode, list[tuple[RawFunction, str]]] = {}
        for given in self._facts.uses.handed:
            for function in self._symbols.definitions_of(given.edge.callee, rebound=True):
                is_bound = function.scope.owner is not None and isinstance(given.site.node.func, libcst.Attribute)
                for arg in given.site.node.args:
                    parameter = parameter_of(function, given.site.node, arg.value, is_bound=is_bound)
                    if parameter is not None:
                        found.setdefault(arg.value, []).append((function, parameter))
        return found

    @cached_property
    def _references(self) -> dict[str, list[ValueReference]]:
        found: dict[str, list[ValueReference]] = {}
        for reference in self._facts.graph.references:
            found.setdefault(reference.function, []).append(reference)
        return found

    @cached_property
    def _calling(self) -> dict[str, list[Site[libcst.Call]]]:
        """The calls of each function of the project."""
        found: dict[str, list[Site[libcst.Call]]] = {}
        for edge in self._facts.graph.edges:
            if edge.node in self._sites:
                found.setdefault(edge.callee, []).append(self._sites[edge.node])
        return found

    @cached_property
    def made(self) -> dict[str, list[Site[libcst.Call]]]:
        """The calls that make an object of each class of the project, also of one that they find in a table."""
        found: dict[str, list[Site[libcst.Call]]] = {}
        for site in self._sites.values():
            cls = self._symbols.resolve(without_subscript(site.node.func), site.scope)
            if cls in self._symbols.classes:
                found.setdefault(cls or "", []).append(site)
        for site, classes in self._facts.references.tables.made_elsewhere.items():
            for cls in classes:
                found.setdefault(cls, []).append(site)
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

    def parameters(self) -> Iterator[tuple[Site[libcst.Call], str, str]]:
        """
        Yield the calls of parameters that give an async session or connection away and do not await it.

        Each comes with the parameter, and with the function that has it: the one around the call or one around that.

        One that only functions or classes in sight are given is left out: each function has its own finding, but for
        one that works on a sync connection, and a class makes an object.
        """
        settled = self._code.awaited | self._facts.uses.run_by.keys() | {site.node for site in self._code.entered}
        settled |= self._facts.fixtures.calls.keys()  # what these run is known, and has its own finding
        for site in self._sites.values():
            func = site.node.func
            if site.node in settled or not isinstance(func, libcst.Name) or not self._is_callable(func, site.scope):
                continue
            if site.caller in self.asking or not self._runs_async(site.owner):
                continue
            if not self.gives_async(site) and self.connection_given(site) is None:
                continue
            if any(map(self._may_need_sync, self._reader.read(func, site.scope))):
                _, [binding, *_] = self._symbols.possible_bindings(func.value, site.scope)
                yield site, func.value, cast("Received", binding).function.name

    def _may_need_sync(self, thing: Thing) -> bool:
        """Tell whether something that is called may work on a sync session or connection, and has no finding for it."""
        return thing.kind not in {"function", "class"} or thing.name in self._facts.excluded

    def _is_callable(self, func: libcst.Name, scope: Scope) -> bool:
        """Tell whether a name is a parameter, of its function or one around it, that may be given a function."""
        _, bindings = self._symbols.possible_bindings(func.value, scope)
        if self._code.is_bound(func) or not bindings or func.value.lower().endswith(names.NAMES_OF_CLASSES):
            return False
        return all(isinstance(binding, Received) and self._takes_a_function(binding) for binding in bindings)

    def _takes_a_function(self, binding: Received) -> bool:
        kind, param = binding.function.parameters[binding.position]
        if param.name.value in self._symbols.fixture_parameters(binding.function):
            return False  # the graph of the fixtures knows what calls the function that one gives
        if kind.startswith("var_") or param.annotation is None:
            return not kind.startswith("var_")
        annotation, scope = param.annotation.annotation, binding.function.outer
        name = (self._symbols.resolve(without_subscript(annotation), scope) or "").rpartition(".")[2]
        type_ = self._symbols.annotated_type(annotation, scope)
        makes_object = name in {"type", "Type"} or (name == "Callable" and self._gives_object(annotation, scope))
        return not makes_object and (type_ is None or type_ in UNTYPED)

    def _gives_object(self, annotation: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether ``Callable[[Session], Repo]`` gives an object that keeps its arguments, and no data."""
        match annotation:
            case libcst.Subscript(slice=[_, libcst.SubscriptElement(slice=libcst.Index(value=given))]):
                cls = self._symbols.annotated_type(given, scope) or ""
                is_made = self._symbols.find_method(cls, "__init__") in self._symbols.functions
                return cls in self._symbols.classes and (is_made or self._symbols.origins.may_have_session(cls))
        return False

    @cached_property
    def asking(self) -> set[str]:
        """The functions that ask whether something is a coroutine, or a function that gives one."""
        return {
            site.caller
            for site in self._sites.values()
            if self._symbols.resolve(site.node.func, site.scope) in names.ASKS_FOR_COROUTINE | names.ASKS_FOR_AWAITABLE
        }
