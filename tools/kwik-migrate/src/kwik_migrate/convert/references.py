"""
What is done with a function that is named and not called.

Once the function is a coroutine, it matters who calls it from there. That can be read when it takes the place of
another function in a test, when a function of the project gets it, and when it is kept in a table that code in sight
calls it from. What a library does with it is not known here; ``contexts`` has a list.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.resolve import Resolved, is_transparent, resolve_call
from kwik_migrate.convert.scopes import Assigned, Derived
from kwik_migrate.convert.sites import TABLES
from kwik_migrate.convert.wrappers import calls_of, without_await

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from kwik_migrate.convert.calls import CallGraph, ValueReference
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

Handling = Literal["awaited", "called", "threaded", "unknown"]
"""
What a function of the project does with one that it is given.

``awaited``: it awaits it, or reads an attribute of it and no more. ``called``: it calls it without awaiting.
``threaded``: it runs it in a thread, where nothing awaits it.
"""
FIRST: tuple[Handling, ...] = ("threaded", "called", "unknown", "awaited")
"""Of several ways, the one that counts comes first."""


@dataclass(frozen=True)
class Given:
    """A function of the project that is given another one, with what it does with it."""

    receiver: str
    handling: Handling


class References:
    """Reads what the functions that are named are used for."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        """Read the references of ``graph``."""
        self._symbols = symbols
        self._graph = graph
        self._handled: dict[tuple[RawFunction, str], Handling] = {}
        self._variables: dict[libcst.BaseExpression, list[tuple[Scope, str]]] | None = None

    def _scope(self, reference: ValueReference) -> Scope:
        return self._symbols.scope_named(reference.holder, reference.module)

    # -- in the place of another function ----------------------------------------------------------------------

    def replaces(self, reference: ValueReference) -> list[str]:
        """
        Return the functions of the project or of kwik that a test puts a function in the place of.

        That is what ``monkeypatch.setattr(target, "name", function)`` and ``patch.object(target, "name", function)``
        do, also with the function as the ``side_effect`` of a mock.
        """
        call, scope = reference.call, self._scope(reference)
        if call is not None and not self._is_replacing(call, scope):  # it may be a mock with the function
            is_effect = _keyword(call, reference.node) == names.SIDE_EFFECT
            call = self._graph.code.receivers.get(call) if is_effect else None
        if call is None or not self._is_replacing(call, scope):
            return []
        target, name = argument(call, 0, "target"), argument(call, 1, "name", "attribute")
        if isinstance(target, libcst.SimpleString):
            return self._at_path(str(target.evaluated_value))
        if target is None or not isinstance(name, libcst.SimpleString):
            return []
        replaced = libcst.Attribute(target, libcst.Name(str(name.evaluated_value)))
        return self._behind(replaced, reference.module, scope)

    def _is_replacing(self, call: libcst.Call, scope: Scope) -> bool:
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        return method in names.REPLACING_METHODS or self._symbols.resolve(call.func, scope) in names.REPLACING_FUNCTIONS

    def _behind(self, expression: libcst.Attribute, module: str, scope: Scope) -> list[str]:
        owner = self._symbols.function_of.get(scope)
        found = resolve_call(
            libcst.Call(expression),
            module=module,
            function=owner,
            symbols=self._symbols,
            manifest=self._symbols.manifest,
        )
        if isinstance(found, Resolved) and found.kind in {"kwik", "project"}:
            return [found.target]
        return [info.name for info in self._symbols.functions_behind(expression, scope)]

    def _at_path(self, path: str) -> list[str]:
        """Return the functions at a dotted path in quotes, which starts with the name of a module."""
        module, _, rest = path.rpartition(".")
        while module and module not in self._symbols.module_scopes:
            module, _, last = module.rpartition(".")
            rest = f"{last}.{rest}"
        if not module or not all(part.isidentifier() for part in rest.split(".")):
            return []
        expression = libcst.parse_expression(rest)
        scope = self._symbols.module_scopes[module]
        if isinstance(expression, libcst.Attribute):
            return self._behind(expression, module, scope)
        name = self._symbols.resolve(expression, scope)
        return [] if name is None else [name]

    # -- given to a function of the project ----------------------------------------------------------------------

    def given_to(self, reference: ValueReference) -> Given | None:
        """Return the function of the project that is given one, also inside ``partial``; None for anything else."""
        scope, node, call = self._scope(reference), reference.node, reference.call
        while call is not None and self._symbols.resolve(call.func, scope) == names.PARTIAL:
            node, call = call, self._graph.code.receivers.get(call)
        found = () if call is None else self._symbols.definitions_behind(call.func, scope)
        if call is None or len(found) != 1:
            return None
        [receiver] = found
        parameter = _parameter_of(receiver, call, node)
        return Given(receiver.name, "unknown" if parameter is None else self._handling(receiver, parameter))

    def _handling(self, function: RawFunction, parameter: str) -> Handling:
        key = (function, parameter)
        if key not in self._handled:
            self._handled[key] = "awaited"  # a function that only gives it to itself does nothing else with it
            self._handled[key] = self._read_handling(function, parameter)
        return self._handled[key]

    def _read_handling(self, function: RawFunction, parameter: str) -> Handling:
        """Return what a function does with the function that it gets as ``parameter``."""
        symbols, scope = self._symbols, function.scope
        decorators = symbols.function_of[scope].decorators
        if not all(is_transparent(decorator, symbols) for decorator in decorators):
            return "unknown"
        uses = _Uses(parameter)
        function.node.body.visit(uses)
        if uses.is_open or uses.is_in_closure:
            return "unknown"
        calls = calls_of(function, parameter)
        lost = without_await(function, parameter, symbols)
        found: set[Handling] = {"called"} if lost else set()
        for call, node in uses.given:
            name = symbols.resolve(call.func, scope) or ""
            method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
            if name in names.ASKS_FOR_COROUTINE:
                if len(lost) < len(calls):
                    return "awaited"  # there is another way for one that is none
            elif name in names.THREAD_OFFLOADS | names.THREAD_CONSUMERS or method in names.THREAD_CONSUMER_METHODS:
                found.add("threaded")
            elif name in names.SYNC_CONSUMERS or method in names.SYNC_CONSUMER_METHODS:
                found.add("called")
            elif name not in names.ONLY_READ:
                definitions = symbols.definitions_behind(call.func, scope)
                inner = _parameter_of(definitions[0], call, node) if len(definitions) == 1 else None
                found.add("unknown" if inner is None else self._handling(definitions[0], inner))
        return next(handling for handling in FIRST if handling in {*found, "awaited"})

    # -- kept in a table -----------------------------------------------------------------------------------------

    def places(self, table: libcst.BaseExpression) -> list[Site[libcst.Call]]:
        """Return the calls of what is in a table, through the variables or the attribute that has it."""
        holders = self._holders().get(table, [])
        return [
            site
            for site in (self._graph.code.calls if holders else ())
            if not site.is_quoted and self._is_item(site.node.func, site.scope, holders, set())
        ]

    def are_awaited(self, table: libcst.BaseExpression) -> bool:
        """
        Tell whether the code that calls what is in a table awaits it.

        That is so for each place, unless the function around it asks whether it has a coroutine function.
        """
        holders = self._holders().get(table, [])
        places = self.places(table)
        awaited = self._graph.code.awaited
        asking = {
            site.caller
            for site in self._graph.code.calls
            if self._symbols.resolve(site.node.func, site.scope) in names.ASKS_FOR_COROUTINE
            if any(self._is_item(arg.value, site.scope, holders, set()) for arg in site.node.args)
        }
        in_way = {site.caller for site in places if site.node in awaited} & asking
        return bool(places) and all(site.node in awaited or site.caller in in_way for site in places)

    def _holders(self) -> Mapping[libcst.BaseExpression, list[tuple[Scope, str]]]:
        """Return the variables of the project that have a table, by the table, each with the scope that binds it."""
        if self._variables is None:
            self._variables = {}
            symbols = self._symbols
            scopes = [*symbols.module_scopes.values(), *(info.scope for info in symbols.classes.values())]
            bound = [
                (scope, name, binding)
                for scope in (*scopes, *symbols.function_of)
                for name, bindings in scope.bindings.items()
                for binding in bindings
            ]
            bound += [
                (info.scope, name, binding)
                for cls, info in symbols.classes.items()
                for name in symbols.written_attributes(cls)
                for binding, _ in symbols.attribute_bindings(cls, name)
            ]
            for scope, name, binding in bound:
                for table in _tables_in(binding.value) if isinstance(binding, Assigned) and binding.value else ():
                    self._variables.setdefault(table, []).append((scope, name))
        return self._variables

    def _is_table(
        self, node: libcst.BaseExpression, scope: Scope, holders: list[tuple[Scope, str]], seen: set[object]
    ) -> bool:
        """Tell whether an expression is one of the variables that have the table, or another name of one."""
        symbols, key = self._symbols, ("table", node, scope)
        if key in seen:
            return False
        seen.add(key)
        if symbols.resolve(node, scope) in {f"{at.name}.{name}" for at, name in holders if at.kind != "function"}:
            return True
        if isinstance(node, libcst.Name):
            binder, bindings = symbols.possible_bindings(node.value, scope)
            named = [
                b for b in bindings if isinstance(b, Assigned) and isinstance(b.value, libcst.Name | libcst.Attribute)
            ]
            return (binder, node.value) in holders or any(
                self._is_table(b.value, b.scope, holders, seen) for b in named if b.value is not None
            )
        if isinstance(node, libcst.Attribute) and (cls := symbols.type_of(node.value, scope)) is not None:
            return any(at.name in symbols.order_behind(cls) and name == node.attr.value for at, name in holders)
        return False

    def _is_item(
        self, node: libcst.BaseExpression, scope: Scope, holders: list[tuple[Scope, str]], seen: set[object]
    ) -> bool:
        """Tell whether an expression gives something out of the table."""
        if (node, scope) in seen:
            return False
        seen.add((node, scope))

        def is_item(inner: libcst.BaseExpression, at: Scope = scope) -> bool:
            return self._is_item(inner, at, holders, seen)

        def is_part(inner: libcst.BaseExpression, at: Scope = scope) -> bool:
            return self._is_table(inner, at, holders, seen) or is_item(inner, at)

        match node:
            case libcst.Subscript(value=inner):
                return is_part(inner)
            case libcst.Attribute(value=inner):
                return is_item(inner)
            case libcst.Call(func=libcst.Attribute(value=inner)):  # ``table.get(name)``
                return is_part(inner)
            case libcst.Name(value=name):
                _, bindings = self._symbols.possible_bindings(name, scope)
                return any(_gives(binding, is_item, is_part) for binding in bindings)
        return False


def _keyword(call: libcst.Call, node: libcst.BaseExpression) -> str | None:
    """Return the name of the parameter that a call gives an argument to, if it says it."""
    return next((arg.keyword.value for arg in call.args if arg.value is node and arg.keyword is not None), None)


def _gives(
    binding: Binding,
    is_item: Callable[[libcst.BaseExpression, Scope], bool],
    is_part: Callable[[libcst.BaseExpression, Scope], bool],
) -> bool:
    """Tell whether a binding gives a name something out of a table, or out of a part of one."""
    match binding:
        case Assigned(value=value, scope=scope) if value is not None:
            return is_item(value, scope)
        case Derived(source=source, scope=scope):
            inner = source
            if isinstance(source, libcst.Call) and isinstance(source.func, libcst.Attribute) and not source.args:
                inner = source.func.value  # ``table.items()``
            return is_part(inner, scope)
    return False


def _parameter_of(function: RawFunction, call: libcst.Call, node: libcst.BaseExpression) -> str | None:
    """Return the parameter of a function that a call gives ``node``, None when that is not certain."""
    named = [param.name.value for kind, param in function.parameters if not kind.startswith("var_")]
    for place, arg in enumerate(call.args):
        if arg.star:
            return None
        if arg.value is node:
            if arg.keyword is not None:
                return arg.keyword.value if arg.keyword.value in named else None
            is_method = function.scope.owner is not None and isinstance(call.func, libcst.Attribute)
            by_place = [param.name.value for kind, param in function.parameters if kind.startswith("positional")]
            return next(iter(by_place[place + is_method :]), None)
    return None


def _tables_in(node: libcst.CSTNode) -> list[libcst.BaseExpression]:
    tables = _Tables()
    node.visit(tables)
    return tables.found


class _Tables(libcst.CSTVisitor):
    """Collects the outermost containers that are written out in an expression."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[libcst.BaseExpression] = []

    def on_visit(self, node: libcst.CSTNode) -> bool:
        if isinstance(node, TABLES):
            self.found.append(node)  # type: ignore[arg-type]
            return False
        return True


