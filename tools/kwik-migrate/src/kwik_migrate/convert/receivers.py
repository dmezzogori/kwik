"""
What the object of a call may be, when the resolver does not prove it.

``CallableReader`` follows an expression to everything it may stand for. It is asked here for objects of any kind, so
literals, items, loops, ``with``, dependencies, fixtures and the attributes of the objects of a library count too. What
stays unknown may be anything, and so may an object whose class lacks the method that is called: the call would fail on
it. What a library makes is an object of that library, unless it only gives back what it got.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, override

import libcst

from kwik_migrate.convert import names, signatures
from kwik_migrate.convert.callables import UNKNOWN, LimitedReader, Passing, Thing
from kwik_migrate.convert.inference import KWIK, argument
from kwik_migrate.convert.inference import UNKNOWN as UNKNOWN_BASE
from kwik_migrate.convert.resolve import CONVERTED_OWNERS, OWNERS
from kwik_migrate.convert.scopes import Assigned, Derived, Entered, Scope

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from types import UnionType

    from kwik_migrate.convert.callables import _Frame
    from kwik_migrate.convert.callers import Callers
    from kwik_migrate.convert.inference import FixtureAt
    from kwik_migrate.convert.scopes import Binding, RawFunction
    from kwik_migrate.convert.sites import Code
    from kwik_migrate.convert.symbols import SymbolIndex

ROW = Thing("unknown", "row")
"""What a method of a session gives when its object is one: a row or a result, and no session. Else it is unknown."""

SETTLED = Thing("lambda", "reported")
"""A function that has an entry where it is given: what calls it is as good as one that is no coroutine."""

LITERALS: tuple[tuple[type[libcst.BaseExpression] | UnionType, str], ...] = (
    (libcst.Dict | libcst.DictComp, "builtins.dict"),
    (libcst.List | libcst.ListComp, "builtins.list"),
    (libcst.Set | libcst.SetComp, "builtins.set"),
    (libcst.Tuple, "builtins.tuple"),
    (libcst.GeneratorExp, "types.GeneratorType"),
    (libcst.BaseString, "builtins.str"),
    (libcst.BaseNumber | libcst.Comparison | libcst.UnaryOperation, "builtins.int"),
)
"""What Python makes of an expression that is written in place."""

HOLDERS = frozenset(
    {
        *("builtins", "collections", "contextlib", "contextvars", "copy", "functools", "importlib", "itertools"),
        *("operator", "queue", "threading", "types", "typing", "typing_extensions", "weakref"),
    }
)
"""The packages whose functions and objects give back what they got: an item, a copy, the value of a variable."""
GIVING = frozenset(f"builtins.{name}" for name in ("__import__", "getattr", "max", "min", "next", "type"))
"""
The functions of Python that do so, or give a module, which may be one of the project.

