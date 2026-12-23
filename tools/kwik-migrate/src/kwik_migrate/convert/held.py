"""
What becomes of a coroutine, a connection or a transaction that is not awaited or entered where it is made.

Code that works may give it to something that runs it, or keep it and await it later, also in a function that gets it as
a parameter. There are two questions. What runs the coroutine that a call gives is read back from where one is awaited
or run (``Held.runners``). For the others it is read from the call on what is done with the coroutine (``Held.fates``).
An expression that needs its result shows that the call was written for one; where the code in sight ends, nothing does.

``Held.fates`` is the one place that tells whether something is awaited, run, started or entered later. It follows a
value through variables, attributes of the project's classes, containers, loops, and functions of the project that get
it. A connection or transaction is followed to the callers of a function that returns it as well, and a coroutine to
those of one that returns it in a container.

Not followed, so that what a session gives is awaited where it is made: the fields of a named tuple, what is added to a
copy of a container, tuples that ``+`` joins, ``map`` with a function that is not of the project, and an item that is
set in a container inside another one.

What is awaited out of a container is one item for certain by a key that is written out, by the place in a tuple, and
in a loop over the container that leaves none out. Otherwise it may be another one than that in question. When
something else is done with the item or the container as well, the ``await`` is not left out where a session gives it,
since code of 1.x may keep a result beside a coroutine. So three shapes of right code of 2.0 get one too many beside
``return jobs`` or ``log(jobs)``: ``await jobs[0]`` for each place of a list, ``pair[-1]``, and slices as in
``gather(*jobs[:2])``. The fourth is a variable that has one of two coroutines, before ``if job: await job``.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from functools import cached_property
from operator import itemgetter
from typing import TYPE_CHECKING, Literal

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.arguments import argument
from kwik_migrate.convert.callables import CallableReader, Passing
from kwik_migrate.convert.inference import FIRST_ITEM, is_none
from kwik_migrate.convert.references import is_stub
from kwik_migrate.convert.resolve import Resolved, is_transparent, method_of, resolve_call
from kwik_migrate.convert.scopes import ADDING, LOCALS, Assigned, Derived
from kwik_migrate.convert.solver import Solver
from kwik_migrate.convert.tables import code_in
from kwik_migrate.convert.wrappers import is_runner, run_by

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

    Path = tuple[int | str | None, ...]
    """
    Where a coroutine is in the containers around it, the outermost first, or an empty path for the coroutine itself.

    A step is the place in a tuple, None for an item that may be any one, and a text for a value of a dictionary: that
    is ``VALUE``, with the key after it where the code writes it out.
    """

FateKind = Literal["run", "asked", "called", "entered", "needed", "lost", "back", "read"]
Manager = Literal["used", "started", "called", "entered", "kept", "lost"]
"""
What becomes of a connection or transaction that ``with`` does not enter where it is made.

