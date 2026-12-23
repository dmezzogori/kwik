"""
What comes out of a module that the code loads by its path or name when it runs, as a test does with a migration.

Nothing in sight says what such a function does, or whether it is converted too: it gets an async session or connection
from code that is. Only the name of a module of the project may show the function.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, override

import libcst
from libcst import matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.arguments import argument
from kwik_migrate.convert.callables import UNKNOWN, UNTYPED, LimitedReader, Thing
from kwik_migrate.convert.scopes import LOCALS

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kwik_migrate.convert.callables import Passing, _Frame
    from kwik_migrate.convert.scopes import RawFunction, Scope

BY_NAME = frozenset({"importlib.import_module", "builtins.__import__"})
"""What loads a module by its name, which may be one of the project."""
LOADERS = BY_NAME | {
    *("importlib.util.module_from_spec", "importlib.machinery.SourceFileLoader", "runpy.run_path", "runpy.run_module"),
}
"""What gives a module, or its names in a dictionary, or loads one with a method."""
MODULE = "types.ModuleType"
SEEN_THROUGH = frozenset({MODULE, "builtins.dict", "builtins.str"})
"""The classes of what these give and are given: where that comes from says more."""
UNTOLD = tuple(f"{name}." for name in (*UNTYPED, MODULE))
"""How the name of an attribute begins when only an annotation says what it is one of, as ``Any`` or a module."""
ANY_NAME = "*"
"""Stands for what the source does not have of a name."""
TEXTS = (libcst.SimpleString, libcst.ConcatenatedString, libcst.FormattedString, libcst.BinaryOperation)


@dataclass(frozen=True)
class Loaded(Thing):
    """
    A module that the code loads, or something in one.

    The ``name`` is that of the module and what follows it: ``app.plugins.*.run`` for
    ``import_module(f"app.plugins.{name}").run``.
    """

    def attribute(self, name: str) -> Loaded:
        """Return what has a name in it."""
        return replace(self, name=f"{self.name}.{name}")


class _Text(Thing):
    """A string: its ``name`` is the text, with ``ANY_NAME`` for each part that is no literal."""


class ModuleReader(LimitedReader):
    """Finds what is in a module that one of ``LOADERS`` gives, also through functions and fixtures of the project."""

    def loaded(self, func: libcst.BaseExpression, scope: Scope) -> list[Loaded]:
        """
        Return what a call of ``func`` may run out of such a module.

        A class is none, by its name, or by that of the variable when its own is not known: an object may keep what it
        is given for later.
        """
        found = [thing for thing in self.read(func, scope) if isinstance(thing, Loaded)]
        own, called = {thing.name.rpartition(".")[2] for thing in found}, _called(func)
        is_of_class = called.lower().endswith(names.NAMES_OF_CLASSES) or _is_class(called)
        return [] if any(map(_is_class, own)) or (ANY_NAME in own and is_of_class) else found

    def functions(self, loaded: Iterable[Loaded], func: libcst.BaseExpression) -> frozenset[str]:
        """
        Return the functions of the project among these, when the call of ``func`` and the source have their name.

        Without it, as in ``handler_for(name)(session)``, nothing else has an entry for the call.
        """
        patterns = [one.name for one in loaded if ANY_NAME not in {one.name[:1], one.name[-1:]}]
        called = _called(func)
        return frozenset(
            name
            for name, info in (self._symbols.functions.items() if patterns else ())
            if info.class_name is None and LOCALS not in name and called == info.node.name.value
            if any(fnmatchcase(name, pattern) for pattern in patterns)
        )

    @override
    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        type_ = super()._type(expression, scope)
        return None if type_ in SEEN_THROUGH else type_

    @override
    def _read_one(
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        if isinstance(expression, TEXTS):
            return [_Text("instance", _text(expression))]
        before = {*seen}  # it reads the same expressions
        found = super()._read_one(expression, scope, frames, seen)
        is_untold = any(thing == UNKNOWN or thing.name.startswith(UNTOLD) for thing in found)
        holder, name = None, ""
        match expression:
            case libcst.Attribute(value=holder, attr=libcst.Name(value=name)) if is_untold:
                pass
            case libcst.Subscript(value=holder, slice=[libcst.SubscriptElement(slice=libcst.Index(value=key)), *_]) if (
                is_untold
            ):
                name = _text(key)
            case libcst.Call(func=libcst.Attribute(attr=libcst.Name(value="load_module"), value=holder)):
                pass
            case libcst.Call(args=[libcst.Arg(value=holder), libcst.Arg(value=key), *_]) if (
                Thing("made", names.GETATTR) in found
            ):
                name = _text(key)
            case _:
                holder = None
        if holder is not None:
            behind = [thing for thing in self._read(holder, scope, frames, before) if isinstance(thing, Loaded)]
            found = [*found, *(one.attribute(name) if name else one for one in behind)]
        is_module = self._symbols.type_of(expression, scope) == MODULE
        if is_module and not any(isinstance(thing, Loaded) for thing in found):
            found = [*found, Loaded("made", ANY_NAME)]
        return found

    @override
    def _called(self, callee: Thing, passing: Passing, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        if callee.kind != "outside" or callee.name not in LOADERS:
            return super()._called(callee, passing, frames, seen)
        name = argument(passing.call, 0, "name") if callee.name in BY_NAME and passing.call is not None else None
        found = [] if name is None else self._read(name, passing.scope, frames, seen)
        texts = [thing.name for thing in found if isinstance(thing, _Text)]
        return [Loaded("made", text) for text in texts or [ANY_NAME]]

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


def _called(func: libcst.BaseExpression) -> str:
    """Return the name that a call has, also with ``getattr``, and empty for anything else, as what a call gives."""
    match func:
        case libcst.Name(value=name) | libcst.Attribute(attr=libcst.Name(value=name)):
            return name
        case libcst.Call(func=libcst.Name(value="getattr"), args=[_, libcst.Arg(value=key), *_]):
            return _text(key)
    return ""


def _is_class(name: str) -> bool:
    return (name[:1].isupper() and not name.isupper()) or name.endswith("_class")


def _text(node: libcst.BaseExpression) -> str:
    """Return the text of a string, with ``ANY_NAME`` for each part that is no literal."""
    match node:
        case (
            libcst.SimpleString(evaluated_value=str() as text)
            | libcst.ConcatenatedString(evaluated_value=str() as text)
        ):
            return text
        case libcst.FormattedString(parts=parts):
            return "".join(one.value if isinstance(one, libcst.FormattedStringText) else ANY_NAME for one in parts)
        case libcst.BinaryOperation(left=left, operator=libcst.Add(), right=right):
            return f"{_text(left)}{_text(right)}"
    return ANY_NAME


def through_run_sync(call: libcst.Call, given: libcst.BaseExpression) -> str:
    """Return the code that calls a function with the sync object inside the async one that is ``given`` to it."""
    func, first = _code_of(call.func), call.args[0]
    if first.value is not given or first.keyword is not None:
        return in_run_sync(given, f"lambda sync: {func}(...)")
    return in_run_sync(given, f"{func}{', ...' if len(call.args) > 1 else ''}")


def in_run_sync(holder: libcst.BaseExpression, given: str) -> str:
    """Return the call of ``run_sync`` of a session or connection, as the conversion writes that, with some code."""
    text = _code_of(holder)
    if m.matches(holder, m.Call(func=m.Attribute(attr=m.Name("connection")))):
        text = f"(await {text})"
    elif isinstance(holder, libcst.Await):
        text = f"({text})"
    return f"await {text}.run_sync({given})"


def _code_of(node: libcst.CSTNode) -> str:
    return " ".join(libcst.Module([]).code_for_node(node).split())


def is_read_with_async_for(call: libcst.Call, body: libcst.CSTNode) -> bool:
    """Tell whether ``async for`` reads what a call gives in some code, there or through a variable: it is right."""
    loops = m.For(asynchronous=m.Asynchronous()) | m.CompFor(asynchronous=m.Asynchronous())
    read = [loop.iter for loop in m.findall(body, loops)]
    named = {one.value for one in read if isinstance(one, libcst.Name)}
    held = m.findall(body, m.Assign(value=m.MatchIfTrue(lambda value: value is call)))
    names = {target.target.value for one in held for target in one.targets if isinstance(target.target, libcst.Name)}
    return any(one is call for one in read) or not named.isdisjoint(names)
