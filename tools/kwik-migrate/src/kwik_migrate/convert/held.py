"""
What becomes of a coroutine that is not awaited where it is made.

Code that works may give it to something that runs it, or keep it and await it later, also in a function that gets it as
a parameter. There are two questions. What runs the coroutine that a call gives is read back from where one is awaited
or run (``Held.runners``). For the others it is read from the call on what is done with the coroutine (``Held.fates``).
An expression that needs its result shows that the call was written for one; where the code in sight ends, nothing does.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import CallableReader, Passing
from kwik_migrate.convert.inference import FIRST_ITEM, is_none
from kwik_migrate.convert.references import is_stub
from kwik_migrate.convert.resolve import Resolved, is_transparent, resolve_call
from kwik_migrate.convert.scopes import ADDING, Assigned, Derived, Received, bound_names
from kwik_migrate.convert.solver import Solver
from kwik_migrate.convert.wrappers import is_runner, run_by

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

FateKind = Literal["run", "needed", "lost", "back"]
MADE_CONTAINERS = (
    *(libcst.List, libcst.Tuple, libcst.Set, libcst.Dict),
    *(libcst.ListComp, libcst.SetComp, libcst.DictComp),
)
MAX_DEPTH = 3
"""How many containers around a coroutine are followed."""


@dataclass(frozen=True)
class Fate:
    """
    One thing that is done with a coroutine, or a result in its place, at ``node`` in the code of ``scope``.

    ``run``: it is awaited, or given to what runs it. ``needed``: only a result can be used so. ``lost``: it goes to
    code that is not in sight, or into something that is not followed. ``back``: a function gives back what it is
    given, inside ``depth`` containers.
    """

    kind: FateKind
    node: libcst.CSTNode
    scope: Scope
    depth: int = 0


@dataclass(frozen=True, eq=False)
class _Place:
    """Some code of ``scope``, in the ``body`` of that function or of one around it."""

    body: _Body
    scope: Scope


class _Body(libcst.CSTVisitor):
    """What is around each part of the code of a function, and where that reads variables, by their name."""

    def __init__(self, function: RawFunction, scopes: Mapping[libcst.CSTNode, Scope]) -> None:
        super().__init__()
        self.around: dict[libcst.CSTNode, libcst.CSTNode] = {}
        self.names: dict[str, list[tuple[libcst.Name, Scope]]] = {}
        """Each name with the scope of the code around it; also where it is bound."""
        self._scopes = scopes
        self._open: list[libcst.CSTNode] = [function.node]
        self._in = [function.scope]
        function.node.body.visit(self)

    def on_visit(self, node: libcst.CSTNode) -> bool:
        self.around[node] = self._open[-1]
        self._open.append(node)
        return super().on_visit(node)

    def on_leave(self, original_node: libcst.CSTNode) -> None:
        self._open.pop()
        super().on_leave(original_node)

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:
        self._in.append(self._scopes[node])

    def leave_FunctionDef(self, original_node: libcst.FunctionDef) -> None:  # noqa: ARG002
        self._in.pop()

    def visit_Name(self, node: libcst.Name) -> None:
        match self.around[node]:
            case libcst.Attribute(attr=other) | libcst.Arg(keyword=other) | libcst.Param(name=other) if other is node:
                return
        self.names.setdefault(node.value, []).append((node, self._in[-1]))


class Held:
    """Follows the coroutines of a project to what runs them."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        """Read the calls of ``graph``."""
        self._symbols = symbols
        self._code = graph.code
        self._callers = graph.callers
        self._reader = CallableReader(symbols, graph.code)
        self._scopes = {raw.node: raw.scope for raw in symbols.raw_functions.values()}
        self._bodies: dict[RawFunction, _Body] = {}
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
        """Fill ``runners``; ``awaited`` stands there for an ``await`` of a variable that holds the coroutine."""
        pending: list[tuple[libcst.Name, Scope, str, bool]] = []
        for site in calls:
            func = site.node.func
            for arg in run_by(site.node, site.scope, self._symbols):
                runner = self._symbols.resolve(func, site.scope) or func.attr.value  # type: ignore[attr-defined]
                if isinstance(func, libcst.Attribute) and is_runner(func.value, site.scope, self._symbols):
                    runner = names.CREATE_TASK
                self._run[arg] = is_many = arg.star == "*" or runner in names.CONSUMERS_OF_MANY
                for node in coroutines_in(arg.value, is_many=is_many):
                    self.runners[node] = runner
                    if isinstance(node, libcst.Name):
                        pending.append((node, site.scope, runner, is_many))
        pending += [(node, scope, awaited, False) for node, scope in self._code.awaited_names]
        seen = {node for node, *_ in pending}
        while pending:
            node, scope, runner, is_many = pending.pop()
            for value, at, holds_many in self._held_by(node, scope, is_many=is_many):
                for one in coroutines_in(value, is_many=holds_many):
                    if isinstance(one, libcst.Name) and one not in seen:
                        seen.add(one)
                        pending.append((one, at, runner, holds_many))
                    self.runners.setdefault(one, runner)

    def _held_by(
        self, node: libcst.Name, scope: Scope, *, is_many: bool
    ) -> Iterator[tuple[libcst.BaseExpression, Scope, bool]]:
        """
        Yield what gives a variable the coroutines that are awaited or run where ``node`` reads it.

        Each comes with its scope, and with whether it has many. A variable that is read as a result has none, and one
        with several values holds them when nothing else is done with any: another value may be a result.
        """
        binder, bindings = self._bindings(node, scope)
        kinds = set() if binder is None else {fate.kind for fate in self._of_variable(node.value, binder, int(is_many))}
        if binder is None or "needed" in kinds or (len(bindings) > 1 and kinds != {"run"}):
            return
        for binding in bindings:
            match binding:
                case Assigned(value=value, scope=at) if value is not None:
                    yield value, at, is_many
                case Derived(source=source, scope=at, path=path):
                    for value, is_inside in _items(source, path):
                        yield value, at, is_many or is_inside
                case Received(function=function):
                    yield from self._passed(function, node.value, is_many=is_many)
        for binding in binder.added.get(node.value, ()) if is_many else ():
            yield binding.source, binding.scope, bool(binding.path)

    def _passed(
        self, function: RawFunction, parameter: str, *, is_many: bool
    ) -> Iterator[tuple[libcst.BaseExpression, Scope, bool]]:
        """Yield what the calls in sight give a parameter."""
        for passing in self._callers.get(function, ()):
            for arg in () if passing.call is None else passing.call.args:
                found = self._parameter(function, passing.call, arg, passing.scope)
                if found is not None and found[0] == parameter:
                    yield arg.value, passing.scope, is_many and not found[1]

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

    def fates(self, site: Site[libcst.Call], *, with_own: bool = False) -> frozenset[Fate]:
        """
        Return what is done with the coroutine that a call in the body of a function gives, as far as is known.

        That the function gives it back itself is left out, unless it is asked for ``with_own``.
        """
        function = self._symbols.raw_functions[site.scope]
        found = self._around(site.node, _Place(self._body(function), site.scope), 0)
        # What the function itself gives back, its callers await.
        own = {fate for fate in found if fate.kind == "back" and fate.scope is site.scope and not fate.depth}
        others = frozenset(replace(fate, kind="lost") if fate.kind == "back" else fate for fate in found - own)
        return others | own if with_own else others

    def _body(self, function: RawFunction) -> _Body:
        if function not in self._bodies:
            self._bodies[function] = _Body(function, self._scopes)
        return self._bodies[function]

    def _of_variable(self, name: str, scope: Scope, depth: int) -> frozenset[Fate]:
        """Return what is done with what a variable of a function has, or with an item ``depth`` containers deep."""

        def compute() -> frozenset[Fate]:
            body = self._body(self._symbols.raw_functions[scope])
            found = [
                self._around(node, _Place(body, inner), depth)
                for node, inner in body.names.get(name, ())
                if self._bindings(node, inner)[0] is scope
            ]
            return self._settled(frozenset().union(*found), is_one=not depth and len(scope.bindings.get(name, ())) == 1)

        return self._solver.solve((scope, name, depth), compute)

    def _settled(self, found: frozenset[Fate], *, is_one: bool) -> frozenset[Fate]:
        """Return the fates that count: when they are all of one object, one that is clear says it for the others."""
        for kind in ("needed", "run") if is_one else ():
            if clear := frozenset(fate for fate in found if fate.kind == kind):
                return clear
        return found

    def _around(self, node: libcst.CSTNode, at: _Place, depth: int) -> frozenset[Fate]:  # noqa: C901, PLR0911, PLR0912
        """Return what is done with ``node``, which gives a coroutine or has some ``depth`` containers deep."""
        parent = at.body.around[node]
        lost, needed = frozenset({Fate("lost", parent, at.scope)}), frozenset({Fate("needed", parent, at.scope)})
        if depth > MAX_DEPTH:
            return lost
        match parent:
            case libcst.Await():
                return frozenset({Fate("run", parent, at.scope)})
            case libcst.Arg():
                return self._given(parent, at, depth)
            case libcst.Return():
                return frozenset({Fate("back", parent, at.scope, depth)})
            case libcst.Yield() | libcst.From() | libcst.Lambda():
                return lost
            case libcst.Assign(targets=targets):
                return frozenset().union(*(self._kept(one.target, at, depth) for one in targets))
            case libcst.AnnAssign(target=target, value=value) if value is node:
                return self._kept(target, at, depth)
            case libcst.NamedExpr(target=target, value=value) if value is node:
                return self._kept(target, at, depth) | self._around(parent, at, depth)
            case libcst.AugAssign(value=value, target=target):
                return needed if not depth else self._kept(target, at, depth) if value is node else frozenset()
            case libcst.Element() | libcst.DictElement():
                return self._in_container(parent, node, at, depth)
            case libcst.StarredElement() | libcst.StarredDictElement():
                return self._around(at.body.around[parent], at, depth) if depth else needed
            case libcst.ListComp(elt=item) | libcst.SetComp(elt=item) | libcst.GeneratorExp(elt=item) if item is node:
                return self._around(parent, at, depth + 1)
            case libcst.DictComp(value=item) if item is node:
                return self._around(parent, at, depth + 1)
            case libcst.IfExp(test=test) if test is not node:
                return self._around(parent, at, depth)
            case libcst.BooleanOperation():
                return self._around(parent, at, depth)
            case libcst.BinaryOperation():
                return self._around(parent, at, depth) if depth else needed
            case libcst.For(iter=source, target=target) | libcst.CompFor(iter=source, target=target) if source is node:
                return self._looped(source, target, at, depth) if depth else needed
            case libcst.Subscript(value=value, slice=parts) if value is node:
                if isinstance(at.body.around[parent], libcst.AssignTarget | libcst.Del):
                    return frozenset()
                is_part = any(isinstance(part.slice, libcst.Slice) for part in parts)
                return self._around(parent, at, depth if is_part else depth - 1) if depth else needed
            case libcst.Attribute():
                return self._member(parent, at, depth)
        return frozenset()

    def _in_container(self, element: libcst.CSTNode, node: libcst.CSTNode, at: _Place, depth: int) -> frozenset[Fate]:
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
                    return self._kept(target.elements[items.index(element)].value, at, depth)
        if isinstance(element, libcst.DictElement) and element.key is node:
            return frozenset({Fate("lost", container, at.scope)})
        return self._around(container, at, depth + 1)

    def _kept(self, target: libcst.BaseExpression, at: _Place, depth: int) -> frozenset[Fate]:
        """Return what is done with what is assigned to a target."""
        match target:
            case libcst.Name(value=name):
                binder, _ = self._bindings(target, at.scope)
                if binder is not None:
                    return self._of_variable(name, binder, depth)
            case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
                if not depth:
                    return frozenset({Fate("needed", target, at.scope)})
                return frozenset().union(
                    *(self._kept(one.value, at, depth - isinstance(one, libcst.Element)) for one in elements)
                )
            case libcst.Subscript(value=libcst.Name() as holder):
                return self._added(holder, target, at, depth + 1)
        return frozenset({Fate("lost", target, at.scope)})

    def _added(self, holder: libcst.BaseExpression, node: libcst.CSTNode, at: _Place, depth: int) -> frozenset[Fate]:
        """Return what is done with what ``node`` adds to a container, when a variable has it and nothing else."""
        if isinstance(holder, libcst.Name):
            binder, bindings = self._bindings(holder, at.scope)
            if binder is not None and all(self._is_container(binding) for binding in bindings):
                return self._of_variable(holder.value, binder, depth)
        return frozenset({Fate("lost", node, at.scope)})

    def _is_container(self, binding: Binding) -> bool:
        match binding:
            case Assigned(value=libcst.Call(func=func), scope=scope):
                return self._symbols.resolve(func, scope) in names.MAKES_TABLE
            case Assigned(value=value):
                return isinstance(value, MADE_CONTAINERS)
        return isinstance(binding, Derived) and not binding.path  # ``jobs += [...]``

    def _looped(
        self, source: libcst.BaseExpression, target: libcst.BaseAssignTargetExpression, at: _Place, depth: int
    ) -> frozenset[Fate]:
        """Return what a loop over a container does with its items."""
        found: list[frozenset[Fate]] = []
        after = source if isinstance(at.body.around[target], libcst.For) else None
        for name in bound_names(target):
            bindings = [*at.scope.inner_bindings.get(name.value, ()), *at.scope.bindings.get(name.value, ())]
            paths = [len(b.path) for b in bindings if isinstance(b, Derived) and b.source is source]
            inside = max(depth - max(paths, default=1), 0)
            fates = [
                self._around(node, _Place(at.body, scope), inside)
                for node, scope in at.body.names.get(name.value, ())
                if self._code.loops.get(node, after) is source
            ]
            is_one = not inside and all(isinstance(binding, Derived) for binding in bindings)
            found.append(self._settled(frozenset().union(*fates), is_one=is_one))
        return frozenset().union(*found)

    def _member(self, node: libcst.Attribute, at: _Place, depth: int) -> frozenset[Fate]:
        """Return what is done with an attribute of a coroutine or of a container of some, or by its method."""
        name, outer = node.attr.value, at.body.around[node]
        if not depth:
            kind: FateKind = "lost" if name in names.COROUTINE_MEMBERS else "needed"
            return frozenset({Fate(kind, node, at.scope)})
        if isinstance(outer, libcst.Call) and outer.func is node:
            if name in ADDING or name in names.HARMLESS_METHODS:
                return frozenset()
            if name in names.SAME_ITEMS_METHODS:
                return self._around(outer, at, depth)
            if name == names.PAIR_METHOD:
                return self._around(outer, at, depth + 1)
            if name in names.ITEM_METHODS:
                return self._around(outer, at, depth - 1)
        return frozenset({Fate("lost", node, at.scope)})

    def _given(self, arg: libcst.Arg, at: _Place, depth: int) -> frozenset[Fate]:
        """Return what a call does with an argument."""
        call = at.body.around[arg]
        if not isinstance(call, libcst.Call):
            return frozenset()  # of a class
        if not depth and self._run.get(arg, bool(arg.star)):
            return frozenset({Fate("needed", call, at.scope)})
        if arg in self._run:
            return frozenset({Fate("run", call, at.scope)})
        if any(other in self._run for other in call.args):
            return frozenset()  # a name or the like, for what runs another one
        if callees := self._callees.get(call):
            functions = [raw for name in callees for raw in self._symbols.definitions_of(name, rebound=True)]
            return frozenset().union(*(self._received(function, call, arg, at, depth) for function in functions))
        return self._given_outside(call, arg, at, depth)

    def _given_outside(self, call: libcst.Call, arg: libcst.Arg, at: _Place, depth: int) -> frozenset[Fate]:
        """Return the same for a function that is not of the project."""
        func, name = call.func, self._symbols.resolve(call.func, at.scope) or ""
        if name in names.WRAPPER_ARGUMENTS:
            return self._around(call, at, depth)
        if name in {*names.SAME_ITEMS, *names.JOINED_ITEMS, names.CHAINED_ITEMS, *FIRST_ITEM}:
            inside = depth + (name in names.JOINED_ITEMS) - (name in FIRST_ITEM) - bool(arg.star)
            return self._around(call, at, inside) if depth else frozenset({Fate("needed", call, at.scope)})
        is_target = name == "builtins.setattr" and arg is call.args[0]
        if is_target or not names.TAKE_RESULTS.isdisjoint((name, *self._symbols.order_behind(name))):
            return frozenset({Fate("needed", call, at.scope)})
        is_text = isinstance(func, libcst.Attribute) and isinstance(func.value, libcst.SimpleString)
        if name in names.ONLY_NEED_VALUES or is_text or self._is_known(call, at.scope):
            return frozenset()
        if isinstance(func, libcst.Attribute) and func.attr.value in ADDING and arg is call.args[-1]:
            return self._added(func.value, call, at, depth + (not ADDING[func.attr.value]))
        return frozenset({Fate("lost", call, at.scope)})

    def _is_known(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call is one of kwik or of a session, which run no coroutine that they are given."""
        symbols = self._symbols
        info = symbols.function_of[scope]
        found = resolve_call(call, module=scope.module, function=info, symbols=symbols, manifest=symbols.manifest)
        return isinstance(found, Resolved) and found.target not in names.TAKE_COROUTINES

    def _received(
        self, function: RawFunction, call: libcst.Call, arg: libcst.Arg, at: _Place, depth: int
    ) -> frozenset[Fate]:
        """Return what a function of the project does with an argument of a call."""
        lost = frozenset({Fate("lost", call, at.scope)})
        info = self._symbols.function_of[function.scope]
        parameter = self._parameter(function, call, arg, at.scope)
        is_plain = all(is_transparent(decorator, self._symbols) for decorator in info.decorators)
        if parameter is None or not is_plain or is_stub(function, self._symbols):
            return lost
        found = self._of_variable(parameter[0], function.scope, depth + parameter[1])
        back = {fate for fate in found if fate.kind == "back"}
        if any(fate.scope is not function.scope or info.is_async for fate in back):
            return found - back | lost
        return found.difference(back).union(*(self._around(call, at, fate.depth) for fate in back))


def _items(node: libcst.BaseExpression, path: Sequence[int | None]) -> Iterator[tuple[libcst.BaseExpression, bool]]:
    """Yield what is at a path in an expression, with whether it has the item inside: it is not written out then."""
    if not path:
        yield node, False
        return
    step, *rest = path
    match node:
        case libcst.List(elements=elements) | libcst.Tuple(elements=elements) | libcst.Set(elements=elements):
            is_fixed = step is not None and not any(isinstance(one, libcst.StarredElement) for one in elements)
            for one in elements[step : step + 1] if is_fixed and step is not None else elements:
                if isinstance(one, libcst.StarredElement):
                    yield one.value, True
                else:
                    yield from _items(one.value, rest)
        case libcst.ListComp(elt=item) | libcst.SetComp(elt=item) | libcst.GeneratorExp(elt=item):
            yield from _items(item, rest)
        case _:
            yield node, True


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
        case libcst.IfExp(body=left, orelse=right):
            yield from coroutines_in(left, is_many=is_many)
            yield from coroutines_in(right, is_many=is_many)
        case _ if not is_many or isinstance(node, libcst.Name):
            yield node
