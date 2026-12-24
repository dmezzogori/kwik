"""
What the names and expressions of a project stand for: qualified names, classes and class hierarchies.

Every answer is one the source proves; what is not certain is None. Names are the dotted paths of their definitions,
whatever path imports them; names defined in functions contain ``<locals>``, as in ``__qualname__``. The definitions of
the project win over the rows of the manifest.

A name has one meaning per scope, not one per line: when it is bound several times, all its bindings must agree. A
binding to ``None`` is left out, because a call or an attribute read on None would fail anyway.

Names may depend on each other, or on themselves (``x = x.parent``). Every internal answer is therefore ``NOTHING``, a
name or None, and ``Solver`` finds the least solution. For it to be unique, a rule that gets ``NOTHING`` gives
``NOTHING``, and a rule that gets None where it had a name gives None or the same answer. The questions that cannot keep
to that are asked in a lower level, which is solved first and does not depend on the levels above it.
"""

from __future__ import annotations

import builtins
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import TYPE_CHECKING, Literal

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.arguments import argument, call_in_thread
from kwik_migrate.convert.imports import CONFTEST, is_test_module
from kwik_migrate.convert.libraries import names_given_by
from kwik_migrate.convert.scopes import (
    LOCALS,
    Assigned,
    Defined,
    Derived,
    Entered,
    Imported,
    RawClass,
    Received,
    TypeAliased,
    TypeParameter,
)
from kwik_migrate.convert.solver import NOTHING, Solver, join

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.imports import ImportRoots
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Binding, ModuleScopes, ParameterKind, RawFunction, Scope

UNKNOWN = "<unknown>"
"""Stands for a base class or a decorator that cannot be named."""

PytestRole = Literal["test", "fixture"]

TYPING = ("typing", "typing_extensions")
WRAPPERS = frozenset(
    f"{module}.{name}" for module in TYPING for name in ("Annotated", "Optional", "Final", "ClassVar", "Required")
)
"""Generic forms whose first argument is the type; for ``Optional``, besides None."""
UNIONS = frozenset(f"{module}.Union" for module in TYPING)
TYPE_ALIASES = frozenset(f"{module}.TypeAlias" for module in TYPING)
TYPE_VARS = frozenset(f"{module}.TypeVar" for module in TYPING)
TYPE_VARIABLES = TYPE_VARS | {f"{module}.{name}" for module in TYPING for name in ("ParamSpec", "TypeVarTuple")}
WITHOUT_MEMBERS = frozenset(
    {"builtins.object", "abc.ABC", *(f"{module}.{name}" for module in TYPING for name in ("Generic", "Protocol"))}
)
"""External bases that define no method or attribute an application could mean."""
NEVER_ENTERED = WITHOUT_MEMBERS | {
    "contextlib.AbstractAsyncContextManager",
    "pydantic.BaseModel",
    "pydantic.main.BaseModel",
}
"""Those that no plain ``with`` can enter."""
ENTER, ENTER_ASYNC = "__enter__", "__aenter__"

PROTOCOLS = frozenset(f"{module}.Protocol" for module in TYPING)
SELF = "typing.Self"
SELF_TYPES = frozenset(f"{module}.Self" for module in TYPING)
OVERLOADS = frozenset(f"{module}.overload" for module in TYPING)
MARKS = "pytest.mark."
TRANSPARENT_DECORATORS = frozenset(
    {
        "builtins.staticmethod",
        "builtins.classmethod",
        "abc.abstractmethod",
        "functools.wraps",
        *(f"{module}.{name}" for module in TYPING for name in ("final", "override")),
    }
)
"""Decorators after which a call still runs the function itself and gives its result."""
PROPERTIES = frozenset({"builtins.property", "functools.cached_property"})
ITERATORS = ("Iterator", "Generator")
YIELDED_TYPES = {
    "contextlib.contextmanager": frozenset(f"{m}.{name}" for m in ("typing", "collections.abc") for name in ITERATORS),
    "contextlib.asynccontextmanager": frozenset(
        f"{m}.Async{name}" for m in ("typing", "collections.abc") for name in ITERATORS
    ),
}
"""For each decorator that makes a context manager, the generic types whose first argument is what ``with`` binds."""
ITEM_TYPES = frozenset().union(*YIELDED_TYPES.values()) | {
    f"{module}.{name}" for module in ("typing", "collections.abc") for name in ("Iterable", "AsyncIterable")
}
"""The generic types that say what a generator yields, by their first argument."""
CONTAINER_MODULES = frozenset({"builtins", "collections", *TYPING})
MAPPING_TYPES = frozenset({"dict", "defaultdict", "ordereddict", "mapping", "mutablemapping"})
CONTAINER_TYPES = MAPPING_TYPES | {
    *("list", "tuple", "set", "frozenset", "deque", "sequence", "mutablesequence", "collection", "abstractset"),
    *("mutableset", "iterable", "iterator", "valuesview"),
}
"""The last part, in lower case, of the names of the generic types whose arguments are those of their items."""
MAKERS = frozenset({names.SESSIONMAKER, names.ASYNC_SESSIONMAKER})
"""The classes whose objects make sessions when they are called."""
FIRST_ITEM = frozenset({"builtins.next", "builtins.anext"})

PLUGIN = 3
"""How far the fixtures of a plugin are from any code: farther than those of a class, a module or a conftest."""
FIXTURE_DECORATORS = frozenset({"pytest.fixture", "pytest_asyncio.fixture"})
NAMES, TYPES, EVERYTHING = range(3)
"""
The levels: names alone, for the bases of classes; then types too, for the decorators that mark fixtures and the
application whose state is read; then the types of the parameters filled by fixtures and of the application's session
factory.
"""

MANAGER, ASYNC_MANAGER = YIELDED_TYPES
ENTERED_AS_ITSELF = (
    *(names.SESSION, names.ASYNC_SESSION, names.CONNECTION, names.ASYNC_CONNECTION),
    names.KWIK_CLIENT,
)
"""The classes outside the project whose objects ``with`` or ``async with`` gives as they are."""

LOCAL = "<local>"
"""Starts the name a local variable has while definitions are solved; the public methods return None for it."""

ANY_FIXTURE = "*"
"""Stands for a fixture whose name is not a literal: it may have any name."""
KWIK = "kwik."
PYTEST_PLUGINS = "pytest_plugins"
USE_FIXTURES = "pytest.mark.usefixtures"
TEST_MARKS = "pytestmark"
"""The variable of a module or class with the marks of its tests."""
UNITTEST = "TestCase"
"""How the names of the classes of ``unittest`` end, and of those that other libraries derive from them."""
AWAITING = "IsolatedAsyncioTestCase"
"""The one that awaits its tests."""
PARAMETRIZE = "pytest.mark.parametrize"
INDIRECT = 2
"""The position of the argument of that mark which names the parameters that fixtures fill."""
MAX_CONSTANTS = 5
"""How many constants are followed that each have the value of the next."""
PATCHES = {"unittest.mock.patch": 1, "unittest.mock.patch.object": 2}
"""Decorators that pass a mock as the first free argument, with the position of the argument that prevents it."""

_Written = tuple[libcst.BaseExpression, "Scope"]
"""An expression, with the scope that evaluates it."""


@dataclass(frozen=True)
class Parameter:
    """
    A parameter of a function.

    ``annotation`` is the qualified name in the annotation, without ``Annotated``, ``| None`` or a subscript; ``type``
    is the class of the value: project aliases are followed, and in a test or fixture a parameter named like a fixture
    of kwik has the type of that ``fixture``. Both are None when unknown.
    """

    name: str
    kind: ParameterKind
    annotation: str | None
    type: str | None
    has_default: bool
    fixture: str | None = None


@dataclass(frozen=True)
class HidingStar:
    """
    ``from library import *`` in ``module``, of a library of which it is not known what it gives.

    ``hidden`` has the names that may be another thing below it, by the module that imports or defines them.
    """

    module: str
    library: str
    hidden: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True)
class FixtureAt:
    """
    A fixture where pytest finds it: in the class or module that defines it, or in a module that imports it.

    ``attribute`` is what it is called there, and ``function`` is None when it is not known, and for a fixture of kwik,
    whose name in the API table is ``kwik``. It is not ``is_certain`` in a module that nothing is known to load as a
    plugin. ``is_autouse`` tells that pytest runs it without a request. ``node`` is what makes it: its function, or the
    value of an assignment.
    """

    name: str
    attribute: str
    function: RawFunction | None
    place: Scope
    kwik: str | None = None
    is_certain: bool = True
    is_autouse: bool = False
    node: libcst.CSTNode | None = field(default=None, compare=False)
    keywords: Mapping[str, libcst.BaseExpression] = field(default_factory=dict, compare=False)
    """What ``pytest.fixture`` is given, but for the function."""


@dataclass(frozen=True)
class _Made:
    """What makes a fixture: its function or its name in kwik, and the keywords that ``pytest.fixture`` is given."""

    function: RawFunction | None
    given: Mapping[str, libcst.BaseExpression]
    kwik: str | None = None
    node: libcst.CSTNode | None = None


def is_none(node: libcst.CSTNode | None) -> bool:
    """Tell whether an expression is the literal None."""
    return isinstance(node, libcst.Name) and node.value == "None"


