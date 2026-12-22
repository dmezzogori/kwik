"""
The places in the code of a project where something is called, read, entered or registered, collected in one traversal.

Nothing is decided here: a site keeps its syntax and the scope that evaluates it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo

if TYPE_CHECKING:
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex


@dataclass(frozen=True, eq=False)
class Site[Node: libcst.CSTNode]:
    """
    A piece of code, evaluated in ``scope``.

    ``owner`` is the innermost function around it, or class for code in a class body, and None for that of a module.
    ``anchor`` is the node that has a place in the source: ``node`` itself, or the string it is quoted in.
    """

    node: Node
    module: str
    scope: Scope
    owner: FunctionInfo | ClassInfo | None
    anchor: libcst.CSTNode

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
    """The sites of a project, by module name and then in the order of the source."""

    calls: list[Site[libcst.Call]] = field(default_factory=list)
    reads: list[Site[libcst.Attribute]] = field(default_factory=list)
    """The attributes that are read, without those that are called."""
    entered: list[Site[libcst.BaseExpression]] = field(default_factory=list)
    """The context managers of ``with`` and ``async with``."""
    decorators: list[tuple[Site[libcst.BaseExpression], FunctionInfo]] = field(default_factory=list)
    """Each decorator with the function it is written on."""
    stored: list[tuple[libcst.Subscript | libcst.Attribute, Site[libcst.BaseExpression]]] = field(default_factory=list)
    """The targets ``x[key]`` and ``x.name`` of assignments, each with its value."""
    annotations: dict[tuple[libcst.Call, Scope], tuple[libcst.BaseExpression, Scope]] = field(default_factory=dict)
    """
    For a call in ``Annotated`` or in the value of a parameter or field, the type that it annotates.

    A call and a type come each with its scope: equal quoted annotations are one node.
    """


def collect_code(symbols: SymbolIndex) -> Code:
    """Collect the sites of every module of a project."""
    owners: dict[libcst.CSTNode, FunctionInfo | ClassInfo] = {
        info.node: info
        for infos in (symbols.function_of.values(), symbols.classes.values(), *symbols.redefinitions.values())
        for info in infos
    }
    code = Code()
    for module in symbols.index.iter_modules():
        module.wrapper.module.visit(_Collector(symbols, module.name, owners, code))
    return code


class _Collector(libcst.CSTVisitor):
    def __init__(
        self,
        symbols: SymbolIndex,
        module: str,
        owners: dict[libcst.CSTNode, FunctionInfo | ClassInfo],
        code: Code,
    ) -> None:
        super().__init__()
        self.symbols = symbols
        self.module = module
        self.owners = owners
        self.code = code
        self.scope = symbols.module_scopes[module]
        self.owner: FunctionInfo | ClassInfo | None = None
        self.anchor: libcst.CSTNode | None = None
        self.called: set[libcst.CSTNode] = set()

    def _site[Node: libcst.CSTNode](self, node: Node) -> Site[Node]:
        return Site(node, self.module, self.scope, self.owner, self.anchor or node)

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
        self._visit_quoted(node.annotation)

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
        if isinstance(node.value, libcst.Call):
            self.code.annotations[node.value, self.scope] = (node.annotation.annotation, self.scope)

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

    def visit_Attribute(self, node: libcst.Attribute) -> None:
        if node not in self.called and self.anchor is None:
            self.code.reads.append(self._site(node))

    def visit_WithItem(self, node: libcst.WithItem) -> None:
        self.code.entered.append(self._site(node.item))

    def visit_Assign(self, node: libcst.Assign) -> None:
        for target in node.targets:
            if isinstance(target.target, libcst.Subscript | libcst.Attribute):
                self.code.stored.append((target.target, self._site(node.value)))
