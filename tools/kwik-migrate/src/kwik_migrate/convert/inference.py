"""
What the names and expressions of a project stand for: qualified names, classes and class hierarchies.

Every answer is one the source proves; what is not certain is None. Names are the dotted paths of their definitions,
whatever path imports them; names defined in functions contain ``<locals>``, as in ``__qualname__``. The definitions of
the project win over the rows of the manifest.

A name has one meaning per scope, not one per line: when it is bound several times, all its bindings must agree. A
binding to ``None`` is left out, because a call or an attribute read on None would fail anyway.
"""

from __future__ import annotations

import builtins
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.scopes import Assigned, Defined, Entered, Imported, RawClass, Received, TypeAliased

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Binding, ModuleScopes, ParameterKind, RawFunction, Scope

UNKNOWN = "<unknown>"
"""Stands for a base class or a decorator that cannot be named."""

NOTHING = ""
"""What a binding to None says about a name: nothing. Internal; the public methods return None."""

PytestRole = Literal["test", "fixture"]

TYPING = ("typing", "typing_extensions")
WRAPPERS = frozenset(
    f"{module}.{name}" for module in TYPING for name in ("Annotated", "Optional", "Final", "ClassVar", "Required")
)
"""Generic forms whose first argument is the type; for ``Optional``, besides None."""
UNIONS = frozenset(f"{module}.Union" for module in TYPING)
TYPE_ALIASES = frozenset(f"{module}.TypeAlias" for module in TYPING)
TYPE_VARIABLES = frozenset(f"{module}.{name}" for module in TYPING for name in ("TypeVar", "ParamSpec", "TypeVarTuple"))
WITHOUT_MEMBERS = frozenset(
    {"builtins.object", "abc.ABC", *(f"{module}.{name}" for module in TYPING for name in ("Generic", "Protocol"))}
)
"""External bases that define no method or attribute an application could mean."""

FIXTURE_DECORATORS = frozenset({"pytest.fixture", "pytest_asyncio.fixture"})
ANY_FIXTURE = "*"
"""Stands for a fixture whose name is not a literal: it may have any name."""
PARAMETRIZE = "pytest.mark.parametrize"
PATCHES = {"unittest.mock.patch": 1, "unittest.mock.patch.object": 2}
"""Decorators that pass a mock as the first free argument, with the position of the argument that prevents it."""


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


def join(values: Iterable[str | None]) -> str | None:
    """Return the value all agree on, None when they differ or one is unknown, ``NOTHING`` when none says anything."""
    distinct = set(values) - {NOTHING}
    if not distinct:
        return NOTHING
    return distinct.pop() if len(distinct) == 1 else None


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


def _argument(call: libcst.Call, position: int | None, keyword: str) -> libcst.BaseExpression | None:
    for index, arg in enumerate(call.args):
        if arg.keyword is None:
            if index == position:
                return arg.value
        elif arg.keyword.value == keyword:
            return arg.value
    return None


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


def is_unknown(name: str) -> bool:
    """Tell whether a base class stands for one that cannot be named."""
    return name.startswith(UNKNOWN)


def is_annotated(binding: Binding) -> bool:
    """Tell whether a binding declares the type of its name."""
    return isinstance(binding, Assigned) and binding.annotation is not None


def _binds_none(binding: Binding) -> bool:
    return isinstance(binding, Assigned) and binding.annotation is None and is_none(binding.value)


