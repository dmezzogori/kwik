"""
The runner of the application, and what gives the settings of an engine.

A task that is split has its engine from the runner, which connects to the database of its own settings. So both have to
be shown to have the same ones, and that is so only when both name the same thing: the same function, class or variable
of a module, a function or class with equal literal arguments. One of them may also be what a function of the other
gives, when this one does nothing but return it: ``Settings`` for ``def make_settings(): return Settings()``, also under
a cache. A function that does more may change what it returns.

A variable of a module is only the same as itself, not as what gave it its value: any code may change it afterwards,
also with a method of its own. ``task_shapes`` says when a variable of the task counts as what it was given. Not
looked for are a method that changes an object that a cache keeps, a change to an object that was taken out of the
settings, as with ``nested = own.nested`` or ``own.__dict__``, and other code that replaces a function.

Two names for the same thing are one here also when it gives other settings each time: the runner keeps the first.
"""

from __future__ import annotations

import ast
from dataclasses import astuple, dataclass
from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.scopes import Assigned, Entered
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex

ONLY_RETURNS = m.SimpleStatementSuite(body=[m.Return()]) | m.IndentedBlock(
    body=[
        m.AtMostN(m.SimpleStatementLine(body=[m.Expr(m.SimpleString() | m.ConcatenatedString())]), n=1),
        m.SimpleStatementLine(body=[m.Return()]),
    ]
)
"""The body of a function that is a ``return``, after its docstring."""


@dataclass(frozen=True)
class Runner:
    """The runner of the application: ``name`` is ``<module>.<variable>``, as the setting has it."""

    module: str
    name: str
    target: str
    """The name of the variable where it is defined, when ``module`` imports it from another one."""
    site: CallSite
    """Where it is made, or the start of ``module`` when nothing in the project makes it."""
    settings: frozenset[str]
    """What gives its settings, as ``settings_of`` finds it; empty when that is not known, or it is another object."""


def find_runner(setting: str | None, symbols: SymbolIndex) -> Runner | None:
    """Return the runner that the ``runner`` setting names, None when the project has no such variable."""
    module, _, variable = (setting or "").partition(":")
    top = symbols.module_scopes.get(module)
    if top is None or variable not in top.bindings:
        return None
    name = f"{module}.{variable}"
    target = symbols.resolve(libcst.Name(variable), top) or name
    bindings = symbols.variable_bindings(target)
    made = next(values_behind(libcst.Name(variable), top, symbols), None)
    if made is None:
        return Runner(module, name, target, CallSite(module, 1, 0, 1, 0), frozenset())
    call, scope = made
    settings: frozenset[str] = frozenset()
    if len(bindings) == 1 and isinstance(call, libcst.Call) and symbols.resolve(call.func, scope) == names.ASYNC_RUNNER:
        factory = argument(call, 0, "settings_factory")
        if factory is not None:
            given = factory.body if isinstance(factory, libcst.Lambda) else libcst.Call(factory)
            settings = settings_of(given, scope, symbols)
    site = CallSite(scope.module, *astuple(symbols.span_of(scope.module, call)))
    return Runner(module, name, target, site, settings)


def values_behind(
    node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex
) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
    """Yield what a variable is assigned, or gets from a ``with``, each with the scope that evaluates it."""
    bindings = symbols.variable_bindings(symbols.resolve(node, scope))
    if not bindings and isinstance(node, libcst.Name):
        _, bindings = symbols.possible_bindings(node.value, scope)
    for binding in bindings:
        value = binding.context if isinstance(binding, Entered) else getattr(binding, "value", None)
        if value is not None and isinstance(binding, Assigned | Entered):
            yield value, binding.scope


def settings_of(value: libcst.BaseExpression | None, scope: Scope, symbols: SymbolIndex) -> frozenset[str]:
    """
    Return the name of what gives ``value``, and that of what this one returns when it does nothing else.

    Two values that have a name in common are the same; there is none for a value that is not known.
    """
    found = [_name_of(value, scope, symbols)]
    if found[0] is not None and isinstance(value, libcst.Call):
        functions = symbols.definitions_of(symbols.resolve(value.func, scope) or "")
        for function in functions if len(functions) == 1 else ():
            is_plain = names.CACHES.issuperset(symbols.function_of[function.scope].decorators)
            if is_plain and function.returned and m.matches(function.node.body, ONLY_RETURNS):
                found.append(_name_of(function.returned[0], function.scope, symbols))
    return frozenset(name for name in found if name is not None)


def _name_of(node: libcst.BaseExpression | None, scope: Scope, symbols: SymbolIndex) -> str | None:
    """Return a name that is equal only for the same value, None for an attribute of several objects."""
    if isinstance(node, libcst.Call):
        args = sorted(node.args, key=lambda arg: "" if arg.keyword is None else arg.keyword.value)
        name, given = _name_of(node.func, scope, symbols), [_literal(arg) for arg in args]
        return None if name is None or None in given else f"{name}({', '.join(map(str, given))})"
    name = symbols.resolve(node, scope) if isinstance(node, libcst.Name | libcst.Attribute) else None
    owner = (name or "").rpartition(".")[0]
    if isinstance(node, libcst.Attribute):
        is_one = owner in symbols.module_scopes or owner == symbols.resolve(node.value, scope)
    else:
        is_one = owner not in symbols.classes
    return name if is_one else None


def _literal(arg: libcst.Arg) -> str | None:
    """Return the text of an argument whose value stands there, the same one for equal values."""
    try:
        value = ast.literal_eval(libcst.Module([]).code_for_node(arg.value))
    except ValueError:
        return None
    keyword = "" if arg.keyword is None else f"{arg.keyword.value}="
    return None if arg.star else f"{keyword}{value!r}"