``used``: its methods are called, so it is open by then, or nothing is done with it. ``started``: something awaits it,
enters it with ``async with`` or starts it by hand. ``called``: only an ``await`` of the calls of its function starts
it, which does so as long as that is a plain function. ``entered``: a plain ``with`` enters it before it is used.
``kept``: only what does the same as ``with`` gets it, or what nothing in sight calls returns it. ``lost``: it goes out
of sight.
"""
MADE_CONTAINERS = (
    *(libcst.List, libcst.Tuple, libcst.Set, libcst.Dict),
    *(libcst.ListComp, libcst.SetComp, libcst.DictComp),
)
OWNERS_OF_MANAGERS = ("AsyncConnection", *names.TRANSACTION_METHODS)
DICTIONARIES = frozenset({"builtins.dict", "collections.OrderedDict", "collections.defaultdict"})
GIVE_ITEMS = frozenset(
    {
        *(*names.SAME_ITEMS, *names.JOINED_ITEMS, *FIRST_ITEM, *DICTIONARIES),
        *(names.CHAINED_ITEMS, names.FLATTENED_ITEMS, names.BATCHED_ITEMS),
    }
)
"""The functions that give the items of what they are given, or one of them."""
VALUE = "value"
"""The step to a value of a dictionary: what goes over that gets the keys, which are no coroutines."""
STEPS_TO_ITEMS: dict[str, Path] = {
    **dict.fromkeys(names.ITEM_METHODS, ()),
    names.PAIR_METHOD: (None, 1),
    names.PAIR_ITEM_METHOD: (1,),
}
"""Where an item is in what a method of its container gives."""
MAX_DEPTH = 3
"""How many containers around a coroutine are followed."""
READS = (
    *(libcst.Comparison, libcst.ComparisonTarget, libcst.UnaryOperation, libcst.IfExp, libcst.If, libcst.While),
    *(libcst.Assert, libcst.Match, libcst.FormattedStringExpression, libcst.Index, libcst.Slice),
)
"""What is around an expression whose value counts there, whatever it is."""
CONDITIONS = (libcst.If, libcst.IfExp, libcst.BooleanOperation, libcst.Match)
"""What may leave out the code in it."""
NUMBERS = frozenset({"builtins.len", "builtins.range"})
"""What gives the numbers of the items, as ``range(len(jobs))``."""
TAKES_OUT = m.Call(func=m.Attribute(attr=m.Name("pop") | m.Name("popitem") | m.Name("popleft")))


@dataclass(frozen=True)
class Fate:
    """
    One thing that is done with a coroutine, or a result in its place, at ``node`` in the code of ``scope``.

    ``run``: it is awaited, or given to what runs it; a manager is also entered with ``async with``, or started by hand.
    ``asked``: code asks whether it has something to await, and so does either. ``called``: a call of the plain function
    that returns a manager is awaited. ``entered``: a plain ``with``, or what does the same, enters a manager.
    ``needed``: only a result can be used so, or a manager that is started. ``lost``: it goes to code that is not in
    sight, or into something that is not followed. ``back``: a function gives back what it is given, at ``path`` in
    what it returns. For the first two, there is a ``path`` when the item of a container that is run may be another one.
    ``read``: something else is done with its value, which a result is for. That only counts beside such a ``run``, and
    is left out otherwise.
    """

    kind: FateKind
    node: libcst.CSTNode
    scope: Scope
    path: Path = ()


@dataclass(frozen=True, eq=False)
class _Place:
    """
    Some code of ``scope``, in the ``body`` of that function or of one around it.

    What is followed there is a coroutine, or an ``is_manager``: a connection or transaction, which can be awaited or
    entered.
    """

    body: Body
    scope: Scope
    is_manager: bool = False


class Body:
    """What is around each part of the code of a function, and where that reads variables, by their name."""

    def __init__(self, function: RawFunction, scopes: Mapping[libcst.CSTNode, Scope]) -> None:
        """Read the code of ``function``; ``scopes`` has those of the functions in it."""
        self.around: dict[libcst.CSTNode, libcst.CSTNode] = {}
        self.names: dict[str, list[tuple[libcst.Name, Scope]]] = {}
        """Each name with the scope of the code around it; also where it is bound."""
        pending: list[tuple[libcst.CSTNode, libcst.CSTNode, Scope]] = [
            (function.node.body, function.node, function.scope)
        ]
        while pending:
            node, outer, scope = pending.pop()
            self.around[node] = outer
            if isinstance(node, libcst.Name):
                self._note_name(node, outer, scope)
            elif isinstance(node, libcst.FunctionDef):
                scope = scopes[node]
            pending += [(part, node, scope) for part in code_in(node)]

    def _note_name(self, node: libcst.Name, outer: libcst.CSTNode, scope: Scope) -> None:
        match outer:
            case libcst.Attribute(attr=other) | libcst.Arg(keyword=other) | libcst.Param(name=other) if other is node:
                return
        self.names.setdefault(node.value, []).append((node, scope))


class Held:
    """Follows the coroutines of a project to what runs them."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        """Read the calls of ``graph``."""
        self._symbols = symbols
        self._graph = graph
        self._code = graph.code
        self._callers = graph.callers
        self._reader = CallableReader(symbols, graph.code)
        self._scopes = {raw.node: raw.scope for raw in symbols.raw_functions.values()}
        self._bodies = symbols.bodies
        self._classes_read: dict[str, dict[str | None, list[Site[libcst.Attribute]]]] = {}
        self._ordered: dict[frozenset[Fate], frozenset[Fate]] = {}
        self._callees: dict[libcst.CSTNode, list[str]] = {}
        for edge in graph.edges:
            if edge.kind in {"call", "unproven"}:
                self._callees.setdefault(edge.node, []).extend((edge.callee, *graph.overrides.get(edge.callee, ())))
        self._solver: Solver[frozenset[Fate]] = Solver(frozenset(), lambda found: frozenset().union(*found))
        self.runners: dict[libcst.CSTNode, str] = {}
        """What runs the coroutine that an expression gives, by the expression."""
        self._run: dict[libcst.Arg, bool] = {}
        """The arguments that the calls they are in run, each with whether it has many coroutines."""

    # -- from what runs one, back to the calls -------------------------------------------------------------------

    def read(self, calls: Iterable[Site[libcst.Call]], awaited: str) -> None:
        """Fill ``runners``; ``awaited`` stands there for an ``await`` of what holds the coroutine."""
        calls, runs = list(calls), {}
        for site in calls:
            func = site.node.func
            for arg in run_by(site.node, site.scope, self._symbols):
                runner = self._symbols.resolve(func, site.scope) or func.attr.value  # type: ignore[attr-defined]
                if isinstance(func, libcst.Attribute) and is_runner(func.value, site.scope, self._symbols):
                    runner = names.CREATE_TASK
                self._run[arg] = is_many = arg.star == "*" or runner in names.CONSUMERS_OF_MANY
                runs[site.node] = runner
                self.runners.update(dict.fromkeys(coroutines_in(arg.value, is_many=is_many), runner))
        known = self._code.awaited | self.runners.keys()
        going_on = self._going_on() if known else ()  # without any of these, nothing is run later either
        for site in calls:
            is_asked = site.node in going_on and site.node not in known and site.scope in self._symbols.raw_functions
            fates = self.fates(site) if is_asked else ()
            found = [fate for fate in fates if fate.kind == "run"]
            is_certain = any(not fate.path for fate in found) and all(fate.kind != "needed" for fate in fates)
            if found and (is_certain or len(found) == len(fates)):
                self.runners[site.node] = runs.get(min(map(self._place_of, found), key=itemgetter(0))[1], awaited)

    def _going_on(self) -> set[libcst.CSTNode]:
        """
        Return the calls whose value goes into a call, a container or a variable: something may run it later.

        That of others is dropped, returned or used where it is. When only variables have it, a function around the
        call awaits one of them, or has it go on in the same way.
        """
        passed = [(_outermost(site.scope), site.node, variables) for site, variables in self._code.passed]
        used = {
            (_outermost(site.scope), site.node.value)
            for site in self._code.started
            if isinstance(site.node, libcst.Name)
        }
        used |= {(function, node.value) for function, node, _ in passed if isinstance(node, libcst.Name)}
        return {
            node
            for function, node, variables in passed
            if variables is None or not used.isdisjoint((function, name) for name in variables)
        }

    def _place_of(self, fate: Fate) -> tuple[tuple[object, ...], libcst.CSTNode]:
        """Return where the code of a fate is, by which several have an order, with that code."""
        module = fate.scope.module
        return (module, *astuple(self._symbols.span_of(module, fate.node))), fate.node

    def _bindings(self, node: libcst.Name, scope: Scope) -> tuple[Scope | None, Sequence[Binding]]:
        """
        Return the function whose variable a name reads, with what this one may be bound to; None for any other name.

        In a loop over its values, that is what this loop gives.
        """
        binder, bindings = self._symbols.possible_bindings(node.value, scope)
        loop = self._code.loops.get(node)
        looped = [binding for binding in bindings if isinstance(binding, Derived) and binding.source is loop]
        if looped and all(isinstance(binding, Derived) for binding in bindings):
            return scope if binder is None else binder, looped
        is_own = binder in self._symbols.raw_functions and not (loop is None and self._code.is_bound(node))
        return (binder, bindings) if is_own else (None, ())

    def _parameter(
        self, function: RawFunction, call: libcst.Call, given: libcst.Arg, scope: Scope
    ) -> tuple[str, int] | None:
        """
        Return the parameter that an argument of a call goes to, with 1 when it is one of several in that.

        It is None when that is not certain.
        """
        named = {param.name.value for kind, param in function.parameters if not kind.startswith("var_")}
        others = {kind: param.name.value for kind, param in function.parameters if kind.startswith("var_")}
        by_place = [param.name.value for kind, param in function.parameters if kind.startswith("positional")]
        by_place = by_place[self._reader._skipped(function, Passing(scope, call)) :]  # noqa: SLF001
        before = call.args[: call.args.index(given)]
        if given.keyword is not None:
            name = given.keyword.value
            return (name, 0) if name in named else (others["var_keyword"], 1) if "var_keyword" in others else None
        if given.star == "**" or any(arg.star for arg in before):
            return None
        if len(before) < len(by_place):
            return None if given.star else (by_place[len(before)], 0)
        return (others["var_positional"], int(not given.star)) if "var_positional" in others else None

    def returned(self, function: RawFunction) -> Iterator[libcst.BaseExpression]:
        """Yield what a function returns besides None: for a variable, each value that it is given."""
        return self._behind(function.returned, function)

    def given_by(self, fixture: RawFunction) -> Iterator[libcst.BaseExpression]:
        """Yield the same for a fixture, which may yield its value."""
        return self._behind(fixture.yielded if fixture.is_generator else fixture.returned, fixture)

    def _behind(
        self, values: Iterable[libcst.BaseExpression], function: RawFunction
    ) -> Iterator[libcst.BaseExpression]:
        pending, seen = [*values], set()
        while pending:
            value = pending.pop()
            if value in seen or is_none(value):
                continue
            seen.add(value)
            match value:
                case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                    pending += [left, right]
                case libcst.Name():
                    _, bindings = self._bindings(value, function.scope)
                    given = [binding.value for binding in bindings if isinstance(binding, Assigned)]
                    is_known = bool(given) and len(given) == len(bindings) and None not in given
                    pending += [one for one in given if one is not None] if is_known else []
                    if not is_known:
                        yield value
                case _:
                    yield value

    # -- from a call, on to what is done with it -----------------------------------------------------------------

    def fates(self, site: Site[libcst.Call], *, is_manager: bool = False, with_own: bool = False) -> frozenset[Fate]:
        """
        Return what is done with the coroutine that a call in the body of a function gives, as far as is known.

        With ``is_manager``, the call gives a connection or transaction, or an ``await`` of the call does. A function
        that returns one and that nothing in sight calls has the fate ``back``. A coroutine is followed to the callers
        only in a container: what a function returns itself, they await. That is left out, unless it is asked for
        ``with_own``.
        """
        place = _Place(self._body_of(site.scope), site.scope, is_manager)
        around = place.body.around[site.node]
        found = self._around(around if is_manager and isinstance(around, libcst.Await) else site.node, place, ())
        if is_manager:
            return self._with_callers(found)
        own = {fate for fate in found if fate.kind == "back" and fate.scope is site.scope}
        found = (found - own) | self._with_callers(frozenset(fate for fate in own if fate.path), is_manager=False)
        found |= {replace(fate, kind="read") for fate in own if not fate.path}
        is_open = any(fate.kind in {"run", "asked"} and fate.path for fate in found)
        kinds: dict[FateKind, FateKind] = {"back": "lost", "asked": "run"}
        found = frozenset(
            replace(fate, kind=kinds.get(fate.kind, fate.kind)) for fate in found if is_open or fate.kind != "read"
        )
        return found | {fate for fate in own if not fate.path} if with_own else found

    def are_items_run(self, call: libcst.Call | None, scope: Scope) -> bool:
        """Tell whether the coroutines in what a call gives are run, as in ``gather(*map(session.scalar, xs))``."""
        if call is None or scope not in self._symbols.raw_functions:
            return False
        fates = self._around(call, _Place(self._body_of(scope), scope), (None,))
        return {fate.kind for fate in fates} == {"run"}

    def manager(self, site: Site[libcst.Call]) -> Manager:
        """
        Tell what the code does with a connection, or a transaction, that ``with`` does not enter where it is made.

        One that is ``used`` is open by then, so it has to be awaited where it is made. That of a statement is too.
        """
        if site.scope not in self._symbols.raw_functions:
            return "used"  # nothing can await it there, which is said of it
        fates = self.fates(site, is_manager=True)
        kinds = {fate.kind for fate in fates}
        found: Manager = "lost"
        if "run" in kinds or "called" in kinds:
            found = "called" if "run" not in kinds else "started"
        elif "entered" in kinds and "needed" not in kinds:
            is_with = all(isinstance(fate.node, libcst.WithItem) for fate in fates if fate.kind == "entered")
            found = "entered" if is_with else "kept"
        elif "lost" not in kinds and kinds != {"back"}:
            found = "used"
        elif "needed" in kinds:
            # What gets it may start it, but not in 1.x, where nothing awaits its methods.
            found = "used" if any(map(self.is_old, fates)) else "lost"
        elif kinds == {"back"}:
            found = "kept"
        return found

    def _in_order(self, fates: frozenset[Fate]) -> frozenset[Fate]:
        """Return what is done with one manager: what comes after a ``with`` that enters it uses it as it should."""
        if fates not in self._ordered:
            places = [(fate, astuple(self._symbols.span_of(fate.scope.module, fate.node))) for fate in fates]
            first = min((place for place in places if place[0].kind == "entered"), key=itemgetter(1), default=None)
            needed = {fate for fate, _ in places if fate.kind == "needed"}
            is_late = first is not None and all(
                fate.scope is first[0].scope and place > first[1] for fate, place in places if fate in needed
            )
            self._ordered[fates] = fates - needed if is_late else fates
        return self._ordered[fates]

    def is_old(self, fate: Fate) -> bool:
        """Tell whether code calls a method, which is a coroutine in 2.0, without awaiting it."""
        if fate.kind != "needed" or not isinstance(fate.node, libcst.Attribute) or fate.node not in self._called:
            return False
        methods = [method_of(owner, fate.node.attr.value, self._symbols.manifest) for owner in OWNERS_OF_MANAGERS]
        return any(method is not None and method.awaitable for method in methods)

    @cached_property
    def _called(self) -> set[libcst.CSTNode]:
        """What is called without an ``await``: a method that is only named may be awaited by what calls it."""
        return {site.node.func for site in self._code.calls if site.node not in self._code.awaited}

    def is_awaited_again(self, site: Site[libcst.Call]) -> bool:
        """Tell whether what an ``await`` of a call gives is awaited too."""
        function = self._symbols.raw_functions.get(site.scope)
        around = {} if function is None else self._body(function).around
        return isinstance(around.get(around.get(site.node)), libcst.Await)  # type: ignore[arg-type]

    def _with_callers(self, found: frozenset[Fate], *, is_manager: bool = True) -> frozenset[Fate]:
        """Return what is done with something, with what the callers of a function that returns it do in its place."""
        backs = [fate for fate in found if fate.kind == "back"]
        by_callers = [self._by_callers(back, is_manager=is_manager) for back in backs]
        return self._in_order(found.difference(backs)).union(*by_callers)

    def _by_callers(self, back: Fate, *, is_manager: bool) -> frozenset[Fate]:
        """Return what the callers of a function do with what it returns, when they are all in sight."""
        function = self._symbols.raw_functions[back.scope]
        info = self._symbols.function_of[function.scope]

        def compute() -> frozenset[Fate]:
            if info.name in self._open or info.decorators or function.is_generator:
                return frozenset({replace(back, kind="lost")})
            found = [
                self._by_caller(passing, back, is_async=info.is_async, is_manager=is_manager)
                for passing in self._callers.get(function, ())
            ]
            return frozenset().union(*found) if found else frozenset({back})

        return self._solver.solve((function, back.path, is_manager), compute)

    @cached_property
    def _open(self) -> set[str]:
        """The functions that code out of sight may call: those that are named, and the methods that others override."""
        overrides = self._graph.overrides
        found = {reference.function for reference in self._graph.references}
        return found.union(overrides, *overrides.values())

    def _by_caller(self, passing: Passing, back: Fate, *, is_async: bool, is_manager: bool) -> frozenset[Fate]:
        outer, node = self._symbols.raw_functions.get(passing.scope), passing.call
        if outer is None or node is None:
            return frozenset({replace(back, kind="lost")})
        body = self._body(outer)
        around = body.around[node]
        if isinstance(around, libcst.Await) and not is_async and not back.path:
            return frozenset({Fate("called" if is_manager else "run", around, passing.scope)})
        if is_async and not isinstance(around, libcst.Await):
            return frozenset({replace(back, kind="lost")})
        found = self._around(around if is_async else node, _Place(body, passing.scope, is_manager), back.path)
        return self._with_callers(found, is_manager=is_manager)

    def _body_of(self, scope: Scope) -> Body:
        return self._body(self._symbols.raw_functions[scope])

    def _body(self, function: RawFunction) -> Body:
        if function not in self._bodies:
            self._bodies[function] = Body(function, self._scopes)
        return self._bodies[function]

    def _of_variable(self, name: str, scope: Scope, path: Path, *, is_manager: bool = False) -> frozenset[Fate]:
        """Return what is done with what a variable of a function has, or with what is at a path in it."""

        def compute() -> frozenset[Fate]:
            body = self._body(self._symbols.raw_functions[scope])
            found = [
                self._around(node, _Place(body, inner, is_manager), path)
                for node, inner in body.names.get(name, ())
                if self._bindings(node, inner)[0] is scope
            ]
            fates, values = frozenset().union(*found), scope.bindings.get(name, ())
            others = [one for one in values if not isinstance(one, Assigned) or not is_none(one.value)]
            if len(others) > 1 and not is_manager and any(fate.kind in {"lost", "back", "read"} for fate in fates):
                # Of several values, it is not known which one is run and of which one something else is done.
                fates = frozenset(fate for fate in fates if fate.kind != "run")
            return self._settled(fates, is_one=not path and len(values) == 1, is_manager=is_manager)

        return self._solver.solve((scope, name, path, is_manager), compute)

    def _of_attribute(self, target: libcst.Attribute, at: _Place, path: Path) -> frozenset[Fate]:
        """
        Return the same for an attribute, as far as code in sight reads it: of objects of its class and related ones.

        An object that nothing says the class of may be one of them. When that is the one with the attribute, it only
        counts that the same function awaits or enters what it has put there, and awaits what it calls on it then.
        """
        symbols, name = self._symbols, target.attr.value
        cls = symbols.type_of(target.value, at.scope)
        lost = frozenset({Fate("lost", target, at.scope)})
        if cls in symbols.classes:
            return self._of_field(cls, name, at, path, lost)
        reads = [
            read.node
            for read in self._reads.get(name, ())
            if read.scope is at.scope and read.node.value.deep_equals(target.value)
        ]

        def compute() -> frozenset[Fate]:
            place = replace(at, body=self._body_of(at.scope))
            found = frozenset().union(*(self._around(node, place, path) for node in reads))
            used = {fate for fate in found if at.is_manager and fate.kind == "needed" and not self.is_old(fate)}
            return found if {fate.kind for fate in found - used} == {"run"} else lost

        # What is put back there, as in ``x.a = same(x.a)``, is asked about while this is: it says nothing more.
        found = self._solver.solve(("attribute", *reads, path, at.is_manager), compute) if reads else lost
        return lost if any(fate.kind == "lost" for fate in found) else found

    def _of_field(self, cls: str, name: str, at: _Place, path: Path, lost: frozenset[Fate]) -> frozenset[Fate]:
        """Return the same for an attribute of the objects of a class, or ``lost`` when that is not known."""
        symbols = self._symbols
        related = {*symbols.family(cls), *symbols.mro(cls)}

        def compute() -> frozenset[Fate]:
            by_class = self._reads_by_class(name)
            reads = [read for one in sorted(related) for read in by_class.get(one, ())]
            if None in by_class or any(read.scope not in symbols.raw_functions for read in reads):
                return frozenset()
            found = [
                self._around(read.node, _Place(self._body_of(read.scope), read.scope, at.is_manager), path)
                for read in reads
            ]
            return self._settled(frozenset().union(*found), is_one=False, is_manager=at.is_manager)

        return self._solver.solve((min(related), name, path, at.is_manager), compute) or lost

    def _field_of(self, call: libcst.Call, arg: libcst.Arg, scope: Scope) -> tuple[str, str] | None:
        """Return the class and the field that an argument goes to when the call makes an object of a dataclass."""
        cls = self._symbols.resolve(call.func, scope)
        fields = self._symbols.origins.fields_by_place(cls) if cls in self._symbols.classes else []
        if cls is None or not fields or any(one.star for one in call.args):
            return None
        if arg.keyword is not None:
            return (cls, arg.keyword.value) if arg.keyword.value in fields else None
        return next(((cls, field) for field in fields[call.args.index(arg) :]), None)

    @cached_property
    def _reads(self) -> dict[str, list[Site[libcst.Attribute]]]:
        """The attributes that are read, by their name."""
        targets = {target for target, _ in self._code.stored}
        found: dict[str, list[Site[libcst.Attribute]]] = {}
        for site in self._code.reads:
            if site.node not in targets:
                found.setdefault(site.node.attr.value, []).append(site)
        return found

    def _reads_by_class(self, name: str) -> Mapping[str | None, Sequence[Site[libcst.Attribute]]]:
        """Return the reads of the attributes of a name by the class of the object, None when nothing says it."""
        if name not in self._classes_read:
            found = self._classes_read[name] = {}
            for read in self._reads.get(name, ()):
                holder = read.node.value, read.scope
                cls = self._symbols.type_of(*holder) or self._symbols.origins.value(*holder).cls
                found.setdefault(cls, []).append(read)
        return self._classes_read[name]

    def _settled(self, found: frozenset[Fate], *, is_one: bool, is_manager: bool = False) -> frozenset[Fate]:
        """
        Return the fates that count: when they are all of one object, one that is clear says it for the others.

        A manager may be started and used after that, so all of them count. Code that asks does all of them right.
        """
        if asked := frozenset(replace(fate, kind="run") for fate in found if fate.kind == "asked" and not fate.path):
            return asked
        for kind in ("needed", "run") if is_one and not is_manager else ():
            if clear := frozenset(fate for fate in found if fate.kind == kind and not fate.path):
                return clear
        return found

    def _around(self, node: libcst.CSTNode, at: _Place, path: Path) -> frozenset[Fate]:  # noqa: C901, PLR0911, PLR0912
        """Return what is done with ``node``, which gives a coroutine or has some at a path in it."""
        parent = at.body.around[node]
        lost, needed = frozenset({Fate("lost", parent, at.scope)}), frozenset({Fate("needed", parent, at.scope)})
        if len(path) > MAX_DEPTH:
            return lost
        match parent:
            case libcst.Await():
                return frozenset({Fate("run", parent, at.scope)})
            case libcst.WithItem() if at.is_manager and not path:
                is_async = getattr(at.body.around[parent], "asynchronous", None) is not None
                return frozenset({Fate("run" if is_async else "entered", parent, at.scope)})
            case libcst.Arg():
                return self._given(parent, at, path)
            case libcst.Return():
                return frozenset({Fate("back", parent, at.scope, path)})
            case libcst.Yield() | libcst.From() | libcst.Lambda():
                return lost
            case libcst.Assign(targets=targets):
                return frozenset().union(*(self._kept(one.target, at, path) for one in targets))
            case libcst.AnnAssign(target=target, value=value) if value is node:
                return self._kept(target, at, path)
            case libcst.NamedExpr(target=target, value=value) if value is node:
                return self._kept(target, at, path) | self._around(parent, at, path)
            case libcst.AugAssign(value=value, target=target):
                return needed if not path else self._kept(target, at, _moved(path)) if value is node else frozenset()
            case libcst.Element() | libcst.DictElement():
                return self._in_container(parent, node, at, path)
            case libcst.StarredElement() if _is_value(path):
                return frozenset()
            case libcst.StarredElement() | libcst.StarredDictElement():
                return self._around(at.body.around[parent], at, _moved(path)) if path else needed
            case libcst.ListComp(elt=item) | libcst.SetComp(elt=item) | libcst.GeneratorExp(elt=item) if item is node:
                return self._around(parent, at, (None, *path))
            case libcst.DictComp(value=item) if item is node:
                return self._around(parent, at, (VALUE, *path))
            case libcst.IfExp(test=test) if test is not node:
                return self._around(parent, at, path)
            case libcst.BooleanOperation(left=left, operator=libcst.And()) if left is node:
                return needed  # it gives its own value only when that is false, which no coroutine is
            case libcst.BooleanOperation():
                return self._around(parent, at, path)
            case libcst.BinaryOperation():
                return self._around(parent, at, _moved(path)) if path else needed
            case libcst.For(iter=source, target=target) | libcst.CompFor(iter=source, target=target) if source is node:
                return self._looped(source, target, at, path) if path else needed
            case libcst.Subscript(value=value, slice=parts) if value is node:
                if isinstance(at.body.around[parent], libcst.AssignTarget | libcst.Del):
                    return frozenset()
                if not path:
                    return needed
                if any(isinstance(part.slice, libcst.Slice) for part in parts):
                    return _of_another(self._around(parent, at, _moved(path)))
                index = getattr(parts[0].slice, "value", None) if len(parts) == 1 else None
                return self._item(parent, value, index, at, path)
            case libcst.Attribute():
                return self._member(parent, at, path)
            case libcst.Comparison(
                comparisons=[libcst.ComparisonTarget(operator=libcst.Is() | libcst.IsNot(), comparator=other)]
            ) if is_none(other):
                return frozenset()
        is_read = isinstance(parent, READS) and not path and not at.is_manager
        return frozenset({Fate("read", node, at.scope)} if is_read else ())

    def _item(  # noqa: PLR0913, PLR0917
        self,
        node: libcst.BaseExpression,
        container: libcst.BaseExpression,
        index: libcst.BaseExpression | None,
        at: _Place,
        path: Path,
        step: Path = (),
    ) -> frozenset[Fate]:
        """Return what is done with an item at ``step`` in ``node``, which gives the one at an index of a container."""
        is_it = _is_item(path[0], index)
        if is_it is False:
            return frozenset()
        found = self._around(node, at, (*step, *path[1:]))
        source = self._code.loops.get(index) if isinstance(index, libcst.Name) else None
        is_each = source is not None and self._goes_over(source, container, at) and self._is_each(index, source, at)
        # ``while jobs: await jobs.pop()`` takes out all of them.
        is_each = is_each or (m.matches(node, TAKES_OUT) and self._is_each(node, container, at))
        is_it = is_it and (isinstance(path[0], int) or self._values_at(path[0], container, at) <= 1)
        return found if is_it or is_each else _of_another(found)

    def _values_at(self, key: str | None, container: libcst.BaseExpression, at: _Place) -> int:
        """Return how many values code puts in a dictionary by the same key, without what it makes of the one there."""
        around, count = at.body.around, 0
        for name, _ in at.body.names.get(container.value, ()) if isinstance(container, libcst.Name) else ():
            item = around[name]
            target = around[item] if isinstance(item, libcst.Subscript) else item
            value = getattr(around[target], "value", None) if isinstance(target, libcst.AssignTarget) else None
            match value, item:
                case None | libcst.Await(), _:
                    pass
                case libcst.Dict(elements=elements), libcst.AssignTarget():
                    count += any(_key_of(getattr(one, "key", None)) == key for one in elements)
                case libcst.Call(args=args), libcst.AssignTarget():
                    count += any(_named(arg) == key for arg in args)
                case _, libcst.Subscript(slice=[libcst.SubscriptElement(slice=libcst.Index(value=index))]):
                    is_own = any(one.deep_equals(item) for one in m.findall(value, m.Subscript()))
                    count += _key_of(index) == key and not is_own
        return count

    def _goes_over(self, source: libcst.BaseExpression, container: libcst.BaseExpression, at: _Place) -> bool:
        """Tell whether a loop gives the keys or the numbers of all items of a container."""
        match source:
            case libcst.Call(func=libcst.Attribute(value=inner, attr=libcst.Name(value="keys" | "items")), args=[]):
                return inner.deep_equals(container)
            case libcst.Call(func=func, args=[libcst.Arg(value=inner, star=""), *others]):
                name = self._symbols.resolve(func, at.scope)
                is_whole = name in names.SAME_ITEMS or (not others and name in {names.ENUMERATE, *NUMBERS})
                return is_whole and self._goes_over(inner, container, at)
        return source.deep_equals(container)

    def _is_each(self, node: libcst.CSTNode, source: libcst.BaseExpression, at: _Place) -> bool:
        """Tell whether a loop over ``source``, or while it has items, comes to some code for each, without a test."""
        while (parent := at.body.around.get(node)) is not None:
            loop = parent.for_in if isinstance(parent, libcst.BaseComp) else parent
            while isinstance(loop, libcst.For | libcst.CompFor):
                if loop.iter is source:
                    return not getattr(loop, "ifs", ()) and not m.findall(loop, m.Continue() | m.Break())
                loop = getattr(loop, "inner_for_in", None)
            if isinstance(parent, libcst.While) and parent.test.deep_equals(source):
                return not m.findall(parent, m.Continue() | m.Break())
            always = [getattr(parent, part, None) for part in ("test", "left", "subject")]
            if isinstance(parent, CONDITIONS) and node not in always:
                return False
            node = parent
        return False

    def _in_container(self, element: libcst.CSTNode, node: libcst.CSTNode, at: _Place, path: Path) -> frozenset[Fate]:
        """Return what is done with a container that is written out, or with the variable that gets this item of it."""
        container = at.body.around[element]
        match at.body.around[container]:
            case libcst.AssignTarget():
                return frozenset()
            case libcst.Assign(targets=[libcst.AssignTarget(target=libcst.Tuple() | libcst.List() as target)]):
                items = container.elements  # type: ignore[attr-defined]
                is_plain = len(items) == len(target.elements) and not any(
                    isinstance(one, libcst.StarredElement) for one in (*items, *target.elements)
                )
                if is_plain:
                    return self._kept(target.elements[items.index(element)].value, at, path)
        if isinstance(element, libcst.DictElement) and element.key is node:
            return frozenset({Fate("lost", container, at.scope)})
        before = container.elements[: container.elements.index(element)]  # type: ignore[attr-defined]
        is_fixed = isinstance(container, libcst.Tuple) and not any(
            isinstance(one, libcst.StarredElement) for one in before
        )
        step = _key_of(element.key) if isinstance(element, libcst.DictElement) else len(before) if is_fixed else None
        return self._around(container, at, (step, *path))

    def _kept(self, target: libcst.BaseExpression, at: _Place, path: Path) -> frozenset[Fate]:
        """Return what is done with what is assigned to a target."""
        match target:
            case libcst.Name(value=name):
                binder, _ = self._bindings(target, at.scope)
                if binder is not None:
                    return self._of_variable(name, binder, path, is_manager=at.is_manager)
            case libcst.Attribute():
                return self._of_attribute(target, at, path)
            case libcst.Tuple() | libcst.List():
                if not path:
                    return frozenset({Fate("needed", target, at.scope)})
                return _of_targets([self._kept(one, at, inside) for one, inside in _unpacked(target, path)])
            case libcst.Subscript(value=libcst.Name() | libcst.Attribute() as holder, slice=[part]):
                return self._added(holder, target, at, (_key_of(getattr(part.slice, "value", None)), *path))
        return frozenset({Fate("lost", target, at.scope)})

    def _added(self, holder: libcst.BaseExpression, node: libcst.CSTNode, at: _Place, path: Path) -> frozenset[Fate]:
        """Return what is done with what ``node`` adds to a container, when a variable has it and nothing else."""
        if not path:
            return frozenset({Fate("needed", node, at.scope)})  # the items of what a coroutine gives
        match holder:  # one that is an item of another one
            case (
                libcst.Subscript(value=outer, slice=[libcst.SubscriptElement(slice=libcst.Index(value=key))])
                | libcst.Call(
                    func=libcst.Attribute(value=outer, attr=libcst.Name(value="setdefault")),
                    args=[libcst.Arg(value=key), *_],
                )
            ):
                is_inside = not isinstance(outer, libcst.Name | libcst.Attribute)
                step = None if is_inside and not isinstance(key, libcst.SimpleString) else _key_of(key)
                return self._added(outer, node, at, (step, *path)) or frozenset({Fate("lost", node, at.scope)})
        if isinstance(holder, libcst.Name):
            binder, bindings = self._bindings(holder, at.scope)
            if binder is not None and all(self._is_container(binding) for binding in bindings):
                return self._of_variable(holder.value, binder, self._step_in(bindings, path), is_manager=at.is_manager)
        elif isinstance(holder, libcst.Attribute):
            cls = self._symbols.type_of(holder.value, at.scope) or ""
            bindings = [one for one, _ in self._symbols.attribute_bindings(cls, holder.attr.value)]
            if bindings and all(self._is_container(binding) for binding in bindings):
                return self._of_attribute(holder, at, self._step_in(bindings, path))
        return frozenset({Fate("lost", node, at.scope)})

    def _step_in(self, bindings: Iterable[Binding], path: Path) -> Path:
        """Return the path to what is added to a container: only in a dictionary, it has the key."""
        for value, scope in map(_value_of, bindings):
            is_dictionary = isinstance(value, libcst.Dict | libcst.DictComp)
            if isinstance(value, libcst.Call) and scope is not None:
                is_dictionary = self._symbols.resolve(value.func, scope) in DICTIONARIES
            if is_dictionary:
                return path if _is_value(path) else (VALUE, *path[1:])
        return (None, *path[1:]) if _is_value(path) else path

    def _is_container(self, binding: Binding) -> bool:
        value, scope = _value_of(binding)
        if isinstance(value, libcst.Call) and scope is not None:
            return self._symbols.resolve(value.func, scope) in names.MAKES_TABLE
        is_added_to = isinstance(binding, Derived) and not binding.path  # ``jobs += [...]``
        return is_added_to or isinstance(value, MADE_CONTAINERS)

    def _looped(
        self, source: libcst.BaseExpression, target: libcst.BaseAssignTargetExpression, at: _Place, path: Path
    ) -> frozenset[Fate]:
        """Return what a loop over a container does with its items."""
        if _is_value(path):
            return frozenset()
        # ``for x in [x]`` reads the ``x`` of the loop before too.
        question = ("loop", source, at.body, at.scope, path, at.is_manager)
        return self._solver.solve(question, lambda: self._in_loop(source, target, at, path))

    def _in_loop(
        self, source: libcst.BaseExpression, target: libcst.BaseAssignTargetExpression, at: _Place, path: Path
    ) -> frozenset[Fate]:
        """Return what the code of a loop, and what comes after it, does with each item."""
        found: list[frozenset[Fate]] = []
        after = source if isinstance(at.body.around[target], libcst.For) else None
        for name, inside in _unpacked(target, path[1:]):
            if not isinstance(name, libcst.Name):
                found.append(self._kept(name, at, inside))
                continue
            bindings = [*at.scope.inner_bindings.get(name.value, ()), *at.scope.bindings.get(name.value, ())]
            read = [
                (node, self._around(node, replace(at, scope=scope), inside))
                for node, scope in at.body.names.get(name.value, ())
                if self._code.loops.get(node, after) is source
            ]
            fates = [one if self._is_each(node, source, at) else _of_another(one) for node, one in read]
            is_one = not inside and all(isinstance(binding, Derived) for binding in bindings)
            found.append(self._settled(frozenset().union(*fates), is_one=is_one, is_manager=at.is_manager))
        return _of_targets(found)

    def _member(self, node: libcst.Attribute, at: _Place, path: Path) -> frozenset[Fate]:
        """Return what is done with an attribute of a coroutine or of a container of some, or by its method."""
        name, outer = node.attr.value, at.body.around[node]
        if not path:
            kind: FateKind = "lost" if name in names.COROUTINE_MEMBERS else "needed"
            if at.is_manager:
                kind = "run" if name in names.STARTS else "entered" if name == names.PLAIN_ENTER else "needed"
            return frozenset({Fate(kind, node, at.scope)})
        if isinstance(outer, libcst.Call) and outer.func is node:
            if name in ADDING or name in names.HARMLESS_METHODS:
                return frozenset()
            if name in names.SAME_ITEMS_METHODS:
                return self._around(outer, at, path if name == "copy" else (None, *path[1:]))
            if name == names.PAIR_METHOD:
                return self._around(outer, at, (*STEPS_TO_ITEMS[name], *path[1:]))
            if (step := STEPS_TO_ITEMS.get(name)) is not None:
                return self._item(outer, node.value, argument(outer, 0), at, path, step)
        return frozenset({Fate("lost", node, at.scope)})

    def _given(self, arg: libcst.Arg, at: _Place, path: Path) -> frozenset[Fate]:
        """Return what a call does with an argument."""
        call = at.body.around[arg]
        if not isinstance(call, libcst.Call) or (arg.star == "*" and _is_value(path)):
            return frozenset()  # of a class, or the keys of a dictionary
        if not path and self._run.get(arg, bool(arg.star)):
            return frozenset({Fate("needed", call, at.scope)})
        read = frozenset({Fate("read", call, at.scope)} if not path and not at.is_manager else ())
        if any(other in self._run for other in call.args):  # a name or the like is for what runs another one
            return frozenset({Fate("run", call, at.scope)}) if arg in self._run else read
        if callees := self._callees.get(call):
            functions = [raw for name in callees for raw in self._symbols.definitions_of(name, rebound=True)]
            return frozenset().union(*(self._received(function, call, arg, at, path) for function in functions))
        if (field := self._field_of(call, arg, at.scope)) is not None:
            return self._of_field(*field, at, path, frozenset({Fate("lost", call, at.scope)}))
        return self._given_outside(call, arg, at, path)

    def _given_outside(  # noqa: PLR0911
        self, call: libcst.Call, arg: libcst.Arg, at: _Place, path: Path
    ) -> frozenset[Fate]:
        """Return the same for a function that is not of the project."""
        func, name = call.func, self._symbols.resolve(call.func, at.scope) or ""
        if name in names.WRAPPER_ARGUMENTS:
            return self._around(call, at, path)
        if name == names.MAPPED_ITEMS and path and not _is_value(path) and not arg.star:
            made = libcst.Call(call.args[0].value, call.args[1:])
            functions = self._symbols.definitions_behind(made.func, at.scope) if arg in made.args else []
            found = [self._received(function, made, arg, at, path[1:], by=call) for function in functions]
            return frozenset().union(*found) if found else frozenset({Fate("lost", call, at.scope)})
        if name in GIVE_ITEMS:
            if not path and (arg.keyword is None or name not in DICTIONARIES):
                return frozenset({Fate("needed", call, at.scope)})
            inside = _given_items(call, arg, name, path)
            fates = frozenset() if inside is None else self._around(call, at, inside)
            return _of_another(fates) if name in FIRST_ITEM else fates
        is_target = arg is call.args[0] and name in names.LISTENER_FUNCTIONS | {"builtins.setattr"}
        is_target = is_target or (name == names.CLOSING and not at.is_manager)
        if is_target or not names.TAKE_RESULTS.isdisjoint((name, *self._symbols.order_behind(name))):
            return frozenset({Fate("needed", call, at.scope)})
        is_text = isinstance(func, libcst.Attribute) and isinstance(func.value, libcst.SimpleString)
        if name in names.ONLY_NEED_VALUES or is_text or self._is_known(call, at.scope):
            return frozenset({Fate("read", call, at.scope)} if not path and not at.is_manager else ())
        method = func.attr.value if isinstance(func, libcst.Attribute) else ""
        if (
            isinstance(func, libcst.Attribute)
            and method in ADDING
            and (arg is call.args[-1] or arg.keyword is not None)
        ):
            is_many = bool(ADDING[method])
            is_moved = is_many and arg.keyword is None
            step = None if arg.keyword is None else _named(arg)
            step = _key_of(argument(call, 0)) if method == "setdefault" else step
            return self._added(func.value, call, at, _moved(path) if is_moved else (step, *path))
        kind: FateKind = "lost"
        if not path and name in names.ASKS_FOR_AWAITABLE and not isinstance(arg.value, libcst.Call):
            kind = "asked"  # of what a variable has, so that the code may await it
        elif not path and method in names.ENTERS:
            kind = names.ENTERS[method] if at.is_manager else "needed"
        return frozenset({Fate(kind, call, at.scope)})

    def _is_known(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call is one of kwik or of a session, which run no coroutine that they are given."""
        symbols = self._symbols
        info = symbols.function_of[scope]
        found = resolve_call(call, module=scope.module, function=info, symbols=symbols, manifest=symbols.manifest)
        return isinstance(found, Resolved) and found.target not in names.TAKE_COROUTINES

    def _received(  # noqa: PLR0913
        self,
        function: RawFunction,
        call: libcst.Call,
        arg: libcst.Arg,
        at: _Place,
        path: Path,
        *,
        by: libcst.Call | None = None,
    ) -> frozenset[Fate]:
        """Return what a function of the project does with an argument of a call, which ``by`` makes for each item."""
        outer, step = (call, ()) if by is None else (by, (None,))
        lost = frozenset({Fate("lost", outer, at.scope)})
        info = self._symbols.function_of[function.scope]
        parameter = self._parameter(function, call, arg, at.scope)
        is_plain = all(is_transparent(decorator, self._symbols) for decorator in info.decorators)
        if parameter is None or not is_plain or is_stub(function, self._symbols):
            return lost
        by_name = {param.name.value for kind, param in function.parameters if kind == "var_keyword"}
        inside = (_named(arg) if parameter[0] in by_name else None,) * parameter[1] + path
        found = self._of_variable(parameter[0], function.scope, inside, is_manager=at.is_manager)
        back = {fate for fate in found if fate.kind == "back"}
        if any(fate.scope is not function.scope or info.is_async for fate in back):
            return found - back | lost
        return found.difference(back).union(*(self._around(outer, at, (*step, *fate.path)) for fate in back))


