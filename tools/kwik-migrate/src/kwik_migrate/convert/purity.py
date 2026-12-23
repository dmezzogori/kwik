"""
The sync dependencies that only compute, which become ``async def`` although they await nothing.

FastAPI runs a sync dependency in a thread, which costs more than what such a function does. In the event loop it must
not block, so everything it runs has to be known. One that is not pure stays ``def``, and is right as it is: so only the
plainest code is read here, and whatever is not listed is not pure. An operator, a test or an f-string may run a method
of a class: it takes plain values only, which are constants, parameters of ``PLAIN_TYPES``, and what is made of these.
"""

from __future__ import annotations

import builtins
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.inference import UNIONS, argument, is_none
from kwik_migrate.convert.mentions import count_mentions
from kwik_migrate.convert.roots import CONFIGURED, DEPENDENCY
from kwik_migrate.convert.scopes import Assigned

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.report import Entry

PLAIN_TYPES = frozenset(
    {
        *(f"builtins.{name}" for name in ("bool", "bytes", "float", "int", "str")),
        *(f"datetime.{name}" for name in ("date", "datetime", "time", "timedelta")),
        *("decimal.Decimal", "uuid.UUID"),
    }
)
PURE_BUILTINS = names.PURE_CALLS | {
    *(f"builtins.{name}" for name in ("all", "any", "bytes", "chr", "divmod", "format", "hash", "ord", "pow", "round")),
    *("datetime.date", "datetime.datetime", "datetime.timedelta", "decimal.Decimal", "uuid.UUID", "uuid.uuid4"),
}
"""The functions and classes outside the project that make a plain value of plain ones, and wait for nothing."""
ERRORS = frozenset(
    f"builtins.{name}"
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
) | {"fastapi.HTTPException", "fastapi.exceptions.HTTPException", "starlette.exceptions.HTTPException"}
STATUS_CODES = frozenset({"fastapi.status", "http.HTTPStatus", "starlette.status"})
"""The modules, and the class, whose names are all numbers."""
OF_PLAIN = (
    *(libcst.BaseNumber, libcst.SimpleString, libcst.ConcatenatedString, libcst.FormattedString, libcst.Ellipsis),
    *(libcst.UnaryOperation, libcst.BinaryOperation, libcst.Comparison, libcst.Subscript, libcst.Set),
)
"""The expressions that are pure, and give a plain value, when all that they are made of is plain."""

MADE_ASYNC = "`{}` only computes: it becomes `async def`, and no longer takes a thread for each request"


def is_pure(function: FunctionInfo, symbols: SymbolIndex, manifest: Manifest, config: Config) -> bool:
    """Tell whether a function, with all it runs, is known to compute and nothing more."""
    return _Purity(symbols, manifest, config).is_pure(function)


def with_pure_dependencies(analysis: Analysis, config: Config) -> tuple[Analysis, list[Entry]]:
    """
    Return the analysis with the pure dependencies among the functions that become ``async def``, each with an entry.

    That is so only for a function that is registered and nothing else. What calls it, takes its place in a test or
    passes it on would get a coroutine; in a thread it is right for them too, and there is no entry.
    """
    facts = analysis.facts
    symbols, reasons = facts.symbols, facts.roots.async_reasons
    kept = analysis.to_async | facts.kept.keys() | facts.in_task.keys() | analysis.excluded
    kept |= analysis.pinned.keys() | analysis.sync_only.keys()
    kept |= {name.replace(":", ".") for name in config.entry_points}
    # A test that takes a function out of its ``Depends(...)`` does not name it.
    kept |= {edge.callee for edge in facts.graph.edges} | {one.function for one in facts.fixtures.passed_on}
    found = [
        symbols.functions[name]
        for name, why in reasons.items()
        if DEPENDENCY in why and not set(why) - {DEPENDENCY, CONFIGURED} and name not in kept
    ]
    # What else calls a method, or a function that a decorator has taken, is not in sight.
    plain = {info.name: info for info in found if info.class_name is None and not info.decorators}
    registered = _registrations(symbols, plain.keys())
    mentioned = count_mentions(symbols, plain.keys())
    purity = _Purity(symbols, facts.manifest, config)
    pure = [info for name, info in plain.items() if mentioned[name] == registered[name] and purity.is_pure(info)]
    entries = [
        entry("CV001", symbols.index.modules[info.module].path, info.span.line, MADE_ASYNC.format(info.name))
        for info in pure
    ]
    return replace(analysis, to_async=analysis.to_async.union(info.name for info in pure)), entries