def without_subscript(node: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return ``name`` for ``name[...]``, and any other expression unchanged."""
    return node.value if isinstance(node, libcst.Subscript) else node


def _elements(node: libcst.Subscript) -> list[libcst.BaseExpression]:
    return [item.slice.value for item in node.slice if isinstance(item.slice, libcst.Index)]


def _string(node: libcst.BaseExpression) -> str | None:
    if isinstance(node, libcst.SimpleString) and isinstance(text := node.evaluated_value, str):
        return text
    return None


def _strings(node: libcst.BaseExpression | None) -> list[str] | None:
    """Return the strings of a literal list or tuple of strings, else None."""
    if not isinstance(node, libcst.List | libcst.Tuple):
        return None
    texts = [_string(element.value) for element in node.elements]
    return None if None in texts else [text for text in texts if text is not None]


def is_container(name: str) -> bool:
    """Tell whether a generic type, by its name, is one whose arguments are those of its items."""
    return name.partition(".")[0] in CONTAINER_MODULES and name.rpartition(".")[2].lower() in CONTAINER_TYPES


def parametrized_names(call: libcst.Call) -> list[str] | None:
    """Return the parameters that a call of ``pytest.mark.parametrize`` gives values, None when it does not say."""
    given = argument(call, 0, "argnames")
    text = None if given is None else _string(given)
    return _strings(given) if text is None else [name.strip() for name in text.split(",")]


def _merge(sequences: list[list[str]]) -> list[str] | None:
    """Merge the orders of the bases as Python linearizes them, or return None when no order is consistent."""
    merged: list[str] = []
    while sequences := [s for s in sequences if s]:
        tails = {name for s in sequences for name in s[1:]}
        head = next((s[0] for s in sequences if s[0] not in tails), None)
        if head is None:
            return None
        merged.append(head)
        sequences = [s[1:] if s[0] == head else s for s in sequences]
    return merged


def _certain_prefix(merged: Sequence[str], sequences: Sequence[Sequence[str]], is_open: Callable[[str], bool]) -> int:
    """Return how many classes of ``merged`` come before every class that ``is_open``, by the order of ``sequences``."""
    certain = set(merged)
    for unknown in filter(is_open, merged):
        before = {unknown}
        size = 0
        while size != len(before):
            size = len(before)
            for sequence in sequences:
                last = max((place for place, name in enumerate(sequence) if name in before), default=0)
                before.update(sequence[:last])
        certain &= before - {unknown}
    return next((place for place, name in enumerate(merged) if name not in certain), len(merged))


def is_unknown(name: str) -> bool:
    """Tell whether a base class stands for one that cannot be named."""
    return name.startswith(UNKNOWN)


def is_annotated(binding: Binding) -> bool:
    """Tell whether a binding declares the type of its name."""
    return isinstance(binding, Assigned) and binding.annotation is not None


def is_accessor(node: libcst.FunctionDef | libcst.ClassDef) -> bool:
    """Tell whether a definition adds to the property of its name."""
    return any(
        isinstance(d.decorator, libcst.Attribute)
        and isinstance(d.decorator.value, libcst.Name)
        and d.decorator.value.value == node.name.value
        and d.decorator.attr.value in {"setter", "deleter", "getter"}
        for d in node.decorators
    )


def is_declaration(binding: Binding) -> bool:
    """Tell whether a binding only declares its name, without a value."""
    return isinstance(binding, Assigned) and binding.value is None


def binds_none(binding: Binding) -> bool:
    """Tell whether a binding is ``name = None``."""
    return isinstance(binding, Assigned) and binding.annotation is None and is_none(binding.value)


class Inference:
    """
    The meaning of any name or expression, given the scope that evaluates it.

    The scope is ``module_scopes[module]``, or the ``scope`` of a function or class.
    """

    def __init__(
        self, collected: Mapping[str, ModuleScopes], manifest: Manifest, imports: ImportRoots | None = None
    ) -> None:
        """Answer for the scopes of the modules of a project; ``imports`` locates the plugins that tests name."""
        self.manifest = manifest
        self._imports = imports
        self.module_scopes: dict[str, Scope] = {name: module.scope for name, module in collected.items()}
        self._packages = {name[:i] for name in collected for i, char in enumerate(name) if char == "."} - set(collected)
        self._raw_functions = {
            function.name: function for module in collected.values() for function in module.functions
        }
        self.raw_functions = {
            function.scope: function for module in collected.values() for function in module.functions
        }
        """The function of each function scope."""
        self._definitions_of: dict[str, list[RawFunction]] = {}
        for function in (function for module in collected.values() for function in module.functions):
            self._definitions_of.setdefault(function.name, []).append(function)
        self._raw_classes: dict[str, RawClass] = {}
        self._ambiguous: set[str] = set()
        """Classes defined more than once: which definition a name means is not known."""
        for cls in (cls for module in collected.values() for cls in module.classes):
            if cls.name in self._raw_classes:
                self._ambiguous.add(cls.name)
            self._raw_classes[cls.name] = cls
        self._variables: dict[str, tuple[Scope, str]] = {
            f"{scope.name}.{name}": (scope, name)
            for scope in (*self.module_scopes.values(), *(cls.scope for cls in self._raw_classes.values()))
            for name in scope.bindings
        }
        self._class_aliases = {name: cls for name, cls in names.CLASS_ALIASES.items() if name in manifest.symbols}
        self._manifest_modules: dict[str, set[str]] = {}
        for path, symbol in manifest.symbols.items():
            module, _, name = path.rpartition(".")
            if symbol.kind != "method" and not name.startswith("_"):
                self._manifest_modules.setdefault(module, set()).add(name)

        self._collected = collected
        self._threaded: dict[tuple[libcst.Call, Scope], libcst.Call | None] = {}
        self._level = EVERYTHING
        self._solvers = {level: Solver(NOTHING, join) for level in (NAMES, TYPES, EVERYTHING)}
        self._definitions = {level: Solver(NOTHING, join) for level in (NAMES, TYPES, EVERYTHING)}
        self._orders: dict[str, list[str]] = {}
        self._ancestors_of: dict[str, dict[str, None]] = {}
        self._derived: dict[str, list[str]] | None = None
        self._named_subclasses: dict[str, list[str]] | None = None
        self._bases_of: dict[str, tuple[str, ...]] = {}
        self._markers: dict[RawFunction, frozenset[str]] = {}
        self._given: dict[RawFunction, frozenset[str]] = {}
        self._fixtures: dict[str, list[FixtureAt]] | None = None
        self._places: dict[RawFunction, list[Scope]] = {}
        self._by_hand: set[RawFunction] = set()
        """The functions that are given to ``pytest.fixture`` in an assignment, and not under it."""
        self._from_place: dict[tuple[str, Scope, RawFunction | None], list[FixtureAt | None]] = {}
        self._run_places: dict[RawFunction, dict[Scope, None]] | None = None
        self._star_names: dict[str, frozenset[str]] = {}
        self._exported: dict[tuple[str | None, str], frozenset[str]] = {}
        self._open: dict[str | None, bool] = {}
        self._parsed: dict[str, libcst.BaseExpression | None] = {}

    # -- the questions -----------------------------------------------------------------------------------------

    def lookup(self, name: str, scope: Scope) -> str | None:
        """Return the qualified name ``name`` stands for in ``scope``; None for a local variable."""
        return self._lookup(name, scope) or self._defined_as(libcst.Name(name), scope) or None

    def resolve(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """
        Return the qualified name of a dotted expression evaluated in ``scope``.

        A method is named in the class that defines it, whether it is reached from the class, an instance or a typed
        attribute. When no known class defines it, the name is ``<class>.<attribute>`` for a value whose class is known
        (``fastapi.APIRouter.get``), else ``<name>.<attribute>`` for a receiver that has a name. Such a name is never
        that of a definition of the project.
        """
        found = self._path(expression, scope) or self._defined_as(expression, scope)
        if found or not isinstance(expression, libcst.Attribute):
            return found or None
        receiver = self.type_of(expression.value, scope) or self.resolve(expression.value, scope)
        if receiver is None or self._is_plain_module(receiver):
            return None
        name = f"{receiver}.{expression.attr.value}"
        return None if name in self._raw_functions or name in self._raw_classes else name

    def type_of(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of the value of ``expression`` evaluated in ``scope``."""
        return self._type(expression, scope) or None

    def instance_type(self, name: str) -> str | None:
        """Return the class of the module-level instance ``name``, of the project or of the manifest."""
        return self._instance_type(name) or None

    def canonical(self, name: str) -> str:
        """Return the one name used here for a name outside the project."""
        symbol = self.manifest.symbols.get(name)
        return names.SPELLINGS.get(name, name) if symbol is None else symbol.name

    def own_name(self, path: str) -> str:
        """Return the name used here for one that code or a text may have in another form: see ``ImportRoots``."""
        return path if self._imports is None else self._imports.own_name(path)

    def name_in_setting(self, name: str) -> str:
        """Return the same for a name in the settings, which also has the form ``module:function``."""
        return name if self._imports is None else self._imports.own_name(name, is_setting=True)

    def mro(self, cls: str) -> list[str]:
        """
        Return the method resolution order of a class.

        It holds the classes of the project and of the manifest, and the external bases they name. ``UNKNOWN`` stands
        for a base that cannot be named, wherever it may come: only the classes before the first one are certain to be
        in their place. When the bases have no order, it follows the class itself.
        """
        return [UNKNOWN if is_unknown(name) else name for name in self._order(cls)]

    def is_subclass(self, cls: str, base: str) -> bool:
        """Return whether ``cls`` is known to be ``base`` or to derive from it, whatever its resolution order is."""
        return base == cls or base in self._ancestors(cls)

    def find_method(self, cls: str, name: str, *, after: str | None = None) -> str | None:
        """
        Return the qualified name of the method (or nested class) ``name`` of ``cls``, in the class that defines it.

        With ``after``, start after that class of the order, as ``super()`` does. None when no class is known to define
        it, or when a class whose members are not known comes first.
        """
        return self._method(cls, name, after=after) or None

    def _method(self, cls: str, name: str, *, after: str | None = None) -> str | None:
        order = [cls] if self._level == NAMES else self._order(cls)
        if after is not None:
            order = order[order.index(after) + 1 :] if after in order else []

        def in_project(raw: RawClass) -> str | None:
            found = None if name in raw.writes else self._name_in(raw.scope, name)
            return None if found and self._variable(found) is not None else found

        is_listed = not name.startswith("_")
        return self._search(
            order, name, in_project, lambda current: self._manifest_method(current, name), is_listed=is_listed
        )

    def annotated_type(self, annotation: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class an annotation names."""
        return self._annotated(annotation, scope) or None

    def classes_in(self, annotation: libcst.BaseExpression, scope: Scope) -> frozenset[str]:
        """
        Return the names of the classes that are written in an annotation, such as those in ``list[Session] | None``.

        Aliases are not followed, and the metadata of ``Annotated`` does not count.
        """
        found: set[str] = set()
        pending: list[libcst.BaseExpression | None] = [annotation]
        while pending:
            match current := pending.pop():
                case libcst.SimpleString():
                    pending.append(self.parse(current))
                case libcst.BinaryOperation(left=left, right=right):
                    pending += [left, right]
                case libcst.Subscript(value=form):
                    name = self.resolve(form, scope) or ""
                    pending += [form, *_elements(current)[: 1 if name.endswith(".Annotated") else None]]
                case libcst.Name() | libcst.Attribute():
                    found.add(self.canonical(self.resolve(current, scope) or ""))
        return frozenset(found)

    def annotated_items(
        self,
        annotation: libcst.BaseExpression,
        scope: Scope,
        *,
        is_form: Callable[[str], bool] = is_container,
        classes: list[tuple[libcst.BaseExpression, Scope]] | None = None,
    ) -> tuple[list[tuple[libcst.BaseExpression, Scope]], bool]:
        """
        Return the annotations of the items when one is that of a container, also through an alias; else none.

        The second value tells whether they are those of the items of a tuple, each in its place. ``is_form`` tells
        which generic types count, by their names. What names a class beside them is added to ``classes``.
        """
        found: list[tuple[libcst.BaseExpression, Scope]] = []
        is_fixed = True
        pending: list[tuple[libcst.BaseExpression | None, Scope]] = [(annotation, scope)]
        seen: set[str] = set()
        while pending:
            current, at = pending.pop()
            match current:
                case libcst.SimpleString():
                    pending.append((self.parse(current), at))
                case libcst.BinaryOperation(left=left, right=right):
                    pending += [(right, at), (left, at)]
                case libcst.Subscript(value=form):
                    name, elements = self.resolve(form, at) or "", _elements(current)
                    kind = name.rpartition(".")[2].lower()
                    if name in WRAPPERS or name in UNIONS:
                        pending += [(element, at) for element in elements[: None if name in UNIONS else 1]]
                    elif is_form(name):
                        is_open = any(isinstance(element, libcst.Ellipsis) for element in elements)
                        is_fixed = kind == "tuple" and not is_open and not found
                        given = elements[1:] if kind in MAPPING_TYPES else elements
                        found += [(element, at) for element in given if not isinstance(element, libcst.Ellipsis)]
                case libcst.Name() | libcst.Attribute():
                    name = self.resolve(current, at) or ""
                    bindings = [] if name in seen else self.variable_bindings(name)
                    seen.add(name)
                    pending += [(b.value, b.scope) for b in bindings if isinstance(b, Assigned | TypeAliased)]
                    if classes is not None and not bindings:
                        classes.append((current, at))
        return found, is_fixed

    def annotated_given(
        self, annotation: libcst.BaseExpression, scope: Scope
    ) -> tuple[tuple[libcst.BaseExpression, Scope] | None, list[tuple[libcst.BaseExpression, Scope]]]:
        """
        Return the annotation of what a plain ``with`` gives when one is that of a context manager, else None.

        The second value has the classes that the object may be of instead.
        """
        classes: list[tuple[libcst.BaseExpression, Scope]] = []
        is_form = names.CONTEXT_MANAGER_TYPES.__contains__
        found, _ = self.annotated_items(annotation, scope, is_form=is_form, classes=classes)
        return found[0] if found else None, classes

    def annotated_result(self, function: RawFunction) -> str | None:
        """Return the class in the return annotation of a function, or in the iterator that a generator gives."""
        if function.node.returns is None:
            return None
        annotation = function.node.returns.annotation
        if function.is_generator:
            return self._yielded(annotation, function, ITEM_TYPES) or None
        return self._annotated(annotation, function.outer) or None

    def yielded_by(self, annotation: libcst.BaseExpression) -> libcst.BaseExpression:
        """Return the annotation of the items of an iterator or generator, from that of the function that gives it."""
        parsed = self.parse(annotation) if isinstance(annotation, libcst.SimpleString) else annotation
        elements = _elements(parsed) if isinstance(parsed, libcst.Subscript) else []
        return elements[0] if elements else annotation

    def attribute_type(self, cls: str, name: str) -> str | None:
        """Return the class of the attribute ``name`` of the instances of ``cls``."""
        return self._attribute_type(cls, name) or None

    def is_app_session_factory(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is the session factory that kwik keeps in the state of an application."""
        return isinstance(expression, libcst.Attribute) and self._is_app_session_factory(expression, scope)

    def is_protocol(self, cls: str) -> bool:
        """Tell whether a class of the project is itself a protocol, not only one that names a protocol as a base."""
        return not PROTOCOLS.isdisjoint(self._bases(cls))

    def definitions_of(self, name: str, *, rebound: bool = False) -> Sequence[RawFunction]:
        """
        Return the definitions a function of the project has, without overloads and the accessors of a property.

        There are none when the name is also bound to something else, as in ``load = retry(load)``, unless ``rebound``
        asks for them.
        """
        if not rebound and self._variable(name) is not None:
            return []
        return [
            raw
            for raw in self._definitions_of.get(name, [])
            if OVERLOADS.isdisjoint(self._decorated(raw)) and not is_accessor(raw.node)
        ]

    def calls_below(self, function: RawFunction) -> Iterator[tuple[libcst.Call, Scope]]:
        """Yield the calls in the body of a function, also those in the functions defined in it, with their scopes."""
        prefix = f"{function.name}.{LOCALS}."
        for raw in (function, *(raw for raw in self.raw_functions.values() if raw.name.startswith(prefix))):
            yield from ((call, raw.scope) for call in raw.calls)

    def variable_bindings(self, name: str | None) -> Sequence[Binding]:
        """Return the bindings of a module or class variable of the project, none for any other name."""
        variable = self._variable(name or "")
        return [] if variable is None else variable[0].bindings[variable[1]]

    def added_to(self, name: str) -> Sequence[Derived]:
        """Return what code anywhere adds to the container that a module or class variable of the project stands for."""
        return self._added.get(name, ())

    @cached_property
    def _added(self) -> dict[str, list[Derived]]:
        found: dict[str, list[Derived]] = {}
        classes = (cls.scope for cls in self._raw_classes.values())
        for scope in (*self.module_scopes.values(), *classes, *self.raw_functions):
            for name, added in scope.added.items():
                if (target := self.lookup(name, scope)) is not None:  # no variable of a function
                    found.setdefault(target, []).extend(added)
        return found

    def bindings_of(self, name: str, scope: Scope) -> tuple[Scope, Sequence[Binding]] | None:
        """Return the scope whose binding of ``name`` the code of ``scope`` sees, with its bindings of the name."""
        binder = None if name in scope.inner_names else self._binder(name, scope)
        return None if binder is None else (binder, binder.bindings.get(name, []))

    def attribute_bindings(self, cls: str, name: str, *, after: str | None = None) -> Sequence[tuple[Binding, bool]]:
        """
        Return what may give the attribute ``name`` of the objects of exactly ``cls`` its value, from all its classes.

        These are the declarations, the first value in a class body and every assignment in a method. The flag tells
        whether each is certain to count: not when a class whose members are not known comes first. With ``after``, the
        search starts after that class of the order, as for ``super()``.
        """
        order = self._order(cls)
        if after is not None:
            order = order[order.index(after) + 1 :] if after in order else self._order(after)[1:]
        found: list[tuple[Binding, bool]] = []
        is_certain, has_value = True, False
        for current in order:
            raw = self._raw_classes.get(current)
            is_certain = is_certain and (current in WITHOUT_MEMBERS if raw is None else current not in self._ambiguous)
            if raw is None:
                continue
            in_body = raw.scope.bindings.get(name, [])
            values = [binding for binding in in_body if not is_declaration(binding)]
            chosen = in_body if not has_value else [binding for binding in in_body if is_declaration(binding)]
            has_value = has_value or bool(values)
            found += [(binding, is_certain) for binding in (*chosen, *raw.writes.get(name, []))]
        return found

    def written_attributes(self, cls: str) -> list[str]:
        """Return the attributes that the methods of a class of the project and of its bases assign."""
        raws = [self._raw_classes[name] for name in self._order(cls) if name in self._raw_classes]
        return list(dict.fromkeys(name for raw in raws for name in raw.writes))

    def defined_names(self, cls: str) -> list[str]:
        """Return the names of the methods and nested classes of a class of the project and of its bases."""
        raws = [self._raw_classes[name] for name in self._order(cls) if name in self._raw_classes]
        return list(
            dict.fromkeys(
                name
                for raw in raws
                for name, bindings in raw.scope.bindings.items()
                if any(isinstance(binding, Defined) for binding in bindings)
            )
        )

    def declared_fields(self, cls: str) -> list[str]:
        """Return the attributes annotated in the bodies of a class of the project and of its bases, bases first."""
        raws = [self._raw_classes[name] for name in reversed(self._order(cls)) if name in self._raw_classes]
        return list(
            dict.fromkeys(
                name
                for raw in raws
                for name, bindings in raw.scope.bindings.items()
                if any(map(is_annotated, bindings))
            )
        )

    def may_take_fields(self, cls: str) -> bool:
        """Tell whether what is declared in the body of a class may be given to its constructor, as for a dataclass."""
        return any(
            current not in WITHOUT_MEMBERS if raw is None else bool(raw.node.decorators)
            for current in self._order(cls)
            for raw in [self._raw_classes.get(current)]
        )

    def family(self, cls: str) -> Sequence[str]:
        """Return the classes an object known as a ``cls`` may be of: also what derives from a class of the project."""
        if cls not in self._raw_classes:
            return (cls,)
        if self._derived is None:
            self._derived = {}
            for name in self._raw_classes:
                # A base whose name is bound again cannot be named, but may still be that class.
                for base in dict.fromkeys((*self._ancestors(name), *self._order_behind(name, set()))):
                    if base != name:
                        self._derived.setdefault(base, []).append(name)
        return (cls, *self._derived.get(cls, ()))

    def classes_read(self, node: libcst.BaseExpression, scope: Scope) -> tuple[Sequence[str], str | None]:
        """
        Return the classes of the project ``node`` may stand for, none for an instance.

        ``cls``, ``type(self)`` and ``super()`` may be those of a subclass. The second value is the class of their order
        after which ``super()`` looks.
        """
        read = self._class_read(node, scope)
        if not read:
            return (), None
        cls, after = read
        is_name = isinstance(node, libcst.Attribute) and node.attr.value != "__class__"
        if isinstance(node, libcst.Name):
            _, bindings = self.possible_bindings(node.value, scope)
            is_name = not any(
                isinstance(binding, Received) or (isinstance(binding, Assigned) and binding.scope.kind == "function")
                for binding in bindings
            )
        return ((cls,) if is_name else self.family(cls)), after

    def reads_class(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether ``node`` stands for a class of the project and not for an instance."""
        return bool(self._class_read(node, scope))

    def definitions_behind(self, expression: libcst.BaseExpression, scope: Scope) -> Sequence[RawFunction]:
        """
        Return the functions of the project that a callee may lead to, also when it is not proven to be one.

        It is for what follows calls without relying on their target: a function whose name is bound again (``go =
        retry(go)``) or a method of a class whose name is (``Shelf = register(Shelf)``) counts, although ``resolve``
        may give no name for it.
        """
        name = self.resolve(expression, scope)
        if name is not None and (found := self.definitions_of(name, rebound=True)):
            return found
        if isinstance(expression, libcst.Attribute):
            classes = self._classes_behind(expression.value, scope)
            paths = [f"{owner}.{expression.attr.value}" for owner in classes]
            return next((found for path in paths if (found := self.definitions_of(path, rebound=True))), [])
        return [
            raw for path in self._defined_behind(expression, scope) for raw in self.definitions_of(path, rebound=True)
        ]

    def classes_named(self, expression: libcst.BaseExpression, scope: Scope) -> list[str]:
        """Return the classes of the project a name may stand for, also when it is bound again to something else."""
        found = (self.resolve(expression, scope) or "", *self._defined_behind(expression, scope))
        return [name for name in dict.fromkeys(found) if name in self._raw_classes]

    def order_behind(self, cls: str) -> list[str]:
        """Return the order of a class, with the classes that a base whose name is bound again may be."""
        return self._order_behind(cls, set())

    def _defined_behind(self, expression: libcst.BaseExpression, scope: Scope) -> list[str]:
        """Return the definitions a name may be bound to."""
        if not isinstance(expression, libcst.Name):
            return []
        _, bindings = self.possible_bindings(expression.value, scope)
        found = [binding.name for binding in bindings if isinstance(binding, Defined)]
        imported = [f"{b.path}.{b.name}" for b in bindings if isinstance(b, Imported) and b.name is not None]
        return [*found, *(name for name in imported if self._is_defined(name))]

    def _classes_behind(
        self, expression: libcst.BaseExpression, scope: Scope, seen: set[object] | None = None
    ) -> list[str]:
        """
        Return the classes, in their order, whose instance or name an expression may be.

        A name or an attribute leads to what it is bound to, and a parameter to its annotation: a class whose name is
        bound again gives no type. ``seen`` holds what is being followed.
        """
        seen = set() if seen is None else seen
        if (cls := self.super_class(expression, scope)) is not None:
            return self._order_behind(cls, seen)[1:]
        if (type_ := self.type_of(expression, scope)) is not None:
            return self._order_behind(type_, seen)
        called = without_subscript(expression.func if isinstance(expression, libcst.Call) else expression)
        for name in (self.resolve(called, scope) or "", *self._defined_behind(called, scope)):
            if name in self._raw_classes:
                return self._order_behind(name, seen)
        sources = [
            source for binding in self._bindings_behind(expression, scope, seen) for source in self._read_by(binding)
        ]
        return next((found for source in sources if (found := self._classes_behind(*source, seen))), [])

    def _bindings_behind(self, expression: libcst.BaseExpression, scope: Scope, seen: set[object]) -> list[Binding]:
        """Return what a name or attribute may be bound to, without the bindings already ``seen``."""
        bindings: Sequence[Binding] = []
        if isinstance(expression, libcst.Name):
            _, bindings = self.possible_bindings(expression.value, scope)
        elif isinstance(expression, libcst.Attribute) and (holder := self.type_of(expression.value, scope)):
            bindings = [binding for binding, _ in self.attribute_bindings(holder, expression.attr.value)]
        variables = self.variable_bindings(self.resolve(expression, scope))
        found = [binding for binding in dict.fromkeys((*bindings, *variables)) if binding not in seen]
        seen.update(found)
        return found

    def _read_by(self, binding: Binding) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return the value a binding gives to a name, and the names in its annotation."""
        found: list[tuple[libcst.BaseExpression, Scope]] = []
        pending: list[libcst.BaseExpression | None] = []
        match binding:
            case Assigned(value=value, scope=scope, annotation=annotation):
                pending = [annotation]
                if value is not None:
                    found.append((value, scope))
            case Received(function=function, position=position):
                scope, annotated = function.outer, function.parameters[position][1].annotation
                pending = [None if annotated is None else annotated.annotation]
            case _:
                return []
        while pending:
            match current := pending.pop():
                case libcst.SimpleString():
                    pending.append(self.parse(current))
                case libcst.BinaryOperation(left=left, right=right):
                    pending += [right, left]
                case libcst.Subscript():
                    pending += _elements(current)
                case libcst.Name() | libcst.Attribute():
                    found.append((current, scope))
        return found

    def _order_behind(self, cls: str, seen: set[object]) -> list[str]:
        """Return the order of a class, with the classes a base that cannot be named may be in its place."""
        if cls in seen:
            return []
        seen.add(cls)
        found: list[str] = []
        for name in self._order(cls):
            owner, _, position = name.removeprefix(UNKNOWN).rpartition(":")
            if not is_unknown(name):
                found.append(name)
            elif owner in self._raw_classes:
                raw = self._raw_classes[owner]
                found += self._classes_behind(raw.node.bases[int(position)].value, raw.outer, seen)
        return list(dict.fromkeys(found))

    def annotation_metadata(
        self, node: libcst.BaseExpression, scope: Scope
    ) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return the arguments of ``Annotated`` after the type, also through the aliases an annotation names."""
        found: list[tuple[libcst.BaseExpression, Scope]] = []
        seen: set[str] = set()
        pending: list[tuple[libcst.BaseExpression | None, Scope]] = [(node, scope)]
        while pending:
            current, at = pending.pop()
            match current:
                case libcst.SimpleString():
                    pending.append((self.parse(current), at))
                case libcst.BinaryOperation(left=left, right=right):
                    pending += [(left, at), (right, at)]
                case libcst.Subscript(value=form):
                    arguments = _elements(current)
                    if arguments and (self.resolve(form, at) or "").endswith(".Annotated"):
                        found += [(argument, at) for argument in arguments[1:]]
                        pending.append((arguments[0], at))
                    else:
                        pending += [(argument, at) for argument in arguments]
                case libcst.Name() | libcst.Attribute():
                    name = self.resolve(current, at) or ""
                    if name not in seen:
                        seen.add(name)
                        pending += [
                            (binding.value, binding.scope)
                            for binding in self.variable_bindings(name)
                            if isinstance(binding, Assigned | TypeAliased)
                        ]
        return found

    def possible_bindings(self, name: str, scope: Scope) -> tuple[Scope | None, Sequence[Binding]]:
        """
        Return the scope that binds ``name`` for the code of ``scope`` and everything the name may be bound to there.

        Unlike ``bindings_of``, it also answers for the variable of a comprehension, which may be that or a name of the
        scope.
        """
        binder = self._binder(name, scope)
        bindings = [] if binder is None else binder.bindings.get(name, [])
        return binder, [*scope.inner_bindings.get(name, []), *bindings]

    def _attribute_type(self, cls: str, name: str) -> str | None:
        found = self._search(
            self._order(cls),
            name,
            lambda raw: self._own_attribute(raw, name),
            lambda current: names.ATTRIBUTE_TYPES.get((current, name)),
        )
        return cls if found in SELF_TYPES else found

    def _search(
        self,
        order: Sequence[str],
        name: str,
        in_project: Callable[[RawClass], str | None],
        in_manifest: Callable[[str], str | None],
        *,
        is_listed: bool = False,
    ) -> str | None:
        """
        Return what the first class of ``order`` that has ``name`` gives for it.

        A kwik class without a row for ``name`` may still define it: after one, only kwik classes are searched, unless
        the name ``is_listed``, as the public methods are. The search stops at any other class whose members are not
        known.
        """
        passed_kwik = False
        for current in order:
            raw = self._raw_classes.get(current)
            if current in self._ambiguous or (raw is not None and passed_kwik and not is_listed):
                return None
            if raw is not None:
                if name in raw.scope.bindings or name in raw.writes:
                    return in_project(raw)
            elif current not in WITHOUT_MEMBERS:
                if found := in_manifest(current):
                    return found
                if not self._is_manifest_class(current):
                    return None
                passed_kwik = True
        return None

    # -- evaluation --------------------------------------------------------------------------------------------

    def _solve(self, question: tuple[object, ...], compute: Callable[[], str | None]) -> str | None:
        return self._solvers[self._level].solve(question, compute)

    def _at[T](self, level: int, ask: Callable[[], T]) -> T:
        """Ask a question in a lower level."""
        current, self._level = self._level, level
        try:
            return ask()
        finally:
            self._level = current

    # Modules and the kinds of names.

    def _is_module(self, name: str) -> bool:
        return name in self.module_scopes or name in self._packages

    def _is_plain_module(self, name: str) -> bool:
        """Tell whether ``name`` can only be a module: a package may define a variable of the name of a submodule."""
        return self._is_module(name) and not self._is_defined(name)

    def _is_defined(self, name: str) -> bool:
        """Tell whether ``name`` is a function, class or variable of the project."""
        return name in self._raw_functions or name in self._raw_classes or self._variable(name) is not None

    def _variable(self, name: str) -> tuple[Scope, str] | None:
        """Return the scope and name of a module or class variable of the project, None for any other name."""
        found = self._variables.get(name)
        if found is None or all(isinstance(b, Imported | Defined) for b in found[0].bindings[found[1]]):
            return None
        return found

    def _instance_type(self, name: str) -> str | None:
        variable = self._variable(name)
        if variable is not None:
            return self._type_in(*variable)
        cls = None if self._is_defined(name) else self.manifest.class_of_instance(name)
        return None if cls is None else self.canonical(cls)

    def _is_manifest_class(self, name: str) -> bool:
        symbol = self.manifest.symbols.get(name)
        return name in self._class_aliases or (symbol is not None and symbol.kind == "class")

    def _is_class(self, name: str) -> bool:
        return name in self._raw_classes or name in names.EXTERNAL_CLASSES or self._is_manifest_class(name)

    # Star imports.

    def names_from_stars(self, scope: Scope) -> frozenset[str]:
        """Return the names that the star imports of a module are known to give it."""
        if not scope.stars:
            return frozenset()
        if scope.name not in self._star_names:
            self._star_names[scope.name] = frozenset(
                name for path, _ in scope.stars for name in self._exports(path, scope.name)
            )
        return self._star_names[scope.name]

    def listed(self, scope: Scope) -> set[str] | None:
        """Return the names of a literal ``__all__``, else None."""
        declared = scope.bindings.get("__all__", [])
        if len(declared) != 1 or not isinstance(declared[0], Assigned):
            return None
        listed = _strings(declared[0].value)
        return None if listed is None else set(listed)

    def _exports(self, path: str | None, importer: str) -> frozenset[str]:
        """Return the names ``from path import *`` binds in the module ``importer``."""
        if (path, importer) not in self._exported:
            scope = None if path is None else self.module_scopes.get(path)
            listed = None if scope is None else self.listed(scope)
            if listed is None:
                reached = self._reached_by_stars(path, frozenset({importer}))
                found = (self._own_exports(module) for module in reached)
                listed = {name for names_ in found for name in names_ if scope is None or not name.startswith("_")}
            self._exported[path, importer] = frozenset(listed)
        return self._exported[path, importer]

    def _own_exports(self, path: str | None) -> set[str]:
        """Return the names a module offers to a star import, without those of its own star imports."""
        scope = None if path is None else self.module_scopes.get(path)
        if scope is None:
            return self._manifest_modules.get(path or "") or set(names_given_by(path or "") or ())
        listed = self.listed(scope)
        return set(scope.bindings) if listed is None else listed

    def _reached_by_stars(self, path: str | None, without: frozenset[str] = frozenset()) -> list[str | None]:
        """Return ``path`` and every module its star imports reach, each once; an ``__all__`` ends the search."""
        reached: dict[str | None, None] = {}
        pending = [path]
        while pending:
            module = pending.pop()
            if module in reached or module in without:
                continue
            reached[module] = None
            scope = None if module is None else self.module_scopes.get(module)
            if scope is not None and self.listed(scope) is None:
                pending += [star for star, _ in scope.stars]
        return list(reached)

    def _is_open(self, path: str | None) -> bool:
        """Tell whether ``from path import *`` may bind names that are not known."""
        if path not in self._open:
            self._open[path] = any(map(self._is_unknown, self._reached_by_stars(path)))
        return self._open[path]

    def _is_unknown(self, module: str | None) -> bool:
        """Tell whether it is not known which names a module gives to a star import."""
        is_known = module in self.module_scopes or module in self._manifest_modules
        return module is None or not (is_known or names_given_by(module) is not None)

    def hiding_stars(self) -> Iterator[HidingStar]:
        """
        Yield the star imports of libraries that may give another value to what a module imports or defines above them.

        That may also be a module that takes all names from the one with the import.
        """
        found: dict[tuple[str, str], dict[str, list[str]]] = {}
        for name, scope in self.module_scopes.items():
            for path, place in scope.stars:
                hidden = [
                    one
                    for one, bindings in scope.bindings.items()
                    if scope.last_bound.get(one, 0) < place and self._hidden_by_unknown_star(scope, one)
                    if any(self._names_known(binding, scope, one) for binding in bindings)
                ]
                if not hidden or not self._is_open(path):
                    continue
                reached = self._reached_by_stars(path)
                within = [(at, star) for at in reached if at in self.module_scopes for star in self._stars_of(at)]
                for at, library in [(name, path), *within]:
                    if library is not None and library in reached and self._is_unknown(library):
                        found.setdefault((at or "", library), {})[name] = hidden
        for (module, library), names_ in sorted(found.items()):
            yield HidingStar(module, library, tuple((one, tuple(hidden)) for one, hidden in sorted(names_.items())))

    def _stars_of(self, module: str | None) -> list[str | None]:
        return [path for path, _ in self.module_scopes[module or ""].stars]

    def _names_known(self, binding: Binding, scope: Scope, name: str) -> bool:
        """Tell whether an import or definition gives something of the project or of kwik, or a class to look for."""
        target = self._target(binding, scope, name) if isinstance(binding, Imported | Defined) else None
        return target is not None and (
            self._is_defined(target) or self._is_class(target) or target in self.manifest.symbols
        )

    def _stars_with(self, scope: Scope, name: str) -> list[str]:
        """Return the modules whose star import gives ``name`` its value in ``scope``, unless it is rebound later."""
        if name not in self.names_from_stars(scope):
            return []
        last = scope.last_bound.get(name, 0)
        return [
            path for path, place in scope.stars if path and place > last and name in self._exports(path, scope.name)
        ]

    def _has_unknown_star(self, scope: Scope) -> bool:
        return any(self._is_open(path) for path, _ in scope.stars)

    def _hidden_by_unknown_star(self, scope: Scope, name: str) -> bool:
        """Tell whether a star import that may bind any name comes after every binding of ``name``."""
        unknown = [place for path, place in scope.stars if self._is_open(path)]
        if not unknown:
            return False
        known = (place for path, place in scope.stars if name in self._exports(path, scope.name))
        return max(unknown) > max(scope.last_bound.get(name, 0), *known, 0)

    # Names.

    def _binds(self, scope: Scope, name: str) -> bool:
        return name in scope.bindings or name in self.names_from_stars(scope)

    def _binder(self, name: str, scope: Scope) -> Scope | None:
        """Return the scope whose binding of ``name`` the code of ``scope`` sees."""
        current: Scope | None = scope
        sees_class = True  # only the code directly in a class body sees the names of the class
        while current is not None:
            if current.kind != "class" or sees_class:
                if name in current.redirects:
                    return current.redirects[name]
                if self._binds(current, name):
                    return current
            sees_class = sees_class and current.kind == "type_parameters"
            current = current.parent
        return None

    def _lookup(self, name: str, scope: Scope) -> str | None:
        if name in scope.inner_names or name == "None":
            return None
        binder = self._binder(name, scope)
        if binder is not None:
            return self._name_in(binder, name)
        if self._has_unknown_star(self.module_scopes[scope.module]) or not hasattr(builtins, name):
            return None
        return f"builtins.{name}"

    def _name_in(self, scope: Scope, name: str) -> str | None:
        """Return the definition, or the variable of a module or class, all the bindings of ``name`` lead to."""
        return self._solve(("name", scope, name), lambda: self._name_from_bindings(scope, name))

    def _name_from_bindings(self, scope: Scope, name: str) -> str | None:
        if self._hidden_by_unknown_star(scope, name):
            return None
        bindings = scope.bindings.get(name, [])
        stars = self._stars_with(scope, name)
        if bindings and not stars and all(map(binds_none, bindings)):
            return self._own_name(scope, name)
        return join(
            [
                *(self._target(binding, scope, name) for binding in bindings),
                *(self._import(path, name) for path in stars),
            ]
        )

    @staticmethod
    def _own_name(scope: Scope, name: str) -> str | None:
        """Return the name of a variable of a module or class; a local variable has none."""
        return f"{scope.name}.{name}" if scope.kind in {"module", "class"} else None

    def _definition(self, scope: Scope, name: str) -> str | None:
        """
        Return what ``name`` stands for, given the solution for all names.

        It differs from ``_name_in`` for a variable assigned from an attribute that is no definition, as in ``debug =
        settings.debug``: that is a variable of its own, which can only be said once the attribute is known not to be
        a definition. A variable assigned from a name that has no definition, because its own sources disagree, is one
        too. Either gives its name to its aliases.
        """
        found = self._defined(scope, name)
        return None if found and found.startswith(LOCAL) else found

    def _defined(self, scope: Scope, name: str) -> str | None:
        """Return the definition of ``name``, or the name of the variable that gives it its value."""
        found = self._variable_name(scope, name)
        return self._define("definition", scope, name, self._defined) if found is None else found

    def _variable_name(self, scope: Scope, name: str) -> str | None:
        """Return the definition or the one variable ``name`` leads to, following names and imports."""
        return self._define("variable", scope, name, self._variable_name)

    def _define(self, question: str, scope: Scope, name: str, follow: Callable[[Scope, str], str | None]) -> str | None:
        """Solve what ``name`` stands for, asking ``follow`` for the names it is bound from."""
        solver = self._definitions[self._level]

        def assigned(binding: Binding) -> str | None:
            if not isinstance(binding, Assigned) or binding.annotation is not None or binding.value is None:
                return own
            origin = self._read_from(binding.value, binding.scope)
            if origin is None:
                return own
            target = follow(*origin)
            if target is None:
                # A source that depends on ``name`` may only be unknown for now: ``own`` would then depend on which
                # of the two is asked first.
                return own if question == "definition" and solver.is_answered((question, *origin)) else None
            return own if target.startswith(LOCAL) else target

        def compute() -> str | None:
            found = self._name_in(scope, name)
            if found is not None or self._hidden_by_unknown_star(scope, name):
                return found
            origins = [self._origin(path, name) for path in self._stars_with(scope, name)]
            targets = [None if origin is None else follow(*origin) for origin in origins]
            for binding in scope.bindings.get(name, []):
                target = self._target(binding, scope, name)
                if target is None and isinstance(binding, Imported):
                    origin = self._origin(binding.path, binding.name)
                    target = None if origin is None else follow(*origin)
                elif target is None:
                    target = assigned(binding)
                targets.append(target)
            return join(targets)

        own = self._own_name(scope, name) or f"{LOCAL}{scope.name}.{name}"
        return solver.solve((question, scope, name), compute)

    def _origin(self, module: str | None, name: str | None) -> tuple[Scope, str] | None:
        """Return the scope and name ``from module import name`` reads, for a name bound in a module of the project."""
        scope = None if module is None else self.module_scopes.get(module)
        return None if scope is None or name is None or not self._binds(scope, name) else (scope, name)

    def _read_from(self, expression: libcst.BaseExpression, scope: Scope) -> tuple[Scope, str] | None:
        """Return the scope and name a name, or a name read from a module of the project, refers to."""
        if isinstance(expression, libcst.Name):
            name = expression.value
            binder = None if name in scope.inner_names else self._binder(name, scope)
            return None if binder is None else (binder, name)
        if isinstance(expression, libcst.Attribute):
            module = self._path(expression.value, scope)
            name = expression.attr.value
            if module and self._is_plain_module(module) and not self._is_ambiguous_submodule(module, name, scope):
                return self._origin(module, name)
        return None

    def _defined_as(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        origin = self._read_from(expression, scope)
        return None if origin is None else self._definition(*origin)

    def _target(self, binding: Binding, scope: Scope, name: str) -> str | None:  # noqa: PLR0911
        """Return the definition or variable a binding of ``name`` in ``scope`` leads to."""
        match binding:
            case Imported(path=None):
                return None
            case Imported(path=str(path), name=None):
                parent, last = self._rebound_submodule(path)
                return path if last is None else self._import(parent, last) if parent else None
            case Imported(path=str(path), name=str(imported)):
                submodule = f"{path}.{imported}"
                if (path, imported) == (scope.name, name) and self._is_module(submodule):
                    return submodule  # ``from . import name`` in the package itself
                return self._import(path, imported)
            case Defined(name=defined):
                return defined
            case Received(function=function, position=0) if function.scope.receiver == "class":
                return None if function.scope.owner is None else function.scope.owner.name
            case Assigned(value=value, scope=evaluated, annotation=None) if value is not None:
                if is_none(value):
                    return NOTHING
                if isinstance(value, libcst.Name | libcst.Attribute):
                    return self._path(value, evaluated)
                return self._own_name(scope, name)
            case _:
                return self._own_name(scope, name)

    def _rebound_submodule(self, path: str) -> tuple[str, str | None]:
        """
        Return the package and name ``import path as alias`` reads when the package binds the name of its submodule.

        Importing a submodule sets the name in its package. A package that imports the name from the submodule itself
        has loaded it before, so its own binding stays: ``(package, name)``. After any other binding it is not certain
        which came last: ``("", name)``. The name is None when the package does not bind it.
        """
        parent, _, last = path.rpartition(".")
        scope = self.module_scopes.get(parent)
        if scope is None or not self._binds(scope, last):
            return parent, None

        def loads(module: str | None) -> bool:
            return module is not None and f"{module}.".startswith(f"{path}.")

        bindings = scope.bindings.get(last, [])
        itself = [isinstance(b, Imported) and (b.path, b.name) in {(parent, last), (path, None)} for b in bindings]
        if all(itself) and not self._stars_with(scope, last):
            return parent, None
        kept = all(isinstance(b, Imported) and loads(b.path) for b in bindings)
        return (parent if kept and all(map(loads, self._stars_with(scope, last))) else ""), last

    def _is_ambiguous_submodule(self, package: str, name: str, scope: Scope) -> bool:
        """
        Tell whether ``package.name`` read in ``scope`` may be a submodule or what the package binds under its name.

        It may when the module of ``scope`` has imported the submodule, as for ``import package.name as alias``.
        """
        path = f"{package}.{name}"
        return path in self.module_scopes[scope.module].loaded and self._rebound_submodule(path) == ("", name)

    def _import(self, module: str, name: str) -> str | None:
        """Return what ``from module import name`` gives."""
        scope = self.module_scopes.get(module)
        if scope is not None and self._binds(scope, name):
            return self._name_in(scope, name)
        path = self.own_name(f"{module}.{name}")
        if scope is not None or module in self._packages:
            return path if self._is_module(path) else None
        return self.canonical(path)

    def _path(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the definition a dotted expression leads to, None when there is none."""
        if isinstance(expression, libcst.Name):
            return self._lookup(expression.value, scope)
        if not isinstance(expression, libcst.Attribute):
            return None
        return self._solve(("path", expression, scope), lambda: self._attribute_path(expression, scope))

    def _attribute_path(self, expression: libcst.Attribute, scope: Scope) -> str | None:
        receiver = self._path(expression.value, scope)
        name = expression.attr.value
        if receiver is not None and receiver not in self._raw_functions:  # which may be a property
            if self._is_plain_module(receiver) and self._is_ambiguous_submodule(receiver, name, scope):
                return None
            return self._member(receiver, name) if receiver else NOTHING
        type_ = self._type(expression.value, scope)
        return self._method(type_, name) if type_ else type_

    def _member(self, name: str, attribute: str) -> str | None:
        """Return the definition of an attribute of a module, class or instance."""
        variable = self._variable(name)
        if variable is not None:
            type_ = self._type_in(*variable)
            return self._method(type_, attribute) if type_ else type_
        if name in self._raw_functions:
            return None
        if name in self._raw_classes:
            return self._method(name, attribute)
        if self._is_module(name):
            return self._import(name, attribute)
        path = self.canonical(self.own_name(f"{name}.{attribute}"))
        symbol = self.manifest.symbols.get(name)
        if path in self.manifest.symbols or symbol is None or symbol.kind == "module":
            return path
        cls = symbol.name if symbol.kind == "class" else self._instance_type(name)
        return None if cls is None else self._method(cls, attribute)

    # Types.

    def _type_of_name(self, name: str, scope: Scope) -> str | None:
        if name == "None":
            return NOTHING
        binder = None if name in scope.inner_names else self._binder(name, scope)
        return None if binder is None else self._type_in(binder, name)

    def _type_in(self, scope: Scope, name: str) -> str | None:
        """Return the type all the bindings of ``name`` in ``scope`` agree on."""
        if self._level == NAMES or self._hidden_by_unknown_star(scope, name):
            return None
        return self._solve(
            ("type", scope, name),
            lambda: join(
                [
                    *(self._binding_type(binding) for binding in scope.bindings.get(name, [])),
                    *(self._imported_type(path, name) for path in self._stars_with(scope, name)),
                ]
            ),
        )

    def _binding_type(self, binding: Binding) -> str | None:  # noqa: PLR0911
        match binding:
            case Imported(path=str(path), name=str(name)):
                return self._imported_type(path, name)
            case Imported(path=str(path), name=None):
                parent, last = self._rebound_submodule(path)
                return self._imported_type(parent, last) if parent and last else None
            case Assigned(value=value, annotation=annotation, scope=scope):
                # A bare ``Final`` or ``ClassVar`` leaves the type to the value.
                if annotation is not None and self._path(annotation, scope) not in WRAPPERS:
                    return self._annotated(annotation, scope)
                return None if value is None else self._type(value, scope)
            case Entered(context=context, scope=scope, is_async=is_async):
                return self._entered_type(context, scope, is_async=is_async)
            case Received(function=function, position=position):
                return self._received_type(function, position)
            case _:
                return None

    def _received_type(self, function: RawFunction, position: int) -> str | None:
        """Return the type of a parameter inside its function."""
        kind, param = function.parameters[position]
        if position == 0 and function.scope.owner is not None:
            return function.scope.owner.name if function.scope.receiver == "instance" else None
        return None if kind.startswith("var_") else self._parameter_type(function, param)

    def _imported_type(self, module: str, name: str) -> str | None:
        scope = self.module_scopes.get(module)
        if scope is not None:
            return self._type_in(scope, name) if self._binds(scope, name) else None
        return self._instance_type(self.canonical(f"{module}.{name}"))

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of the value of an expression, ``NOTHING`` for None."""
        if self._level == NAMES:
            return None
        if isinstance(expression, libcst.Name):
            return self._type_of_name(expression.value, scope)
        return self._solve(("value", expression, scope), lambda: self._value_type(expression, scope))

    def _value_type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:  # noqa: PLR0911
        match expression:
            case libcst.Await(expression=libcst.Call() as call) if (run := self.run_in_thread(call, scope)) is not None:
                func = libcst.ensure_type(run.func, libcst.BaseExpression)
                found = self._type(run, scope)
                is_method = found is None and isinstance(func, libcst.Attribute)
                return self._method_result(func, scope, names.AWAITED_RESULTS) if is_method else found
            case libcst.Await(expression=libcst.Call(func=func)):
                found = self._called(func, scope, is_async=True)
                if found is None and isinstance(func, libcst.Attribute):
                    return self._method_result(func, scope, names.AWAITED_RESULTS)
                return found
            case libcst.Attribute():
                return self._attribute(expression, scope)
            case libcst.Call(func=func, args=[libcst.Arg(value=libcst.Call() as items), *_]) if (
                self._path(func, scope) in FIRST_ITEM
            ):
                return self._first_item(items, scope)
            case libcst.Call():
                return self._result(expression, scope)
            case libcst.NamedExpr(value=value):
                return self._type(value, scope)
            case (
                libcst.IfExp(body=left, orelse=right)
                | libcst.BooleanOperation(left=left, operator=libcst.Or(), right=right)
            ):
                return join([self._type(left, scope), self._type(right, scope)])
            case _:
                return None

    def run_in_thread(self, call: libcst.Call, scope: Scope) -> libcst.Call | None:
        """
        Return the call that a thread makes, when what it gives is what an ``await`` of ``call`` gives.

        That of a factory of sessions is left out: the conversion rewrites a factory only where it is called.
        """
        key = (call, scope)
        if key not in self._threaded:
            self._threaded[key] = call_in_thread(call, lambda node: self._path(node, scope))
        run = self._threaded[key]
        if run is None:
            return None
        is_factory = self._path(run.func, scope) in names.FACTORY_RESULTS or self._type(run.func, scope) in MAKERS
        return None if is_factory else run

    def _attribute(self, expression: libcst.Attribute, scope: Scope) -> str | None:
        name = expression.attr.value
        if self._is_app_session_factory(expression, scope):
            return names.SESSIONMAKER
        receiver = self._path(expression.value, scope)
        if receiver == NOTHING:
            return NOTHING
        if receiver is not None:
            if self._is_plain_module(receiver):
                ambiguous = self._is_ambiguous_submodule(receiver, name, scope)
                return None if ambiguous else self._imported_type(receiver, name)
            path = self.canonical(f"{receiver}.{name}")
            if self.manifest.class_of_instance(path) is not None:
                return self._instance_type(path)
        read = self._class_read(expression.value, scope)
        if read is not None:
            variable = self._class_variable(*read, name) if read else None
            return self._instance_type(variable) if variable else NOTHING if read == () else None
        type_ = self._type(expression.value, scope)
        return self._attribute_type(type_, name) if type_ else type_

    def _class_read(self, node: libcst.BaseExpression, scope: Scope) -> tuple[str, str | None] | tuple[()] | None:
        """
        Return the class of the project ``node`` stands for, and the class of its order after which to look.

        ``node`` is a name of the class, ``type(x)``, ``x.__class__`` or ``super()``. The result is empty for one that
        is still unknown, and None for any other expression.
        """
        if (cls := self.super_class(node, scope)) is not None:
            return cls, cls
        match node:
            case libcst.Attribute(value=instance, attr=libcst.Name(value="__class__")):
                found = self._type(instance, scope)
            case libcst.Call(func=func, args=[libcst.Arg(value=instance)]) if (
                self._path(func, scope) == "builtins.type"
            ):
                found = self._type(instance, scope)
            case _:
                path = self._path(node, scope)
                found = self._denoted(path) if path else path
        if found == NOTHING:
            return ()
        return (found, None) if found in self._raw_classes else None

    def super_class(self, node: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of a method where ``node`` is ``super()``, or ``super(C, self)`` for its own class."""
        if not isinstance(node, libcst.Call) or not isinstance(node.func, libcst.Name) or scope.owner is None:
            return None
        if node.func.value != "super" or self.bindings_of("super", scope) is not None:
            return None
        owner = scope.owner.name
        match [arg.value for arg in node.args]:
            case []:
                return owner
            case [cls, libcst.Name(value=first)] if first == scope.self_name and self._path(cls, scope) == owner:
                return owner
        return None

    def _class_variable(self, cls: str, after: str | None, name: str) -> str | None:
        """Return the name of the variable a class gives when it is read, in the class that defines it."""
        order = self._order(cls)

        def in_project(raw: RawClass) -> str | None:
            # A method may set it for one instance or, through ``cls``, for all.
            path = f"{raw.name}.{name}"
            return path if name not in raw.writes and self._variable(path) is not None else None

        return self._search(
            order if after is None else order[order.index(after) + 1 :], name, in_project, lambda _: None
        )

    def _is_app_session_factory(self, expression: libcst.Attribute, scope: Scope) -> bool:
        """Tell whether an expression is ``app.state.SessionLocal``, for a name or attribute ``app`` or a FastAPI."""
        state, factory = names.APP_SESSION_FACTORY
        holder = expression.value
        if (
            self._level != EVERYTHING
            or expression.attr.value != factory
            or not isinstance(holder, libcst.Attribute)
            or holder.attr.value != state
        ):
            return False
        app = holder.value
        if type_ := self._at(TYPES, lambda: self._type(app, scope)):
            return self.is_subclass(type_, names.FASTAPI)
        path = self._at(TYPES, lambda: self._path(app, scope))
        if path and self._is_plain_module(path):
            return False
        last = app.attr if isinstance(app, libcst.Attribute) else app
        return isinstance(last, libcst.Name) and last.value == "app"

    def _result(self, call: libcst.Call, scope: Scope) -> str | None:  # noqa: PLR0911
        """Return the class of what a call gives: an instance, or the result of a known factory."""
        callee = self._path(without_subscript(call.func), scope)
        if callee == NOTHING:
            return NOTHING
        if callee is not None:
            if factory := names.FACTORY_RESULTS.get(callee) or names.LIBRARY_FACTORIES.get(callee):
                return factory
            if (found := self._called(call.func, scope)) is not None:
                return found
            cls = self._denoted(callee)
            if cls == NOTHING:
                return NOTHING
            if cls == names.SESSIONMAKER:
                return self._session_factory(call, scope)
            if cls is not None and self._is_class(cls):
                return cls
        if isinstance(call.func, libcst.Attribute):
            # Code that calls a method of what a coroutine gives, without an ``await``, was written for a sync session.
            result = self._method_result(call.func, scope, names.METHOD_RESULTS | names.AWAITED_RESULTS)
            if result is not None:
                return result
        return self._session_from(self._type(call.func, scope))

    def _first_item(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the class of what a call of a generator function of the project yields."""
        name = self._path(call.func, scope)
        if not name:
            return name
        return self._solve(
            ("item", name), lambda: join([self._given_type(raw) for raw in self.definitions_of(name)] or [None])
        )

    def _given_type(self, raw: RawFunction) -> str | None:
        """Return the class of what a function returns, or yields: by its annotation, else by the values it gives."""
        if raw.node.returns is not None:
            annotation = raw.node.returns.annotation
            found = (
                self._yielded(annotation, raw, ITEM_TYPES)
                if raw.is_generator
                else self._annotated(annotation, raw.outer)
            )
            if found is not None:
                return found
        values = raw.yielded if raw.is_generator else raw.returned
        # The class of what ``yield from`` reads is not that of what it gives.
        return join([None if value in raw.delegated else self._type(value, raw.scope) for value in values] or [None])

    def _session_from(self, factory: str | None) -> str | None:
        """Return the class of the sessions a session factory makes, by its own class."""
        if not factory:
            return factory
        makers = {names.SESSIONMAKER: names.SESSION, names.ASYNC_SESSIONMAKER: names.ASYNC_SESSION}
        return next((session for maker, session in makers.items() if self.is_subclass(factory, maker)), None)

    def _called(
        self, func: libcst.BaseExpression, scope: Scope, *, is_async: bool = False, manager: str | None = None
    ) -> str | None:
        """
        Return the class in the return annotation of the function of the project ``func`` is.

        ``is_async`` is for an awaited call; with ``manager``, the decorator that makes a context manager, it is the
        class of what the function yields.
        """
        name = self._path(func, scope)
        if not name or name not in self._raw_functions or self._variable(name) is not None:
            return NOTHING if name == NOTHING else None
        markers = frozenset() if manager is None else frozenset({manager})
        called = func.attr.value if isinstance(func, libcst.Attribute) else None
        found = self._declared_result(name, markers, is_async=is_async or manager == ASYNC_MANAGER, called=called)
        if found not in SELF_TYPES:
            return found
        if not isinstance(func, libcst.Attribute):
            return None
        if (type_ := self._type(func.value, scope)) is not None:
            return type_
        cls = self._denoted(self._path(func.value, scope) or "")
        return cls if cls in self._raw_classes else None

    def _declared_result(
        self, name: str, markers: frozenset[str], *, is_async: bool = False, called: str | None = None
    ) -> str | None:
        """
        Return the class that all the definitions of a function give, which may be ``Self``.

        For a method without an annotation what each subclass has in its place counts, also by another base or as a
        variable: nothing says that it gives the same. It may be ``called`` by another name than its own. What a class
        has under a name by ``store = _store`` or ``partialmethod(...)`` gives nothing here, also in the class itself.
        """

        def compute() -> str | None:
            definitions, (cls, _, own) = self.definitions_of(name), name.rpartition(".")
            found = [self._annotated_result(raw, markers, is_async=is_async) for raw in definitions]
            if any(raw.node.returns is None and raw.scope.owner is not None for raw in definitions):
                others = dict.fromkeys(self._method(one, called or own) for one in self.family(cls) if one != cls)
                for one in others:
                    if one in self._raw_functions and one != name:
                        found.append(self._declared_result(one, markers, is_async=is_async))
                    elif one != name:
                        found.append(NOTHING if one == NOTHING else None)
            return join(found)

        return self._solve(("result", name, markers, is_async, called), compute) if self._level != NAMES else None

    def _annotated_result(self, raw: RawFunction, markers: frozenset[str], *, is_async: bool) -> str | None:
        """
        Return the class in the return annotation of a function decorated with one of ``markers``, or with none.

        Without an annotation it is that of the values which the function gives, and ``Self`` where that is ``self``.
        """
        decorators = {name for name in self._decorated(raw) if not self._is_transparent(name)}
        yielded = [YIELDED_TYPES[name] for name in decorators if name in YIELDED_TYPES]
        if (
            len(decorators) != min(len(markers), 1)
            or not decorators <= markers
            or raw.is_generator != bool(yielded)
            or (raw.node.asynchronous is not None) != is_async
            or self._is_protocol_method(raw, markers)
        ):
            return None
        if raw.node.returns is None:
            own = raw.scope.self_name if raw.scope.receiver == "instance" else None
            is_kept = own is not None and len(raw.scope.bindings.get(own, ())) == 1  # and not bound again
            is_itself = is_kept and all(m.matches(value, m.Name(str(own))) for value in raw.returned)
            return SELF if is_itself and raw.returned else self._given_type(raw)
        annotation = raw.node.returns.annotation
        return self._yielded(annotation, raw, yielded[0]) if yielded else self._annotated(annotation, raw.outer)

    def _yielded(self, annotation: libcst.BaseExpression | None, raw: RawFunction, forms: frozenset[str]) -> str | None:
        """Return the class of the items of an iterator, by an annotation that is one of the generic types ``forms``."""
        if isinstance(annotation, libcst.SimpleString):
            annotation = self.parse(annotation)
        if not isinstance(annotation, libcst.Subscript) or not (arguments := _elements(annotation)):
            return None
        form = self._path(annotation.value, raw.outer)
        return self._annotated(arguments[0], raw.outer) if form in forms else NOTHING if form == NOTHING else None

    def _is_protocol_method(self, raw: RawFunction, markers: frozenset[str]) -> bool:
        """Tell whether a function is the stub of a method of a protocol; a property of one is an attribute."""
        return markers != PROPERTIES and raw.enclosing.kind == "class" and self.is_protocol(raw.enclosing.name)

    def _decorated(self, raw: RawFunction) -> frozenset[str]:
        """Return the decorators of a function, by their names alone."""
        if raw not in self._markers:
            self._markers[raw] = frozenset(self._at(NAMES, lambda: self._decorators(raw)))
        return self._markers[raw]

    @staticmethod
    def _is_transparent(decorator: str) -> bool:
        return decorator in TRANSPARENT_DECORATORS or decorator.startswith(MARKS)

    def _method_result(
        self, method: libcst.Attribute, scope: Scope, results: Mapping[tuple[str, str], str]
    ) -> str | None:
        """Return what calling ``<receiver>.<method>`` gives, by ``results``, unless the project redefines it."""
        receiver = self._type(method.value, scope)
        name = method.attr.value
        if not receiver:
            return receiver
        redefined = self._method(receiver, name)
        if redefined == NOTHING or redefined in self._raw_functions:
            return NOTHING if redefined == NOTHING else None
        return next(
            (result for (cls, called), result in results.items() if called == name and self.is_subclass(receiver, cls)),
            None,
        )

    def _session_factory(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the class of ``sessionmaker(...)`` by the sessions it makes: ``class_`` may name an async one."""
        made = argument(call, None, "class_")
        if made is None:
            unpacked = any(arg.star == "**" for arg in call.args)
            return None if unpacked else names.SESSIONMAKER
        cls = self._annotated(made, scope)
        if not cls:
            return cls
        if self.is_subclass(cls, names.ASYNC_SESSION):
            return names.ASYNC_SESSIONMAKER
        return names.SESSIONMAKER if self.is_subclass(cls, names.SESSION) else None

    def async_entry(self, cls: str) -> str | None:
        """Return the ``__aenter__`` of a class of the project when its objects have no ``__enter__``, else None."""
        found = self._method(cls, ENTER_ASYNC)
        order = self._order(cls) if found in self._raw_functions else ()
        own = [self._raw_classes[one] for one in order if one in self._raw_classes]
        is_known = own and all(one in self._raw_classes or one in NEVER_ENTERED for one in order)
        has_other = any(ENTER in raw.scope.bindings or ENTER in raw.writes for raw in own)
        return found if is_known and not has_other else None

    def async_manager(self, node: libcst.BaseExpression, scope: Scope) -> tuple[libcst.Call, Scope, str] | None:
        """
        Return the call that gives an ``@asynccontextmanager`` of the project, with its scope and that function.

        It is the expression itself, or what gives a variable its only value.
        """
        if isinstance(node, libcst.Name):
            binder = None if node.value in scope.inner_names else self._binder(node.value, scope)
            match [] if binder is None else binder.bindings.get(node.value, []):
                case [Assigned(value=libcst.Call() as call, scope=at)]:
                    node, scope = call, at
        found = self.definitions_behind(node.func, scope) if isinstance(node, libcst.Call) else ()
        if found and all(raw.node.asynchronous is not None and ASYNC_MANAGER in self._decorated(raw) for raw in found):
            return node, scope, found[0].name
        return None

    def _entered_type(self, context: libcst.BaseExpression, scope: Scope, *, is_async: bool) -> str | None:
        """Return the class of ``target`` in ``with context as target``."""
        if (manager := self.async_manager(context, scope)) is not None:
            context, scope, _ = manager
        found = self._entered_result(context, scope, is_async=is_async) if isinstance(context, libcst.Call) else None
        if found is None:
            found = self._type(context, scope)
            # These give themselves; what an object of another library gives is not known.
            if found and not any(self.is_subclass(found, one) for one in ENTERED_AS_ITSELF):
                is_known = found in self._raw_classes and self.async_entry(found) is not None
                own = ENTER_ASYNC if is_async or is_known else ENTER
                enter = self._method(found, own)
                if not enter or enter not in self._raw_functions or not enter.endswith(f".{own}"):
                    return enter if enter == NOTHING else None
                given = self._declared_result(enter, frozenset(), is_async=own == ENTER_ASYNC)
                return found if given in SELF_TYPES else given
        return names.ASYNC_SESSION if is_async and found == names.SESSION else found

    def _entered_result(self, context: libcst.Call, scope: Scope, *, is_async: bool) -> str | None:
        """Return what a call known to give a context manager binds, None for any other call."""
        if isinstance(context.func, libcst.Attribute):
            result = self._method_result(context.func, scope, names.ENTERED_RESULTS)
            if result is not None:
                return result
        path = self._path(context.func, scope)
        if path == NOTHING or path in names.SESSION_CONTEXTS:
            return path and names.SESSION_CONTEXTS[path]
        # A plain ``with`` on an async one becomes ``async with``.
        found = self._called(context.func, scope, manager=ASYNC_MANAGER)
        return self._called(context.func, scope, manager=MANAGER) if found is None and not is_async else found

    def _own_attribute(self, raw: RawClass, name: str) -> str | None:
        """
        Return the type a class itself gives to an attribute: its annotation, else what its assignments agree on.

        The type of a property may be ``Self``.
        """
        bindings = raw.scope.bindings.get(name, [])
        if any(isinstance(b, Defined) for b in bindings):
            is_function = all(isinstance(b, Defined) for b in bindings) and f"{raw.name}.{name}" in self._raw_functions
            return self._declared_result(f"{raw.name}.{name}", PROPERTIES) if is_function else None
        chosen = self._attribute_sources(raw, name)
        return self._solve(
            ("attribute", raw, name), lambda: join([self._instance_attribute(binding) for binding in chosen])
        )

    @staticmethod
    def _attribute_sources(raw: RawClass, name: str) -> list[Binding]:
        """Return the bindings that say what an attribute is: its annotations, else all its assignments."""
        bindings = raw.scope.bindings.get(name, [])
        return [b for b in bindings if is_annotated(b)] or [*bindings, *raw.writes.get(name, [])]

    def _instance_attribute(self, binding: Binding) -> str | None:
        """Return the type of an attribute read through an instance, where ``Mapped[X]`` gives an ``X``."""
        if isinstance(binding, Assigned) and isinstance(annotation := binding.annotation, libcst.BaseExpression):
            parsed = self.parse(annotation) if isinstance(annotation, libcst.SimpleString) else annotation
            if isinstance(parsed, libcst.Subscript) and (arguments := _elements(parsed)):
                form = self._path(parsed.value, binding.scope)
                if form == NOTHING:
                    return NOTHING
                if form == names.MAPPED:
                    return self._mapped(arguments[0], binding.scope)
        return self._binding_type(binding)

    # Annotations.

    def _annotated(  # noqa: C901, PLR0911
        self, node: libcst.BaseExpression, scope: Scope, *, follow: bool = True
    ) -> str | None:
        """Return the class an annotation names, ``NOTHING`` for None; without ``follow``, aliases are not replaced."""
        match node:
            case libcst.SimpleString():
                parsed = self.parse(node)
                return None if parsed is None else self._annotated(parsed, scope, follow=follow)
            case libcst.Name(value="None"):
                return NOTHING
            case libcst.BinaryOperation(left=left, operator=libcst.BitOr(), right=right):
                return self._union([self._annotated(part, scope, follow=follow) for part in (left, right)])
            case libcst.Subscript(value=value):
                form = self._path(value, scope)
                arguments = _elements(node)
                if form in WRAPPERS and arguments:
                    return self._annotated(arguments[0], scope, follow=follow)
                if form in UNIONS:
                    return self._union([self._annotated(argument, scope, follow=follow) for argument in arguments])
                if form == names.MAPPED:
                    return None  # what the class gives; only an instance gives the value
                if form in names.CALLABLES and arguments and not is_none(arguments[-1]):
                    made = self._annotated(arguments[-1], scope)
                    if made == NOTHING or made in names.MAKERS:
                        return names.MAKERS.get(made or "", made)
                class_ = self._named_class(value, scope, follow=True)
                if not class_:
                    return class_
                if self._variable(class_) is not None:
                    return None  # an item of an object, not a generic class
                return class_ if follow else form
            case _:
                return self._named_class(node, scope, follow=follow)

    def _union(self, classes: list[str | None]) -> str | None:
        """Return the class all the parts of a union are; aliases of one class of kwik are that class."""
        found = join(classes)
        return (
            join(None if cls is None else self._class_aliases.get(cls, cls) for cls in classes)
            if found is None
            else found
        )

    def _mapped(self, node: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of ``X`` in ``Mapped[X]``, which is ``list`` in ``Mapped[list[X]]``."""
        match node:
            case libcst.SimpleString():
                parsed = self.parse(node)
                return None if parsed is None else self._mapped(parsed, scope)
            case libcst.BinaryOperation(left=left, operator=libcst.BitOr(), right=right):
                return join([self._mapped(left, scope), self._mapped(right, scope)])
            case libcst.Subscript(value=value):
                form = self._path(value, scope)
                if form == NOTHING:
                    return NOTHING
                if form not in WRAPPERS | UNIONS:
                    return self._annotated(node, scope)
                arguments = _elements(node)[: None if form in UNIONS else 1]
                return join(self._mapped(part, scope) for part in arguments)
            case _:
                return self._annotated(node, scope)

    def parse(self, node: libcst.SimpleString) -> libcst.BaseExpression | None:
        """Return the expression in a quoted annotation, None when it is not one."""
        text = (_string(node) or "").strip()
        if text not in self._parsed:
            try:
                self._parsed[text] = libcst.parse_expression(text)
            except libcst.ParserSyntaxError:
                self._parsed[text] = None
        return self._parsed[text]

    def _named_class(self, node: libcst.BaseExpression, scope: Scope, *, follow: bool) -> str | None:
        if (parameter := self._type_parameter(node, scope)) is not None:
            return self._bound(parameter, follow=follow)
        name = self._path(node, scope)
        if not name or name in WRAPPERS:
            return None if name else name
        class_ = self._denoted(name)
        return class_ if follow or not class_ else name

    def _type_parameter(self, node: libcst.BaseExpression, scope: Scope) -> Binding | None:
        """Return the binding of the type parameter ``node`` names: ``[T: bound]``, or a call of ``TypeVar``."""
        if isinstance(node, libcst.Name):
            _, bindings = self.bindings_of(node.value, scope) or (None, [])
            if len(bindings) == 1 and isinstance(bindings[0], TypeParameter):
                return bindings[0]
        bindings = self.variable_bindings(self._path(node, scope))
        match bindings:
            case [Assigned(value=libcst.Call(func=func), scope=evaluated) as made]:
                return made if self._path(func, evaluated) in TYPE_VARS else None
        return None

    def _bound(self, parameter: Binding, *, follow: bool) -> str | None:
        """Return the class every argument of a type parameter has: that of its bound, or of all its constraints."""
        bounds: list[libcst.BaseExpression] = []
        match parameter:
            case TypeParameter(bound=libcst.Tuple(elements=elements)):
                bounds = [element.value for element in elements]
            case TypeParameter(bound=bound) if bound is not None:
                bounds = [bound]
            case Assigned(value=libcst.Call() as call):
                bound = argument(call, None, "bound")
                constraints = [arg.value for arg in call.args[1:] if arg.keyword is None and not arg.star]
                bounds = constraints if bound is None else [bound]
        if not bounds:
            return None
        return self._solve(
            ("bound", parameter, follow),
            lambda: self._union([self._annotated(bound, parameter.scope, follow=follow) for bound in bounds]),
        )

    def _denoted(self, name: str) -> str | None:
        """Return the class a name denotes, following the aliases of the project; None when it is something else."""
        variable = self._variable(name)  # also a class or function that is bound again
        if variable is None:
            if name in self._raw_classes:
                return name
            if name in self._raw_functions:
                return None
            return None if self._is_module(name) else name
        scope, last = variable
        return self._solve(("alias", scope, last), lambda: self._aliased(name, scope.bindings[last]))

    def _aliased(self, name: str, bindings: Sequence[Binding]) -> str | None:
        """Return the class the variable ``name`` is an alias of, or ``name`` itself when a call made the class."""
        if len(bindings) != 1:
            return None
        match bindings[0]:
            case TypeAliased(value=value, scope=scope):
                return self._annotated(value, scope)
            case Assigned(value=value, scope=scope, annotation=annotation) if value is not None:
                form = None if annotation is None else self._path(annotation, scope)
                if annotation is not None and form not in TYPE_ALIASES:
                    return NOTHING if form == NOTHING else None
                return (
                    self._made(name, value, scope) if isinstance(value, libcst.Call) else self._annotated(value, scope)
                )
            case _:
                return None

    def _made(self, name: str, call: libcst.Call, scope: Scope) -> str | None:
        """Return ``name`` when the call that gives it its value may make a class, None when it makes another object."""
        callee = self._path(without_subscript(call.func), scope)
        if not callee:
            return callee
        if callee in TYPE_VARIABLES or callee in names.FACTORY_RESULTS or callee in names.LIBRARY_FACTORIES:
            return None
        if callee in self._raw_functions:
            return name
        class_ = self._denoted(callee)
        return class_ if not class_ else None if self._is_class(class_) else name

    # Parameters.

    def _parameters(self, raw: RawFunction) -> tuple[Parameter, ...]:
        requested = self.fixture_parameters(raw)
        found = []
        for kind, param in raw.parameters:
            name, node = param.name.value, param.annotation
            annotation = None if node is None else self._annotated(node.annotation, raw.outer, follow=False) or None
            type_ = self._parameter_type(raw, param) or None
            fixture = self._kwik_fixture(raw, name) if name in requested else None
            found.append(Parameter(name, kind, annotation, type_, param.default is not None, fixture))
        return tuple(found)

    def _parameter_type(self, raw: RawFunction, param: libcst.Param) -> str | None:
        """Return the class in the annotation of a parameter; without one, that of the kwik fixture that fills it."""
        if param.annotation is not None:
            return self._annotated(param.annotation.annotation, raw.outer)
        name = param.name.value
        if self._level != EVERYTHING or name not in self.fixture_parameters(raw):
            return None
        # A fixture of the project may replace kwik's for this test.
        if fixtures := self.fixtures_filling(raw, name):
            return self._solve(("fixture", raw, name), lambda: join(map(self._type_given_by, fixtures)))
        return self.fixture_type(self._kwik_fixture(raw, name) or "")

    def _type_given_by(self, fixture: FixtureAt | None) -> str | None:
        """Return the class of the value of a fixture, None when it is not known."""
        if fixture is None or fixture.function is None:
            return None if fixture is None or fixture.kwik is None else self.fixture_type(fixture.kwik)
        is_manager = not YIELDED_TYPES.keys().isdisjoint(self._decorated(fixture.function))
        return None if is_manager else self._given_type(fixture.function)

    def _kwik_fixture(self, function: RawFunction, name: str) -> str | None:
        """Return the fixture of kwik that a parameter is named like, or gets under the name that an import gives it."""
        if name in self.manifest.fixtures:
            return name
        found = {None if fixture is None else fixture.kwik for fixture in self.fixtures_filling(function, name)}
        return found.pop() if len(found) == 1 else None

    def fixture_type(self, name: str) -> str | None:
        """Return the class of the value of a fixture of kwik."""
        spec = self.manifest.fixtures.get(name)
        return None if spec is None else self._manifest_type(spec.type)

    def fixtures_filling(self, function: RawFunction, name: str) -> Sequence[FixtureAt | None]:
        """
        Return the fixtures that pytest may give a test or fixture that asks for ``name``, by a parameter or otherwise.

        It is the nearest one that pytest finds from the test: in its class, its module, a conftest of its directory or
        of one above, or a plugin. A fixture is looked up from the tests that lead to it, so there are several when
        these have different ones; without such a test, from where it is itself. One that asks for its own name gets the
        next one out, never itself.

        One of kwik is there when it is imported, or in the place of another one for some tests. None stands for one
        that is not known; the result is empty when the project has nothing of the name.
        """
        found = [self._seen_from(place, name, function) for place in self.places_of(function)]
        if not any(found):
            return []
        own = self.kwik_fixture_at(name, function)
        return list(dict.fromkeys(fixture for fixtures in found for fixture in fixtures or [own]))

    def places_of(self, function: RawFunction) -> Iterable[Scope]:
        """Return the places from which pytest looks up what a test or fixture requests: those of the tests."""
        if self._run_places is None:
            self._run_places = self._at(TYPES, self._find_run_places)
        self._project_fixtures()  # a fixture is also where it is imported
        return self._run_places.get(function) or self._places.get(function, [function.enclosing])

    def kwik_fixture_at(self, name: str, function: RawFunction) -> FixtureAt | None:
        """Return the fixture of kwik of a name, as a test or fixture sees it when the project has no other."""
        is_known = name in self.manifest.fixtures
        return FixtureAt(name, name, None, function.enclosing, kwik=name) if is_known else None

    def project_fixtures(self) -> Iterator[FixtureAt]:
        """Yield the fixtures that the project defines, imports or gives a name, wherever pytest may find them."""
        for fixtures in self._project_fixtures().values():
            yield from fixtures

    def reaches(self, fixture: FixtureAt, function: RawFunction) -> bool:
        """Tell whether pytest finds a fixture from a test, whether or not a nearer one has its name."""
        return self._distance(fixture.place, function.enclosing) is not None

    def given_type(self, function: RawFunction) -> str | None:
        """Return the class of what a function returns, or of the items it yields."""
        return self._given_type(function) or None

    def _find_run_places(self) -> dict[RawFunction, dict[Scope, None]]:
        """Return for each test, and each fixture that one leads to, the classes and modules whose tests run it."""
        found: dict[RawFunction, dict[Scope, None]] = {}
        requested: dict[Scope, dict[str, None]] = {}
        for raw in (raw for module in self._collected.values() for raw in module.functions):
            for place in self._test_places(raw):
                found.setdefault(raw, {})[place] = None
                names_ = requested.setdefault(place, {})
                names_.update(dict.fromkeys([*self.used_fixtures(raw), *self._asked_for(raw)]))
        always = [fixture for fixture in self.project_fixtures() if fixture.is_autouse]
        for place, names_ in requested.items():
            running = [fixture.name for fixture in always if self._distance(fixture.place, place) is not None]
            pending: list[tuple[str, RawFunction | None]] = [(name, None) for name in (*running, *names_)]
            seen: set[str] = set()
            while pending:
                name, asking = pending.pop()
                fixtures = self._seen_from(place, name, asking)
                if not any(fixtures) and name not in seen:
                    seen.add(name)
                    pending += [(other, None) for other in names.KWIK_REQUESTS.get(name, ())]
                for raw in (fixture.function for fixture in fixtures if fixture is not None):
                    if raw is not None and place not in found.setdefault(raw, {}):
                        found[raw][place] = None
                        pending += [(other, raw) for other in self._asked_for(raw)]
        return found

    def is_run_by_pytest(self, raw: RawFunction) -> bool:
        """Tell whether a function is a fixture or a test, also one of ``unittest``."""
        return self._pytest_role(raw) is not None or any(self._test_places(raw))

    def _test_places(self, raw: RawFunction) -> Iterator[Scope]:
        """Yield the module that a test is in, or the classes that pytest makes objects of to run it."""
        name, enclosing = raw.node.name.value, raw.enclosing
        if enclosing.kind != "class":
            if self._pytest_role(raw) == "test":
                yield enclosing
            return
        for cls in (enclosing.name, *self.subclasses(enclosing.name)) if name.startswith("test") else ():
            if self.is_made_by_pytest(cls) and self._definer(cls, name) == enclosing.name:
                yield self._raw_classes[cls].scope

    def is_made_by_pytest(self, cls: str) -> bool:
        """Tell whether pytest makes the objects of a class, without arguments: in ``unittest`` it may have any name."""
        if cls not in self._raw_classes:
            return False
        scope = self._raw_classes[cls].scope
        is_unittest = any(base.endswith(UNITTEST) and base not in self._raw_classes for base in self._order(cls))
        return self._is_collected(scope) or (is_unittest and is_test_module(scope.module))

    def _asked_for(self, raw: RawFunction) -> Iterator[str]:
        """Yield what a test or fixture requests itself, everything there is when that is not known."""
        filled = self.fixture_parameters(raw)
        # Nothing is certain to be a fixture when the names that a mark gives values to are not known.
        yield from filled or (param.name.value for _, param in raw.parameters if param.default is None)
        for call in raw.asked:
            found = self.names_asked(raw, call)
            yield from self._project_fixtures() if found is None else found

    def names_asked(self, raw: RawFunction, call: libcst.Call) -> list[str] | None:
        """
        Return the fixtures that a call of ``getfixturevalue`` in a test may name, None when they are not known.

        The name is literal, or its values are in sight: those that a mark of the test, the decorator of the fixture or
        a loop gives it, in the code there or in a constant.
        """
        name = argument(call, 0, "argname")
        given = None if name is None else self._names_given(name, raw)
        texts = [self._text(one) for one in given or ()]
        return None if given is None or None in texts else [text for text in dict.fromkeys(texts) if text is not None]

    def _names_given(self, name: libcst.BaseExpression, raw: RawFunction) -> list[_Written] | None:
        """Return the expressions that give the name of a fixture its value in a test or fixture."""
        calls = [one.decorator for one in raw.node.decorators if isinstance(one.decorator, libcst.Call)]
        if isinstance(name, libcst.Attribute) and name.attr.value == "param":
            params = [argument(call, None, "params") for call in calls]
            return next((self._items(one, raw.enclosing) for one in params if one is not None), None)
        if not isinstance(name, libcst.Name):
            return [(name, raw.scope)]
        for mark in calls:
            named = (parametrized_names(mark) or []) if self.resolve(mark.func, raw.enclosing) == PARAMETRIZE else []
            if name.value in named:
                values, is_text = (
                    argument(mark, 1, "argvalues"),
                    isinstance(argument(mark, 0, "argnames"), libcst.BaseString),
                )
                rows = None if values is None else self._items(values, raw.enclosing)
                return rows if is_text and len(named) == 1 else self._column(rows, [named.index(name.value)])
        match self.possible_bindings(name.value, raw.scope)[1]:
            case [Derived(source=source, scope=scope, path=(None, *path))]:
                return self._column(self._items(source, scope), path)
        return [(name, raw.scope)]

    def _column(self, rows: list[_Written] | None, path: Sequence[int | None]) -> list[_Written] | None:
        """Return what a path leads to in each of some rows of values, None when one is not written out."""
        for place in path:
            cells = [self._cells(row) for row in rows or ()]
            if rows is None or place is None or any(len(row) <= place for row in cells):
                return None
            rows = [row[place] for row in cells]
        return rows

    def _cells(self, row: _Written) -> list[_Written]:
        """Return the values that a tuple, or ``pytest.param(...)``, is made of."""
        match self._written(row):
            case (libcst.Tuple(elements=elements) | libcst.List(elements=elements), scope):
                return [(element.value, scope) for element in elements]
            case (libcst.Call(func=func, args=args), scope) if self.resolve(func, scope) == names.PYTEST_PARAM:
                return [(arg.value, scope) for arg in args if arg.keyword is None]
        return []

    def _written(self, one: _Written) -> _Written:
        """Return what a constant has, when it gets one value and nothing is added to that; else the expression."""
        for _ in range(MAX_CONSTANTS):
            node, scope = one
            path = self.resolve(node, scope) if isinstance(node, libcst.Name | libcst.Attribute) else None
            bindings, added = self.variable_bindings(path), self.added_to(path or "")
            if not bindings and isinstance(node, libcst.Name):
                binder, bindings = self.possible_bindings(node.value, scope)
                added = [] if binder is None else binder.added.get(node.value, [])
            match bindings:
                case [Assigned(value=value, scope=at)] if value is not None and not added:
                    one = (value, at)
                case _:
                    break
        return one

    def _items(
        self, node: libcst.BaseExpression, scope: Scope, inside: frozenset[libcst.BaseExpression] = frozenset()
    ) -> list[_Written] | None:
        """
        Return the items of a container that is written out, the keys of a dictionary; None when they are not known.

        ``inside`` has the expressions that are read already: ``NAMES = [*NAMES]`` in a class does not lead anywhere.
        """
        found: list[_Written] | None = None
        around = inside | {node}
        match (None, scope) if node in inside else self._written((node, scope)):
            case (libcst.List(elements=parts) | libcst.Tuple(elements=parts) | libcst.Set(elements=parts), at):
                each = [
                    self._items(part.value, at, around)
                    if isinstance(part, libcst.StarredElement)
                    else [(part.value, at)]
                    for part in parts
                ]
                found = None if None in each else [one for items in each for one in items or ()]
            case (libcst.Dict() as table, at):
                found = self._of_dictionary(table, at, "keys")
            case (libcst.Call(func=libcst.Attribute(value=holder, attr=libcst.Name(value=method)), args=[]), at):
                table, where = self._written((holder, at))
                found = self._of_dictionary(table, where, method) if isinstance(table, libcst.Dict) else None
            case (libcst.Call(func=func, args=[libcst.Arg(value=first), *_]), at):
                is_same = names.SAME_ITEMS.get(self.resolve(func, at) or "") == 0
                found = self._items(first, at, around) if is_same else None
        return found

    @staticmethod
    def _of_dictionary(table: libcst.Dict, scope: Scope, method: str) -> list[_Written] | None:
        """Return what ``keys()``, ``values()`` or ``items()`` of a dictionary gives."""
        found: list[_Written] = []
        for element in table.elements:
            if not isinstance(element, libcst.DictElement) or method not in {"keys", "values", "items"}:
                return None
            pair = libcst.Tuple([libcst.Element(element.key), libcst.Element(element.value)])
            found.append(({"keys": element.key, "values": element.value, "items": pair}[method], scope))
        return found

    def _text(self, one: _Written) -> str | None:
        """Return the string that an expression is, also in a constant or ``pytest.param(...)``."""
        node, scope = self._written(one)
        if isinstance(node, libcst.Call):
            node, scope = self._written(next(iter(self._cells((node, scope))), (node, scope)))
        return _string(node)

    def used_fixtures(self, raw: RawFunction) -> Iterator[str]:
        """Yield the fixtures that the marks of a test, its classes and its module name."""
        node, scope = raw.node, raw.enclosing
        marks: list[tuple[libcst.BaseExpression, Scope]] = []
        while True:
            marks += [(decorator.decorator, scope) for decorator in getattr(node, "decorators", ())]
            marks += [
                (binding.value, scope)
                for binding in scope.bindings.get(TEST_MARKS, ())
                if isinstance(binding, Assigned) and binding.value is not None
            ]
            if scope.kind != "class" or scope.parent is None:
                break
            node, scope = self._raw_classes[scope.name].node, scope.parent
        for mark, evaluated in marks:  # it grows
            for call in m.findall(mark, m.Call()):
                if isinstance(call, libcst.Call) and self.resolve(call.func, evaluated) == USE_FIXTURES:
                    for arg in call.args:
                        texts = self._items(arg.value, evaluated) if arg.star == "*" else [(arg.value, evaluated)]
                        yield from filter(None, map(self._text, texts or ()))
            for one in [element.value for element in mark.elements] if isinstance(mark, libcst.List) else [mark]:
                bindings = self.variable_bindings(self._path(one, evaluated) or "")
                held = [(found.value, found.scope) for found in bindings if isinstance(found, Assigned)]
                marks += [found for found in held if found[0] is not None and found not in marks]

    def _seen_from(self, place: Scope, name: str, asking: RawFunction | None) -> list[FixtureAt | None]:
        """Return what a test in ``place`` may get as ``name``, or a fixture ``asking`` for it that the test runs."""
        fixtures = self._project_fixtures()
        named, any_name = fixtures.get(name, []), fixtures.get(ANY_FIXTURE, [])
        if not named and not any_name:
            return []
        own = [f for f in (*named, *any_name) if asking is not None and f.function is asking]
        key = (name, place, asking if own else None)
        if key not in self._from_place:
            candidates = [fixture for fixture in (*named, *any_name) if fixture not in own]
            within = [fixture.place for fixture in own if fixture.name == name]
            self._from_place[key] = self._nearest(name, candidates, place, within)
        return self._from_place[key]

    def subclasses(self, cls: str) -> Sequence[str]:
        """Return the classes known to derive from a class, by the names of their bases alone."""
        if self._named_subclasses is None:
            self._named_subclasses = {}
            for name in self._raw_classes:
                for base in self._ancestors(name):
                    if base != name:
                        self._named_subclasses.setdefault(base, []).append(name)
        return self._named_subclasses.get(cls, ())

    def _nearest(
        self, name: str, candidates: Sequence[FixtureAt], place: Scope, within: Sequence[Scope]
    ) -> list[FixtureAt | None]:
        """
        Return the fixtures ``name`` may be for a test in ``place``, or the next ones out from ``within``.

        That is where a fixture is that asks for its own name.

        Two of a name in one class or module, under different names of functions, count both: pytest takes the last one
        in an order that is not that of the source.
        """
        visible = [(distance, f) for f in candidates if (distance := self._distance(f.place, place)) is not None]
        visible = [
            (level, fixture)
            for (*level, position), fixture in visible
            if not any(
                (other_level, other.attribute) == (level, fixture.attribute) and other_position < position
                for (*other_level, other_position), other in visible
            )
        ]
        found: list[FixtureAt] = []
        if within:
            seen = [distance for scope in within if (distance := self._distance(scope, place)) is not None]
            *itself, _ = min(seen, default=(PLUGIN, 0, 0))
            found = [fixture for level, fixture in visible if level == itself]
            visible = [(level, fixture) for level, fixture in visible if level > itself]
        nearest = min((level for level, fixture in visible if fixture.name == name), default=None)
        found += [
            fixture
            for level, fixture in visible
            if level == nearest or (fixture.name == ANY_FIXTURE and (nearest is None or level < nearest))
        ]
        # A module that nothing is known to load does not count next to a plugin.
        found = [fixture for fixture in found if fixture.is_certain] or found
        # Without one of kwik, nothing is farther out than those beside the fixture that asks for its own name.
        is_own = any(fixture.name == name for fixture in found) and name not in self.manifest.fixtures
        is_certain = (nearest is not None or is_own) and all(fixture.is_certain for fixture in found)
        return [*found, *([] if is_certain or not found else [None])]

    def _distance(self, place: Scope, other: Scope) -> tuple[int, int, int] | None:
        """Return how far a fixture in ``place`` is from the code in ``other``, None when pytest does not find it."""
        if place.kind == "class":
            enclosing, depth = other, 0
            while enclosing.kind == "class" and enclosing.parent is not None:
                order = self._order(enclosing.name)
                if place.name in order:
                    return 0, depth, order.index(place.name)
                enclosing, depth = enclosing.parent, depth + 1
            return None
        if not is_test_module(place.module, or_conftest=True):
            return PLUGIN, -self._plugin_order.get(place.module, 0), 0  # what is loaded last is the nearest
        if place.module == other.module:
            return 1, 0, 0
        package, _, last = place.module.rpartition(".")
        if last == CONFTEST:
            inside = other.module.rpartition(".")[0]
            is_above = not package or f"{inside}.".startswith(f"{package}.")
            return (2, -len(package), 0) if is_above else None
        return None

    def _project_fixtures(self) -> dict[str, list[FixtureAt]]:
        """Return the fixtures the project defines or imports, by name, with every place where pytest finds them."""
        if self._fixtures is None:
            self._fixtures = {}
            for fixture in self._at(TYPES, self._find_fixtures):
                self._fixtures.setdefault(fixture.name, []).append(fixture)
                if fixture.function is not None:
                    self._places.setdefault(fixture.function, []).append(fixture.place)
        return self._fixtures

    def _find_fixtures(self) -> list[FixtureAt]:
        found: list[FixtureAt] = []
        for module in self._collected.values():
            # Those of kwik are in the manifest, also when kwik itself is the project.
            if module.scope.name.startswith(KWIK):
                continue
            for raw in module.functions:
                for decorator in raw.node.decorators:
                    given = self._marker(decorator.decorator, raw.enclosing)
                    if given is not None:
                        found.append(self._fixture_at(raw.node.name.value, _Made(raw, given), raw.enclosing))
        found += self._renamed_fixtures({fixture.attribute for fixture in found} | set(self.manifest.fixtures))
        return list(self._seen(found))

    def _seen(self, found: Sequence[FixtureAt]) -> Iterator[FixtureAt]:
        """Yield the fixtures that a test may get: a module that is no plugin only gives those that a test imports."""
        order, is_known = self._plugin_order, self.registered_plugins() is not None
        # Those of kwik win over those of the plugins before its own; 1.x has none with the names that are new.
        after = max((place for name, place in order.items() if f"{name}.".startswith(KWIK)), default=0)
        hidden = {name for name, spec in self.manifest.fixtures.items() if spec.fate != "new"}
        local = {
            f.function
            for f in found
            if f.function and f.place is not f.function.enclosing and is_test_module(f.place.module, or_conftest=True)
        }
        for fixture in found:
            module = fixture.place.module
            if is_test_module(module, or_conftest=True):
                yield fixture
            elif module in order:
                if order[module] > after or fixture.name not in hidden:
                    yield fixture
            elif not is_known or fixture.function not in local:
                yield replace(fixture, is_certain=False)

    def _fixture_at(self, attribute: str, made: _Made, place: Scope) -> FixtureAt:
        """Return a fixture under what it is called in a module or class: that is its name unless it is given one."""
        given = made.given.get("name")
        name = attribute if given is None or is_none(given) else _string(given) or ANY_FIXTURE
        autouse = made.given.get("autouse")
        is_autouse = isinstance(autouse, libcst.Name) and autouse.value == "True"
        node = made.node if made.function is None else made.function.node
        found = FixtureAt(name, attribute, made.function, place, kwik=made.kwik, is_autouse=is_autouse, node=node)
        return replace(found, keywords=made.given)

    def _renamed_fixtures(self, known: set[str]) -> list[FixtureAt]:
        """
        Return the fixtures that a module or class makes in an assignment, gives a second name, or imports.

        ``known`` has the last parts of the names of the others: what is imported or assigned under none of them, nor
        under one that is found here, is not looked at.
        """
        made: dict[str, _Made] = {}
        found: list[FixtureAt] = []
        pending: list[tuple[Scope, str, Binding | None, str]] = []

        def add(scope: Scope, name: str, new: _Made) -> None:
            found.append(self._fixture_at(name, new, scope))
            made[f"{scope.name}.{name}"] = new
            known.add(name)

        modules = [module for module in self._collected.values() if not module.scope.name.startswith(KWIK)]
        for scope in (scope for module in modules for scope in (module.scope, *(cls.scope for cls in module.classes))):
            pending += [(scope, *item) for item in self._second_names(scope)]
            for name, call, evaluated in self._assigned_calls(scope):
                if (new := self._made_by_hand(call, evaluated)) is not None:
                    add(scope, name, new)
        size = -1
        while size != len(found):  # each may be a name of one that comes later
            size, others = len(found), []
            for item in pending:
                scope, name, binding, last = item
                new = None
                if last in known or name in self.manifest.fixtures:
                    path = self._before(binding, scope, name)
                    new = self._fixture_of(path or "", made) or self._from_library(name, path, scope)
                if new is None:
                    others.append(item)
                else:
                    add(scope, name, new)
            pending = others
        return found

    def _before(self, binding: Binding | None, scope: Scope, name: str) -> str | None:
        """Return what a name that is imported or assigned stands for; without a binding, it comes from a star."""
        if binding is None:
            return self._name_in(scope, name)
        if isinstance(binding, Assigned) and binding.value is not None:
            return self._path(binding.value, binding.scope)
        return self._target(binding, scope, name)

    def _second_names(self, scope: Scope) -> Iterator[tuple[str, Binding | None, str]]:
        """Yield the names that a module or class imports or assigns, with the binding and what they were before."""
        for name, bindings in scope.bindings.items():
            for binding in bindings:
                match binding:
                    case Imported(name=str(last)) if scope.kind == "module":
                        yield name, binding, last
                    case Assigned(value=libcst.Name(value=last) | libcst.Attribute(attr=libcst.Name(value=last))):
                        yield name, binding, last
        yield from ((name, None, name) for name in sorted(self.names_from_stars(scope)))

    @staticmethod
    def _assigned_calls(scope: Scope) -> Iterator[tuple[str, libcst.Call, Scope]]:
        for name, bindings in scope.bindings.items():
            for binding in bindings:
                if isinstance(binding, Assigned) and isinstance(binding.value, libcst.Call):
                    yield name, binding.value, binding.scope

    def _made_by_hand(self, call: libcst.Call, scope: Scope) -> _Made | None:
        """Return the fixture that a call of ``pytest.fixture``, or of what it gives, makes of a function."""
        function = argument(call, 0, "fixture_function")
        if function is None or self._path(call.func, scope) == names.PARTIAL:
            return None
        given = self._marker(call, scope)
        if given is None:
            return None
        raw = self._raw_functions.get(self._path(function, scope) or "")
        if raw is not None:
            self._by_hand.add(raw)
        return _Made(raw, given, node=call)

    def _fixture_of(self, name: str, named: Mapping[str, _Made]) -> _Made | None:
        """Return the fixture that a qualified name stands for; ``named`` has those that variables hold."""
        last = name.rpartition(".")[2]
        if name.startswith(KWIK):
            return _Made(None, {}, kwik=last) if last in self.manifest.fixtures else None
        if name in named:
            return named[name]
        raw = self._raw_functions.get(name)
        given = [self._marker(d.decorator, raw.enclosing) for d in raw.node.decorators] if raw is not None else []
        return next((_Made(raw, one) for one in given if one is not None), None)

    def _from_library(self, name: str, path: str | None, scope: Scope) -> _Made | None:
        """
        Return a fixture that is not known for what tests import from a library under the name of one of kwik.

        Nothing says that it is one, but if it is, what the tests request is not kwik's.
        """
        packages = {module.partition(".")[0] for module in self.module_scopes}
        is_inside = path is None or path.partition(".")[0] in packages
        is_seen = name in self.manifest.fixtures and is_test_module(scope.module, or_conftest=True)
        return _Made(None, {}) if is_seen and not is_inside else None

    def registered_plugins(self) -> tuple[str, ...] | None:
        """
        Return the modules that ``pytest_plugins`` names, None when one of its values is not literal.

        They come in the order in which pytest loads them, and a fixture of a later one wins: those of the conftest
        files first, then those of the tests. A plugin is loaded once, before those that it names itself.
        """
        named = {module: self._plugins_of(scope) for module, scope in self.module_scopes.items()}
        if any(found is None for found in named.values()):
            return None
        found: dict[str, None] = {}

        def load(module: str) -> None:
            for name in named.get(module) or ():
                if name not in found:
                    found[name] = None
                    load(name)

        tests = [name for name in named if is_test_module(name, or_conftest=True)]
        for module in sorted(tests, key=lambda name: (is_test_module(name), name.count("."), name)):
            load(module)
        # What names the others is loaded in a way that is not in sight, such as an option, and before a conftest.
        others = {name: None for module in sorted(named.keys() - {*tests, *found}) for name in named[module] or ()}
        return tuple(dict.fromkeys((*(name for name in others if name not in found), *found)))

    def _plugins_of(self, scope: Scope) -> list[str] | None:
        """Return the plugins that a module names, by their names in the index."""
        listed: list[str] = []
        for binding in scope.bindings.get(PYTEST_PLUGINS, []):
            value = binding.value if isinstance(binding, Assigned) else None
            text = None if value is None else _string(value)
            names_ = _strings(value) if text is None else [text]
            if names_ is None:
                return None
            listed += names_
        # A test may name one by the directory of tests that it lies in, as it may import it.
        return [name if self._imports is None else self._imports.full_name(scope.module, name) for name in listed]

    @cached_property
    def _plugin_order(self) -> dict[str, int]:
        """The plugins that are known, each with its place in the order in which pytest loads them, from 1."""
        return {name: place for place, name in enumerate(self.registered_plugins() or (), start=1)}

    def _marker(self, node: libcst.BaseExpression, scope: Scope) -> Mapping[str, libcst.BaseExpression] | None:
        """
        Return the keywords that ``pytest.fixture`` is given, None for an expression that makes no fixture.

        ``node`` is a decorator, or the value of an assignment: ``fixture``, ``fixture(...)``, ``fixture(make)`` or
        ``fixture(...)(make)``. Each may be in a variable, and ``partial(fixture, ...)`` makes fixtures too.
        """
        given: dict[str, libcst.BaseExpression] = {}
        seen: set[libcst.BaseExpression] = set()
        while node not in seen:
            seen.add(node)
            if isinstance(node, libcst.Call):
                given = {arg.keyword.value: arg.value for arg in node.args if arg.keyword is not None} | given
                is_partial = self._path(node.func, scope) == names.PARTIAL and bool(node.args)
                node = node.args[0].value if is_partial else node.func
                continue
            name = self._path(node, scope) or ""
            if name in FIXTURE_DECORATORS:
                return given
            match self.variable_bindings(name):
                case [Assigned(value=value, scope=evaluated)] if value is not None:
                    node, scope = value, evaluated
        return None

    def _manifest_type(self, text: str) -> str | None:
        head = text.partition("[")[0].strip()
        if head == "None" or "|" in head:
            return None
        return self.canonical(head if "." in head else f"builtins.{head}")

    def _pytest_role(self, raw: RawFunction) -> PytestRole | None:
        markers = self._at(TYPES, lambda: [self._marker(d.decorator, raw.enclosing) for d in raw.node.decorators])
        self._project_fixtures()  # it finds those made by hand
        if raw in self._by_hand or any(given is not None for given in markers):
            return "fixture"
        name, enclosing = raw.node.name.value, raw.enclosing
        if not name.startswith("test"):
            return None
        if enclosing.kind != "class":
            return "test" if enclosing.kind == "module" and is_test_module(raw.scope.module) else None
        if self._is_collected(enclosing) or any(
            self._is_collected(self._raw_classes[cls].scope) and self._definer(cls, name) == enclosing.name
            for cls in self.subclasses(enclosing.name)
        ):
            return "test"
        return None

    def is_collected(self, cls: str) -> bool:
        """Tell whether pytest makes objects of a class of the project, to run its tests."""
        return self._is_collected(self._raw_classes[cls].scope)

    @staticmethod
    def _is_collected(scope: Scope) -> bool:
        """Tell whether pytest makes objects of a class, by its name and the names of what it is in."""
        while scope.kind == "class" and scope.parent is not None:
            if not scope.name.rpartition(".")[2].startswith("Test"):
                return False
            scope = scope.parent
        return scope.kind == "module" and is_test_module(scope.module)

    def _definer(self, cls: str, name: str) -> str | None:
        """Return the first class of the project, in the order of ``cls``, whose body binds ``name``."""
        raws = (self._raw_classes.get(current) for current in self._order(cls))
        return next((raw.name for raw in raws if raw is not None and name in raw.scope.bindings), None)

    def fixture_parameters(self, raw: RawFunction) -> frozenset[str]:
        """Return the parameters of a test or fixture that pytest fills with fixtures."""
        if raw not in self._given:
            self._given[raw] = frozenset(self._at(TYPES, lambda: self._find_fixture_parameters(raw)))
        return self._given[raw]

    def _find_fixture_parameters(self, raw: RawFunction) -> set[str]:
        if self._pytest_role(raw) is None:
            return set()
        requested = [
            param.name.value
            for position, (kind, param) in enumerate(raw.parameters)
            if kind in {"positional", "keyword_only"}
            and param.default is None
            and not (position == 0 and raw.scope.owner is not None)
        ]
        decorated: list[RawFunction | RawClass] = [raw]
        while decorated[-1].enclosing.kind == "class":
            decorated.append(self._raw_classes[decorated[-1].enclosing.name])
        mocks, given = 0, set()
        for item in decorated:
            for decorator in item.node.decorators:
                call = decorator.decorator
                if not isinstance(call, libcst.Call):
                    continue
                callee = self.resolve(call.func, item.enclosing)
                if callee == PARAMETRIZE:
                    listed = parametrized_names(call)
                    if listed is None:
                        return set()  # any parameter may be a value of the test
                    given.update(set(listed) - self._indirect(call, listed))
                elif callee in PATCHES and argument(call, PATCHES[callee], "new") is None:
                    mocks += 1
        return set(requested[mocks:]) - given

    @staticmethod
    def _indirect(call: libcst.Call, listed: Sequence[str]) -> set[str]:
        """Return the parameters among ``listed`` whose values the mark gives to the fixture of their name."""
        indirect = argument(call, INDIRECT, "indirect")
        if isinstance(indirect, libcst.Name) and indirect.value == "True":
            return set(listed)
        return set(_strings(indirect) or ())

    # Class hierarchies.

    def _class_bases(self, raw: RawClass) -> tuple[str, ...]:
        """Return the bases of a class; one that cannot be named is unlike any other class."""
        found = []
        for position, arg in enumerate(raw.node.bases):
            name = None
            if not arg.star:
                name = self._class_of_object(arg.value, raw.outer) or self._annotated(arg.value, raw.outer)
            found.append(name or f"{UNKNOWN}{raw.name}:{position}")
        return tuple(found)

    def _class_of_object(self, node: libcst.BaseExpression, scope: Scope) -> str | None:
        """
        Return the class that ``type(crud_users)`` or ``crud_users.__class__`` gives, or a variable with that value.

        Only an object of kwik has one here.
        """
        bindings = self.variable_bindings(self._path(node, scope) or self._defined_as(node, scope))
        if not bindings and isinstance(node, libcst.Name):
            _, bindings = self.possible_bindings(node.value, scope)
        match bindings:
            case [Assigned(value=libcst.Call() | libcst.Attribute() as value, scope=evaluated)]:
                node, scope = value, evaluated
        match node:
            case libcst.Call(func=func, args=[libcst.Arg(value=instance)]) if (
                self._path(func, scope) == "builtins.type"
            ):
                name = self._path(instance, scope) or ""
            case libcst.Attribute(value=instance, attr=libcst.Name(value="__class__")):
                name = self._path(instance, scope) or ""
            case _:
                return None
        cls = None if self._is_defined(name) else self.manifest.class_of_instance(name)
        return None if cls is None else self.canonical(cls)

    def _bases(self, cls: str) -> tuple[str, ...]:
        raw = self._raw_classes.get(cls)
        if raw is not None:
            if cls not in self._bases_of:
                self._bases_of[cls] = self._at(NAMES, lambda: self._class_bases(raw))
            return self._bases_of[cls]
        if cls in self._class_aliases:
            return (self._class_aliases[cls],)
        symbol = self.manifest.symbols.get(cls)
        return () if symbol is None else tuple(map(self.canonical, symbol.bases))

    def _manifest_method(self, cls: str, name: str) -> str | None:
        if name in self.manifest.protocols.get(cls, ()):
            return f"{cls}.{name}"
        symbol = self.manifest.symbols.get(f"{cls}.{name}")
        return symbol.name if symbol is not None and symbol.kind == "method" else None

    def _order(self, cls: str) -> list[str]:
        """
        Return the resolution order of a class; what cannot be named is unlike anything else in it.

        A base that cannot be named, or that a call made, may derive from any class, and then comes before it. Only the
        classes that every such base has to follow are certain to come first; the others are listed after an unknown.
        """
        if cls not in self._orders:
            found = None
            if cls not in self._ambiguous and not self._derives_from_itself(cls):
                found = self._merged_bases(cls)
            self._orders[cls] = [cls, f"{UNKNOWN}{cls}"] if found is None else [cls, *found]
        return self._orders[cls]

    def _merged_bases(self, cls: str) -> list[str] | None:
        """Return the order of what ``cls`` derives from, None when there is none."""
        bases = self._bases(cls)
        sequences = [*(self._order(base) for base in bases), [*bases]]
        merged = _merge(sequences)
        if merged is not None:
            certain = _certain_prefix(merged, sequences, self._may_derive_from_any)
            if certain < len(merged) and not is_unknown(merged[certain]):
                merged.insert(certain, f"{UNKNOWN}{cls}")
            return merged
        # An unknown base takes one place in the order of each class, and two such orders may not fit together.
        ancestors = self._ancestors(cls)
        if not any(map(self._may_derive_from_any, ancestors)):
            return None
        return [f"{UNKNOWN}{cls}", *(name for name in ancestors if not is_unknown(name))]

    def _ancestors(self, cls: str) -> dict[str, None]:
        """Return what a class derives from, directly or not, in the order it is reached."""
        if cls not in self._ancestors_of:
            found: dict[str, None] = {}
            pending = [cls]
            while pending:
                current = pending.pop()
                # Which bases a class defined twice has is not known.
                bases = () if current in self._ambiguous else self._bases(current)
                new = [base for base in bases if base not in found]
                found.update(dict.fromkeys(new))
                pending += reversed(new)
            self._ancestors_of[cls] = found
        return self._ancestors_of[cls]

    def _may_derive_from_any(self, name: str) -> bool:
        """Tell whether a base is one that cannot be named, or the result of a call that may return any class."""
        if is_unknown(name):
            return True
        variable = self._variable(name)
        if variable is None:
            return False
        scope, last = variable
        match scope.bindings[last]:
            case [Assigned(value=libcst.Call(func=func), scope=evaluated)]:
                return self._at(NAMES, lambda: self._path(without_subscript(func), evaluated)) != names.DECLARATIVE_BASE
        return False

    def _derives_from_itself(self, cls: str) -> bool:
        return cls in self._ancestors(cls)

    # Decorators.

    def _decorators(self, raw: RawFunction | RawClass) -> tuple[str, ...]:
        return tuple(
            self.resolve(d.decorator.func if isinstance(d.decorator, libcst.Call) else d.decorator, raw.enclosing)
            or UNKNOWN
            for d in raw.node.decorators
        )