def _outermost(scope: Scope) -> str:
    """Return the name of a scope, or that of the function around all others that it is in."""
    return scope.name.partition(f".{LOCALS}")[0]


def _value_of(binding: Binding) -> tuple[libcst.BaseExpression | None, Scope | None]:
    """Return what a variable is bound to, also as one of several in ``jobs, names = [], []``, and its scope."""
    match binding:
        case Assigned(value=value, scope=scope):
            return value, scope
        case Derived(source=libcst.Tuple(elements=elements) | libcst.List(elements=elements), path=(int(place),)):
            if place < len(elements) and not any(isinstance(one, libcst.StarredElement) for one in elements):
                return elements[place].value, binding.scope
    return None, None


def _moved(path: Path) -> Path:
    """Return a path in a container whose items have moved to another place, or into another container of its kind."""
    return (None if isinstance(path[0], int) else path[0], *path[1:]) if path else path


def _of_another(fates: frozenset[Fate]) -> frozenset[Fate]:
    """Return what is done with an item of a container that may be another one: it may be that one which is run."""
    return frozenset(replace(fate, path=(None,)) if fate.kind in {"run", "asked"} else fate for fate in fates)


def _of_targets(found: Sequence[frozenset[Fate]]) -> frozenset[Fate]:
    """Return what is done with an item that is unpacked, by the targets that may get it."""
    is_run = all(any(fate.kind == "run" and not fate.path for fate in one) for one in found)
    return frozenset().union(*found) if is_run or len(found) == 1 else _of_another(frozenset().union(*found))