def _registrations(symbols: SymbolIndex, functions: Collection[str]) -> Counter[str]:
    """Count the ``Depends(...)`` that name each function."""
    found: Counter[str] = Counter()
    for site in CallGraph.build(symbols).code.calls:
        if symbols.resolve(site.node.func, site.scope) in names.DEPENDENCY_MARKERS:
            given = argument(site.node, 0, "dependency")
            name = None if given is None else symbols.resolve(given, site.scope)
            if name in functions:
                found[name] += 1
    return found


class _Purity:
    """Reads functions, each of them once."""

    def __init__(self, symbols: SymbolIndex, manifest: Manifest, config: Config) -> None:
        self.symbols, self._manifest = symbols, manifest
        self._blocking = tuple(config.blocking_modules)
        self._known: dict[str, bool] = {}

    def is_pure(self, function: FunctionInfo) -> bool:
        """Tell whether a function and all that it leads to are pure; one that leads back to itself is not."""
        name = function.name
        if name not in self._known:
            self._known[name] = False
            is_itself = not (function.is_async or function.decorators or name in self.symbols.redefinitions)
            if is_itself and not self.blocks(name):
                self._known[name] = _Code(self, function).is_pure(function.node.body)
        return self._known[name]

    def blocks(self, name: str) -> bool:
        """Tell whether the settings or the API table say that a function blocks."""
        return self._manifest.is_blocking(name) or any(
            name == prefix or name.startswith(f"{prefix}.") for prefix in self._blocking
        )


