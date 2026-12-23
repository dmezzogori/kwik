"""
What an expression may stand for, when it is a function, a class or an object that is passed on to something else.

``SymbolIndex.resolve`` gives the one definition a name proves. Here every value the expression may have counts, also
through variables, the results of functions, and the parameters of a function whose callers are known.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, override

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import PROPERTIES, TYPING, argument, is_declaration, is_none, without_subscript
from kwik_migrate.convert.scopes import Assigned, Defined, Entered, Imported, Received

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Code
    from kwik_migrate.convert.symbols import SymbolIndex

ThingKind = Literal["function", "class", "instance", "outside", "made", "lambda", "fixture", "tuple", "unknown"]

MAX_FRAMES = 4
"""How many calls inside each other are followed to what they return."""

MAX_READS = 1000
"""How many expressions a ``LimitedReader`` reads for one question; past the limit, the rest is unknown."""
MAX_DEPTH = 40
"""How many of them one leads to after the other, as through the callers of callers; past it, too."""

UNTYPED = frozenset(
    {
        "builtins.object",
        "builtins.type",
        "collections.abc.Callable",
        *(f"{module}.{name}" for module in TYPING for name in ("Any", "Callable", "Type")),
    }
)
"""The annotations that do not say what a value is."""

GIVEN_BACK = frozenset({names.PARTIAL, "contextlib.asynccontextmanager", "contextlib.contextmanager"})
"""The functions whose result calls their first argument."""

DATACLASS = ".dataclass"
"""How the names of the decorators end whose classes get what they declare from their constructor."""
FIELD_BASES = (*(f"{module}.NamedTuple" for module in TYPING), "pydantic.", "pydantic_settings.")
"""How the names of the base classes start whose classes do."""


@dataclass(frozen=True)
class Thing:
    """
    One value an expression may have.

    ``name`` is the qualified name of a ``function`` or ``class`` of the project, or the class of an ``instance``. An
    ``outside`` name is not of the project, and what is ``made`` is the result of calling one. Only the reader of
    ``tests_graph`` gives a ``fixture`` or a ``tuple``.
    """

    kind: ThingKind
    name: str = ""


UNKNOWN = Thing("unknown")


@dataclass(frozen=True, eq=False)
class Passing:
    """What a function is given: by ``call``, evaluated in ``scope``, or as the decorator of ``decorated``."""

    scope: Scope
    call: libcst.Call | None = None
    decorated: str = ""


@dataclass(frozen=True, eq=False)
class _Frame:
    """A function whose returned values are read for one call of it."""

    function: RawFunction
    passing: Passing
    outer: tuple[_Frame, ...]


class CallableReader:
    """Finds what expressions stand for; without ``callers``, a parameter is unknown."""

    def __init__(
        self,
        symbols: SymbolIndex,
        code: Code,
        callers: Mapping[RawFunction, Sequence[Passing]] | None = None,
        *,
        is_open: Callable[[str], bool] = lambda _: False,
    ) -> None:
        """
        Answer for the expressions in the code of a project, given the known callers of its functions.

        ``is_open`` tells of a function that others may call as well: what its parameters are is not known then.
        """
        self._has_others = is_open
        self._symbols = symbols
        self._code = code
        self._callers = callers
        self._packages = {name.partition(".")[0] for name in symbols.module_scopes}

    def read(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        """Return everything ``expression`` may stand for in ``scope``; nothing stands for None."""
        return list(dict.fromkeys(self._read(expression, scope, (), set())))

    def given(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        """Return everything that callers give the parameter that a name is, whatever its annotation says."""
        name = expression.value if isinstance(expression, libcst.Name) else ""
        _, bindings = self._symbols.possible_bindings(str(name), scope)
        if not bindings or not all(isinstance(binding, Received) for binding in bindings):
            return [UNKNOWN]
        return list(dict.fromkeys(thing for binding in bindings for thing in self._bound(binding, (), set())))

    def returned(self, function: str) -> list[Thing]:
        """Return everything a function of the project may return, whatever it is given."""
        definitions = self._symbols.definitions_of(function, rebound=True)
        return list(dict.fromkeys(thing for raw in definitions for thing in self._given(raw, (), set())))

    def is_outside(self, name: str) -> bool:
        """Tell whether a dotted name is one of a library."""
        return name.partition(".")[0] not in self._packages

    def passed(self, function: RawFunction, position: int) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield what the known callers of a function pass for a parameter, each with the scope of the call."""
        name = function.parameters[position][1].name.value
        for passing in (self._callers or {}).get(function, ()):
            place = position - self._skipped(function, passing)
            given = None if passing.call is None else argument(passing.call, place, name)
            if given is not None:
                yield given, passing.scope

    def _read(  # noqa: PLR0911
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        key = (expression, scope, frames)
        if is_none(expression) or key in seen:
            return []
        seen.add(key)
        match expression:
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                return [*self._read(left, scope, frames, seen), *self._read(right, scope, frames, seen)]
            case libcst.NamedExpr(value=value) | libcst.Await(expression=value):
                return self._read(value, scope, frames, seen)
            case libcst.Lambda():
                return [Thing("lambda")]
            case libcst.Subscript(value=value):
                found = self._read(value, scope, frames, seen)
                return [thing if thing.kind in {"class", "outside"} else UNKNOWN for thing in found]
            case libcst.Name() | libcst.Attribute():
                return self._reference(expression, scope, frames, seen)
            case libcst.Call():
                return self._result(expression, scope, frames, seen)
            case _:
                return [UNKNOWN]

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        type_ = self._symbols.type_of(expression, scope)
        return None if type_ in UNTYPED else type_

    # -- names -------------------------------------------------------------------------------------------------

    def _reference(
        self,
        expression: libcst.Name | libcst.Attribute,
        scope: Scope,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        if self._code.is_bound(expression):
            return [UNKNOWN]
        if type_ := self._type(expression, scope):
            return [Thing("instance", type_)]
        name = self._symbols.resolve(expression, scope) or ""
        bindings = self._valued(self._symbols.variable_bindings(name), name.rpartition(".")[0])
        if not bindings and (thing := self._defined(name)) is not None:
            if thing.kind == "function" and not PROPERTIES.isdisjoint(self._symbols.functions[name].decorators):
                return [found for raw in self._symbols.definitions_of(name) for found in self._given(raw, frames, seen)]
            return [thing]
        if not bindings and isinstance(expression, libcst.Name):
            _, bindings = self._symbols.possible_bindings(expression.value, scope)
        elif isinstance(expression, libcst.Attribute) and not any(map(_gives, bindings)):
            bindings = self._of_family(expression, scope) or bindings
        if bindings and not all(isinstance(binding, Imported) for binding in bindings):
            return [thing for binding in bindings for thing in self._bound(binding, frames, seen)]
        return [Thing("outside", name) if name and self.is_outside(name) else UNKNOWN]

    def _of_family(self, expression: libcst.Attribute, scope: Scope) -> list[Binding]:
        """
        Return what may give an attribute of an object of a known class its value.

        What is a base of other classes may use what only these set: it has no value for that, or None.
        """
        cls, name = self._type(expression.value, scope), expression.attr.value
        own = [] if cls is None else self._attribute(cls, name)
        family = () if cls is None or any(map(_gives, own)) else self._symbols.family(cls)
        return [one for other in family for one in self._attribute(other, name)] or own

    def _attribute(self, cls: str, name: str) -> list[Binding]:
        """Return what may give an attribute of the objects of a class its value."""
        return self._valued([binding for binding, _ in self._symbols.attribute_bindings(cls, name)], cls)

    def _valued(self, bindings: Sequence[Binding], cls: str) -> list[Binding]:
        """Return the bindings that may give an attribute of a class its value; one that only declares it is none."""
        if not any(map(is_declaration, bindings)) or self._takes_fields(cls):
            return [*bindings]
        return [one for one in bindings if not is_declaration(one)]

    def _takes_fields(self, cls: str) -> bool:
        """Tell whether the constructor of a class gets what it declares: a dataclass, ``NamedTuple`` or model."""
        classes = self._symbols.classes
        order = self._symbols.order_behind(cls) if cls in classes else []
        decorators = [name for one in order if one in classes for name in classes[one].decorators]
        return any(one.startswith(FIELD_BASES) for one in order) or any(one.endswith(DATACLASS) for one in decorators)

    def _defined(self, name: str) -> Thing | None:
        if name in self._symbols.functions:
            return Thing("function", name)
        return Thing("class", name) if name in self._symbols.classes else None

    def _bound(self, binding: Binding, frames: tuple[_Frame, ...], seen: set[object]) -> Iterable[Thing]:
        match binding:
            case Assigned(value=value, scope=scope) if value is not None:
                return self._read(value, scope, frames, seen)
            case Defined(name=name):
                return [self._defined(name) or UNKNOWN]
            case Imported(path=str(path), name=str(name)) if self.is_outside(path):
                return [Thing("outside", f"{path}.{name}")]
            case Received(function=function, position=position):
                return self._parameter(function, position, frames, seen)
            case Entered(context=context, scope=scope, is_async=is_async):
                method = "__aenter__" if is_async else "__enter__"
                return self._entered(context, method, scope, frames, seen)
            case _:
                return [UNKNOWN]

    def _entered(
        self,
        context: libcst.BaseExpression | None,
        method: str,
        scope: Scope,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        """
        Return what ``with context as target`` gives, by the ``method`` that it calls.

        As anywhere here, what was read before gives nothing more: the same name may be bound twice to the same thing.
        """
        behind: list[tuple[libcst.BaseExpression | None, Scope]] = []
        match context:
            case libcst.Call() if len(frames) < MAX_FRAMES:
                return self._entered_call(context, method, scope, frames, seen)
            case libcst.IfExp(body=left, orelse=right):
                behind = [(left, scope), (right, scope)]
            case libcst.Name(value=name):
                if (key := (name, scope, method, frames)) in seen:
                    return []
                seen.add(key)
                _, bindings = self._symbols.possible_bindings(name, scope)
                behind = [(one.value, one.scope) if isinstance(one, Assigned) else (None, scope) for one in bindings]
        found = [thing for value, at in behind for thing in self._entered(value, method, at, frames, seen)]
        return found if behind else [UNKNOWN]

    def _entered_call(
        self, call: libcst.Call, method: str, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        """Return the same for a call: what a function yields, or what the ``method`` of an object returns."""
        func, found = without_subscript(call.func), list[Thing]()
        if self._symbols.resolve(func, scope) in names.GIVE_THEIR_ARGUMENT and call.args:
            return self._read(call.args[0].value, scope, frames, seen)
        # What makes the manager is read apart: another call of the same may be given something else.
        callees = [*self._callees(func, scope, frames, {*seen})]
        for callee in callees:
            is_class = callee.kind == "class"
            name = self._symbols.find_method(callee.name, method) if is_class else callee.name
            definitions = self._symbols.definitions_of(name or "", rebound=True)
            if callee.kind == "outside" and callee.name in names.CLIENTS:
                found += self._called(callee, Passing(scope, call), frames, seen)  # it gives itself
            elif callee.kind not in {"class", "function"} or not definitions:
                return [UNKNOWN]
            for raw in definitions:
                inside = frames if is_class else (_Frame(raw, Passing(scope, call), frames), *frames)
                values = raw.yielded if raw.is_generator else raw.returned
                found += [] if values else [UNKNOWN]
                for value in values:
                    if is_class or raw.is_generator:
                        found += self._read(value, raw.scope, inside, seen)
                    else:
                        found += self._entered(value, method, raw.scope, inside, seen)
        return found if callees else [UNKNOWN]

    def _callees(
        self, func: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> Iterable[Thing]:
        """Return what the call that makes a context manager may call."""
        return self._read(func, scope, frames, seen)

    # -- parameters --------------------------------------------------------------------------------------------

    def _parameter(
        self, function: RawFunction, position: int, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        """Return what the callers of a function pass for a parameter: the one that is read, or all that are known."""
        for frame in frames:
            if frame.function is function:
                return self._argument(function, position, frame.passing, frame.outer, seen)
        key = (function, position)
        if key in seen:
            return []
        seen.add(key)
        passed = [
            thing
            for passing in (self._callers or {}).get(function, ())
            for thing in self._argument(function, position, passing, (), seen)
        ]
        is_known = bool((self._callers or {}).get(function)) and not self._has_others(function.name)
        return passed if is_known else [*passed, UNKNOWN]

    def _argument(
        self,
        function: RawFunction,
        position: int,
        passing: Passing,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        kind, param = function.parameters[position]
        call = passing.call
        if kind.startswith("var_"):
            return [UNKNOWN]
        if call is None:
            return [Thing("function", passing.decorated)] if position == self._skipped(function, passing) else [UNKNOWN]
        place = position - self._skipped(function, passing)
        for index, arg in enumerate(call.args):
            if arg.star:
                return [UNKNOWN]
            if arg.keyword is None and index == place and kind != "keyword_only":
                return self._read(arg.value, passing.scope, frames, seen)
            if arg.keyword is not None and arg.keyword.value == param.name.value:
                return self._read(arg.value, passing.scope, frames, seen)
        return [UNKNOWN] if param.default is None else self._read(param.default, function.enclosing, frames, seen)

    def _skipped(self, function: RawFunction, passing: Passing) -> int:
        """Return how many parameters Python fills before the arguments of a call: the object of a method."""
        if function.scope.owner is None:
            return 0
        func = None if passing.call is None else passing.call.func
        if isinstance(func, libcst.Attribute) and function.scope.receiver == "instance":
            is_super = self._symbols.super_class(func.value, passing.scope) is not None
            return int(is_super or not self._symbols.reads_class(func.value, passing.scope))
        return 1

    # -- calls -------------------------------------------------------------------------------------------------

    def _result(self, call: libcst.Call, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        """Return what a call gives."""
        func = without_subscript(call.func)
        if self._symbols.resolve(func, scope) in GIVEN_BACK:
            first = next((arg.value for arg in call.args if arg.keyword is None and not arg.star), None)
            return [UNKNOWN] if first is None else self._read(first, scope, frames, seen)
        if type_ := self._type(call, scope):
            return [Thing("instance", type_)]
        return [
            thing
            for callee in self._read(func, scope, frames, seen)
            for thing in self._called(callee, Passing(scope, call), frames, seen)
        ]

    def _called(self, callee: Thing, passing: Passing, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        if callee.kind == "class":
            return [Thing("instance", callee.name)]
        if callee.kind == "outside":
            return [UNKNOWN if self._gives_away(passing) else Thing("made", callee.name)]
        name = callee.name if callee.kind == "function" else None
        if callee.kind == "instance":
            name = self._symbols.find_method(callee.name, "__call__")
        definitions = self._symbols.definitions_of(name or "", rebound=True)
        if not definitions or len(frames) == MAX_FRAMES:
            return [UNKNOWN]
        return [
            thing for raw in definitions for thing in self._given(raw, (_Frame(raw, passing, frames), *frames), seen)
        ]

    def _given(self, function: RawFunction, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        """Return what a function returns."""
        if function.is_generator:
            return [UNKNOWN]
        return [thing for value in function.returned for thing in self._read(value, function.scope, frames, seen)]

    def _gives_away(self, passing: Passing) -> bool:
        """Tell whether a call passes a function or class of the project, which its result may then call."""
        args = () if passing.call is None else passing.call.args
        return any(
            isinstance(arg.value, libcst.Lambda)
            or self._defined(self._symbols.resolve(arg.value, passing.scope) or "") is not None
            for arg in args
        )


class LimitedReader(CallableReader):
    """Follows an expression only so far: what takes longer to find is unknown."""

    _left = _depth = 0

    @override
    def read(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        self._begin()
        return super().read(expression, scope)

    @override
    def given(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        self._begin()
        return super().given(expression, scope)

    def _begin(self) -> None:
        """Start with a new question."""
        self._left = MAX_READS

    @override
    def _read(
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        self._left -= 1
        if self._left < 0 or self._depth == MAX_DEPTH:
            return [UNKNOWN]
        self._depth += 1
        found = self._read_one(expression, scope, frames, seen)
        self._depth -= 1
        return found

    def _read_one(
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        """Return what one expression may stand for, within the limits."""
        return super()._read(expression, scope, frames, seen)


def _gives(binding: Binding) -> bool:
    """Tell whether a binding gives something else than None."""
    return not isinstance(binding, Assigned) or not is_none(binding.value)
