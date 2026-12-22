"""A project converted by the tables of its analysis alone, and what a second analysis would still change."""

import shutil
import tempfile
from pathlib import Path
from typing import override

import libcst
from kwik_migrate.convert import names
from kwik_migrate.convert.analysis import Analysis, CallSite
from kwik_migrate.convert.scopes import Scope
from kwik_migrate.convert.symbols import SymbolIndex
from kwik_migrate.convert.uses import joined_arguments

FACTORIES = {
    "kwik.database.create_engine": "create_async_engine",
    "kwik.database.create_session": "create_async_session",
    "kwik.database.create_session_factory": "create_async_session_factory",
    "kwik.database.session_scope": "async_session_scope",
}
CLASSES = {
    names.SESSION: "AsyncSession",
    names.SESSIONMAKER: "async_sessionmaker",
    names.ENGINE: "AsyncEngine",
    names.CONNECTION: "AsyncConnection",
}
IMPORTS = f"""
from kwik.database import {", ".join(FACTORIES.values())}
from sqlalchemy.ext.asyncio import {", ".join(CLASSES.values())}
"""
EDITS = (
    *("to_async", "await_sites", "enter_sites", "factory_sites", "loop_sites", "offload_sites"),
    *("retyped_functions", "retyped_attributes", "retyped_elsewhere"),
)
"""The tables of an analysis that change the source."""


def edits(analysis: Analysis) -> dict[str, object]:
    """Return the tables that change something, by name."""
    return {name: table for name in EDITS if (table := getattr(analysis, name))}


def converted_sources(analysis: Analysis) -> dict[Path, str]:
    """Return the new source of each module that changes, by its path."""
    found = {}
    for name, info in analysis.facts.symbols.index.modules.items():
        module = info.wrapper.module
        changed = module.visit(Rewrite(analysis, name))
        if not changed.deep_equals(module):
            found[info.path] = _with_imports(changed)
    return found


def copy_converted(analysis: Analysis, directory: Path) -> Path:
    """Write the converted project below a directory, and return its root."""
    root = analysis.facts.config.root
    target = Path(shutil.copytree(root, directory / root.name))
    for path, source in converted_sources(analysis).items():
        (target / path.resolve().relative_to(root.resolve())).write_text(source, encoding="utf-8")
    return target


def assert_nothing_left(analysis: Analysis) -> None:
    """Assert that the conversion of a converted project changes nothing."""
    from .conftest import analyse_  # noqa: PLC0415  # it imports this module

    with tempfile.TemporaryDirectory() as directory:
        left = edits(analyse_(copy_converted(analysis, Path(directory))))
    assert left == {}, left


def _with_imports(module: libcst.Module) -> str:
    """Return the code of a module with the names of 2.0 imported after its docstring and future imports."""
    place = 0
    for position, statement in enumerate(module.body):
        match statement:
            case libcst.SimpleStatementLine(body=[libcst.Expr(value=libcst.SimpleString()), *_]) if position == 0:
                place = 1
            case libcst.SimpleStatementLine(body=[libcst.ImportFrom(module=libcst.Name(value="__future__")), *_]):
                place = position + 1
    added = libcst.parse_module(IMPORTS).body
    return module.with_changes(body=[*module.body[:place], *added, *module.body[place:]]).code


