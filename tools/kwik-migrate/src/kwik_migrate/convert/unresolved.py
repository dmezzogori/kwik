"""
The calls that may give a coroutine and that neither the resolver nor the analysis explains.

What counts as one, and what is not seen, is in the docstring of ``report_calls``, which makes the entries.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names, signatures
from kwik_migrate.convert.called import find_called
from kwik_migrate.convert.callers import given_away
from kwik_migrate.convert.coroutines import Conversions, Coroutines
from kwik_migrate.convert.inference import PROPERTIES
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.scopes import LOCALS, Assigned, Defined, Entered, Imported, Received
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.type_names import all_type_names
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.callables import Thing
    from kwik_migrate.convert.called import Called
    from kwik_migrate.convert.inference import Parameter
    from kwik_migrate.convert.receivers import ReceiverReader
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Site

    Kind = tuple[tuple[Parameter, ...] | None, bool, bool]
    """The parameters of a function, None when they are not known, and whether it is of a store and of the tests."""

STORES = (names.STORE_PROTOCOL, "kwik.auth.memory.InMemoryAuthSessionStore")
"""The stores of auth sessions of kwik."""
STORE_METHODS = frozenset({"create", "get", "update", "rotate", "revoke"})
"""The methods that every store has."""
STORE_NAMES = ("store", "sessions")
"""How the names of what holds a store of auth sessions end."""
SESSION = "AsyncSession"
"""The class of a session in the API table, and in the names of the coroutines that a call may give."""
CLOSING = frozenset({"close", "flush"})
"""The methods of a session that files, clients and many other objects have as well."""
SESSION_NAMES = ("session", "sess", "db")
"""How the names of sessions end."""


@dataclass(frozen=True, eq=False)
class Found:
    """A call with the coroutines it may give: they are ``known``, or only have its name and fit its arguments."""

    called: Called
    targets: tuple[str, ...]
    is_known: bool
    is_already: bool
    """Each of the functions is ``async def`` already, because of another conversion before."""


class UnresolvedCalls:
    """Finds the calls of an analysis that nothing explains."""

    def __init__(self, analysis: Analysis, reader: ReceiverReader) -> None:
        """Answer for the project of an analysis; ``reader`` finds what the objects of its calls may be."""
        self._analysis = analysis
        self._facts = analysis.facts
        self._symbols = analysis.facts.symbols
        self._graph = analysis.facts.graph
        self._code = analysis.facts.graph.code
        self._reader = reader
        self._offloads = {*analysis.offload_sites, *(item.site for item in analysis.blocked)}
        """The calls that the analysis rewrites because of what they run in a thread, or reports."""
        self._explained = {
            *analysis.await_sites,
            *analysis.enter_sites,
            *analysis.run_sites,
            *analysis.maker_calls,
            *self._offloads,
        }
        """The places that the analysis awaits, leaves for a reason, or reports."""
        reported = {(item.site, item.target) for item in analysis.blocked if item.entry is not None}
        self._reported = {(item.holder, item.target) for item in analysis.blocked if item.code is not None}
        """What the entries of the analysis are about, by the code that they name."""
        self._reported_values = {
            one.function
            for one in self._graph.references
            if self._symbols.functions[one.function].class_name is None
            if (CallSite(one.module, *astuple(one.span)), one.function) in reported
        }
        """
        The functions of modules that have an entry where they are named and not called.

        A variable only holds one that is named somewhere, and the entry is about the calls from there too.
        """
        self._in_loop = analysis.to_async | self._facts.asynchronous | analysis.in_event_loop
        self._fates = Coroutines(analysis)
        self._given_away = given_away(self._facts)
        self._callees, self._named = self._find_known()
        self._wrapped: dict[libcst.CSTNode, list[str]] = {}
        """The calls that wrappers make of functions that are coroutines already, where they have to change for them."""
        self._hidden = {
            (module, name) for star in self._symbols.hiding_stars() for module, names_ in star.hidden for name in names_
        }
        """The names that a star import may hide, which has an entry of its own, each with the module that has them."""
        self._find_converted()

    def _find_converted(self) -> None:
        """
        Find the functions that are coroutines because of a conversion, and all that count by their names.

        One that awaits what may be such a coroutine is one too: somebody corrected it by hand, as an entry says. So is
        one that reads or enters what a generator among them gives.
        """
        conversions = Conversions(self._facts)
        left = [*find_called((s for s in self._code.calls if s.caller in self._facts.asynchronous), self._symbols)]
        corrected: set[str] = set()
        while True:
            self._before = conversions.with_corrected(corrected)
            self._coroutines = self._find_coroutines(self._before)
            left = [called for called in left if called.site.caller not in self._before]
            found = {one.site.caller for one in left if self._possible(one) and conversions.is_awaited(one)}
            if not found:
                break
            corrected |= found
        self._coroutines = self._find_coroutines(filter(self._is_already, self._before))
        for name in sorted(filter(self._is_already, self._before)):
            for around in self._facts.uses.decorators.of(self._symbols.functions[name]).around:
                for call in around.calls:
                    self._wrapped.setdefault(call, []).append(name)

    def find(self) -> Iterator[Found]:
        """Yield each call that may give a coroutine, and that nothing explains."""
        settled: set[libcst.CSTNode] = {*self._code.awaited, *self._facts.more}
        # ``@x.get("/")`` gives a decorator, and no coroutine.
        settled |= {site.node for site, _ in self._code.decorators}
        for called in find_called(self._code.calls, self._symbols):
            if called.runs is None and called.outer.node in settled:
                continue
            targets, is_known = self._targets(called)
            if not targets or self._is_explained(called) or self._is_run(called, targets):
                continue
            if self._is_told(called) or self._is_hidden(called) or self._is_made_by_value(called):
                continue
            is_already = all(map(self._is_already, targets))
            if not self._may_be_right(called, is_already=is_already):
                yield Found(called, tuple(targets), is_known=is_known, is_already=is_already)

    def _targets(self, called: Called) -> tuple[list[str], bool]:
        """Return the coroutines that a call may give, and whether it is known that it gives one of them."""
        known = (self._callees if called.runs is None else self._named).get(called.site.node, ())
        already = [name for name in known if self._is_already(name) and self._gives_coroutine(name)]
        if already:
            return already, self._resolved(called) is not None
        if called.outer.node in self._wrapped:
            return self._wrapped[called.outer.node], True
        if not called.is_written and (found := self._resolved(called)) is not None:
            return self._certain(called, found), True
        targets = self._possible(called)
        is_other = bool(targets) and called.is_written and self._resolved(called) is not None
        return [] if is_other else targets, False

    def place_of(self, site: Site[libcst.CSTNode]) -> CallSite:
        """Return the place of some code."""
        return CallSite(site.module, *astuple(self._symbols.span_of(site.module, site.anchor)))

    def _is_explained(self, called: Called) -> bool:
        """Tell whether the analysis says what becomes of a call, or leaves the whole function around it alone."""
        if called.site.caller in self._analysis.excluded or self._analysis.is_in_left_task(called.site.caller):
            return True
        known = self._named.get(called.site.node, ()) if called.runs == "later" else ()
        if any((called.site.caller, name) in self._reported for name in known):
            return True  # where the ``partial`` is called or given
        return self.place_of(called.outer) in self._offloads or self.place_of(called.site) in self._explained

    def _is_told(self, called: Called) -> bool:
        """Tell whether the special rewrites say what to do: with a transaction it ends, or a listener it is in."""
        analysis, site = self._analysis, called.outer
        return analysis.held_managers.is_end_of_reported(site) or analysis.listeners.replaced.has(site)

    def _is_hidden(self, called: Called) -> bool:
        """
        Tell whether a star import of a library may hide what the object of a call is, or the class it is said to be of.

        That import has the entry: until it is moved, nothing that is done at the call shows more.
        """
        root = _root(called.func)
        if not self._hidden or not isinstance(root, libcst.Name):
            return False
        _, bindings = self._symbols.possible_bindings(root.value, called.site.scope)
        read = [(root, called.site.scope), *(one for binding in bindings for one in self._said_by(binding))]
        return any(self._is_name_hidden(_root(node), scope) for node, scope in read)

    def _is_name_hidden(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        binder = self._symbols.possible_bindings(node.value, scope)[0] if isinstance(node, libcst.Name) else None
        return binder is not None and (binder.name, node.value) in self._hidden

    def _is_made_by_value(self, called: Called) -> bool:
        """Tell whether a factory of kwik that is a value makes the object: until that is another one, it is sync."""
        passed, func, scope = self._analysis.passed_factories, called.func, called.site.scope
        if not passed or not isinstance(func, libcst.Attribute):
            return False
        root = _root(func)
        bindings = self._symbols.possible_bindings(root.value, scope)[1] if isinstance(root, libcst.Name) else ()
        starts = [(func.value, scope), *(one for binding in bindings for one in self._said_by(binding))]
        behind = self._analysis.transactions.flow.behind(*starts)
        return any(
            CallSite(at.module, *astuple(self._symbols.span_of(at.module, node))) in passed for node, at in behind
        )

    def _said_by(self, binding: Binding) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield the names in the annotation of a variable, or what gives it its value."""
        annotation, scope = None, None
        match binding:
            case Received(function=function, position=position):
                _, param = function.parameters[position]
                annotation, scope = param.annotation and param.annotation.annotation, function.outer
            case Assigned(annotation=annotation, scope=scope, value=value) if annotation is None and value is not None:
                yield value, scope
            case Assigned(annotation=annotation, scope=scope):
                pass
            case Entered(context=context, scope=scope):
                yield context, scope
        if annotation is not None and scope is not None:
            yield from ((name, scope) for name in all_type_names(annotation, scope, self._symbols))

    def _is_run(self, called: Called, targets: Sequence[str]) -> bool:
        """Tell whether something runs what a call gives, and gets from it what it got before the conversion."""
        converted = self._analysis.to_async
        is_run = called.runs is None and called.outer.node in self._facts.uses.run_by
        return is_run and all(name not in converted or self._facts.gives_the_same(name, converted) for name in targets)

    def _is_already(self, name: str) -> bool:
        """Tell whether an earlier conversion has made a function of the project one that gives a coroutine."""
        return name in self._before and not self._symbols.functions[name].is_generator

    def _gives_coroutine(self, name: str) -> bool:
        """Tell whether a call of a function gives its coroutine, whatever its decorators are."""
        return self._facts.uses.decorators.give_coroutine(self._symbols.functions[name])

    def _may_be_right(self, called: Called, *, is_already: bool) -> bool:
        """Tell whether other code awaits the coroutine of a call, or may, when it is given to ``partial``."""
        if called.runs == "later":
            return is_already and self._fates.may_be_used(called.outer)
        gives_it = is_already if called.runs is None else called.runs == "items"
        return gives_it and self._fates.is_used(called.outer)

    # -- what is in sight --------------------------------------------------------------------------------------

    def _find_coroutines(self, already: Iterable[str]) -> dict[str, dict[Kind, list[tuple[int, str]]]]:
        """
        Return the functions that become coroutines or are ``already``, by their own name and what is asked of them.

        Each has its place in the order in which they are named: methods come first. Nothing calls tests and fixtures,
        and a function that is defined in another one is out of reach until it is given away.
        """
        symbols, manifest = self._symbols, self._symbols.manifest
        functions = [*self._analysis.to_async, *already]
        definitions = [
            (info.node.name.value, name, signatures.of_function(info))
            for name in sorted(functions, key=lambda name: (symbols.functions[name].class_name is None, name))
            if symbols.functions[name].class_name or LOCALS not in name or name in self._given_away
            for info in symbols.redefinitions.get(name, (symbols.functions[name],))
            if isinstance(info, FunctionInfo) and info.pytest_role is None
        ]
        # The methods of the protocol of a store have the names and parameters of those of the store in memory.
        of_kwik = sorted(symbol.name for symbol in manifest.symbols.values() if symbol.fate == "coroutine")
        in_sight = tuple(f"{module}." for module in symbols.module_scopes)  # as those of kwik itself are
        definitions += [
            (name.rpartition(".")[2], name, signatures.of_kwik(name))
            for name in of_kwik
            if not name.startswith(in_sight)
        ]
        found: dict[str, dict[Kind, list[tuple[int, str]]]] = {}
        for position, (own_name, name, parameters) in enumerate(definitions):
            kind = (parameters, self._is_of_store(name), name in symbols.functions and self._facts.is_test_code(name))
            found.setdefault(own_name, {}).setdefault(kind, []).append((position, name))
        return found

    def _find_known(self) -> tuple[dict[libcst.CSTNode, list[str]], dict[libcst.CSTNode, list[str]]]:
        """
        Return the functions of the project that calls are known to run, and those that names are known to be.

        A method of a protocol stands for that of any class, and a call of a property for one of what it gives.
        """
        callees: dict[libcst.CSTNode, list[str]] = {}
        for edge in self._graph.edges:
            is_property = not PROPERTIES.isdisjoint(self._symbols.functions[edge.callee].decorators)
            if not is_property and not self._is_stub(edge.callee):
                own = callees.setdefault(edge.node, [])
                if edge.kind in {"call", "unproven"}:
                    own.append(edge.callee)
        named: dict[libcst.CSTNode, list[str]] = {}
        for reference in self._graph.references:
            if not self._is_stub(reference.function):
                named.setdefault(reference.node, []).append(reference.function)
        return callees, named

    def _is_stub(self, function: str) -> bool:
        cls = self._symbols.functions[function].class_name
        return cls is not None and self._symbols.is_protocol(cls)

    def _resolved(self, called: Called) -> Resolved | None:
        site, symbols = called.site, self._symbols
        found = resolve_call(
            called.call, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest
        )
        return found if isinstance(found, Resolved) else None

    def _certain(self, called: Called, found: Resolved) -> list[str]:
        """Return the coroutine that a call is proven to give, when it is not written as one that the analysis sees."""
        if found.kind == "project":
            is_coroutine = found.target in self._analysis.to_async or self._is_already(found.target)
        elif found.kind == "kwik":
            is_coroutine = self._symbols.manifest.is_coroutine(found.target)
        else:
            is_coroutine = found.kind == "session_awaitable" and self._is_async_session(called, found)
        target = found.target if found.owner is None else f"{found.owner}.{found.target}"
        return [target] if is_coroutine else []

    def _is_async_session(self, called: Called, found: Resolved) -> bool:
        """Tell whether a session that is known is an async one after the conversion."""
        if called.outer.node in self._facts.uses.in_run_sync:
            return False
        needs = {CallSite(need.module, *astuple(need.span)) for need in found.conditions}
        if needs:
            return needs <= self._analysis.factory_sites.keys() | self._analysis.maker_calls.keys()
        return called.site.caller in self._analysis.in_event_loop

    # -- what a name may be ------------------------------------------------------------------------------------

    def _possible(self, called: Called) -> list[str]:
        """Return the coroutines that a call may give by its name and arguments."""
        found = [*self._functions(called), *self._session_methods(called)]
        return [name for name in found if called.method not in CLOSING or self._may_close(called, name)]

    def _functions(self, called: Called) -> list[str]:
        """Return those of the functions with the name of a call that it may be."""
        site, func, method = called.site, called.func, called.method
        found = [
            one
            for (parameters, is_of_store, is_of_tests), functions in self._coroutines.get(method, {}).items()
            if parameters is None or signatures.fits(called.call, parameters)
            if not is_of_store or _is_like_store(called.call, func)
            if not is_of_tests or site.module in self._facts.test_modules
            for one in functions
        ]
        if not found:
            return []
        fitting = list(dict.fromkeys(name for _, name in sorted(found)))
        if isinstance(func, libcst.Name):
            if any(site.caller in others for others in self._graph.wrappers.values()):
                return []  # what the wrapper of a decorator does with the function is known
            _, bindings = self._symbols.possible_bindings(func.value, site.scope)
            if bindings and not any(isinstance(binding, Defined | Imported) for binding in bindings):
                fitting = [name for name in fitting if name not in self._reported_values]
        else:
            holders = self._reader.read(func.value, site.scope)
            if holders and not any(self._reader.may_be_of_project(thing, method) for thing in holders):
                return []
        callees = self._reader.read(func, site.scope)
        named = {thing.name for thing in callees if thing.kind == "function"}
        if not callees or any(self._may_be_function(thing, method) for thing in callees):
            return fitting
        return [name for name in fitting if name in named]

    def _may_be_function(self, thing: Thing, method: str) -> bool:
        """Tell whether what is called may be a function that is not in sight."""
        if thing.kind == "function":
            return self._is_stub(thing.name)
        return thing.kind in {"unknown", "made", "outside"} and self._reader.may_be_of_project(thing, method)

    def _is_of_store(self, name: str) -> bool:
        """Tell whether a method is one of a class that is a store of auth sessions, or has all its methods."""
        owner = name.rpartition(".")[0]
        if owner in self._analysis.stores or any(self._symbols.is_subclass(owner, store) for store in STORES):
            return True
        return owner in self._symbols.classes and {*self._symbols.defined_names(owner)} >= STORE_METHODS

    def _session_methods(self, called: Called) -> list[str]:
        """Return the method of a session that a call may be, in code that the event loop runs."""
        site, func, method = called.site, called.func, called.method
        if not isinstance(func, libcst.Attribute) or not _is_chain(func.value):
            return []
        if not self._reader.is_call_of_session(called.call, method, site.scope) or not self._may_be_async(called):
            return []
        if self._symbols.resolve(func.value, site.scope) in self._symbols.module_scopes:
            return []
        if self._symbols.origins.value(func.value, site.scope).is_sync:
            return []
        holders = self._reader.read(func.value, site.scope)
        is_open = not holders or any(self._reader.may_be_session(thing, method) for thing in holders)
        return [f"{SESSION}.{method}"] if is_open else []

    def _may_close(self, called: Called, name: str) -> bool:
        """
        Tell whether a call of one of ``CLOSING`` may be one of the coroutine ``name``: other objects have both too.

        Its object has the name of a session, or of the class of the project, or it gets another call of that class in
        the same function. Arguments show a class of the project as well: files and clients take none.
        """
        owner, info = name.rpartition(".")[0], self._symbols.functions.get(name)
        if not isinstance(called.func, libcst.Attribute):
            return info is not None and info.class_name is None
        ends: tuple[str, ...] = (_plain(owner.rpartition(".")[2]),)
        if any(self._symbols.is_subclass(owner, one) for one in (SESSION, names.SESSION, names.ASYNC_SESSION)):
            owner, ends = SESSION, SESSION_NAMES
        elif called.call.args:
            return True
        holder, caller = called.func.value, called.site.caller
        return _plain(_last_name(holder)).endswith(ends) or any(
            isinstance(func := site.node.func, libcst.Attribute)
            and site.caller == caller
            and func.attr.value not in CLOSING
            and self._is_call_of(owner, site, func.attr.value)
            and func.value.deep_equals(holder)
            for site in self._code.calls
        )

    def _is_call_of(self, owner: str, site: Site[libcst.Call], method: str) -> bool:
        """Tell whether a call may be one of a method of a class, or of a session, by its name and arguments."""
        if owner != SESSION:
            info = self._symbols.functions.get(self._symbols.find_method(owner, method) or "")
            return info is not None and signatures.fits(site.node, signatures.of_function(info))
        if (owner, method) not in self._symbols.manifest.session_methods:
            return False
        return signatures.of_session(method) is None or self._reader.is_call_of_session(site.node, method, site.scope)

    def _may_be_async(self, called: Called) -> bool:
        """
        Tell whether a session in some code is an async one, when nothing is known of it.

        It is in a function that is a coroutine, now or after the conversion, in a ``def`` that the event loop runs, and
        in one that is defined in either, unless SQLAlchemy runs that with the sync session.
        """
        facts, caller = self._facts, called.site.caller
        if called.outer.node in facts.uses.in_run_sync:
            return False
        while caller not in facts.outside:
            if caller in self._in_loop:
                return True
            caller, separator, _ = caller.rpartition(f".{LOCALS}.")
            if not separator:
                return False
        return False


