"""
What each scope of a module binds, collected in one traversal per module.

Nothing is resolved here: a binding keeps the syntax that gives the name its value, and ``symbols`` reads it.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

import libcst
from libcst.helpers import get_absolute_module_from_package_for_import, get_full_name_for_node

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from kwik_migrate.convert.imports import ImportRoots
    from kwik_migrate.index import ModuleInfo

ScopeCategory = Literal["module", "class", "function", "type_parameters"]
Receiver = Literal["instance", "class"]
ParameterKind = Literal["positional_only", "positional", "var_positional", "keyword_only", "var_keyword"]

LOCALS = "<locals>"
GET_FIXTURE = "getfixturevalue"
"""The method of the ``request`` of pytest that gives a fixture by its name."""
IMPLICIT_CLASS_METHODS = frozenset({"__new__", "__init_subclass__", "__class_getitem__"})
DECLARED = "declared_attr"
"""SQLAlchemy calls a method under ``declared_attr``, or under a modifier of it, with the class."""
ADDING: dict[str, tuple[int | None, ...]] = {
    **dict.fromkeys(("add", "append", "appendleft", "insert", "put", "put_nowait", "setdefault"), ()),
    **dict.fromkeys(("extend", "extendleft", "update"), (None,)),
}
"""The methods of containers that add their last argument, or its items, each with the path to what is added."""
HYBRID_CLASS_LEVEL = (".expression", ".comparator")
"""SQLAlchemy calls a method under ``<hybrid>.expression``, also ``<hybrid>.inplace.expression``, with the class."""


@dataclass(frozen=True, eq=False)
class Imported:
    """``import path``, or ``from path import name``; ``path`` is None for a relative import above the top package."""

    path: str | None
    name: str | None = None


@dataclass(frozen=True, eq=False)
class Defined:
    """A ``def`` or ``class`` statement."""

    name: str


@dataclass(frozen=True, eq=False)
class Assigned:
    """``name = value``, evaluated in ``scope``; ``annotation`` when the assignment has one."""

    value: libcst.BaseExpression | None
    scope: Scope
    annotation: libcst.BaseExpression | None = None


@dataclass(frozen=True, eq=False)
class TypeAliased:
    """``type name = value``."""

    value: libcst.BaseExpression
    scope: Scope


@dataclass(frozen=True, eq=False)
class Entered:
    """``with context as name``."""

    context: libcst.BaseExpression
    scope: Scope
    is_async: bool


@dataclass(frozen=True, eq=False)
class Received:
    """The parameter at ``position`` of ``function``."""

    function: RawFunction
    position: int


@dataclass(frozen=True, eq=False)
class Derived:
    """
    A name bound to a part of ``source``, or to what it gives: an unpacking, a loop, a pattern.

    ``path`` leads there from the source, from item to item: each step is the position of the item, or None for any.
    ``key`` is the one that code gives it in the container which it is added to.
    """

    source: libcst.BaseExpression
    scope: Scope
    path: tuple[int | None, ...] = ()
    key: libcst.BaseExpression | None = None
    is_rest: bool = False
    """The name is starred: it has a list of some of the items there."""


@dataclass(frozen=True, eq=False)
class TypeParameter:
    """The type parameter ``name: bound`` of a function, class or alias; the bound is evaluated in ``scope``."""

    bound: libcst.BaseExpression | None
    scope: Scope


@dataclass(frozen=True, eq=False)
class Opaque:
    """A name bound in a way that says nothing about its value."""


Binding = Imported | Defined | Assigned | TypeAliased | Entered | Received | Derived | TypeParameter | Opaque
OPAQUE = Opaque()


@dataclass(eq=False)
class Scope:
    """The names a module, class or function binds; ``name`` is its qualified name."""

    kind: ScopeCategory
    module: str
    name: str
    parent: Scope | None = None
    bindings: dict[str, list[Binding]] = field(default_factory=dict)
    inner_names: set[str] = field(default_factory=set)
    """Names bound by a comprehension or a lambda directly in this scope: inside it they may be another object."""
    inner_bindings: dict[str, list[Binding]] = field(default_factory=dict)
    """What those comprehensions bind them to."""
    added: dict[str, list[Derived]] = field(default_factory=dict)
    """What the code of this scope adds to the container that a name stands for, as in ``x.append(value)``."""
    redirects: dict[str, Scope] = field(default_factory=dict)
    """The scope of each name declared ``global`` or ``nonlocal``."""
    nonlocals: set[str] = field(default_factory=set)
    stars: list[tuple[str | None, int]] = field(default_factory=list)
    """The module of each ``from module import *``, with its place in the order of the bindings."""
    last_bound: dict[str, int] = field(default_factory=dict)
    clock: int = 0
    loaded: set[str] = field(default_factory=set)
    """Of a module: the modules that imports anywhere in it name, and their packages."""
    self_name: str | None = None
    owner: RawClass | None = None
    """The class of a method whose first parameter is an instance or the class itself."""
    receiver: Receiver | None = None
    """Which of them it is; None when it is not known."""

    def bind(self, name: str, binding: Binding) -> None:
        """Add a binding of ``name`` made by the code of this scope."""
        target = self.redirects.get(name, self)
        target.bindings.setdefault(name, []).append(binding)
        if target is self:
            self.last_bound[name] = self.tick()

    def tick(self) -> int:
        """Return the next place in the order of the bindings."""
        self.clock += 1
        return self.clock

    def child_name(self, name: str) -> str:
        """Return the qualified name of a definition in this scope."""
        return f"{self.name}.{LOCALS}.{name}" if self.kind == "function" else f"{self.name}.{name}"


@dataclass(eq=False)
class RawFunction:
    """A function; ``outer`` is the scope that evaluates its annotations, ``enclosing`` the one that defines it."""

    name: str
    node: libcst.FunctionDef
    enclosing: Scope
    outer: Scope
    scope: Scope
    parameters: list[tuple[ParameterKind, libcst.Param]]
    is_generator: bool = False
    returned: list[libcst.BaseExpression] = field(default_factory=list)
    """The values of its ``return`` statements."""
    yielded: list[libcst.BaseExpression] = field(default_factory=list)
    delegated: set[libcst.BaseExpression] = field(default_factory=set)
    """Those of the yielded values that ``yield from`` reads, which give what the function yields."""
    calls: list[libcst.Call] = field(default_factory=list)
    """All calls in its own code."""
    constructor_calls: list[libcst.Call] = field(default_factory=list)
    """Its calls of ``<something>.__init__``."""
    asked: list[libcst.Call] = field(default_factory=list)
    """The calls of ``<something>.getfixturevalue`` in it, also in the functions that it defines."""


@dataclass(eq=False)
class RawClass:
    """A class; ``writes`` holds the assignments to ``self.<name>`` in its methods."""

    name: str
    node: libcst.ClassDef
    enclosing: Scope
    outer: Scope
    scope: Scope
    writes: dict[str, list[Binding]] = field(default_factory=dict)


@dataclass(eq=False)
class ModuleScopes:
    """The scope of a module and the functions and classes defined anywhere in it, in source order."""

    scope: Scope
    functions: list[RawFunction]
    classes: list[RawClass]


def collect(info: ModuleInfo, imports: ImportRoots | None = None) -> ModuleScopes:
    """Collect the scopes of a module; ``imports`` locates what tests import from the directories of tests."""
    collector = _Collector(info, imports)
    info.wrapper.module.visit(collector)
    # A nonlocal name is the one an enclosing function binds anywhere in its body, also after the inner function.
    for scope in collector.scopes:  # outer scopes first
        for name in sorted(scope.nonlocals):
            target = _enclosing_binder(scope, name)
            if target is not None:
                target.bindings.setdefault(name, []).extend(scope.bindings.pop(name, []))
                scope.redirects[name] = target
    return ModuleScopes(collector.module, collector.functions, collector.classes)


def _enclosing_binder(scope: Scope, name: str) -> Scope | None:
    current = scope.parent
    while current is not None:
        if current.kind == "function":
            if name in current.redirects:
                return current.redirects[name]
            if name in current.bindings:
                return current
        current = current.parent
    return None


def parameters_of(node: libcst.Parameters) -> Iterator[tuple[ParameterKind, libcst.Param]]:
    """Yield the parameters of a function or lambda, each with its kind."""
    yield from (("positional_only", p) for p in node.posonly_params)
    yield from (("positional", p) for p in node.params)
    if isinstance(node.star_arg, libcst.Param):
        yield "var_positional", node.star_arg
    yield from (("keyword_only", p) for p in node.kwonly_params)
    if node.star_kwarg is not None:
        yield "var_keyword", node.star_kwarg


def _receiver(node: libcst.FunctionDef, parameter: str) -> Receiver | None:
    """Tell what the first parameter of a method stands for; None for the ``cls`` of an unknown decorator."""
    decorators = [d.decorator.func if isinstance(d.decorator, libcst.Call) else d.decorator for d in node.decorators]
    for name in (get_full_name_for_node(decorator) or "" for decorator in decorators):
        if name == "classmethod" or DECLARED in name.split(".") or name.endswith(HYBRID_CLASS_LEVEL):
            return "class"
    if node.name.value in IMPLICIT_CLASS_METHODS:
        return "class"
    return None if parameter == "cls" else "instance"


def _is_static(node: libcst.FunctionDef) -> bool:
    return any(isinstance(d.decorator, libcst.Name) and d.decorator.value == "staticmethod" for d in node.decorators)


class _Collector(libcst.CSTVisitor):
    """Record every binding of a module in the scope Python gives it."""

    def __init__(self, info: ModuleInfo, imports: ImportRoots | None) -> None:
        super().__init__()
        self.imports = imports
        self.package = info.name if info.path.name == "__init__.py" else info.name.rpartition(".")[0]
        self.module = Scope("module", info.name, info.name)
        self.functions: list[RawFunction] = []
        self.classes: list[RawClass] = []
        self.scopes: list[Scope] = []
        self.scope = self.module
        self.function: RawFunction | None = None
        self.around: tuple[RawFunction, ...] = ()
        """The functions around the code that is read, the innermost last, also through classes."""
        self.subjects: list[libcst.BaseExpression] = []

    # -- scopes ------------------------------------------------------------------------------------------------

    def _outer(self, name: str, parameters: libcst.TypeParameters | None) -> Scope:
        """Return the scope of the header of a definition: the current one, plus its type parameters."""
        if parameters is None:
            return self.scope
        outer = Scope("type_parameters", self.module.name, name, self.scope)
        for item in parameters.params:
            param = item.param
            bound = TypeParameter(param.bound, outer) if isinstance(param, libcst.TypeVar) else OPAQUE
            outer.bind(param.name.value, bound)
        return outer

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        enclosing, enclosing_function = self.scope, self.function
        name = enclosing.child_name(node.name.value)
        enclosing.bind(node.name.value, Defined(name))
        for decorator in node.decorators:
            decorator.visit(self)
        node.params.visit(self)

        outer = self._outer(name, node.type_parameters)
        scope = Scope("function", self.module.name, name, outer)
        function = RawFunction(name, node, enclosing, outer, scope, list(parameters_of(node.params)))
        self.functions.append(function)
        self.scopes.append(scope)
        for position, (kind, param) in enumerate(function.parameters):
            scope.bind(param.name.value, Received(function, position))
            if position == 0 and enclosing.kind == "class" and kind.startswith("positional") and not _is_static(node):
                scope.self_name = param.name.value
                scope.receiver = _receiver(node, param.name.value)
                scope.owner = next(c for c in reversed(self.classes) if c.scope is enclosing)

        self.scope, self.function = scope, function
        self.around = (*self.around, function)
        node.body.visit(self)
        self.around = self.around[:-1]
        self.scope, self.function = enclosing, enclosing_function
        return False

    def visit_ClassDef(self, node: libcst.ClassDef) -> bool:
        enclosing, enclosing_function = self.scope, self.function
        name = enclosing.child_name(node.name.value)
        enclosing.bind(node.name.value, Defined(name))
        for part in (*node.decorators, *node.bases, *node.keywords):
            part.visit(self)

        outer = self._outer(name, node.type_parameters)
        scope = Scope("class", self.module.name, name, outer)
        self.classes.append(RawClass(name, node, enclosing, outer, scope))
        self.scopes.append(scope)
        self.scope, self.function = scope, None
        node.body.visit(self)
        self.scope, self.function = enclosing, enclosing_function
        return False

    def visit_Lambda(self, node: libcst.Lambda) -> None:
        self.scope.inner_names.update(param.name.value for _, param in parameters_of(node.params))

    def visit_CompFor(self, node: libcst.CompFor) -> None:
        for name, path in _bound_items(node.target, (None,)):
            self.scope.inner_names.add(name.value)
            self.scope.inner_bindings.setdefault(name.value, []).append(Derived(node.iter, self.scope, path))

    def visit_Yield(self, node: libcst.Yield) -> None:
        if self.function is not None:
            self.function.is_generator = True
            value = node.value.item if isinstance(node.value, libcst.From) else node.value
            if value is not None:
                self.function.yielded.append(value)
            if isinstance(node.value, libcst.From):
                self.function.delegated.add(node.value.item)

    def visit_Call(self, node: libcst.Call) -> None:
        if self.function is not None:
            self.function.calls.append(node)
            if isinstance(node.func, libcst.Attribute) and node.func.attr.value == "__init__":
                self.function.constructor_calls.append(node)
        if isinstance(node.func, libcst.Attribute) and node.func.attr.value == GET_FIXTURE:
            for function in self.around:
                function.asked.append(node)
        match node:
            case libcst.Call(
                func=libcst.Attribute(value=libcst.Name(value=name), attr=libcst.Name(value=method)), args=[first, *_]
            ) if method in ADDING:
                added = self.scope.added.setdefault(name, [])
                for arg in node.args if method == "update" else node.args[-1:]:
                    if arg.keyword is not None:
                        key = libcst.SimpleString(repr(arg.keyword.value))
                        added.append(Derived(arg.value, self.scope, (), key))
                    else:
                        key = first.value if method == "setdefault" else None
                        added.append(Derived(arg.value, self.scope, ADDING[method], key))

    def visit_Return(self, node: libcst.Return) -> None:
        if self.function is not None and node.value is not None:
            self.function.returned.append(node.value)

    def visit_Global(self, node: libcst.Global) -> None:
        if self.scope is not self.module:
            self.scope.redirects.update((item.name.value, self.module) for item in node.names)

    def visit_Nonlocal(self, node: libcst.Nonlocal) -> None:
        self.scope.nonlocals.update(item.name.value for item in node.names)

    # -- bindings ----------------------------------------------------------------------------------------------

    def _bind_target(self, target: libcst.BaseExpression, binding: Binding) -> None:
        if isinstance(target, libcst.Name):
            self.scope.bind(target.value, binding)
        elif isinstance(target, libcst.Attribute):
            owner = self._owner_of(target.value)
            if owner is not None:
                owner.writes.setdefault(target.attr.value, []).append(binding)
        elif isinstance(target, libcst.Tuple | libcst.List):
            match binding:
                case Assigned(value=value) if value is not None:
                    binding = Derived(value, self.scope)
                case Entered(context=context):
                    binding = Derived(context, self.scope)
            for element, step in zip(target.elements, _steps(target), strict=True):
                is_rest = isinstance(element, libcst.StarredElement)
                self._bind_target(element.value, _part_of(binding, step, is_rest=is_rest))
        elif isinstance(target, libcst.Subscript) and isinstance(target.value, libcst.Name):
            self._note_subscript(target.value.value, target, binding)

    def _note_subscript(self, name: str, target: libcst.Subscript, binding: Binding) -> None:
        """Note what ``name[key] = value`` adds, also as one of several targets that share a value."""
        place = target.slice[0].slice
        key = place.value if isinstance(place, libcst.Index) and len(target.slice) == 1 else None
        match binding:
            case Assigned(value=source) if source is not None:
                path: tuple[int | None, ...] = ()
            case Derived(source=source, path=path) if path:
                pass
            case _:
                return
        self.scope.added.setdefault(name, []).append(Derived(source, self.scope, path, key))

    def _owner_of(self, receiver: libcst.BaseExpression) -> RawClass | None:
        """Return the class whose instance ``receiver`` is, when it is the ``self`` of an enclosing method."""
        if not isinstance(receiver, libcst.Name):
            return None
        scope: Scope | None = self.scope
        while scope is not None:
            if scope.kind == "function" and receiver.value in scope.bindings:
                return scope.owner if receiver.value == scope.self_name else None
            scope = scope.parent
        return None

    def visit_Assign(self, node: libcst.Assign) -> None:
        for target in node.targets:
            self._bind_target(target.target, Assigned(node.value, self.scope))

    def visit_AnnAssign(self, node: libcst.AnnAssign) -> None:
        self._bind_target(node.target, Assigned(node.value, self.scope, node.annotation.annotation))

    def visit_AugAssign(self, node: libcst.AugAssign) -> None:
        self._bind_target(node.target, Derived(node.value, self.scope))

    def visit_NamedExpr(self, node: libcst.NamedExpr) -> None:
        self._bind_target(node.target, Assigned(node.value, self.scope))

    def visit_TypeAlias(self, node: libcst.TypeAlias) -> None:
        self.scope.bind(node.name.value, TypeAliased(node.value, self._outer(node.name.value, node.type_parameters)))

    def visit_With(self, node: libcst.With) -> None:
        for item in node.items:
            if item.asname is not None:
                self._bind_target(item.asname.name, Entered(item.item, self.scope, node.asynchronous is not None))

    def visit_For(self, node: libcst.For) -> None:
        self._bind_target(node.target, Derived(node.iter, self.scope, (None,)))

    def visit_ExceptHandler(self, node: libcst.ExceptHandler) -> None:
        if node.name is not None:
            self._bind_target(node.name.name, OPAQUE)

    def visit_ExceptStarHandler(self, node: libcst.ExceptStarHandler) -> None:
        if node.name is not None:
            self._bind_target(node.name.name, OPAQUE)

    def visit_Match(self, node: libcst.Match) -> None:
        self.subjects.append(node.subject)

    def leave_Match(self, original_node: libcst.Match) -> None:  # noqa: ARG002
        self.subjects.pop()

    def _bind_pattern(self, name: libcst.Name | None) -> None:
        if name is not None:
            self.scope.bind(name.value, Derived(self.subjects[-1], self.scope))

    def visit_MatchAs(self, node: libcst.MatchAs) -> None:
        self._bind_pattern(node.name)

    def visit_MatchStar(self, node: libcst.MatchStar) -> None:
        self._bind_pattern(node.name)

    def visit_MatchMapping(self, node: libcst.MatchMapping) -> None:
        self._bind_pattern(node.rest)

    def _full_name(self, path: str, names: Sequence[str] = ()) -> str:
        return path if self.imports is None else self.imports.full_name(self.module.name, path, names)

    def _load(self, path: str) -> None:
        parts = path.split(".")
        self.module.loaded.update(".".join(parts[: count + 1]) for count in range(len(parts)))

    def visit_Expr(self, node: libcst.Expr) -> None:
        match node.value:
            case libcst.Call(func=libcst.Attribute(value=libcst.Name(value="__all__"))):
                self.module.bind("__all__", OPAQUE)  # ``__all__.append(...)``: its first value is not all of it

    def visit_Import(self, node: libcst.Import) -> None:
        for alias in node.names:
            written = get_full_name_for_node(alias.name) or ""
            path = self._full_name(written)
            self._load(path)
            if alias.asname is None:
                top, dot, rest = written.partition(".")
                self.scope.bind(top, Imported(path.removesuffix(f"{dot}{rest}") if path.endswith(written) else top))
            else:
                self._bind_target(alias.asname.name, Imported(path))

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> None:
        path = get_absolute_module_from_package_for_import(self.package, node)
        if path is not None and not node.relative:
            aliases = () if isinstance(node.names, libcst.ImportStar) else node.names
            taken = [get_full_name_for_node(alias.name) or "" for alias in aliases]
            path = self._full_name(path, taken)
        self._load(path or "")
        if isinstance(node.names, libcst.ImportStar):
            self.scope.stars.append((path, self.scope.tick()))
            return
        for alias in node.names:
            name = get_full_name_for_node(alias.name)
            target = libcst.Name(name or "") if alias.asname is None else alias.asname.name
            self._bind_target(target, Imported(path, name))


def bound_names(target: libcst.BaseExpression) -> Iterator[libcst.Name]:
    """Yield the names an assignment to ``target`` binds."""
    yield from (name for name, _ in _bound_items(target, ()))


def _bound_items(
    target: libcst.BaseExpression, path: tuple[int | None, ...]
) -> Iterator[tuple[libcst.Name, tuple[int | None, ...]]]:
    """Yield the names an assignment to ``target`` binds, with the path to their items from what is at ``path``."""
    if isinstance(target, libcst.Name):
        yield target, path
    elif isinstance(target, libcst.Tuple | libcst.List):
        for element, step in zip(target.elements, _steps(target), strict=True):
            yield from _bound_items(element.value, (*path, *step))


def _part_of(binding: Binding, step: tuple[int | None, ...], *, is_rest: bool) -> Binding:
    """Return the binding of a part of what a name is bound to."""
    if not isinstance(binding, Derived):
        return binding
    return replace(binding, path=(*binding.path, *step), is_rest=is_rest)


def _steps(target: libcst.Tuple | libcst.List) -> Iterator[tuple[int | None, ...]]:
    """Yield the step to what each element of a target gets: a starred one gets a list of items."""
    is_counted = True
    for position, element in enumerate(target.elements):
        if isinstance(element, libcst.StarredElement):
            is_counted = False
            yield ()
        else:
            yield (position if is_counted else None,)
