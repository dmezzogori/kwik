"""
The event hooks that a test gives kwik's client: ``client.event_hooks["request"].append(sign)``.

The client is an async one in 2.0 and awaits what each hook gives, so a plain function fails every request. What a
statement puts there is read where ``event_hooks`` is named, or a variable with nothing but that, and so is the argument
``event_hooks=`` of a ``KwikClient``. A hook that nothing is known of is one to look at.

``setattr`` and the methods of ``monkeypatch`` put them there too. Not seen are the hooks that a loop over
``event_hooks`` puts there, and those of a container that a function gives.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, cast

import libcst
import libcst.matchers as m
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert.clients import Finding
from kwik_migrate.convert.coroutines import WRITTEN_OUT, gives_plain_value
from kwik_migrate.convert.inference import argument, is_none
from kwik_migrate.convert.patches import LITERALS, code_of, listed
from kwik_migrate.convert.scopes import Assigned
from kwik_migrate.convert.sync_objects import value_behind

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.tests_graph import FixtureGraph

EVENT_HOOKS = "event_hooks"
ADDING = frozenset({"append", "extend", "insert", "setdefault", "update"})
"""The methods of a list or dictionary that put what they are given into it."""
CONTAINERS = frozenset(f"builtins.{name}" for name in ("dict", "list", "tuple"))
WRITTEN = (libcst.Lambda, libcst.List, libcst.Tuple, libcst.Dict, libcst.BinaryOperation)
"""What a variable is followed to: a hook that is written out, or a container of hooks."""
ASYNC_METHODS = frozenset({"aclose", "aread"})
"""The methods of a request and a response that give a coroutine."""
READS_BODY = m.Call(func=m.Attribute(attr=m.Name("read")), args=[])

SETATTR = m.Name("setattr") | m.Attribute(attr=m.Name("setattr"))
SETITEM = m.Attribute(attr=m.Name("setitem"))

Gives = Literal["plain", "unknown", "awaitable"]
"""What a call gives; the first of these counts when it may give several."""

AWAITED = (
    "kwik's client awaits what its hooks give, and {} gives nothing to await: its requests fail with a `TypeError`"
)
UNSURE = "kwik's client awaits what its hooks give, and nothing shows that {} gives something to await"
WRITE_ASYNC = "write {} as `async def`, and `await` its other calls"
WRITE_ANOTHER = "write an `async def` function that does the same as {}, and take it here"
TAKE_MOCK = "make {} an `AsyncMock`"
CHECK_HOOK = "check {}: when it is no coroutine function, take an `async def` one that calls it"
READ_BODY = "in a hook of a response, `await response.aread()` takes the place of `response.read()`"


class ClientHooks:
    """Reads the hooks that the tests of a converted project give to kwik's client."""

    def __init__(self, analysis: Analysis, graph: FixtureGraph) -> None:
        """Tell what the hooks are once the project is converted."""
        self._facts, self._symbols, self._graph = analysis.facts, analysis.facts.symbols, graph
        self._patches = analysis.patches

    def read(self, code: Code) -> Iterator[Finding]:
        """Yield a finding for each statement that gives a client a hook which it cannot await."""
        clients = self._graph.clients
        for site in code.reads:
            if site.node.attr.value == EVENT_HOOKS and clients.is_client(site.node.value, site.scope):
                yield from self._of_hooks(site.node, site.scope, self._put_into(site.node, site))
        for call in code.calls:
            given = argument(call.node, None, EVENT_HOOKS)
            if given is not None and clients.is_client(call.node, call.scope):
                yield from self._of_hooks(call.node, call.scope, [given])
            given = argument(call.node, 2, "value")
            if given is not None and self._sets_hooks(call.node, call.scope):
                yield from self._of_hooks(call.node, call.scope, [given])

    def _sets_hooks(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether ``setattr`` or ``setitem`` gives a client its hooks, or some of them."""
        holder = argument(call, 0)
        if holder is not None and m.matches(call.func, SETATTR) and m.matches(call.args[1].value, m.SimpleString()):
            name = cast("libcst.SimpleString", call.args[1].value).evaluated_value
            return name == EVENT_HOOKS and self._graph.clients.is_client(holder, scope)
        return holder is not None and m.matches(call.func, SETITEM) and self._has_hooks(holder, scope)

    def _has_hooks(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is what kwik's client has as hooks, or some of them, also in a variable."""
        behind = value_behind(node, scope, self._symbols)
        if isinstance(behind, libcst.Subscript):
            behind = value_behind(behind.value, scope, self._symbols)
        is_one = isinstance(behind, libcst.Attribute) and behind.attr.value == EVENT_HOOKS
        return is_one and self._graph.clients.is_client(behind.value, scope)

    def _put_into(
        self, node: libcst.BaseExpression, site: Site[libcst.Attribute], *, is_variable: bool = False
    ) -> Iterator[libcst.BaseExpression]:
        """Yield what the statement around an expression puts into the container that it is, or into one in it."""
        parents = self._symbols.index.modules[site.module].wrapper.resolve(ParentNodeProvider)
        while True:
            outer = parents[node]
            match outer:
                case libcst.Attribute(attr=libcst.Name(value=method)) if method in ADDING:
                    pass
                case libcst.Subscript(value=value) if value is node:
                    pass
                case libcst.Call(func=func, args=args) if func is node:
                    yield from (arg.value for arg in args)
                case libcst.AssignTarget():
                    yield cast("libcst.Assign", parents[outer]).value
                    return
                case libcst.AugAssign(target=target, value=value) if target is node:
                    yield value
                    return
                case libcst.Assign(targets=[libcst.AssignTarget(target=libcst.Name(value=name))]) if not is_variable:
                    _, bindings = self._symbols.possible_bindings(name, site.scope)
                    is_one = site.owner is not None and len(bindings) == 1
                    for one in m.findall(site.owner.node, m.Name(name)) if site.owner is not None and is_one else ():
                        yield from self._put_into(cast("libcst.Name", one), site, is_variable=True)
                    return
                case _:
                    return
            node = cast("libcst.BaseExpression", outer)

    def _of_hooks(
        self, node: libcst.CSTNode, scope: Scope, given: Iterable[libcst.BaseExpression]
    ) -> Iterator[Finding]:
        """Yield one finding for the hooks that a statement adds: of those that fail, when there are any."""
        hooks = {code_of(hook): (hook, at) for value in given for hook, at in self._hooks_in(value, scope, set())}
        gives = {text: self._gives(*hook) for text, hook in hooks.items()}
        for kind, message, severity in (("plain", AWAITED, None), ("unknown", UNSURE, "review")):
            if found := [text for text in hooks if gives[text] == kind]:
                fixes = [CHECK_HOOK.format(listed(found))]
                if kind == "plain":
                    fixes = [*dict.fromkeys(fix for text in found for fix in self._fixes_for(*hooks[text]))]
                yield Finding("CV061", node, message.format(listed(found)), "; ".join(fixes), severity)
                return

    def _hooks_in(
        self, node: libcst.BaseExpression, scope: Scope, seen: set[libcst.BaseExpression]
    ) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield the hooks in what is put there: a hook, or a container of them, also in a variable."""
        if node in seen or self._has_hooks(node, scope):
            return  # what is there already
        seen.add(node)
        parts: list[tuple[libcst.BaseExpression, Scope]] = []
        match node:
            case libcst.List(elements=elements) | libcst.Tuple(elements=elements) | libcst.Dict(elements=elements):
                parts = [(element.value, scope) for element in elements]
            case libcst.BinaryOperation(left=left, right=right):
                parts = [(left, scope), (right, scope)]
            case libcst.Call(func=func, args=args) if self._symbols.resolve(func, scope) in CONTAINERS:
                parts = [(arg.value, scope) for arg in args]
            case libcst.Name(value=name):
                binder, bindings = self._symbols.possible_bindings(name, scope)
                values = [(one.value, one.scope) for one in bindings if isinstance(one, Assigned) and one.value]
                is_written = all(isinstance(one, WRITTEN) for one, _ in values)
                if not bindings or len(values) != len(bindings) or not is_written:
                    yield node, scope
                    return
                added = [] if binder is None else binder.added.get(name, [])
                parts = [*values, *((one.source, one.scope) for one in added)]
            case libcst.BaseString() | libcst.BaseNumber():
                return  # where it goes
            case _:
                yield node, scope
        for part, at in parts:
            yield from self._hooks_in(part, at, seen)

    # -- what a hook gives -------------------------------------------------------------------------------------

    def _gives(self, hook: libcst.BaseExpression, scope: Scope, inside: Collection[str] = ()) -> Gives:
        """Tell what a call of a hook gives; ``inside`` has the functions whose results are read."""
        if isinstance(hook, libcst.Lambda):
            return self._of_values([hook.body], scope, hook.params, inside)
        if isinstance(hook, libcst.Attribute) and self._is_plain_object(hook.value, scope):
            return "plain"
        kind, things = self._patches.kind_of(hook, scope), self._graph.things(hook, scope)
        if kind in {"async", "mock"}:
            return "awaitable" if kind == "async" else "plain"
        if things and all(one.kind == "outside" and one.name.startswith("builtins.") for one in things):
            return "plain"
        functions = self._functions(hook, scope) if kind == "function" else []
        return _first(self._of_function(name, inside) for name in functions) if functions else "unknown"

    def _is_plain_object(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is a list or the like, whose methods give nothing to await."""
        behind = value_behind(node, scope, self._symbols)
        return isinstance(behind, LITERALS) or (self._symbols.type_of(node, scope) or "").startswith("builtins.")

    def _functions(self, hook: libcst.BaseExpression, scope: Scope) -> list[str]:
        """Return the functions of the project that a call of a hook runs."""
        symbols = self._symbols
        found = [
            symbols.find_method(one.name, "__call__") or "" if one.kind == "instance" else one.name
            for one in self._graph.things(hook, scope)
        ]
        return [name for name in found if name in symbols.functions]

    def _of_function(self, name: str, inside: Collection[str]) -> Gives:
        if self._patches.is_coroutine(name):
            return "awaitable"
        if name in inside or gives_plain_value(name, self._facts):
            return "plain"
        held = self._facts.uses.held
        return _first(
            self._of_values(held.returned(raw), raw.scope, raw.node.params, {*inside, name})
            for raw in self._symbols.definitions_of(name)
        )

    def _of_values(
        self, values: Iterable[libcst.BaseExpression], scope: Scope, params: libcst.Parameters, inside: Collection[str]
    ) -> Gives:
        """
        Tell what a function gives that returns one of some values, given its parameters.

        The request or response is the one that has to be given, and is not the object of the method.
        """
        given = {param.name.value for param in params.params if param.default is None} - {scope.self_name}
        found = set[Gives]()
        for value in values:
            match value:
                case libcst.Call(func=func):
                    kind = self._gives(func, scope, inside)
                    if kind == "unknown" and isinstance(func, libcst.Attribute) and _root(func) in given:
                        is_async = func.attr.value in ASYNC_METHODS
                        kind = "awaitable" if is_async else "plain" if len(given) == 1 else kind
                    found.add(kind)
                case _:
                    found.add("plain" if is_none(value) or m.matches(value, WRITTEN_OUT) else "unknown")
        return _first(found)

    def _fixes_for(self, hook: libcst.BaseExpression, scope: Scope) -> Iterator[str]:
        """Yield what to do about a hook that gives nothing to await."""
        is_lambda = isinstance(hook, libcst.Lambda)
        own = [] if is_lambda else [name for name in self._functions(hook, scope) if self._facts.is_test_code(name)]
        if own:
            yield WRITE_ASYNC.format(listed(own))
            nodes = [raw.node for name in own for raw in self._symbols.definitions_of(name)]
            yield from [READ_BODY] if any(m.findall(node, READS_BODY) for node in nodes) else ()
        else:
            is_mock = not is_lambda and self._patches.kind_of(hook, scope) == "mock"
            yield (TAKE_MOCK if is_mock else WRITE_ANOTHER).format(f"`{code_of(hook)}`")


def _first(found: Iterable[Gives]) -> Gives:
    """Return the one of these that counts; a function that returns nothing gives None."""
    given = {*found} or {"plain"}
    return "plain" if "plain" in given else "unknown" if "unknown" in given else "awaitable"


def _root(node: libcst.BaseExpression) -> str:
    """Return the name that an expression starts from."""
    while isinstance(node, libcst.Attribute | libcst.Subscript | libcst.Call):
        node = node.func if isinstance(node, libcst.Call) else node.value
    return node.value if isinstance(node, libcst.Name) else ""
