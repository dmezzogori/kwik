"""
The places in the code of a project where something is called, read, entered or registered, collected in one traversal.

Nothing is decided here: a site keeps its syntax and the scope that evaluates it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert.scopes import bound_names, parameters_of
from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex


Use = Literal["argument", "item", "value"]
"""
What is done with a function that is named and not called: it is given to a call, put in a list, tuple, set or
dictionary, or it is the value of something else, such as a variable, a default or a ``return``.
"""


@dataclass(frozen=True, eq=False)
class Site[Node: libcst.CSTNode]:
    """
    A piece of code, evaluated in ``scope``.

    ``owner`` is the innermost function around it, or class for code in a class body, and None for that of a module.
    ``anchor`` is the node that has a place in the source: ``node`` itself, or the string it is quoted in. ``within``
    has the lambdas, generator expressions and other comprehensions between the owner and the code, the outermost first;
    the first iterable of a comprehension and the defaults of a lambda are not inside it.
    """

    node: Node
    module: str
    scope: Scope
    owner: FunctionInfo | ClassInfo | None
    anchor: libcst.CSTNode
    within: tuple[libcst.BaseExpression, ...] = ()

    @property
    def caller(self) -> str:
        """The qualified name of the function, class or module whose body has the code."""
        return self.module if self.owner is None else self.owner.name

    @property
    def is_quoted(self) -> bool:
        """Tell whether the code is in a quoted annotation, which Python does not run."""
        return self.anchor is not self.node


@dataclass
class Code:
    """The sites of a project, by module name; those of a comprehension do not come in the order of the source."""

    calls: list[Site[libcst.Call]] = field(default_factory=list)
    reads: list[Site[libcst.Attribute]] = field(default_factory=list)
    """The attributes that are read, without those that are called."""
    entered: list[Site[libcst.BaseExpression]] = field(default_factory=list)
    """The context managers of ``with`` and ``async with``."""
    statements: set[libcst.CSTNode] = field(default_factory=set)
    """The calls that are a statement, whose result is dropped."""
    aliases: list[tuple[libcst.BaseExpression, str]] = field(default_factory=list)
    """What ``with`` enters, with the name that it gives it."""
    declared: list[Site[libcst.AnnAssign]] = field(default_factory=list)
    """The variables and attributes that are annotated."""
    decorators: list[tuple[Site[libcst.BaseExpression], FunctionInfo]] = field(default_factory=list)
    """Each decorator with the function it is written on."""
    stored: list[tuple[libcst.BaseExpression, Site[libcst.BaseExpression]]] = field(default_factory=list)
    """The targets ``x[key]`` and ``x.name`` of assignments, and those of ``x |= y``, each with its value."""
    named: list[tuple[Site[libcst.BaseExpression], Use, libcst.Call | None]] = field(default_factory=list)
    """The names and dotted names used as values, each with the call that it is an argument of."""
    tables: dict[libcst.BaseExpression, libcst.BaseExpression] = field(default_factory=dict)
    """For each of these names in a list, tuple, set or dictionary, however deep, the outermost one."""
    receivers: dict[libcst.BaseExpression, libcst.Call] = field(default_factory=dict)
    """For each call, tuple and list that is an argument of a call, that call."""
    passed: list[tuple[Site[libcst.BaseExpression], frozenset[str] | None]] = field(default_factory=list)
    """
    The names and calls whose value goes on: into a call, a container or a variable.

    Each comes with the variables that get it, or None when something else does.
    """
    bound: set[libcst.CSTNode] = field(default_factory=set)
    """The names in a lambda or comprehension that it binds itself, whatever the scope around it binds them to."""
    loops: dict[libcst.Name, libcst.BaseExpression] = field(default_factory=dict)
    """For each name in a loop or comprehension that binds it, what that one goes over: the innermost, if several do."""
    words: dict[str, set[str]] = field(default_factory=dict)
    """All names in the code of each module, also those of attributes and of what it imports."""
    comparisons: list[Site[libcst.Comparison]] = field(default_factory=list)
    matches: list[Site[libcst.Match]] = field(default_factory=list)
    compared: set[libcst.BaseExpression] = field(default_factory=set)
    """The containers that are written out in a comparison."""
    awaited: set[libcst.CSTNode] = field(default_factory=set)
    """What is awaited, or entered with ``async with``, already."""
    started: list[Site[libcst.BaseExpression]] = field(default_factory=list)
    """The same with the scope of each."""
    in_annotations: set[libcst.Call] = field(default_factory=set)
    """The calls in annotations and type aliases, where Python allows no ``await``."""
    annotations: dict[tuple[libcst.Call, Scope], tuple[libcst.BaseExpression, Scope]] = field(default_factory=dict)
    """
    For a call in ``Annotated`` or in the value of a parameter or field, the type that it annotates.

    A call and a type come each with its scope: equal quoted annotations are one node.
    """

    def is_bound(self, node: libcst.CSTNode) -> bool:
        """Tell whether an expression starts from a name that the lambda or comprehension around it binds."""
        while not isinstance(node, libcst.Name):
            match node:
                case libcst.Attribute(value=inner) | libcst.Subscript(value=inner) | libcst.Call(func=inner):
                    node = inner
                case _:
                    return False
        return node in self.bound


def parts_of(node: libcst.BaseExpression) -> Iterator[libcst.BaseExpression]:
    """
    Yield an expression, and each part of it that may give a coroutine or a context manager as its value.

    The left part of ``and`` gives its own only when it is false, and none of these is.
    """
    yield node
    match node:
        case (
            libcst.IfExp(body=left, orelse=right)
            | libcst.BooleanOperation(left=left, operator=libcst.Or(), right=right)
        ):
            yield from parts_of(left)
            yield from parts_of(right)
        case libcst.BooleanOperation(right=right):
            yield from parts_of(right)
        case libcst.NamedExpr(value=value):
            yield from parts_of(value)


TABLES = (libcst.List, libcst.Tuple, libcst.Set, libcst.Dict)
"""The containers that are written out."""


def collect_code(symbols: SymbolIndex) -> Code:
    """Collect the sites of every module of a project."""
    code = Code()
    for module in symbols.index.iter_modules():
        module.wrapper.module.visit(_Collector(symbols, module.name, code))
    return code


class _Collector(libcst.CSTVisitor):
    def __init__(
        self,
        symbols: SymbolIndex,
        module: str,
        code: Code,
    ) -> None:
        super().__init__()
        self.symbols = symbols
        self.module = module
        self.owners = symbols.owners
        self.code = code
        self.words = code.words.setdefault(module, set())
        self.scope = symbols.module_scopes[module]
        self.owner: FunctionInfo | ClassInfo | None = None
        self.anchor: libcst.CSTNode | None = None
        self.called: set[libcst.CSTNode] = set()
        self.within: tuple[libcst.BaseExpression, ...] = ()
        self.bound: frozenset[str] = frozenset()
        self.loops: dict[str, libcst.BaseExpression] = {}
        """What the loops around the code go over, by the names they bind."""
        self.is_target = False
        self.annotation_depth = 0
        self.table: libcst.BaseExpression | None = None
        """The outermost container around the code."""

    def _site[Node: libcst.CSTNode](self, node: Node) -> Site[Node]:
        return Site(node, self.module, self.scope, self.owner, self.anchor or node, self.within)

    def _visit_in(self, node: libcst.CSTNode, scope: Scope, owner: FunctionInfo | ClassInfo | None) -> None:
        outer = self.scope, self.owner
        self.scope, self.owner = scope, owner
        node.visit(self)
        self.scope, self.owner = outer

    # -- definitions -------------------------------------------------------------------------------------------

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        info = self.owners[node]
        for decorator in node.decorators:
            if isinstance(info, FunctionInfo):
                self.code.decorators.append((self._site(decorator.decorator), info))
            decorator.visit(self)
        header = info.scope.parent or self.scope  # where type parameters are known
        params = node.params
        stars = [param for param in (params.star_arg, params.star_kwarg) if isinstance(param, libcst.Param)]
        for param in (*params.posonly_params, *params.params, *params.kwonly_params, *stars):
            if param.annotation is not None:
                self._visit_in(param.annotation, header, self.owner)
            if param.default is not None:
                if param.annotation is not None and isinstance(param.default, libcst.Call):
                    self.code.annotations[param.default, self.scope] = (param.annotation.annotation, header)
                self._refer(param.default)
                param.default.visit(self)
        if node.returns is not None:
            self._visit_in(node.returns, header, self.owner)
        self._visit_in(node.body, info.scope, info)
        return False

    def visit_ClassDef(self, node: libcst.ClassDef) -> bool:
        info = self.owners[node]
        for decorator in node.decorators:
            decorator.visit(self)
        for argument in (*node.bases, *node.keywords):
            self._visit_in(argument, info.scope.parent or self.scope, self.owner)
        self._visit_in(node.body, info.scope, info)
        return False

    # -- annotations -------------------------------------------------------------------------------------------

    def visit_Annotation(self, node: libcst.Annotation) -> None:
        self.annotation_depth += 1
        self._visit_quoted(node.annotation)

    def leave_Annotation(self, original_node: libcst.Annotation) -> None:  # noqa: ARG002
        self.annotation_depth -= 1

    def visit_TypeAlias(self, node: libcst.TypeAlias) -> None:  # noqa: ARG002
        self.annotation_depth += 1

    def leave_TypeAlias(self, original_node: libcst.TypeAlias) -> None:  # noqa: ARG002
        self.annotation_depth -= 1

    def _visit_quoted(self, node: libcst.BaseExpression) -> None:
        """Visit the code in a string that is, or is a part of, an annotation."""
        match node:
            case libcst.SimpleString():
                parsed = self.symbols.parse(node)
                if parsed is not None and self.anchor is None:
                    self.anchor = node
                    parsed.visit(self)
                    self.anchor = None
            case libcst.BinaryOperation(left=left, right=right):
                self._visit_quoted(left)
                self._visit_quoted(right)

    def visit_AnnAssign(self, node: libcst.AnnAssign) -> None:
        self.code.declared.append(self._site(node))
        if isinstance(node.value, libcst.Call):
            self.code.annotations[node.value, self.scope] = (node.annotation.annotation, self.scope)
        self._refer(node.value)
        if node.value is not None:
            self._store(node.target, node.value)
            self._pass(node.value, [node.target])

    def visit_Subscript(self, node: libcst.Subscript) -> None:
        arguments = [item.slice.value for item in node.slice if isinstance(item.slice, libcst.Index)]
        if len(arguments) > 1 and (self.symbols.resolve(node.value, self.scope) or "").endswith(".Annotated"):
            for argument in arguments[1:]:
                if isinstance(argument, libcst.Call):
                    self.code.annotations[argument, self.scope] = (arguments[0], self.scope)

    # -- the code itself ---------------------------------------------------------------------------------------

    def visit_Call(self, node: libcst.Call) -> None:
        self.called.add(node.func)
        self.code.calls.append(self._site(node))
        if self.annotation_depth:
            self.code.in_annotations.add(node)
        for arg in node.args:
            if not arg.star:
                self._refer(arg.value, "argument", node)
                self._pass(arg.value)

    def visit_Attribute(self, node: libcst.Attribute) -> None:
        if node not in self.called and self.anchor is None:
            self.code.reads.append(self._site(node))

    def visit_Expr(self, node: libcst.Expr) -> None:
        self.code.statements.add(node.value)

    def visit_Comparison(self, node: libcst.Comparison) -> None:
        sides = [node.left, *(target.comparator for target in node.comparisons)]
        self.code.compared.update(side for side in sides if isinstance(side, TABLES))
        self.code.comparisons.append(self._site(node))

    def visit_Match(self, node: libcst.Match) -> None:
        self.code.matches.append(self._site(node))

    def visit_Await(self, node: libcst.Await) -> None:
        self._note_awaited(node.expression)

    def visit_With(self, node: libcst.With) -> None:
        if node.asynchronous is not None:
            for item in node.items:
                self._note_awaited(item.item)

    def _note_awaited(self, node: libcst.BaseExpression) -> None:
        """Note what is awaited or entered, with each part of it that may give the value."""
        for part in parts_of(node):
            self.code.awaited.add(part)
            self.code.started.append(self._site(part))

    def visit_WithItem(self, node: libcst.WithItem) -> None:
        self.code.entered.append(self._site(node.item))
        if node.asname is not None and isinstance(node.asname.name, libcst.Name):
            self.code.aliases.append((node.item, node.asname.name.value))

    def visit_Assign(self, node: libcst.Assign) -> None:
        self._refer(node.value)
        for target in node.targets:
            self._store(target.target, node.value)
        self._pass(node.value, [target.target for target in node.targets])

    def _store(self, target: libcst.BaseExpression, value: libcst.BaseExpression) -> None:
        if isinstance(target, libcst.Subscript | libcst.Attribute):
            self.code.stored.append((target, self._site(value)))

    def visit_NamedExpr(self, node: libcst.NamedExpr) -> None:
        self._pass(node.value)

    def _pass(self, node: libcst.BaseExpression, targets: Sequence[libcst.BaseExpression] = ()) -> None:
        """Note the names and calls that may give the value of an expression, and the variables that get it."""
        names = [target.value for target in targets if isinstance(target, libcst.Name)]
        variables = frozenset(names) if names and len(names) == len(targets) else None
        for part in parts_of(node):
            if isinstance(part, libcst.Name | libcst.Call):
                self.code.passed.append((self._site(part), variables))

    def visit_AugAssign(self, node: libcst.AugAssign) -> None:
        if isinstance(node.operator, libcst.BitOrAssign):
            self.code.stored.append((node.target, self._site(node.value)))

    def visit_AssignTarget(self, node: libcst.AssignTarget) -> None:  # noqa: ARG002
        self.is_target = True

    def leave_AssignTarget(self, original_node: libcst.AssignTarget) -> None:  # noqa: ARG002
        self.is_target = False

    # -- functions as values -----------------------------------------------------------------------------------

    def _refer(self, node: libcst.CSTNode | None, use: Use = "value", call: libcst.Call | None = None) -> None:
        """Record the names an expression may give as its value."""
        match node:
            case libcst.Name() | libcst.Attribute():
                if self.anchor is None and not self.is_target:
                    self.code.named.append((self._site(node), use, call))
                    if self.table is not None:
                        self.code.tables[node] = self.table
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                self._refer(left, use, call)
                self._refer(right, use, call)
            case libcst.NamedExpr(value=value):
                self._refer(value, use, call)
            case libcst.Call() | libcst.Tuple() | libcst.List() if call is not None:
                self.code.receivers[node] = call

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Note the outermost container, which the names in it are read with."""
        if self.table is None and isinstance(node, TABLES) and not self.is_target:
            self.table = node
        return super().on_visit(node)

    def on_leave(self, original_node: libcst.CSTNode) -> None:
        """Leave the outermost container."""
        super().on_leave(original_node)
        if original_node is self.table:
            self.table = None

    def visit_Element(self, node: libcst.Element) -> None:
        self._refer(node.value, "item")
        self._pass(node.value)

    def visit_DictElement(self, node: libcst.DictElement) -> None:
        self._refer(node.value, "item")
        self._pass(node.value)

    def visit_Return(self, node: libcst.Return) -> None:
        self._refer(node.value)

    def visit_Yield(self, node: libcst.Yield) -> None:
        self._refer(node.value)

    # -- lambdas and comprehensions ----------------------------------------------------------------------------

    def visit_Name(self, node: libcst.Name) -> None:
        self.words.add(node.value)
        if node.value in self.bound:
            self.code.bound.add(node)
        if node.value in self.loops:
            self.code.loops[node] = self.loops[node.value]

    def visit_For(self, node: libcst.For) -> bool:
        node.target.visit(self)
        node.iter.visit(self)
        outer = self.loops
        self.loops = outer | dict.fromkeys((name.value for name in bound_names(node.target)), node.iter)
        node.body.visit(self)
        self.loops = outer
        if node.orelse is not None:
            node.orelse.visit(self)
        return False

    def visit_Lambda(self, node: libcst.Lambda) -> bool:
        parameters = [param for _, param in parameters_of(node.params)]
        for param in parameters:
            if param.default is not None:
                self._refer(param.default)
                param.default.visit(self)
        bound = {param.name.value for param in parameters}
        self._visit_within(node, dict.fromkeys(bound), [node.body])
        return False

    def visit_GeneratorExp(self, node: libcst.GeneratorExp) -> bool:
        return self._visit_comprehension(node, [node.elt])

    def visit_ListComp(self, node: libcst.ListComp) -> bool:
        return self._visit_comprehension(node, [node.elt])

    def visit_SetComp(self, node: libcst.SetComp) -> bool:
        return self._visit_comprehension(node, [node.elt])

    def visit_DictComp(self, node: libcst.DictComp) -> bool:
        return self._visit_comprehension(node, [node.value], node.key)

    def _visit_comprehension(
        self, node: libcst.BaseComp, values: list[libcst.BaseExpression], *others: libcst.CSTNode
    ) -> bool:
        """Visit a comprehension that gives ``values``: its loops, and ``others``, are inside it too."""
        loops = [node.for_in]
        while (inner := loops[-1].inner_for_in) is not None:
            loops.append(inner)
        loops[0].iter.visit(self)
        rest = [part for loop in loops for part in (loop.target, *loop.ifs)]
        names = {name.value: loop.iter for loop in loops for name in bound_names(loop.target)}
        self._visit_within(node, names, values, *others, *rest, *(loop.iter for loop in loops[1:]))
        return False

    def _visit_within(
        self,
        node: libcst.BaseExpression,
        names: Mapping[str, libcst.BaseExpression | None],
        values: list[libcst.BaseExpression],
        *others: libcst.CSTNode,
    ) -> None:
        """Visit what is inside a lambda or comprehension, which gives ``values`` and binds ``names`` in its loops."""
        outer = self.within, self.bound, self.loops
        self.within, self.bound = (*self.within, node), self.bound | names.keys()
        kept = {name: source for name, source in self.loops.items() if name not in names}
        self.loops = kept | {name: source for name, source in names.items() if source is not None}
        for value in values:
            self._refer(value)
            self._pass(value)
        for part in (*values, *others):
            part.visit(self)
        self.within, self.bound, self.loops = outer