Its other names are classes, or give something of their own.
"""
TYPE = "builtins.type"
PLAIN = ("builtins.bool", "builtins.int", "builtins.open", "builtins.str")
"""What has nothing but texts and numbers in it."""
MAKING = frozenset({"collections.defaultdict", "collections.deque", "collections.namedtuple"})
"""The classes of the other packages whose name does not start with a capital."""

DUMPS = frozenset({"model_dump", "model_dump_json"})
"""The methods of a model of Pydantic that give its data, whatever is known of the object."""
DATA = Thing("made", "pydantic.BaseModel.model_dump")
OF_ANY_NAME = ("__getattr__", "__getattribute__")
"""The methods with which an object may have whatever it is asked for."""
OF_ITEMS = ("__getitem__", "__iter__", "__enter__")
"""Those that give what ``*`` stands for."""
OF_PYTHON = frozenset({"abc", "builtins", "collections", "collections.abc", "enum", "types", "typing"})
"""The modules whose classes can be asked for their methods."""
DESCRIPTOR = "sqlalchemy.ext.associationproxy.AssociationProxy"
"""The class that annotates an attribute whose value is of another one."""

FROM_THE_APPLICATION = frozenset({"context", "obj"})
"""The attributes of an object of a library that hold an object of the application."""
STATE = "state"
"""The attribute of a request or an application that has such objects as its attributes."""

ROWS = frozenset(
    {
        *("*", "first", "get", "get_one", "merge", "one", "one_or_none"),
        *("scalar", "scalar_one", "scalar_one_or_none"),
    }
)
"""The methods of sessions and results that give an object of a model; ``*`` is an item."""
WITH_SESSIONS = frozenset({"sqlalchemy", "sqlmodel"})
"""The packages that have sessions, also of classes that are not followed."""
OBJECT_SESSION = frozenset({"sqlalchemy.orm.object_session", "sqlalchemy.orm.session.object_session"})
"""The names of the function that gives the session of an object."""
INSPECT = frozenset({"sqlalchemy.inspect", "sqlalchemy.inspection.inspect"})
"""The names of the function that gives the state of an object, which has its session."""
SESSIONS_OF_STATE = frozenset({"session", "async_session"})
SESSION_NAMES = ("session", "sess", "db")
"""How the names of sessions end."""


class ReceiverReader(LimitedReader):
    """
    Finds what the object of a call may be.

    The name of a thing that is ``made`` or ``outside`` is the path that leads to it, as in ``httpx.Client.get.headers``
    for ``httpx.Client().get(url).headers``, with ``*`` for an item.
    """

    def __init__(self, symbols: SymbolIndex, code: Code, callers: Callers) -> None:
        """Answer for the expressions in the code of a project, given what is known of the callers of its functions."""
        super().__init__(symbols, code, callers.passed)
        self._elsewhere = callers.elsewhere
        self._reported = callers.reported

    @override
    def _read_one(
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        for kind, name in LITERALS:
            if isinstance(expression, kind):
                return [Thing("made", name)]
        if (cls := self._symbols.super_class(expression, scope)) is not None:
            after = [*self._symbols.mro(cls)[1:], "builtins.object"]
            return [UNKNOWN] if UNKNOWN_BASE in after else [Thing("instance", after[0])]
        match expression:
            case libcst.BinaryOperation(left=left, right=right):
                sides = [thing for side in (left, right) for thing in self._read(side, scope, frames, seen)]
                # A text or a dictionary with something else gives another one.
                return [thing for thing in sides if thing.kind == "made"] or sides
            case libcst.Subscript(value=value):
                holders = self._read(value, scope, frames, set(seen))
                return self._inside(holders, "*") or super()._read_one(expression, scope, frames, seen)
        return super()._read_one(expression, scope, frames, seen)

    @override
    def _reference(
        self,
        expression: libcst.Name | libcst.Attribute,
        scope: Scope,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        if self._type(expression, scope) == DESCRIPTOR:
            return [UNKNOWN]
        node: libcst.BaseExpression = expression
        while isinstance(node, libcst.Attribute):
            holder = self._type(node.value, scope)
            if holder is not None and self._may_be_below(holder, node.attr.value):
                return [UNKNOWN]
            node = node.value
        found = super()._reference(expression, scope, frames, seen)
        if UNKNOWN not in found:
            return found
        if isinstance(expression, libcst.Attribute):
            return self._inside(self._read(expression.value, scope, frames, set(seen)), expression.attr.value) or found
        if self._code.is_bound(expression) and (loops := scope.inner_bindings.get(expression.value)):
            return [thing for binding in loops for thing in self._bound(binding, frames, seen)]
        return found

    def _inside(self, holders: Sequence[Thing], name: str) -> list[Thing]:
        """Return the part ``name`` of what a library made, nothing when one of ``holders`` may have another one."""
        found = []
        for thing in holders:
            is_ours = thing.name in self._symbols.classes
            if thing == ROW:
                found.append(ROW)
            elif (
                thing.kind not in {"made", "outside", "instance"}
                or (name != "*" and self._lacks(thing, name))
                or (is_ours and self._has(thing.name, *(OF_ITEMS if name == "*" else (name,))))
            ):
                return []
            elif not is_ours:
                found.append(Thing("outside", f"{thing.name}.{name}"))
        return found

    def _has(self, cls: str, *members: str) -> bool:
        """Tell whether an object of a class of the project may have one of ``members``."""
        return self._is_open(cls) or any(self._symbols.attribute_bindings(cls, name) for name in members)

    @override
    def _bound(self, binding: Binding, frames: tuple[_Frame, ...], seen: set[object]) -> Iterable[Thing]:
        match binding:
            case Derived(source=source, scope=scope) | Entered(context=source, scope=scope):
                return self._inside(self._read(source, scope, frames, seen), "*") or [UNKNOWN]
            case Assigned(scope=Scope(kind="class", name=cls)):
                if any(base.startswith("enum.") for base in self._symbols.mro(cls)):
                    return [Thing("instance", cls)]
                found = super()._bound(binding, frames, seen)
                return [UNKNOWN if _is_declaration(thing) else thing for thing in found]
        return super()._bound(binding, frames, seen)

    @override
    def _parameter(
        self, function: RawFunction, position: int, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        kind, param = function.parameters[position]
        if kind.startswith("var_"):
            return [Thing("made", "builtins.tuple" if kind == "var_positional" else "builtins.dict")]
        name = param.name.value
        is_requested = name in self._symbols.fixture_parameters(function)
        if fixtures := self._symbols.fixtures_filling(function, name) if is_requested else ():
            return [thing for one in fixtures for thing in self._given_by_fixture(one, frames, seen)]
        markers = [(param.default, function.enclosing)]
        if param.annotation is not None:
            markers += self._symbols.annotation_metadata(param.annotation.annotation, function.outer)
        injected = [thing for marker, scope in markers for thing in self._injected(marker, scope, frames, seen)]
        if injected and not (self._callers or {}).get(function):
            return injected
        passed = super()._parameter(function, position, frames, seen)
        found = [*injected, *(SETTLED if (function, thing.name) in self._reported else thing for thing in passed)]
        is_one_call = any(frame.function is function for frame in frames)
        return found if is_one_call or function.name not in self._elsewhere else [*found, UNKNOWN]

    def _injected(
        self, marker: libcst.BaseExpression | None, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        """Return what FastAPI fills a parameter with, nothing when ``marker`` does not name a dependency."""
        if not isinstance(marker, libcst.Call):
            return []
        dependency = argument(marker, 0, "dependency")
        if dependency is None or self._symbols.resolve(marker.func, scope) not in names.DEPENDENCY_MARKERS:
            return []
        found: list[Thing] = []
        for thing in self._read(dependency, scope, frames, seen):
            raws = self._symbols.definitions_of(thing.name, rebound=True) if thing.kind == "function" else []
            given = [one for raw in raws for one in self._given_by(raw, frames, seen)]
            found += given or self._called(thing, Passing(scope), frames, seen)
        return found

    def _given_by_fixture(
        self, fixture: FixtureAt | None, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        """Return what a request of a fixture gives; None is one that is not known."""
        if fixture is not None and fixture.function is not None:
            return self._given_by(fixture.function, frames, seen)
        type_ = None if fixture is None or fixture.kwik is None else self._symbols.fixture_type(fixture.kwik)
        return [UNKNOWN if type_ is None else Thing("instance", type_)]

    def _given_by(self, function: RawFunction, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        """Return what a function returns or, for a dependency or a fixture, what it yields."""
        values = function.yielded if function.is_generator else function.returned
        return [thing for value in values for thing in self._read(value, function.scope, frames, seen)]

    @override
    def _called(self, callee: Thing, passing: Passing, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        if callee == ROW:
            return [ROW]
        found = super()._called(callee, passing, frames, seen)
        call = passing.call
        if callee.kind == "outside" and call is not None and not callee.name.startswith("builtins."):
            given = [thing for arg in call.args for thing in self._read(arg.value, passing.scope, frames, set(seen))]
            return [*found, *self._given_back(given)]
        if callee == UNKNOWN and call is not None and isinstance(call.func, libcst.Attribute):
            method = call.func.attr.value
            if method in DUMPS:
                return [DATA]
            parameters = signatures.of_session(method)
            if parameters is None or method == "connection" or not signatures.fits(call, parameters):
                return found
            if method not in signatures.LOOKUPS or self._is_lookup_of_session(call, passing.scope):
                return [ROW]
        return found

    def _given_back(self, given: Iterable[Thing]) -> Iterator[Thing]:
        """Yield what a library may give back, or put in an object with the same methods and some of its own."""
        for thing in given:
            if thing.kind == "instance" and thing.name in self._symbols.classes:
                yield Thing("made", thing.name)
            elif thing.kind == "instance" and (thing.name.startswith(KWIK) or self._owner_of(thing.name) is not None):
                yield thing

    def _owner_of(self, cls: str) -> str | None:
        """Return the async class that takes the place of a session, an engine or a connection."""
        owners = {**CONVERTED_OWNERS, **OWNERS}
        return next((owner for name, owner in owners.items() if self._symbols.is_subclass(cls, name)), None)

    # -- calls of a session ------------------------------------------------------------------------------------

    def is_call_of_session(self, call: libcst.Call, method: str, scope: Scope) -> bool:
        """Tell whether the arguments of a call are those of the method of a session that becomes a coroutine."""
        parameters = signatures.of_session(method)
        if parameters is None or not signatures.fits(call, parameters):
            return False
        if method in signatures.LOOKUPS:
            self._begin()
            return self._is_lookup_of_session(call, scope)
        # SQLAlchemy takes no text where it takes a statement or an object.
        return not any(signatures.is_text(arg.value) for arg in call.args)

    def _is_lookup_of_session(self, call: libcst.Call, scope: Scope) -> bool:
        """
        Tell whether a call is ``x.get(Book, key)`` and not ``x.get(key, default)``.

        A class is what a session takes, whatever the key is, and no dictionary takes arguments by name. After anything
        else a constant is a default.
        """
        entity, key = argument(call, 0, "entity"), argument(call, 1)
        if entity is None or self._is_class(entity, scope):
            return True
        is_named = any(arg.keyword is not None for arg in call.args)
        return not signatures.is_text(entity) and (is_named or key is None or not signatures.is_default(key))

    def _is_class(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is a class: one of the project, or a name of a library that is written as one."""
        if self._symbols.reads_class(expression, scope) or self._symbols.type_of(expression, scope) == TYPE:
            return True
        return any(
            thing.kind == "class" or thing.name == TYPE or (thing.kind == "outside" and _is_class_name(thing.name))
            for thing in self._read(expression, scope, (), set())
        )

    # -- what a thing may be -----------------------------------------------------------------------------------

    def may_be_of_project(self, thing: Thing, method: str) -> bool:
        """Tell whether ``thing`` may be an object of the project or of kwik whose ``method`` is not found."""
        package, *parts = thing.name.split(".")
        if thing.kind == "unknown" or self._lacks(thing, method):
            return True
        if thing.name in self._symbols.classes:
            return self._has(thing.name, method)
        if thing.kind == "instance":
            is_found = self._symbols.find_method(thing.name, method) is not None
            return is_found or self._may_be_below(thing.name, method)
        if package in WITH_SESSIONS:
            return not ROWS.isdisjoint(parts)
        return package == "kwik" or _gives_what_it_got(package, parts)

    def may_be_session(self, thing: Thing, method: str) -> bool:
        """Tell whether ``thing`` may be a session, whose ``method`` is a coroutine after the conversion."""
        if thing.kind == "unknown":
            return thing != ROW
        if (owner := self._owner_of(thing.name)) is not None:
            return (owner, method) in self._symbols.manifest.session_methods
        if self._lacks(thing, method):
            return True
        if thing.name in self._symbols.classes:
            return self._is_open(thing.name)
        package, *parts = thing.name.split(".")
        if package in WITH_SESSIONS:
            return "session" in thing.name.rpartition(".")[2].lower() and not is_session_of_object(thing)
        return thing.kind != "instance" and _gives_what_it_got(package, parts)

    def _lacks(self, thing: Thing, method: str) -> bool:
        """Tell whether something is known not to have a method: what is called has it, and is another object."""
        if thing.kind in {"function", "lambda"}:
            return True
        if thing.kind == "made" and thing.name in self._symbols.classes:
            return False  # a library has something around it
        order = self._symbols.mro(thing.name) if thing.name in self._symbols.classes else [thing.name]
        outside = [name for name in order if name not in self._symbols.classes]
        return not self._has(thing.name, method) and all(_has_itself(name, method) is False for name in outside)

    def _is_open(self, cls: str) -> bool:
        """Tell whether an object known as a ``cls`` may have methods that its class does not show."""
        order = self._symbols.mro(cls)
        if self._symbols.is_protocol(cls) or UNKNOWN_BASE in order:
            return True
        return any(self._symbols.attribute_bindings(cls, name) for name in OF_ANY_NAME)

    def _may_be_below(self, cls: str, member: str) -> bool:
        """
        Tell whether an object annotated with a class of a library may be of another one, by a member it is asked for.

        A method that a class of Python has itself is nearly always that one, and an object is of another class when it
        has not.
        """
        if not self.is_outside(cls):
            return False
        if (has := _has_itself(cls, member)) is not None:
            return not has
        below = self._symbols.subclasses(cls)
        return cls == DESCRIPTOR or any(self._symbols.attribute_bindings(name, member) for name in below)