class Rewrite(libcst.CSTTransformer):
    """Rewrites a module by the tables of an analysis."""

    def __init__(self, analysis: Analysis, module: str) -> None:
        """Rewrite ``module`` of the project."""
        super().__init__()
        self.a, self.module, self.symbols = analysis, module, analysis.facts.symbols
        self.functions = {info.node: info for info in self.symbols.function_of.values()}
        self.classes = {info.node: info for info in self.symbols.classes.values()}

    def at(self, node: libcst.CSTNode) -> CallSite:
        """Return the place of a node."""
        span = self.symbols.span_of(self.module, node)
        return CallSite(self.module, span.line, span.column, span.end_line, span.end_column)

    @override
    def leave_FunctionDef(
        self, original_node: libcst.FunctionDef, updated_node: libcst.FunctionDef
    ) -> libcst.BaseStatement | libcst.FlattenSentinel[libcst.BaseStatement]:
        """Convert a function, and change its annotations."""
        info = self.functions[original_node]
        changed = self.a.retyped_functions.get(info.name, ())
        types = _Types(self.symbols, self.symbols.raw_functions[info.scope].outer)
        if changed:
            updated_node = updated_node.with_changes(params=updated_node.params.visit(_Parameters(changed, types)))
        if "return" in changed and updated_node.returns is not None:
            updated_node = updated_node.with_changes(returns=updated_node.returns.visit(types))
        if info.name in self.a.to_async:
            assert original_node.asynchronous is None
            updated_node = updated_node.with_changes(asynchronous=libcst.Asynchronous())
        return updated_node

    @override
    def leave_ClassDef(self, original_node: libcst.ClassDef, updated_node: libcst.ClassDef) -> libcst.ClassDef:
        """Change the annotations of attributes."""
        info = self.classes.get(original_node)
        changed = () if info is None else self.a.retyped_attributes.get(info.name, ())
        if info is None or not changed:
            return updated_node
        attributes = _Attributes(changed, _Types(self.symbols, info.scope))
        return updated_node.with_changes(body=updated_node.body.visit(attributes))

    @override
    def leave_AnnAssign(self, original_node: libcst.AnnAssign, updated_node: libcst.AnnAssign) -> libcst.AnnAssign:
        """Change the annotation of a variable, or the value of an alias."""
        if self.at(original_node.annotation.annotation) in self.a.retyped_elsewhere:
            updated_node = updated_node.with_changes(annotation=updated_node.annotation.visit(self._types()))
        return self._alias(original_node, updated_node)

    def _alias[Node: libcst.CSTNode](self, original_node: Node, updated_node: Node) -> Node:
        """Change the value of an alias."""
        value = original_node.value
        if value is None or self.at(value) not in self.a.retyped_elsewhere:
            return updated_node
        return updated_node.with_changes(value=value.visit(self._types()))

    leave_Assign = leave_TypeAlias = _alias  # noqa: N815

    def _types(self) -> "_Types":
        return _Types(self.symbols, self.symbols.module_scopes[self.module])

    @override
    def leave_With(self, original_node: libcst.With, updated_node: libcst.With) -> libcst.With:
        """Enter with ``async with``, in nested statements when only some of the items are."""
        kinds = [self.at(item.item) in self.a.enter_sites for item in original_node.items]
        if not any(kinds):
            return updated_node
        body: libcst.BaseSuite = updated_node.body
        items = list(zip(kinds, updated_node.items, strict=True))
        while items:
            kind, group = items[-1][0], []
            while items and items[-1][0] == kind:
                group.insert(0, items.pop()[1].with_changes(comma=libcst.MaybeSentinel.DEFAULT))
            made = libcst.With(items=group, body=body, asynchronous=libcst.Asynchronous() if kind else None)
            body = libcst.IndentedBlock([made])
        return made

    @override
    def leave_Call(self, original_node: libcst.Call, updated_node: libcst.Call) -> libcst.BaseExpression:
        """Await a call, make an async object, or put a call in the place of a thread."""
        site = self.at(original_node)
        if site in self.a.offload_sites:
            updated_node = self._without_thread(original_node, updated_node)
        if site in self.a.factory_sites:
            factory = self.a.factory_sites[site]
            if factory in FACTORIES:
                updated_node = updated_node.with_changes(func=libcst.Name(FACTORIES[factory]))
        given: libcst.BaseExpression = updated_node.args[0].value if site in self.a.loop_sites else updated_node
        if site not in self.a.await_sites and site not in self.a.loop_sites:
            return given
        return libcst.Await(given, lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])

    def _without_thread(self, original: libcst.Call, call: libcst.Call) -> libcst.Call:
        """Return the call that a thread makes in the place of the one that starts it."""
        scope = self.a.facts.graph.code
        [site] = [site for site in scope.calls if site.node is original]
        dropped = names.THREAD_ONLY_KEYWORDS.get(self.symbols.resolve(original.func, site.scope) or "", ())
        first, *rest = [arg for arg in call.args if arg.keyword is None or arg.keyword.value not in dropped]
        if isinstance(first.value, libcst.Call):
            first, *more = first.value.args
            rest = joined_arguments(more, rest)
        return libcst.Call(first.value, [arg.with_changes(comma=libcst.MaybeSentinel.DEFAULT) for arg in rest])


class _Types(libcst.CSTTransformer):
    """Puts the async classes in the place of the sync ones."""

    def __init__(self, symbols: SymbolIndex, scope: Scope) -> None:
        super().__init__()
        self.symbols, self.scope = symbols, scope

    def _changed[Node: libcst.CSTNode](self, original: libcst.BaseExpression, updated: Node) -> Node | libcst.Name:
        cls = CLASSES.get(self.symbols.resolve(original, self.scope) or "")
        return updated if cls is None else libcst.Name(cls)

    @override
    def leave_Name(self, original_node: libcst.Name, updated_node: libcst.Name) -> libcst.BaseExpression:
        return self._changed(original_node, updated_node)

    @override
    def leave_Attribute(self, original_node: libcst.Attribute, updated_node: libcst.Attribute) -> libcst.BaseExpression:
        return self._changed(original_node, updated_node)

    @override
    def leave_SimpleString(
        self, original_node: libcst.SimpleString, updated_node: libcst.SimpleString
    ) -> libcst.BaseExpression:
        parsed = self.symbols.parse(original_node)
        return updated_node if parsed is None else parsed.visit(self)


class _Parameters(libcst.CSTTransformer):
    """Changes the annotations of some parameters."""

    def __init__(self, changed: tuple[str, ...], types: _Types) -> None:
        super().__init__()
        self.changed, self.types = changed, types

    @override
    def visit_Param(self, node: libcst.Param) -> bool:
        return False

    @override
    def leave_Param(self, original_node: libcst.Param, updated_node: libcst.Param) -> libcst.Param:
        if original_node.name.value not in self.changed:
            return updated_node
        assert original_node.annotation is not None
        return updated_node.with_changes(annotation=original_node.annotation.visit(self.types))


class _Attributes(libcst.CSTTransformer):
    """Changes the annotations of some attributes in the body of a class."""

    def __init__(self, changed: tuple[str, ...], types: _Types) -> None:
        super().__init__()
        self.changed, self.types = changed, types

    @override
    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        return False

    @override
    def visit_ClassDef(self, node: libcst.ClassDef) -> bool:
        return False

    @override
    def leave_AnnAssign(self, original_node: libcst.AnnAssign, updated_node: libcst.AnnAssign) -> libcst.AnnAssign:
        if not isinstance(original_node.target, libcst.Name) or original_node.target.value not in self.changed:
            return updated_node
        return updated_node.with_changes(annotation=updated_node.annotation.visit(self.types))