def _is_value(path: Path) -> bool:
    """Tell whether a path leads to a value of a dictionary: what goes over that gets the keys, no coroutines."""
    return bool(path) and isinstance(path[0], str)


def _key_of(node: libcst.CSTNode | None) -> str:
    """Return the step to a value of a dictionary, with its key when that is a text or a number in the source."""
    is_known = isinstance(node, libcst.SimpleString | libcst.Integer)
    return f"{VALUE} {node.evaluated_value!r}" if is_known else VALUE


def _named(arg: libcst.Arg) -> str:
    """Return the same for an argument, which has its name as its key."""
    return VALUE if arg.keyword is None else f"{VALUE} {arg.keyword.value!r}"


def _is_item(step: int | str | None, index: libcst.BaseExpression | None) -> bool | None:
    """Tell whether an index is that of an item, None when it may be: a list says of none which place it has."""
    if isinstance(step, int):
        return step == index.evaluated_value if isinstance(index, libcst.Integer) else None
    key = _key_of(index)
    return None if VALUE in {step, key} or step is None else step == key


def _unpacked(target: libcst.BaseExpression, path: Path) -> Iterator[tuple[libcst.BaseExpression, Path]]:
    """Yield the targets that get what is at a path in the value that is assigned, each with the path in its own."""
    if not path or not isinstance(target, libcst.Tuple | libcst.List):
        yield target, path
        return
    elements = () if _is_value(path) else target.elements
    # What is before a star has its place; an item after that may be in the star, or in what follows it.
    before = [place for place, one in enumerate(elements) if isinstance(one, libcst.StarredElement)][:1]
    fixed = range(before[0] if before else len(elements)) if isinstance(path[0], int) else ()
    for place, one in enumerate(elements):
        if place != path[0] and (place in fixed or path[0] in fixed):
            continue
        is_star = isinstance(one, libcst.StarredElement)
        yield from _unpacked(one.value, (None, *path[1:]) if is_star else path[1:])


