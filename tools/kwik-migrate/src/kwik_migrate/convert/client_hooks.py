"""
The event hooks that a test gives kwik's client: ``client.event_hooks["request"].append(sign)``.

The client is an async one in 2.0 and awaits what each hook gives, so a plain function fails every request. A hook that
nothing is known of is one to look at. ``given_hooks`` finds what a statement puts there.

Not seen are ``patch.dict(client.event_hooks, ...)``, ``patch.object(client, "event_hooks", ...)``, and ``setattr`` with
the name of the attribute in a constant.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import libcst
import libcst.matchers as m

from kwik_migrate.convert.clients import Finding
from kwik_migrate.convert.coroutines import WRITTEN_OUT, gives_plain_value
from kwik_migrate.convert.inference import is_none
from kwik_migrate.convert.patches import LITERALS, code_of, listed
from kwik_migrate.convert.sync_objects import value_behind

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code
    from kwik_migrate.convert.tests_graph import FixtureGraph

ASYNC_METHODS = frozenset({"aclose", "aread"})
"""The methods of a request and a response that give a coroutine."""
READS_BODY = m.Call(func=m.Attribute(attr=m.Name("read")), args=[])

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
        for node, given in self._graph.clients.hooks.read(code):
            yield from self._of_hooks(node, given)

    def _of_hooks(
        self, node: libcst.CSTNode, given: Iterable[tuple[libcst.BaseExpression, Scope]]
    ) -> Iterator[Finding]:
        """Yield one finding for the hooks that a statement adds: of those that fail, when there are any."""
        hooks = {code_of(hook): (hook, at) for hook, at in given}
        gives = {text: self._gives(*hook) for text, hook in hooks.items()}
        for kind, message, severity in (("plain", AWAITED, None), ("unknown", UNSURE, "review")):
            if found := [text for text in hooks if gives[text] == kind]:
                fixes = [CHECK_HOOK.format(listed(found))]
                if kind == "plain":
                    fixes = [*dict.fromkeys(fix for text in found for fix in self._fixes_for(*hooks[text]))]
                yield Finding("CV061", node, message.format(listed(found)), "; ".join(fixes), severity)
                return

    # -- what a hook gives -------------------------------------------------------------------------------------

    def _gives(self, hook: libcst.BaseExpression, scope: Scope, inside: Collection[str] = ()) -> Gives:
        """Tell what a call of a hook gives; ``inside`` has the functions whose results are read."""
        if isinstance(hook, libcst.Lambda):
            if [hook.body] == self._patches.coroutines_used_in(hook, scope):
                return "awaitable"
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