class Inference:
    """
    The meaning of any name or expression, given the scope that evaluates it.

    The scope is ``module_scopes[module]``, or the ``scope`` of a function or class.
    """

    def __init__(self, collected: Mapping[str, ModuleScopes], manifest: Manifest) -> None:
        """Answer for the scopes of the modules of a project, by module name."""
        self.manifest = manifest
        self.module_scopes: dict[str, Scope] = {name: module.scope for name, module in collected.items()}
        self._packages = {name[:i] for name in collected for i, char in enumerate(name) if char == "."} - set(collected)
        self._raw_functions = {
            function.name: function for module in collected.values() for function in module.functions
        }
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
        self._context_aliases = frozenset(name for name in names.CONTEXT_ALIASES if name in manifest.symbols)
        self._manifest_modules: dict[str, set[str]] = {}
        for path, symbol in manifest.symbols.items():
            module, _, name = path.rpartition(".")
            if symbol.kind != "method" and not name.startswith("_"):
                self._manifest_modules.setdefault(module, set()).add(name)

        self._cache: dict[tuple[object, ...], object] = {}
        self._active: dict[tuple[object, ...], int] = {}
        self._reached: float = math.inf
        self._star_names: dict[str, frozenset[str]] = {}
        self._parsed: dict[str, libcst.BaseExpression | None] = {}

    # -- the questions -----------------------------------------------------------------------------------------

    def lookup(self, name: str, scope: Scope) -> str | None:
        """Return the qualified name ``name`` stands for in ``scope``; None for a local variable."""
        return self._lookup(name, scope) or None

    def resolve(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """
        Return the qualified name of a dotted expression evaluated in ``scope``.

        A method is named in the class that defines it, whether it is reached from the class, an instance or a typed
        attribute. When no known class defines it, the name is ``<class>.<attribute>`` for a value whose class is known
        (``fastapi.APIRouter.get``), else ``<name>.<attribute>`` for a receiver that has a name. Such a name is never
        that of a definition of the project.
        """
        found = self._path(expression, scope)
        if found or not isinstance(expression, libcst.Attribute):
            return found or None
        receiver = self.type_of(expression.value, scope) or self.resolve(expression.value, scope)
        if receiver is None or (self._is_module(receiver) and not self._is_defined(receiver)):
            return None
        name = f"{receiver}.{expression.attr.value}"
        return None if name in self._raw_functions or name in self._raw_classes else name

    def type_of(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of the value of ``expression`` evaluated in ``scope``."""
        return self._type(expression, scope) or None

    def instance_type(self, name: str) -> str | None:
        """Return the class of the module-level instance ``name``, of the project or of the manifest."""
        variable = self._variable(name)
        if variable is not None:
            return self._type_in(*variable) or None
        cls = None if self._is_defined(name) else self.manifest.class_of_instance(name)
        return None if cls is None else self.canonical(cls)

    def canonical(self, name: str) -> str:
        """Return the one name used here for a name outside the project."""
        symbol = self.manifest.symbols.get(name)
        return names.SPELLINGS.get(name, name) if symbol is None else symbol.name

    def mro(self, cls: str) -> list[str]:
        """
        Return the method resolution order of a class.

        It holds the classes of the project and of the manifest, and the external bases they name. ``UNKNOWN`` stands
        for a base that cannot be named, and for everything after the class itself when its bases have no order.
        """
        return [UNKNOWN if is_unknown(name) else name for name in self._order(cls)]

    def is_subclass(self, cls: str, base: str) -> bool:
        """Return whether ``cls`` is known to be ``base`` or to derive from it."""
        return base in self._order(cls)

    def find_method(self, cls: str, name: str, *, after: str | None = None) -> str | None:
        """
        Return the qualified name of the method (or nested class) ``name`` of ``cls``, in the class that defines it.

        With ``after``, start after that class of the order, as ``super()`` does. None when no class is known to define
        it, or when a class whose members are not known comes first.
        """
        order = self._order(cls)
        if after is not None:
            order = order[order.index(after) + 1 :] if after in order else []

        def in_project(raw: RawClass) -> str | None:
            found = None if name in raw.writes else self._name_in(raw.scope, name)
            return found if found and self._variable(found) is None else None

        return self._search(order, name, in_project, lambda current: self._manifest_method(current, name))

    def attribute_type(self, cls: str, name: str) -> str | None:
        """Return the class of the attribute ``name`` of the instances of ``cls``."""
        return self._search(
            self._order(cls),
            name,
            lambda raw: self._own_attribute(raw, name) or None,
            lambda current: names.ATTRIBUTE_TYPES.get((current, name)),
        )

    def _search(
        self,
        order: Sequence[str],
        name: str,
        in_project: Callable[[RawClass], str | None],
        in_manifest: Callable[[str], str | None],
    ) -> str | None:
        """
        Return what the first class of ``order`` that has ``name`` gives for it.

        The table lists only the members of kwik that change, so a kwik class without a row for ``name`` may still
        define it: after one, only kwik classes are searched. The search stops at any other class whose members are
        not known.
        """
        passed_kwik = False
        for current in order:
            raw = self._raw_classes.get(current)
            if current in self._ambiguous or (raw is not None and passed_kwik):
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

    def _memo[T](self, key: tuple[object, ...], compute: Callable[[], T], pending: T) -> T:
        """
        Compute the value of ``key`` once.

        A value that depends on itself is ``pending`` while it is computed: for a name, ``NOTHING``, because a name adds
        nothing to its own bindings. What is computed from that provisional value is not kept.
        """
        if key in self._cache:
            return cast("T", self._cache[key])
        if key in self._active:
            self._reached = min(self._reached, self._active[key])
            return pending
        depth = self._active[key] = len(self._active)
        outer, self._reached = self._reached, math.inf
        value = compute()
        del self._active[key]
        if self._reached >= depth:
            self._cache[key] = value
            self._reached = outer
        else:
            self._reached = min(outer, self._reached)
        return value

    # Modules and the kinds of names.

    def _is_module(self, name: str) -> bool:
        return name in self.module_scopes or name in self._packages

    def _is_defined(self, name: str) -> bool:
        """Tell whether ``name`` is a function, class or variable of the project."""
        return name in self._raw_functions or name in self._raw_classes or self._variable(name) is not None

    def _variable(self, name: str) -> tuple[Scope, str] | None:
        """Return the scope and name of a module or class variable of the project, None for any other name."""
        found = self._variables.get(name)
        if found is None or all(isinstance(b, Imported | Defined) for b in found[0].bindings[found[1]]):
            return None
        return found if self._name_in(*found) == name else None

    def _is_manifest_class(self, name: str) -> bool:
        symbol = self.manifest.symbols.get(name)
        return name in self._context_aliases or (symbol is not None and symbol.kind == "class")

    def _is_known_module(self, path: str | None) -> bool:
        return path is not None and (path in self.module_scopes or path in self._manifest_modules)

    def _is_class(self, name: str) -> bool:
        return name in self._raw_classes or name in names.EXTERNAL_CLASSES or self._is_manifest_class(name)

    # Star imports.

    def _names_from_stars(self, scope: Scope) -> frozenset[str]:
        if not scope.stars:
            return frozenset()
        if scope.name not in self._star_names:
            self._star_names[scope.name] = frozenset(
                name for path, _ in scope.stars for name in self._exports(path, frozenset({scope.name}))
            )
        return self._star_names[scope.name]

    def _exports(self, path: str | None, seen: frozenset[str]) -> set[str]:
        """Return the names ``from path import *`` binds."""
        if path is None or path in seen:
            return set()
        scope = self.module_scopes.get(path)
        if scope is None:
            return self._manifest_modules.get(path, set())
        declared = scope.bindings.get("__all__", [])
        if len(declared) == 1 and isinstance(declared[0], Assigned):
            listed = _strings(declared[0].value)
            if listed is not None:
                return set(listed)
        found = set(scope.bindings)
        for star, _ in scope.stars:
            found |= self._exports(star, seen | {path})
        return {name for name in found if not name.startswith("_")}

    def _stars_with(self, scope: Scope, name: str) -> list[str]:
        """Return the modules whose star import gives ``name`` its value in ``scope``, unless it is rebound later."""
        if name not in self._names_from_stars(scope):
            return []
        last = scope.last_bound.get(name, 0)
        seen = frozenset({scope.name})
        return [path for path, place in scope.stars if path and place > last and name in self._exports(path, seen)]

    def _has_unknown_star(self, scope: Scope) -> bool:
        return any(not self._is_known_module(path) for path, _ in scope.stars)

    def _hidden_by_unknown_star(self, scope: Scope, name: str) -> bool:
        """Tell whether a star import of a module that is not known comes after every binding of ``name``."""
        unknown = [place for path, place in scope.stars if not self._is_known_module(path)]
        if not unknown:
            return False
        seen = frozenset({scope.name})
        known = (
            place for path, place in scope.stars if self._is_known_module(path) and name in self._exports(path, seen)
        )
        return max(unknown) > max(scope.last_bound.get(name, 0), *known, 0)

    # Names.

    def _binds(self, scope: Scope, name: str) -> bool:
        return name in scope.bindings or name in self._names_from_stars(scope)

    def _binder(self, name: str, scope: Scope) -> Scope | None:
        """Return the scope whose binding of ``name`` the code of ``scope`` sees."""
        current: Scope | None = scope
        sees_class = True  # only the code directly in a class body sees the names of the class
        while current is not None:
            if name in current.redirects:
                return current.redirects[name]
            if (current.kind != "class" or sees_class) and self._binds(current, name):
                return current
            sees_class = sees_class and current.kind == "type_parameters"
            current = current.parent
        return None

    def _lookup(self, name: str, scope: Scope) -> str | None:
        if name in scope.inner_names:
            return None
        binder = self._binder(name, scope)
        if binder is not None:
            return self._name_in(binder, name)
        if self._has_unknown_star(self.module_scopes[scope.module]) or not hasattr(builtins, name):
            return None
        return f"builtins.{name}"

    def _name_in(self, scope: Scope, name: str) -> str | None:
        """Return what the bindings of ``name`` in ``scope`` stand for."""
        return self._memo(("name", scope, name), lambda: self._name_from_bindings(scope, name), NOTHING)

    def _name_from_bindings(self, scope: Scope, name: str) -> str | None:
        if self._hidden_by_unknown_star(scope, name):
            return None
        own = f"{scope.name}.{name}" if scope.kind in {"module", "class"} else None
        bindings = scope.bindings.get(name, [])
        targets = [self._target(binding, own) for binding in bindings]
        targets += [self._import(path, name) for path in self._stars_with(scope, name)]
        if bindings and len(targets) == len(bindings) and all(map(_binds_none, bindings)):
            return own
        return join(targets)

    def _target(self, binding: Binding, own: str | None) -> str | None:  # noqa: PLR0911
        """Return the definition a binding leads to; ``own`` is the name of the variable when it is one itself."""
        match binding:
            case Imported(path=None):
                return None
            case Imported(path=str(path), name=None):
                # ``import package.module as alias`` binds the attribute of the package, which the package may rebind.
                parent, _, last = path.rpartition(".")
                scope = self.module_scopes.get(parent)
                return self._import(parent, last) if scope is not None and self._binds(scope, last) else path
            case Imported(path=str(path), name=str(name)):
                return self._import(path, name)
            case Defined(name=name):
                return name
            case Assigned(value=value, scope=scope, annotation=None) if value is not None:
                if is_none(value):
                    return NOTHING
                found = self._path(value, scope)
                return own if found is None else found
            case _:
                return own

    def _import(self, module: str, name: str) -> str | None:
        """Return what ``from module import name`` gives."""
        scope = self.module_scopes.get(module)
        path = f"{module}.{name}"
        if scope is not None and self._binds(scope, name):
            found = self._name_in(scope, name)
            # ``from . import name`` in the package itself binds the name to its submodule.
            return path if found == NOTHING and self._is_module(path) else found
        if scope is not None or module in self._packages:
            return path if self._is_module(path) else None
        return self.canonical(path)

    def _path(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the definition a dotted expression leads to, None when there is none."""
        if isinstance(expression, libcst.Name):
            return self._lookup(expression.value, scope)
        if not isinstance(expression, libcst.Attribute):
            return None
        return self._memo(("path", expression, scope), lambda: self._attribute_path(expression, scope), None)

    def _attribute_path(self, expression: libcst.Attribute, scope: Scope) -> str | None:
        # ``NOTHING`` for the receiver is a name still being computed, as in ``x = x.attr``: its value is not known.
        receiver = self._path(expression.value, scope)
        if receiver:
            return self._member(receiver, expression.attr.value)
        type_ = None if receiver == NOTHING else self._type(expression.value, scope)
        return self.find_method(type_, expression.attr.value) if type_ else None

    def _member(self, name: str, attribute: str) -> str | None:
        """Return the definition of an attribute of a module, class or instance."""
        if name in self._raw_functions:
            return None
        if name in self._raw_classes:
            return self.find_method(name, attribute)
        variable = self._variable(name)
        if variable is not None:
            type_ = self._type_in(*variable)
            return self.find_method(type_, attribute) if type_ else None
        if self._is_module(name):
            return self._import(name, attribute)
        path = self.canonical(f"{name}.{attribute}")
        symbol = self.manifest.symbols.get(name)
        if path in self.manifest.symbols or symbol is None or symbol.kind == "module":
            return path
        cls = symbol.name if symbol.kind == "class" else self.instance_type(name)
        return None if cls is None else self.find_method(cls, attribute)

    # Types.

    def _type_of_name(self, name: str, scope: Scope) -> str | None:
        if name == "None":
            return NOTHING
        binder = None if name in scope.inner_names else self._binder(name, scope)
        return None if binder is None else self._type_in(binder, name)

    def _type_in(self, scope: Scope, name: str) -> str | None:
        """Return the type all the bindings of ``name`` in ``scope`` agree on."""
        return self._memo(
            ("type", scope, name),
            lambda: (
                None
                if self._hidden_by_unknown_star(scope, name)
                else join(
                    [
                        *(self._binding_type(binding) for binding in scope.bindings.get(name, [])),
                        *(self._imported_type(path, name) for path in self._stars_with(scope, name)),
                    ]
                )
            ),
            NOTHING,
        )

    def _binding_type(self, binding: Binding) -> str | None:  # noqa: PLR0911
        match binding:
            case Imported(path=str(path), name=str(name)):
                return self._imported_type(path, name)
            case Imported(path=str(path), name=None):
                parent, _, last = path.rpartition(".")
                scope = self.module_scopes.get(parent)
                return self._imported_type(parent, last) if scope is not None and self._binds(scope, last) else None
            case Assigned(annotation=annotation, scope=scope) if (
                annotation is not None and self._path(annotation, scope) not in WRAPPERS  # a bare Final or ClassVar
            ):
                return self._annotated(annotation, scope) or None
            case Assigned(value=value, scope=scope) if value is not None:
                return self._type(value, scope)
            case Entered(context=context, scope=scope, is_async=is_async):
                return self._entered_type(context, scope, is_async=is_async)
            case Received(function=function, position=position):
                if position == 0 and function.scope.owner is not None:
                    return function.scope.owner.name
                parameters = self._parameters(function)
                variadic = function.parameters[position][0].startswith("var_")
                return parameters[position].type if parameters and not variadic else None
            case _:
                return None

    def _imported_type(self, module: str, name: str) -> str | None:
        scope = self.module_scopes.get(module)
        if scope is not None:
            return self._type_in(scope, name) if self._binds(scope, name) else None
        return self.instance_type(self.canonical(f"{module}.{name}"))

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of the value of an expression, ``NOTHING`` for None."""
        if isinstance(expression, libcst.Name):
            return self._type_of_name(expression.value, scope)
        return self._memo(("value", expression, scope), lambda: self._value_type(expression, scope), None)

    def _value_type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:  # noqa: PLR0911
        match expression:
            case libcst.Await(expression=libcst.Call(func=libcst.Attribute() as method)):
                return self._method_result(method, scope, names.AWAITED_RESULTS)
            case libcst.Attribute():
                return self._attribute(expression, scope)
            case libcst.Call():
                return self._result(expression, scope)
            case libcst.NamedExpr(value=value):
                return self._type(value, scope)
            case libcst.IfExp(body=body, orelse=orelse):
                return join([self._type(body, scope), self._type(orelse, scope)])
            case libcst.BooleanOperation(left=left, operator=libcst.Or(), right=right):
                return join([self._type(left, scope), self._type(right, scope)])
            case _:
                return None

    def _attribute(self, expression: libcst.Attribute, scope: Scope) -> str | None:
        name = expression.attr.value
        receiver = self._path(expression.value, scope)
        if receiver and self._is_module(receiver) and not self._is_defined(receiver):
            return self._imported_type(receiver, name)
        if receiver and (instance := self.instance_type(self.canonical(f"{receiver}.{name}"))):
            return instance
        type_ = self._type(expression.value, scope)
        found = self.attribute_type(type_, name) if type_ else None
        if found is None and self._is_app_session_factory(expression, scope):
            return names.SESSIONMAKER
        return found

    def _is_app_session_factory(self, expression: libcst.Attribute, scope: Scope) -> bool:
        """Tell whether an expression is ``app.state.SessionLocal``, for a name or attribute ``app`` or a FastAPI."""
        state, factory = names.APP_SESSION_FACTORY
        holder = expression.value
        if expression.attr.value != factory or not isinstance(holder, libcst.Attribute) or holder.attr.value != state:
            return False
        app = holder.value
        type_ = self._type(app, scope)
        if type_:
            return self.is_subclass(type_, names.FASTAPI)
        path = self._path(app, scope)
        if path and self._is_module(path) and not self._is_defined(path):
            return False
        last = app.attr if isinstance(app, libcst.Attribute) else app
        return isinstance(last, libcst.Name) and last.value == "app"

    def _result(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the class of what a call gives: an instance, or the result of a known factory."""
        callee = self._path(without_subscript(call.func), scope)
        if factory := names.FACTORY_RESULTS.get(callee or "") or names.LIBRARY_FACTORIES.get(callee or ""):
            return factory
        cls = self._denoted(callee) if callee else None
        if cls == names.SESSIONMAKER:
            return self._session_factory(call, scope)
        if cls and self._is_class(cls):
            return cls
        if isinstance(call.func, libcst.Attribute) and (
            result := self._method_result(call.func, scope, names.METHOD_RESULTS)
        ):
            return result
        type_ = self._type(call.func, scope)
        if not type_:
            return None
        makers = {names.SESSIONMAKER: names.SESSION, names.ASYNC_SESSIONMAKER: names.ASYNC_SESSION}
        return next((session for maker, session in makers.items() if self.is_subclass(type_, maker)), None)

    def _method_result(
        self, method: libcst.Attribute, scope: Scope, results: Mapping[tuple[str, str], str]
    ) -> str | None:
        """Return what calling ``<receiver>.<method>`` gives, by ``results``, unless the project redefines it."""
        receiver = self._type(method.value, scope)
        name = method.attr.value
        if not receiver or self.find_method(receiver, name) in self._raw_functions:
            return None
        return next(
            (result for (cls, called), result in results.items() if called == name and self.is_subclass(receiver, cls)),
            None,
        )

    def _session_factory(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the class of ``sessionmaker(...)`` by the sessions it makes: ``class_`` may name an async one."""
        made = _argument(call, None, "class_")
        if made is None:
            unpacked = any(arg.star == "**" for arg in call.args)
            return None if unpacked else names.SESSIONMAKER
        cls = self._annotated(made, scope)
        if cls and self.is_subclass(cls, names.ASYNC_SESSION):
            return names.ASYNC_SESSIONMAKER
        return names.SESSIONMAKER if cls and self.is_subclass(cls, names.SESSION) else None

    def _entered_type(self, context: libcst.BaseExpression, scope: Scope, *, is_async: bool) -> str | None:
        """Return the class of ``target`` in ``with context as target``."""
        found: str | None = None
        match context:
            case libcst.Call(func=libcst.Attribute(value=receiver, attr=libcst.Name(value="transaction"))) if (
                runner := self._type(receiver, scope)
            ) and self.is_subclass(runner, names.ASYNC_RUNNER):
                found = names.ASYNC_SESSION
            case libcst.Call(func=libcst.Attribute() as method) if entered := self._method_result(
                method, scope, names.ENTERED_RESULTS
            ):
                found = entered
            case libcst.Call(func=function):
                found = names.SESSION_CONTEXTS.get(self._path(function, scope) or "")
        if found is None:
            type_ = self._type(context, scope)
            if type_ == NOTHING:
                return NOTHING  # ``with x as x``: what the name adds to itself
            # A session gives itself; what any other object gives is not known.
            sessions = (names.SESSION, names.ASYNC_SESSION)
            found = type_ if type_ and any(self.is_subclass(type_, session) for session in sessions) else None
        return names.ASYNC_SESSION if is_async and found == names.SESSION else found

    def _own_attribute(self, raw: RawClass, name: str) -> str | None:
        """Return the type a class itself gives to an attribute: its annotation, else what its assignments agree on."""
        bindings = raw.scope.bindings.get(name, [])
        if any(isinstance(b, Defined) for b in bindings):
            return None
        chosen = [b for b in bindings if is_annotated(b)] or [*bindings, *raw.writes.get(name, [])]
        return self._memo(("attribute", raw, name), lambda: join(map(self._binding_type, chosen)), NOTHING)

    # Annotations.

    def _annotated(  # noqa: PLR0911
        self, node: libcst.BaseExpression, scope: Scope, *, follow: bool = True
    ) -> str | None:
        """Return the class an annotation names, ``NOTHING`` for None; without ``follow``, aliases are not replaced."""
        match node:
            case libcst.SimpleString():
                parsed = self._parse(node)
                return None if parsed is None else self._annotated(parsed, scope, follow=follow)
            case libcst.Name(value="None"):
                return NOTHING
            case libcst.BinaryOperation(left=left, operator=libcst.BitOr(), right=right):
                return join(self._annotated(part, scope, follow=follow) for part in (left, right))
            case libcst.Subscript(value=value):
                form = self._path(value, scope)
                arguments = _elements(node)
                if form in WRAPPERS and arguments:
                    return self._annotated(arguments[0], scope, follow=follow)
                if form in UNIONS:
                    return join(self._annotated(argument, scope, follow=follow) for argument in arguments)
                if form == names.MAPPED and arguments:
                    return self._mapped(arguments[0], scope, follow=follow)
                class_ = self._named_class(value, scope, follow=True)
                if not class_ or self._variable(class_) is not None:
                    return None  # an item of an object, not a generic class
                return class_ if follow else form
            case _:
                return self._named_class(node, scope, follow=follow)

    def _mapped(self, node: libcst.BaseExpression, scope: Scope, *, follow: bool) -> str | None:
        """Return the class of ``X`` in ``Mapped[X]``; a collection, ``Mapped[list[X]]``, is unknown."""
        value = self._parse(node) if isinstance(node, libcst.SimpleString) else node
        if value is None:
            return None
        if isinstance(value, libcst.Subscript) and self._path(value.value, scope) not in WRAPPERS | UNIONS:
            return None
        return self._annotated(value, scope, follow=follow)

    def _parse(self, node: libcst.SimpleString) -> libcst.BaseExpression | None:
        text = (_string(node) or "").strip()
        if text not in self._parsed:
            try:
                self._parsed[text] = libcst.parse_expression(text)
            except libcst.ParserSyntaxError:
                self._parsed[text] = None
        return self._parsed[text]

    def _named_class(self, node: libcst.BaseExpression, scope: Scope, *, follow: bool) -> str | None:
        name = self._path(node, scope)
        if not name or name in WRAPPERS or not (class_ := self._denoted(name)):
            return None
        return class_ if follow else name

    def _denoted(self, name: str) -> str | None:
        """Return the class a name denotes, following the aliases of the project; None when it is something else."""
        if name in self._raw_classes:
            return name
        if name in self._raw_functions:
            return None
        variable = self._variable(name)
        if variable is None:
            return None if self._is_module(name) else name
        scope, last = variable
        return self._memo(("alias", scope, last), lambda: self._aliased(name, scope.bindings[last]), NOTHING) or None

    def _aliased(self, name: str, bindings: Sequence[Binding]) -> str | None:
        """Return the class the variable ``name`` is an alias of, or ``name`` itself when a call made the class."""
        if len(bindings) != 1:
            return None
        match bindings[0]:
            case TypeAliased(value=value, scope=scope):
                return self._annotated(value, scope)
            case Assigned(value=value, scope=scope, annotation=annotation) if value is not None:
                if annotation is not None and self._path(annotation, scope) not in TYPE_ALIASES:
                    return None
                if isinstance(value, libcst.Call):
                    is_class = self.resolve(value.func, scope) not in TYPE_VARIABLES and not self._type(value, scope)
                    return name if is_class else None
                return self._annotated(value, scope)
            case _:
                return None

    # Parameters.

    def _parameters(self, raw: RawFunction) -> tuple[Parameter, ...]:
        def compute() -> tuple[Parameter, ...]:
            given = self._fixture_parameters(raw)
            return tuple(self._parameter(kind, param, raw, given) for kind, param in raw.parameters)

        return self._memo(("parameters", raw), compute, ())

    def _parameter(self, kind: ParameterKind, param: libcst.Param, raw: RawFunction, given: set[str]) -> Parameter:
        name, annotation, type_ = param.name.value, None, None
        spec = self.manifest.fixtures.get(name) if name in given else None
        if param.annotation is not None:
            # The annotation wins over the fixture's type.
            node = param.annotation.annotation
            annotation = self._annotated(node, raw.outer, follow=False) or None
            type_ = self._annotated(node, raw.outer) or None
        elif spec is not None and not {name, ANY_FIXTURE} & self._project_fixtures():
            # A project fixture of the name may replace kwik's for this test: the fixture graph decides that.
            type_ = self._manifest_type(spec.type)
        return Parameter(
            name, kind, annotation, type_, param.default is not None, fixture=None if spec is None else name
        )

    def _project_fixtures(self) -> frozenset[str]:
        """Return the names of the fixtures the project defines, anywhere."""
        return self._memo(("fixtures",), self._find_fixtures, frozenset())

    def _find_fixtures(self) -> frozenset[str]:
        found: set[str] = set()
        for raw in self._raw_functions.values():
            for decorator in raw.node.decorators:
                expression = decorator.decorator
                call = expression if isinstance(expression, libcst.Call) else None
                if self.resolve(expression if call is None else call.func, raw.enclosing) not in FIXTURE_DECORATORS:
                    continue
                given = None if call is None else _argument(call, None, "name")
                found.add(raw.node.name.value if given is None else _string(given) or ANY_FIXTURE)
        return frozenset(found)

    def _manifest_type(self, text: str) -> str | None:
        head = text.partition("[")[0].strip()
        if head == "None" or "|" in head:
            return None
        return self.canonical(head if "." in head else f"builtins.{head}")

    def _pytest_role(self, raw: RawFunction) -> PytestRole | None:
        if FIXTURE_DECORATORS & set(self._decorators(raw)):
            return "fixture"
        module = raw.scope.module.rpartition(".")[2]
        if not raw.node.name.value.startswith("test") or not (module.startswith("test_") or module.endswith("_test")):
            return None
        enclosing = raw.enclosing
        while enclosing.kind == "class" and enclosing.parent is not None:
            if not enclosing.name.rpartition(".")[2].startswith("Test"):
                return None
            enclosing = enclosing.parent
        return "test" if enclosing.kind == "module" else None

    def _fixture_parameters(self, raw: RawFunction) -> set[str]:
        """Return the parameters of a test or fixture that pytest fills with fixtures."""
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
                    argnames = _argument(call, 0, "argnames")
                    text = None if argnames is None else _string(argnames)
                    listed = _strings(argnames) if text is None else [name.strip() for name in text.split(",")]
                    if listed is None:
                        return set()  # any parameter may be a value of the test
                    given.update(listed)
                elif callee in PATCHES and _argument(call, PATCHES[callee], "new") is None:
                    mocks += 1
        return set(requested[mocks:]) - given

    # Class hierarchies.

    def _class_bases(self, raw: RawClass) -> tuple[str, ...]:
        """Return the bases of a class; one that cannot be named is unlike any other class."""
        found = []
        for position, arg in enumerate(raw.node.bases):
            name = None if arg.star else self._annotated(arg.value, raw.outer)
            found.append(name or f"{UNKNOWN}{raw.name}:{position}")
        return tuple(found)

    def _bases(self, cls: str) -> tuple[str, ...]:
        raw = self._raw_classes.get(cls)
        if raw is not None:
            return self._memo(("bases", raw), lambda: self._class_bases(raw), (f"{UNKNOWN}{cls}",))
        if cls in self._context_aliases:
            return (names.CONTEXT,)
        symbol = self.manifest.symbols.get(cls)
        return () if symbol is None else tuple(map(self.canonical, symbol.bases))

    def _manifest_method(self, cls: str, name: str) -> str | None:
        if name in self.manifest.protocols.get(cls, ()):
            return f"{cls}.{name}"
        symbol = self.manifest.symbols.get(f"{cls}.{name}")
        return symbol.name if symbol is not None and symbol.kind == "method" else None

    def _order(self, cls: str) -> list[str]:
        """Return the resolution order of a class; what cannot be named is unlike anything else in it."""

        def compute() -> list[str]:
            merged = None
            if cls not in self._ambiguous and not self._derives_from_itself(cls):
                bases = self._bases(cls)
                merged = _merge([*(self._order(base) for base in bases), [*bases]])
            return unordered if merged is None else [cls, *merged]

        unordered = [cls, f"{UNKNOWN}{cls}"]
        return self._memo(("order", cls), compute, unordered)

    def _derives_from_itself(self, cls: str) -> bool:
        seen: set[str] = set()
        pending = [*self._bases(cls)]
        while pending:
            base = pending.pop()
            if base == cls:
                return True
            if base not in seen:
                seen.add(base)
                pending += self._bases(base)
        return False

    # Decorators.

    def _decorators(self, raw: RawFunction | RawClass) -> tuple[str, ...]:
        return tuple(
            self.resolve(d.decorator.func if isinstance(d.decorator, libcst.Call) else d.decorator, raw.enclosing)
            or UNKNOWN
            for d in raw.node.decorators
        )