def _has_itself(cls: str, member: str) -> bool | None:
    """Tell whether a class of Python has a member, None for one that cannot be asked."""
    module, _, name = cls.rpartition(".")
    found = getattr(sys.modules.get(module), name, None) if module in OF_PYTHON else None
    return hasattr(found, member) if isinstance(found, type) else None


def _is_declaration(thing: Thing) -> bool:
    """Tell whether something describes an attribute, as what ``relationship`` and ``field`` make does."""
    return thing.kind == "made" and thing.name.partition(".")[0] in names.DECLARING


def _is_class_name(name: str) -> bool:
    """Tell whether the last part of a dotted name is written as a class, and not as a constant."""
    last = name.rpartition(".")[2]
    return last[:1].isupper() and not last.isupper()


def is_session_of_object(thing: Thing) -> bool:
    """Tell whether ``thing`` is the session that SQLAlchemy finds for an object."""
    holder, _, name = thing.name.rpartition(".")
    return thing.name in OBJECT_SESSION or (holder in INSPECT and name in SESSIONS_OF_STATE)


def _gives_what_it_got(package: str, parts: Sequence[str]) -> bool:
    """Tell whether what is at a path in a library is an object that others gave it, and not one of its own."""
    if not FROM_THE_APPLICATION.isdisjoint(parts) or STATE in parts[:-1]:
        return True
    path = ".".join((package, *parts))
    if package == "builtins":
        return path in GIVING or (len(parts) > 1 and f"{package}.{parts[0]}" not in PLAIN)
    # A module gives nothing, and what is written with a capital is a class, whose call makes a new object.
    return package in HOLDERS and path not in MAKING and bool(parts) and not parts[-1][:1].isupper()
