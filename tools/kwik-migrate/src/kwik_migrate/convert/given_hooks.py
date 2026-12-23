"""
Where a test gives kwik's client its event hooks: ``client.event_hooks["request"].append(sign)``.

What a statement puts there is read where ``event_hooks`` is named, or a variable with nothing but that, and so is the
argument ``event_hooks=`` of a ``KwikClient``. ``setattr`` and the methods of ``monkeypatch`` put them there too. Not
seen are the hooks that a loop over ``event_hooks`` puts there, and those of a container that a function gives.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import libcst
import libcst.matchers as m
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.scopes import Assigned
from kwik_migrate.convert.sync_objects import value_behind

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from kwik_migrate.convert.clients import Clients
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import SymbolIndex

EVENT_HOOKS = "event_hooks"
ADDING = frozenset({"append", "extend", "insert", "setdefault", "update"})
"""The methods of a list or dictionary that put what they are given into it."""
CONTAINERS = frozenset(f"builtins.{name}" for name in ("dict", "list", "tuple"))
WRITTEN = (libcst.Lambda, libcst.List, libcst.Tuple, libcst.Dict, libcst.BinaryOperation)
"""What a variable is followed to: a hook that is written out, or a container of hooks."""
SETATTR = m.Name("setattr") | m.Attribute(attr=m.Name("setattr"))
SETITEM = m.Attribute(attr=m.Name("setitem"))


class GivenHooks:
    """Reads what the tests give kwik's client as hooks, before anything is known of what the hooks do."""

    def __init__(self, symbols: SymbolIndex, clients: Clients) -> None:
        """Find the hooks of what is one of these clients."""
        self._symbols, self._clients = symbols, clients

    def read(self, code: Code) -> Iterator[tuple[libcst.BaseExpression, list[tuple[libcst.BaseExpression, Scope]]]]:
        """Yield each statement that gives a client hooks, by the expression that shows it, with the hooks."""
        for site in code.reads:
            if site.node.attr.value == EVENT_HOOKS and self._clients.is_client(site.node.value, site.scope):
                yield site.node, self._all_in(self._put_into(site.node, site), site.scope)
        for call in code.calls:
            given = argument(call.node, None, EVENT_HOOKS)
            if given is not None and self._clients.is_client(call.node, call.scope):
                yield call.node, self._all_in([given], call.scope)
            given = argument(call.node, 2, "value")
            if given is not None and self._sets_hooks(call.node, call.scope):
                yield call.node, self._all_in([given], call.scope)

    def _all_in(
        self, given: Iterable[libcst.BaseExpression], scope: Scope
    ) -> list[tuple[libcst.BaseExpression, Scope]]:
        return [hook for value in given for hook in self._hooks_in(value, scope, set())]

    def _sets_hooks(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether ``setattr`` or ``setitem`` gives a client its hooks, or some of them."""
        holder = argument(call, 0)
        if holder is not None and m.matches(call.func, SETATTR) and m.matches(call.args[1].value, m.SimpleString()):
            name = cast("libcst.SimpleString", call.args[1].value).evaluated_value
            return name == EVENT_HOOKS and self._clients.is_client(holder, scope)
        return holder is not None and m.matches(call.func, SETITEM) and self._has_hooks(holder, scope)

    def _has_hooks(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is what kwik's client has as hooks, or some of them, also in a variable."""
        behind = value_behind(node, scope, self._symbols)
        if isinstance(behind, libcst.Subscript):
            behind = value_behind(behind.value, scope, self._symbols)
        is_one = isinstance(behind, libcst.Attribute) and behind.attr.value == EVENT_HOOKS
        return is_one and self._clients.is_client(behind.value, scope)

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
