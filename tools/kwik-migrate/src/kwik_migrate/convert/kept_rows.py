"""
The options of a statement, or of a connection, with which the server keeps the rows until they are read.

An async session and an async connection have methods of their own to read such rows, and raise where any other one runs
the statement.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import _string, argument
from kwik_migrate.convert.scopes import Assigned

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.flow import Flow
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex

KEEPS_ROWS = frozenset({"yield_per", "stream_results"})
READ_AT_ONCE = {
    "AsyncSession": frozenset({"execute", "scalars"}),
    "AsyncConnection": frozenset({"execute", "scalars", "scalar", "exec_driver_sql"}),
}
"""The methods that raise for such rows, by the class; ``scalar`` of a session reads the row itself."""
STREAMS = {"execute": "stream", "scalars": "stream_scalars"}
"""What reads the rows in the place of a method."""
ENDS_TRANSACTION = frozenset({"commit", "rollback", "close"})
"""The methods of a session after which it takes another connection, or the same one without the options."""

MAX_DEPTH = 3
"""How many variables are followed from one to the other."""


def kept_by(node: libcst.Call | libcst.BaseExpression | None, scope: Scope, symbols: SymbolIndex) -> str | None:
    """
    Return the option of some with which the server keeps the rows: empty when they switch that off.

    ``node`` is a dictionary, or a call that is given them by name. None when it has nothing to do with that.
    """
    found = None
    for name, value in _settings(node, scope, symbols):
        if name in KEEPS_ROWS:
            if not m.matches(value, m.Name("None") | m.Name("False")):
                return name
            found = ""
    return found


def _settings(
    node: libcst.BaseExpression | None, scope: Scope, symbols: SymbolIndex, depth: int = 0
) -> Iterator[tuple[str | None, libcst.BaseExpression]]:
    """Yield the names in a dictionary that is written out, there or in the value of a variable, with their values."""
    match node:
        case libcst.Call(args=args):
            yield from ((arg.keyword.value, arg.value) for arg in args if arg.keyword is not None)
            inner = [arg.value for arg in args if arg.star == "**"]
        case libcst.Dict(elements=elements):
            named = [element for element in elements if isinstance(element, libcst.DictElement)]
            yield from ((_string(element.key), element.value) for element in named)
            inner = [element.value for element in elements if isinstance(element, libcst.StarredDictElement)]
        case _:
            value, scope = _value_of(node, scope, symbols)
            inner, depth = [value], depth + 1
    for one in inner if depth < MAX_DEPTH else ():
        yield from _settings(one, scope, symbols, depth)


def _value_of(
    node: libcst.BaseExpression | None, scope: Scope, symbols: SymbolIndex
) -> tuple[libcst.BaseExpression | None, Scope]:
    """Return what a variable is assigned, when that is done once, with the scope that evaluates it."""
    bindings = symbols.variable_bindings(None if node is None else symbols.resolve(node, scope))
    if not bindings and isinstance(node, libcst.Name):
        _, bindings = symbols.possible_bindings(node.value, scope)
    match bindings:
        case [Assigned(value=value, scope=at)]:
            return value, at
    return None, scope


def kept_by_callers(statement: libcst.BaseExpression, scope: Scope, flow: Flow) -> str:
    """Return the option with which some caller of a function gives it a statement, empty when none does."""
    seen, pending = set(), [(statement, scope)]
    while pending:
        behind = [placed for placed in flow.behind(*pending) if placed not in seen]
        seen.update(behind)
        pending = []
        for node, at in behind:
            if isinstance(node, libcst.Call) and isinstance(node.func, libcst.Attribute):
                is_set = node.func.attr.value == names.OPTIONS
                if is_set and (option := kept_by(node, at, flow.symbols)) is not None:
                    if option:
                        return option
                    continue
                pending.append((node.func.value, at))  # a method of a statement gives one with the same options
    return ""


def options_given(node: libcst.Call, position: int | None = None) -> libcst.BaseExpression | None:
    """Return the options of execution that a call of a session or connection is given."""
    return argument(node, position, names.OPTIONS)