def _root(node: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return what an expression starts with, such as ``x`` in ``x.y[0].z()``."""
    while isinstance(node, libcst.Attribute | libcst.Subscript | libcst.Call):
        node = node.func if isinstance(node, libcst.Call) else node.value
    return node


def _is_chain(node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is a name, or an attribute or item of one."""
    while isinstance(node, libcst.Attribute | libcst.Subscript):
        node = node.value
    return isinstance(node, libcst.Name)


def _plain(name: str) -> str:
    """Return a name without its underscores and capitals, which a class and a variable write differently."""
    return name.replace("_", "").lower()


def _last_name(node: libcst.BaseExpression) -> str:
    """Return the last part of the name of an object, or the text that it is an item for."""
    match node:
        case libcst.Name(value=name) | libcst.Attribute(attr=libcst.Name(value=name)):
            return name
        case libcst.Subscript(slice=[libcst.SubscriptElement(slice=libcst.Index(value=libcst.SimpleString() as key))]):
            return str(key.evaluated_value)
    return ""


def _is_like_store(call: libcst.Call, func: libcst.Name | libcst.Attribute) -> bool:
    """Tell whether a call names an argument of a store, or is made on what has the name of one."""
    if any(arg.keyword is not None for arg in call.args):
        return True
    holder = func.value if isinstance(func, libcst.Attribute) else func
    while isinstance(holder, libcst.Call):
        holder = holder.func
    last = holder.attr if isinstance(holder, libcst.Attribute) else holder
    return isinstance(last, libcst.Name) and last.value.lower().endswith(STORE_NAMES)