def _given_items(call: libcst.Call, arg: libcst.Arg, name: str, path: Path) -> Path | None:  # noqa: PLR0911
    """
    Return the path in what a function gives that goes over its arguments, as ``list``, ``zip``, ``next`` or ``dict``.

    It is None when only the keys of a dictionary are in it.
    """
    before = call.args[: call.args.index(arg)]
    if name in DICTIONARIES:
        if arg.keyword is not None:
            return (_named(arg), *path)
        return path if _is_value(path) else (VALUE, *path[2:]) if path[1:2] in {(1,), (None,)} else None
    if _is_value(path) or (name == names.FLATTENED_ITEMS and _is_value(path[1:])):
        return None
    if arg.star and name in names.JOINED_ITEMS and not before and len(path) > 1:  # rows become columns
        return None if _is_value(path[1:]) else (path[1], path[0], *path[2:])
    if arg.star or any(one.star for one in before):
        depth = len(path) + (name in names.JOINED_ITEMS) - (name in FIRST_ITEM) - bool(arg.star)
        return (None,) * depth
    if name in names.JOINED_ITEMS:
        return (None, 1 if name == names.ENUMERATE else len(before), *path[1:])
    if name == names.BATCHED_ITEMS:
        return (None, None, *path[1:])
    return path[1:] if name in FIRST_ITEM or name == names.FLATTENED_ITEMS else (None, *path[1:])


def coroutines_in(node: libcst.BaseExpression, *, is_many: bool = False) -> Iterable[libcst.BaseExpression]:
    """
    Yield the expressions that give the coroutines in an argument.

    When it is one with many of them, a call in its place gives a list of them and is none itself.
    """
    match node:
        case libcst.ListComp(elt=elt) | libcst.SetComp(elt=elt) | libcst.GeneratorExp(elt=elt):
            yield from coroutines_in(elt)
        case libcst.List(elements=elements) | libcst.Tuple(elements=elements) | libcst.Set(elements=elements):
            for element in elements:
                yield from coroutines_in(element.value, is_many=isinstance(element, libcst.StarredElement))
        case (
            libcst.IfExp(body=left, orelse=right)
            | libcst.BooleanOperation(left=left, operator=libcst.Or(), right=right)
        ):
            yield from coroutines_in(left, is_many=is_many)
            yield from coroutines_in(right, is_many=is_many)
        case libcst.BooleanOperation(right=value) | libcst.NamedExpr(value=value):
            yield from coroutines_in(value, is_many=is_many)
        case _ if not is_many or isinstance(node, libcst.Name):
            yield node
