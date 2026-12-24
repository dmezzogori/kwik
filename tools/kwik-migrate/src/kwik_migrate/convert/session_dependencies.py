"""
The dependencies and routes that get the session of the request from kwik, a context with it, or the auth session store.

An application does not start on kwik 2.0 with one of them that is a plain function, also when it awaits nothing and
only hands on what it gets: what is not awaited there would fail in silence. kwik asks this of the functions, and of the
objects with a ``__call__``, that FastAPI calls; the constructor of a class can be no coroutine function.

Such a function is converted when it is for FastAPI and nothing else. What calls it would have to await it, and what
gets it in another way too: for them it stays as it is, and is an edit in the report. One that works on another database
with a sync engine, as an older application often has, stays too: it has a thread for that, which a coroutine lacks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import CallableReader, Thing
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.mentions import count_mentions
from kwik_migrate.convert.resolve import is_transparent
from kwik_migrate.convert.roots import ADDERS, BUILDERS, DECORATORS, OVERRIDES, ROUTE, WEBSOCKET
from kwik_migrate.convert.scopes import LOCALS, Assigned, TypeAliased

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.calls import CallEdge, CallGraph, ValueReference
    from kwik_migrate.convert.families import Families
    from kwik_migrate.convert.roots import Roots
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

GIVE_SESSION = frozenset(
    {
        *(names.GET_SESSION, names.GET_STORE, "kwik.dependencies.api_key._verify_api_key"),
        *(f"kwik.dependencies.context._get_{kind}_context" for kind in ("user", "no_user")),
    }
)
"""The dependencies of kwik that kwik looks for: they give the session, a context with it, or the store."""
WITH_SESSION = frozenset(
    {
        *("kwik.dependencies.session.Session", "kwik.dependencies.api_key.ApiKeyContext"),
        "kwik.dependencies.token.AuthSessions",
        *(f"kwik.dependencies.context.{name}" for name in ("NoUserContext", "UserContext")),
    }
)
"""The types that are annotated with them."""
CALL = "__call__"
ROUTES = frozenset({ROUTE, WEBSOCKET})
RUN_AT_ONCE = frozenset({"call", "unproven", "implicit"})
"""The kinds of the edges to what a function runs, or may run, in its own thread."""


@dataclass(frozen=True)
class Doubt:
    """
    An expression of ``module`` that may stand for something else than a function, as what a factory gives.

    ``factory`` is the function of the project that gives one or the other, empty when there is none that gives all.
    """

    module: str
    node: libcst.BaseExpression
    others: tuple[str, ...]
    """What else it may stand for, as a sentence names it."""
    factory: str


@dataclass(frozen=True)
class OtherUse:
    """A place that calls a dependency or a route itself, or hands it on to something else than FastAPI."""

    holder: str
    line: int
    call: CallEdge | None = None
    doubt: Doubt | None = None
    """Why it may be a use of something else, None when nothing says so."""


@dataclass(frozen=True)
class SessionDependencies:
    """The plain functions that kwik refuses when nothing changes them."""

    others: dict[str, tuple[OtherUse, ...]]
    """Each of them, with the places in sight that use it in another way: the calls first."""
    alone: frozenset[str]
    """Those that nothing else uses, as far as their code tells it, and that only hand on what they get."""
    with_sync: Mapping[str, Site[libcst.Call]]
    """
    Those that work on a session, connection or engine that stays sync, each with the first call that does so. It may
    be in a function that they call.
    """
    getting: frozenset[str]
    """All that get one of the three from kwik, those that are coroutine functions already among them."""


def find_session_dependencies(
    symbols: SymbolIndex,
    graph: CallGraph,
    families: Families,
    roots: Roots,
    taken_out: Iterable[ValueReference] = (),
) -> SessionDependencies:
    """
    Return the dependencies and routes that get the session or the store from kwik, and are no coroutine functions.

    ``taken_out`` are the places where code names one without its name, as with ``MARKED.dependency``.
    """
    routes = {name for name, reasons in roots.async_reasons.items() if not ROUTES.isdisjoint(reasons)}
    registered = _Registered(symbols, graph, routes, taken_out)
    getting = [name for name in registered.functions if _gets_session(name, symbols)]
    asked = [name for name in getting if _is_plain(name, symbols, graph)]
    others = {name: tuple(registered.other_uses(families.of(name))) for name in asked}
    work = _SyncWork(symbols, graph)
    with_sync = {name: site for name in others if (site := next(filter(None, map(work.of, families.of(name))), None))}
    alone = (
        name
        for name, other in others.items()
        if not other and name not in with_sync and all(registered.is_in_sight(one) for one in families.of(name))
    )
    return SessionDependencies(others, frozenset(alone), with_sync, frozenset(getting))


def _is_plain(name: str, symbols: SymbolIndex, graph: CallGraph) -> bool:
    """Tell whether FastAPI gets a plain function: a decorator of the project may put a coroutine function there."""
    return not any(symbols.functions[one].is_async for one in (name, *graph.wrappers.get(name, ())))


class _SyncWork:
    """
    Finds what a function does with a session, connection or engine that stays sync, or with an object that has one.

    In the event loop, that would stop everything else until the database answers. To give the session to a new object
    of the project is no such work.

    Not seen: what the constructor or a property of such an object does with it, and what a function does that is given
    to another one, which calls it.
    """

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        self._symbols, self._graph = symbols, graph
        self._calls: dict[str, list[Site[libcst.Call]]] = {}
        for site in graph.code.calls:
            self._calls.setdefault(site.caller, []).append(site)
        self._own: dict[str, Site[libcst.Call] | None] = {}
        """The first such call in the code of each function that was read."""

    def of(self, function: str) -> Site[libcst.Call] | None:
        """Return the first call that does such work in a function, or else in what it calls."""
        pending, reached = [function], {function}
        for name in pending:  # it grows
            if name not in self._own:
                self._own[name] = next(filter(self._is_work, self._calls.get(name, ())), None)
            if (found := self._own[name]) is not None:
                return found
            for edge in self._graph.edges_from(name):
                is_new = edge.kind in RUN_AT_ONCE and edge.callee not in reached
                if is_new and not self._symbols.functions[edge.callee].is_async:
                    reached.add(edge.callee)
                    pending.append(edge.callee)
        return None

    def _is_work(self, site: Site[libcst.Call]) -> bool:
        func = site.node.func
        used = [func, *([func.value] if isinstance(func, libcst.Attribute) else [])]
        if self._symbols.resolve(func, site.scope) not in self._symbols.classes:
            used += [arg.value for arg in site.node.args]
        return any(self._symbols.origins.value(one, site.scope).is_sync for one in used)


def _said(thing: Thing) -> str:
    """Return a thing as a sentence names it."""
    return "a lambda" if thing.kind == "lambda" else f"`{thing.name}`" if thing.name else "something else"


class _Registered:
    """Tells what is given to ``Depends``, or is a route, and nothing else."""

    def __init__(
        self, symbols: SymbolIndex, graph: CallGraph, routes: set[str], taken_out: Iterable[ValueReference]
    ) -> None:
        self._symbols, self._graph = symbols, graph
        self._references = (*graph.references, *taken_out)
        self._places: dict[libcst.CSTNode, str] = {}
        """The arguments of ``Depends`` and what registers a route, each with the name that it resolves to."""
        self._in_partial: set[str] = set()
        self._reader, found = CallableReader(symbols, graph.code, graph.callers), set[str]()
        for site in graph.code.calls:
            if (route := _registered_route(site, symbols)) is not None:
                self._places[route] = symbols.resolve(route, site.scope) or ""
            given = argument(site.node, 0, "dependency")
            if given is None or symbols.resolve(site.node.func, site.scope) not in names.DEPENDENCY_MARKERS:
                continue
            self._places[given] = symbols.resolve(given, site.scope) or ""
            is_partial = isinstance(given, libcst.Call) and symbols.resolve(given.func, site.scope) == names.PARTIAL
            functions = set(filter(None, map(self._function, self._reader.read(given, site.scope))))
            found |= functions
            self._in_partial |= functions if is_partial else set()
        self.functions = sorted(found | routes)
        """The functions of the project that FastAPI calls for them; for an object, its ``__call__``."""

    def _function(self, thing: Thing) -> str | None:
        """Return the function of the project that a call of a thing runs."""
        is_object = thing.kind == "instance" and thing.name in self._symbols.classes
        name = self._symbols.find_method(thing.name, CALL) if is_object else thing.name
        return name if (is_object or thing.kind == "function") and name in self._symbols.functions else None

    def other_uses(self, family: Iterable[str]) -> Iterator[OtherUse]:
        """Yield the calls in sight of the functions of a family, and then the places that hand one of them on."""
        family = [*family]
        calls = [edge for name in family for edge in self._graph.edges if edge.callee == name]
        nodes = {edge.node for edge in calls}
        called = {site.node: site for site in self._graph.code.calls if site.node in nodes}
        for edge in calls:
            yield OtherUse(edge.caller, edge.span.line, edge, self._doubt_of(edge, called.get(edge.node), family))
        for name in family:
            yield from self._handed_on(name, [*called.values()], family)

    def _doubt_of(self, edge: CallEdge, site: Site[libcst.Call] | None, family: Sequence[str]) -> Doubt | None:
        """Return what else a call, or a thread, may run in the place of a function."""
        node = site and (argument(site.node, 0, "func") if edge.kind == "thread" else site.node.func)
        if site is None or node is None or edge.kind not in {"unproven", "thread"}:
            return None
        beside = [one for one in self._graph.edges_from(edge.caller) if one.node is edge.node and one.kind == edge.kind]
        return self._doubt(edge.callee, node, site, family, [one.callee for one in beside])

    def _doubt(
        self,
        function: str,
        node: libcst.BaseExpression,
        site: Site[libcst.Call],
        family: Sequence[str],
        alike: Iterable[str] = (),
    ) -> Doubt | None:
        """
        Return what else an expression may stand for than a function; ``alike`` has what the graph knows of it.

        Where the expression itself does not lead to the function, it is all that the function around it may give: one
        that is defined in another one is had from there.
        """

        def has_it(things: Sequence[Thing]) -> bool:
            return any(self._function(thing) in family for thing in things)

        things, around = self._reader.read(node, site.scope), function.rpartition(f".{LOCALS}.")[0]
        if not has_it(things):
            things = [*(Thing("function", name) for name in alike), *self._reader.returned(around)]
        others = [thing for thing in dict.fromkeys(things) if self._function(thing) not in family]
        if not others:
            return None
        holders = (around, *(one.holder for one in self._references if one.function == function))
        given = ((name, self._reader.returned(name)) for name in dict.fromkeys(holders))
        factory = next((name for name, found in given if has_it(found) and {*others} <= {*found}), "")
        return Doubt(site.module, node, tuple(dict.fromkeys(map(_said, others))), factory)

    def _handed_on(
        self, function: str, called: Sequence[Site[libcst.Call]], family: Sequence[str]
    ) -> Iterator[OtherUse]:
        """Yield the places that hand a function on to something else than FastAPI, besides those that call it."""
        makers: set[str] = set()
        for one in self._references:
            if one.function != function or self._is_for_fastapi(one.node, one.module):
                continue
            is_inside = function.startswith(f"{one.holder}.{LOCALS}.")
            if not is_inside or not isinstance(self._parents(one.module)[one.node], libcst.Return):
                yield OtherUse(one.holder, one.span.line)
            else:
                makers.add(one.holder)
        info = self._symbols.functions[function]
        if info.class_name is not None and info.node.name.value == CALL:
            makers = {info.class_name, *self._symbols.subclasses(info.class_name)}
        for site in self._graph.code.calls if makers else ():
            if self._symbols.resolve(site.node.func, site.scope) in makers and self._is_handed_on(site, called):
                line = self._symbols.span_of(site.module, site.node).line
                yield OtherUse(site.caller, line, doubt=self._doubt(function, site.node, site, family))

    def is_in_sight(self, function: str) -> bool:
        """
        Tell whether the calls of a function are known: no decorator has it, nor may an unknown object have it.

        One that ``Depends`` gets in a ``partial`` is left out as well: other reports ask what calls the ``partial``.
        """
        info = self._symbols.functions[function]
        is_changed = not all(is_transparent(decorator, self._symbols) for decorator in info.decorators)
        if is_changed or function in self._in_partial:
            return False
        method = info.node.name.value
        if info.class_name is None or method == CALL:
            return True
        known = {edge.node for edge in self._graph.edges}
        return not any(
            isinstance(site.node.func, libcst.Attribute) and site.node.func.attr.value == method
            for site in self._graph.code.calls
            if site.node not in known
        )

    def _is_handed_on(self, made: Site[libcst.Call], called: Sequence[Site[libcst.Call]]) -> bool:
        """
        Tell whether the result of a call goes to something else than FastAPI and the calls of it.

        Either gets it at once or by a variable of a module.
        """
        if self._is_for_fastapi(made.node, made.module) or any(site.node.func is made.node for site in called):
            return False
        around = self._parents(made.module)[made.node]
        match around:
            case (
                libcst.Assign(targets=[libcst.AssignTarget(target=libcst.Name(value=name))])
                | libcst.AnnAssign(target=libcst.Name(value=name))
            ) if made.scope is self._symbols.module_scopes[made.module]:
                variable = f"{made.module}.{name}"
                known = [*self._places.values(), *(self._symbols.resolve(one.node.func, one.scope) for one in called)]
                # One of the places that name it is where it gets the object.
                return count_mentions(self._symbols, {variable})[variable] != known.count(variable) + 1
        return True

    def _is_for_fastapi(self, node: libcst.BaseExpression, module: str) -> bool:
        """Tell whether a place gives something to FastAPI, or names what an application overrides."""
        if node in self._places:
            return True
        parents, around = self._parents(module), node
        while not isinstance(around, libcst.BaseSmallStatement | libcst.BaseCompoundStatement | libcst.WithItem):
            before, around = around, parents[around]
            if isinstance(around, libcst.Index) or (isinstance(around, libcst.DictElement) and around.key is before):
                return True  # the key of a dictionary, whatever is done with that
            if isinstance(around, libcst.Module):
                return False
        is_block = isinstance(around, libcst.BaseCompoundStatement)
        return not is_block and OVERRIDES in self._symbols.index.modules[module].wrapper.module.code_for_node(around)

    def _parents(self, module: str) -> Mapping[libcst.CSTNode, libcst.CSTNode]:
        return self._symbols.index.modules[module].wrapper.resolve(ParentNodeProvider)


def _registered_route(site: Site[libcst.Call], symbols: SymbolIndex) -> libcst.BaseExpression | None:
    """Return the route that a call registers, as ``router.add_api_route("/", route)`` or ``router.get("/")(route)``."""
    kind, position, keywords = "", 0, ["func"]
    match site.node.func:
        case libcst.Call(func=libcst.Attribute(attr=libcst.Name(value=method))):
            kind = DECORATORS.get(method, "")
        case libcst.Attribute(attr=libcst.Name(value=method)) if method in ADDERS:
            kind, position, *keywords = ADDERS[method]
        case func if (name := symbols.resolve(func, site.scope)) in BUILDERS:
            kind, position, *keywords = BUILDERS[name or ""]
    return argument(site.node, position, *keywords) if kind in ROUTES else None


def _gets_session(name: str, symbols: SymbolIndex) -> bool:
    """Tell whether kwik fills a parameter of a function with the session, a context that has it, or the store."""
    return any(
        _is_session(param, raw, symbols)
        for raw in symbols.definitions_of(name, rebound=True)
        for _, param in raw.parameters
    )


def _is_session(param: libcst.Param, function: RawFunction, symbols: SymbolIndex) -> bool:
    marked = [] if param.default is None else [(param.default, function.enclosing)]
    if param.annotation is not None:
        node = param.annotation.annotation
        if any(name in WITH_SESSION for name in _names_of(node, function.outer, symbols)):
            return True
        marked += symbols.annotation_metadata(node, function.outer)
    for marker, scope in marked:
        if isinstance(marker, libcst.Call) and symbols.resolve(marker.func, scope) in names.DEPENDENCY_MARKERS:
            given = argument(marker, 0, "dependency")
            if given is not None and symbols.resolve(given, scope) in GIVE_SESSION:
                return True
    return False


def _names_of(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> Iterator[str]:
    """Yield the names that an annotation goes by, one alias after the other, also as the type in ``Annotated``."""
    seen, pending = set[str](), [(node, scope)]
    while pending:
        current, at = pending.pop()
        match current:
            case libcst.SimpleString() if (parsed := symbols.parse(current)) is not None:
                pending.append((parsed, at))
            case libcst.Subscript(value=form, slice=[libcst.SubscriptElement(slice=libcst.Index(value=type_)), *_]):
                if (symbols.resolve(form, at) or "").endswith(".Annotated"):
                    pending.append((type_, at))
            case libcst.Name() | libcst.Attribute():
                name = symbols.resolve(current, at) or ""
                if name not in seen:
                    seen.add(name)
                    yield name
                    bindings = symbols.variable_bindings(name)
                    aliases = [one for one in bindings if isinstance(one, Assigned | TypeAliased)]
                    pending += [(one.value, one.scope) for one in aliases if one.value is not None]