class _Code:
    """Reads the statements of a function in their order, which is the one they run in: there is no loop."""

    def __init__(self, purity: _Purity, function: FunctionInfo) -> None:
        self._purity, self._symbols, self._scope = purity, purity.symbols, function.scope
        self._plain = {"False": True, "None": True, "True": True}
        """The constants, parameters and local variables so far, with whether all the values of each are plain."""
        raw = self._symbols.raw_functions[function.scope]
        for _, param in raw.parameters:
            note = param.annotation
            self._plain[param.name.value] = note is not None and self._is_plain_type(note.annotation, raw.outer)

    def _is_plain_type(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        match node:
            case libcst.BinaryOperation(left=left, operator=libcst.BitOr(), right=right):
                parts = [left, right]
            case libcst.Subscript(value=form) if self._symbols.resolve(form, scope) in UNIONS:
                parts = [part for part in _parts(node) if part is not form]
            case _:
                return is_none(node) or self._symbols.annotated_type(node, scope) in PLAIN_TYPES
        return all(self._is_plain_type(part, scope) for part in parts)

    def is_pure(self, node: libcst.CSTNode | None) -> bool:  # noqa: PLR0911
        """Tell whether a statement is pure."""
        match node:
            case None | libcst.Pass() | libcst.Expr(value=libcst.SimpleString()) | libcst.Return(value=None):
                return True
            case libcst.IndentedBlock() | libcst.SimpleStatementLine() | libcst.SimpleStatementSuite():
                return all(map(self.is_pure, node.body))
            case libcst.If(test=test, body=body, orelse=orelse):
                return self._reads(test, plain=True) and self.is_pure(body) and self.is_pure(orelse)
            case libcst.Else(body=body):
                return self.is_pure(body)
            case libcst.Return(value=value):
                return self._reads(value)
            case libcst.Assign(targets=targets, value=value):
                return self._reads(value) and all(self._binds(target.target, value) for target in targets)
            case libcst.AnnAssign(target=target, value=value) if value is not None:
                return self._reads(value) and self._binds(target, value)
            case libcst.Raise(exc=error, cause=None | libcst.From(item=libcst.Name(value="None"))):
                func, args = (error.func, error.args) if isinstance(error, libcst.Call) else (error, ())
                is_error = isinstance(func, libcst.Name) and self._symbols.lookup(func.value, self._scope) in ERRORS
                return is_error and self._takes(args, plain=True)
        return False

    def _binds(self, target: libcst.BaseExpression, value: libcst.BaseExpression) -> bool:
        """Note what a variable gets; False when ``target`` is something else."""
        if isinstance(target, libcst.Name):
            self._plain[target.value] = self._plain.get(target.value, True) and self._reads(value, plain=True)
        return isinstance(target, libcst.Name)

    def _reads(self, node: libcst.BaseExpression, *, plain: bool = False) -> bool:  # noqa: PLR0911
        """Tell whether an expression is pure, and with ``plain``, whether it gives a plain value too."""
        match node:
            case libcst.Name(value=name) if name in self._plain:
                return self._plain[name] or not plain
            case libcst.Name() | libcst.Attribute():
                return self._reads_variable(node, plain=plain)
            case libcst.Tuple() | libcst.List():
                return all(self._reads(part, plain=plain) for part in _parts(node))
            case libcst.Dict(elements=items) if all(isinstance(item, libcst.DictElement) for item in items):
                return all(self._reads(item.key, plain=True) and self._reads(item.value, plain=plain) for item in items)
            case libcst.BooleanOperation(left=left, right=right):
                return self._reads(left, plain=True) and self._reads(right, plain=plain)
            case libcst.IfExp(test=test, body=body, orelse=orelse):
                return self._reads(test, plain=True) and all(self._reads(part, plain=plain) for part in (body, orelse))
            case libcst.Comparison(comparisons=[libcst.ComparisonTarget(operator=libcst.Is() | libcst.IsNot())]):
                return all(map(self._reads, _parts(node)))
            case libcst.Call(func=libcst.Name(value=name), args=args):
                return self._calls(self._symbols.lookup(name, self._scope) or "", args, plain=plain)
        return isinstance(node, OF_PLAIN) and all(self._reads(part, plain=True) for part in _parts(node))

    def _reads_variable(self, node: libcst.Name | libcst.Attribute, *, plain: bool) -> bool:
        """Tell the same of a variable of a module: by its name, or as an attribute, whose value is not looked at."""
        if isinstance(node, libcst.Attribute):
            module = self._symbols.resolve(node.value, self._scope)
            bindings = self._symbols.variable_bindings(self._symbols.resolve(node, self._scope))
            is_variable = module in self._symbols.index.modules and bool(bindings)
            return module in STATUS_CODES or (is_variable and not plain)
        path = self._symbols.lookup(node.value, self._scope)  # none when it has several values
        bindings = self._symbols.variable_bindings(path)
        return bool(bindings) and all(map(_is_literal, bindings)) if plain else path is None or bool(bindings)

    def _calls(self, path: str, args: Sequence[libcst.Arg], *, plain: bool) -> bool:
        if path in PURE_BUILTINS:
            return self._takes(args, plain=True) and not self._purity.blocks(path)
        function = self._symbols.functions.get(path)
        # What it gives is not known. One that is bound again may be anything, and a method that of another class.
        if plain or function is None or self._symbols.variable_bindings(path) or function.class_name is not None:
            return False
        return self._purity.is_pure(function) and self._takes(args)

    def _takes(self, args: Sequence[libcst.Arg], *, plain: bool = False) -> bool:
        return all(not arg.star and self._reads(arg.value, plain=plain) for arg in args)


def _is_literal(binding: Binding) -> bool:
    """Tell whether a variable gets a number or a text that is written out."""
    value = binding.value if isinstance(binding, Assigned) else None
    if isinstance(value, libcst.UnaryOperation):  # a number with a sign
        value = value.expression
    return isinstance(value, libcst.BaseNumber | libcst.SimpleString)


def _parts(node: libcst.CSTNode) -> Iterator[libcst.BaseExpression]:
    """Yield the expressions that one is directly made of."""
    for child in node.children:
        if isinstance(child, libcst.BaseExpression):
            yield child
        else:
            yield from _parts(child)
