"""
What comes out of a module that the code loads by its path or name when it runs, as a test does with a migration.

Nothing in sight says what such a function does: it stays as it is, and gets an async session or connection from code
that is converted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, override

import libcst
from libcst import matchers as m

from kwik_migrate.convert.callables import UNKNOWN, LimitedReader, Thing

if TYPE_CHECKING:
    from kwik_migrate.convert.callables import _Frame
    from kwik_migrate.convert.scopes import RawFunction, Scope

LOADERS = frozenset(
    {
        *("importlib.import_module", "importlib.util.module_from_spec", "importlib.machinery.SourceFileLoader"),
        *("builtins.__import__", "runpy.run_path", "runpy.run_module"),
    }
)
"""What gives a module, or its names in a dictionary, or loads one with a method."""
GETATTR = "builtins.getattr"


class ModuleReader(LimitedReader):
    """Finds what is in a module that one of ``LOADERS`` gives, also through functions and fixtures of the project."""

    def is_loaded(self, func: libcst.BaseExpression, scope: Scope) -> bool:
        """
        Tell whether a call of ``func`` may run a function out of such a module.

        A class is none, by its name: an object may keep what it is given for later.
        """
        name = func.attr.value if isinstance(func, libcst.Attribute) else getattr(func, "value", "")
        is_class = isinstance(name, str) and name[:1].isupper() and not name.isupper()
        return not is_class and any(thing.name in LOADERS for thing in self.read(func, scope))

    @override
    def _read_one(
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        before = {*seen}  # it reads the same expressions
        found = super()._read_one(expression, scope, frames, seen)
        match expression:
            case libcst.Attribute(value=holder) | libcst.Subscript(value=holder) if UNKNOWN in found:
                pass
            case libcst.Call(func=libcst.Attribute(attr=libcst.Name(value="load_module"), value=holder)):
                pass
            case libcst.Call(args=[libcst.Arg(value=holder), *_]) if Thing("made", GETATTR) in found:
                pass
            case _:
                return found
        behind = self._read(holder, scope, frames, before)
        return [*found, *(thing for thing in behind if thing.kind == "made" and thing.name in LOADERS)]

    @override
    def _parameter(
        self, function: RawFunction, position: int, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        found = super()._parameter(function, position, frames, seen)
        name = function.parameters[position][1].name.value
        if name not in self._symbols.fixture_parameters(function):
            return found
        raw = [one.function for one in self._symbols.fixtures_filling(function, name) if one and one.function]
        given = [(value, one.scope) for one in raw for value in (one.yielded if one.is_generator else one.returned)]
        return [*found, *(thing for one in given for thing in self._read(*one, frames, seen))]


def through_run_sync(call: libcst.Call, given: libcst.BaseExpression) -> str:
    """Return the code that calls a function with the sync object inside the async one that is ``given`` to it."""
    holder, func = (" ".join(libcst.Module([]).code_for_node(node).split()) for node in (given, call.func))
    first = call.args[0]
    if m.matches(given, m.Call(func=m.Attribute(attr=m.Name("connection")))):
        holder = f"(await {holder})"  # as the conversion writes it
    elif isinstance(given, libcst.Await):
        holder = f"({holder})"
    if first.value is not given or first.keyword is not None:
        return f"await {holder}.run_sync(lambda sync: {func}(...))"
    return f"await {holder}.run_sync({func}{', ...' if len(call.args) > 1 else ''})"


def is_read_with_async_for(call: libcst.Call, body: libcst.CSTNode) -> bool:
    """Tell whether ``async for`` reads what a call gives in some code, there or through a variable: it is right."""
    loops = m.For(asynchronous=m.Asynchronous()) | m.CompFor(asynchronous=m.Asynchronous())
    read = [loop.iter for loop in m.findall(body, loops)]
    named = {one.value for one in read if isinstance(one, libcst.Name)}
    held = m.findall(body, m.Assign(value=m.MatchIfTrue(lambda value: value is call)))
    names = {target.target.value for one in held for target in one.targets if isinstance(target.target, libcst.Name)}
    return any(one is call for one in read) or not named.isdisjoint(names)