class _Uses(libcst.CSTVisitor):
    """Collects what a function does with a parameter besides calling it."""

    def __init__(self, parameter: str) -> None:
        super().__init__()
        self.given: list[tuple[libcst.Call, libcst.BaseExpression]] = []
        self.is_open = False
        """It is returned, kept, bound again or used in some other way."""
        self.is_in_closure = False
        self._parameter = parameter
        self._settled: set[libcst.CSTNode] = set()
        self._depth = 0

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:  # noqa: ARG002
        self._depth += 1

    def leave_FunctionDef(self, original_node: libcst.FunctionDef) -> None:  # noqa: ARG002
        self._depth -= 1

    def visit_Lambda(self, node: libcst.Lambda) -> None:  # noqa: ARG002
        self._depth += 1

    def leave_Lambda(self, original_node: libcst.Lambda) -> None:  # noqa: ARG002
        self._depth -= 1

    def visit_Call(self, node: libcst.Call) -> None:
        self._settled.add(node.func)
        for arg in node.args:
            if isinstance(arg.value, libcst.Name) and arg.value.value == self._parameter:
                self.given.append((node, arg.value))
                self._settled.add(arg.value)
            if arg.keyword is not None:
                self._settled.add(arg.keyword)

    def visit_Attribute(self, node: libcst.Attribute) -> None:
        self._settled |= {node.value, node.attr}

    def visit_Comparison(self, node: libcst.Comparison) -> None:
        self._settled |= {node.left, *(target.comparator for target in node.comparisons)}

    def visit_Name(self, node: libcst.Name) -> None:
        if node.value == self._parameter:
            self.is_in_closure = self.is_in_closure or self._depth > 0
            self.is_open = self.is_open or node not in self._settled
