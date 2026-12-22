"""
The names that new code uses, and the imports that go with them.

A name of 2.0 is reached through the module object where the old one was, as in ``db.create_session``. Otherwise it is
imported beside the import of the old name: in the same function, and under the same ``if TYPE_CHECKING``. The old
import goes when the rewrite took the last use of its name in the module, and nothing else needs it: it stays in an
``__init__.py``, when ``__all__`` lists it, and when another module of the project takes the name from this one. What
had no use before stays too.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

import libcst
from libcst.codemod import CodemodContext
from libcst.codemod.visitors import AddImportsVisitor
from libcst.helpers import get_absolute_module_from_package_for_import, get_full_name_for_node

from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.import_blocks import Change, edit_imports, new_import
from kwik_migrate.convert.mentions import NameReader
from kwik_migrate.convert.scopes import Imported

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.index import ModuleInfo

    Statement = libcst.Import | libcst.ImportFrom

WORD = re.compile(r"[^\W\d]\w*")
QUOTING_CALLS = frozenset({"cast", "TypeVar", "NewType", "ForwardRef"})
"""The functions of ``typing`` that take a type in quotes."""


@dataclass(frozen=True, eq=False)
class _Import:
    """A name that an import statement binds; ``is_typing`` when only a type checker runs the statement."""

    statement: Statement
    alias: libcst.ImportAlias
    local: str
    scope: Scope
    is_typing: bool


@dataclass(frozen=True)
class _Added:
    """A name of 2.0 to import in ``scope``, beside ``home``, or at the top of the module without one."""

    new: str
    local: str
    scope: Scope
    is_typing: bool
    home: Statement | None


class ImportEdits:
    """The imports of one module: what the hooks ask for, and what is done once the module is rewritten."""

    def __init__(self, module: ModuleInfo, symbols: SymbolIndex) -> None:
        """Start without any change."""
        self.renamed: Mapping[str, str] = {}
        """The new name of what has another one in 2.0: no import of the old name can stay."""
        self._module = module
        self._symbols = symbols
        self._top = symbols.module_scopes[module.name]
        self._package = module.name if self._is_package else module.name.rpartition(".")[0]
        self._added: list[_Added] = []
        self._left: dict[Statement, Statement] = {}
        self._found: list[_Import] | None = None
        self._bound: set[str] | None = None

    @property
    def _is_package(self) -> bool:
        return self._module.path.name == "__init__.py"

    @property
    def _imports(self) -> list[_Import]:
        if self._found is None:
            finder = _Finder(self._symbols, self._top)
            self._module.wrapper.module.visit(finder)
            self._found = finder.found
        return self._found

    # -- what the hooks ask for --------------------------------------------------------------------------------

    def replace(self, old: libcst.BaseExpression, new: str, scope: Scope) -> libcst.BaseExpression:
        """
        Return what takes the place of the name ``old``, plain or dotted, to stand for ``new``.

        ``old`` is an original node, and ``new`` the dotted name of something in a module, such as
        ``kwik.database.create_async_session``. ``scope`` is the one that evaluates ``old``.
        """
        module, _, name = new.rpartition(".")
        if isinstance(old, libcst.Attribute) and self._symbols.resolve(old.value, scope) == module:
            return old.with_changes(attr=old.attr.with_changes(value=name))
        root = old
        while isinstance(root, libcst.Attribute):
            root = root.value
        home = self._home(root.value, scope) if isinstance(root, libcst.Name) else None
        local = self._name_for(new, scope, home)
        return libcst.Name(local, lpar=getattr(old, "lpar", ()), rpar=getattr(old, "rpar", ()))

    def name_for(self, new: str, scope: Scope) -> str:
        """Return the name that ``new`` has for the code of ``scope``, and import it at the top when it has none."""
        return self._name_for(new, scope, None)

    def _name_for(self, new: str, scope: Scope, home: _Import | None) -> str:
        is_typing = home is not None and home.is_typing
        known = self._known(new, scope, is_typing=is_typing)
        if known is not None:
            return known
        where = self._top if home is None else home.scope
        around = list(_around(scope))
        for added in self._added:
            if added.new == new and added.scope in around and (is_typing or not added.is_typing):
                return added.local
        local = self._free_name(new)
        self._added.append(_Added(new, local, where, is_typing, None if home is None else home.statement))
        return local

    def _known(self, new: str, scope: Scope, *, is_typing: bool) -> str | None:
        """Return the name that ``new`` has already in a scope, at run time too unless it is only needed for typing."""
        names = [new.rpartition(".")[2], *(item.local for item in self._imports)]
        for local in dict.fromkeys(names):
            if self._symbols.lookup(local, scope) != new:
                continue
            binder, _ = self._symbols.possible_bindings(local, scope)
            imports = [item for item in self._imports if item.local == local and item.scope is binder]
            if is_typing or not imports or not all(item.is_typing for item in imports):
                return local
        return None

    def _home(self, name: str, scope: Scope) -> _Import | None:
        """Return the import that gives the code of a scope a name; the last one, when there are several."""
        binder, _ = self._symbols.possible_bindings(name, scope)
        return next((item for item in reversed(self._imports) if item.local == name and item.scope is binder), None)

    def _free_name(self, new: str) -> str:
        """Return the last part of ``new``, or a name made from it when the module gives that one to something else."""
        if self._bound is None:
            self._bound = {name for scope in self._scopes() for name in (*scope.bindings, *scope.inner_names)}
        module, _, name = new.rpartition(".")
        others = {added.local for added in self._added if added.new != new}
        top = module.partition(".")[0]
        longer = f"{top.capitalize()}{name}" if name[0].isupper() else f"{top}_{name}"
        candidates = [name, longer, *(f"{longer}_{number}" for number in range(2, len(self._bound) + len(others) + 3))]
        return next(one for one in candidates if one not in others and not self._is_taken(one, new))

    def _is_taken(self, name: str, new: str) -> bool:
        """Tell whether the module binds a name to anything but ``new``, in any scope."""
        if name in (self._bound or ()):
            return not all(
                self._symbols.lookup(name, scope) == new
                for scope in self._scopes()
                if name in scope.bindings or name in scope.inner_names
            )
        return self._symbols.lookup(name, self._top) is not None  # from a star import, or of Python

    def _scopes(self) -> Iterator[Scope]:
        yield self._top
        for info in self._symbols.owners.values():
            if info.module == self._module.name:
                yield info.scope

    # -- once the module is rewritten --------------------------------------------------------------------------

    def left(self, original: Statement, updated: object) -> None:
        """Take what the hooks have made of an import statement."""
        if isinstance(updated, libcst.Import | libcst.ImportFrom):
            self._left[original] = updated

    def apply(self, module: libcst.Module) -> libcst.Module:
        """Return the rewritten module with the imports it needs, and without those it has no use for any more."""
        changes: dict[Statement, Change] = {}
        without_use = self._without_use(module)
        for item in without_use:
            changes.setdefault(self._left[item.statement], Change()).removed.add(item.local)
        for item, new in self._stale(without_use):
            path, _, name = new.rpartition(".")
            change = changes.setdefault(self._left[item.statement], Change())
            change.removed.add(item.local)
            change.added.append((path, new_import(name, None if name == item.local else item.local)))
        context = CodemodContext()
        at_top = False
        for added in self._added:
            path, _, name = added.new.rpartition(".")
            alias = None if added.local == name else added.local
            home = None if added.home is None else self._left.get(added.home)
            if home is None:
                AddImportsVisitor.add_needed_import(context, path, name, alias)
                at_top = True
            else:
                changes.setdefault(home, Change()).added.append((path, new_import(name, alias)))
        if changes:
            module = edit_imports(module, changes, self._package)
        return AddImportsVisitor(context).transform_module(module) if at_top else module

    def _without_use(self, module: libcst.Module) -> list[_Import]:
        """Return the imports whose last use the rewrite took, and that nothing else needs."""
        words = Counter(WORD.findall(self._module.code))
        words.subtract(WORD.findall(module.code))
        fewer = [item for item in self._imports if words[item.local] > 0 and item.statement in self._left]
        if not fewer:
            return []
        before = _Uses(fewer, {item.statement: item.statement for item in fewer})
        self._module.wrapper.module.visit(before)
        after = _Uses(fewer, self._left)
        module.visit(after)
        return [item for item in fewer if before.count[item] and not after.count[item] and not self._is_needed(item)]

    def _stale(self, without: Iterable[_Import]) -> Iterator[tuple[_Import, str]]:
        """Yield the other imports of a name that has a new one, which the module still uses or offers as the old."""
        for item in self._imports if self.renamed else ():
            if item in without or item.statement not in self._left or not isinstance(item.statement, libcst.ImportFrom):
                continue
            path = get_absolute_module_from_package_for_import(self._package, item.statement)
            new = self.renamed.get(f"{path}.{item.alias.evaluated_name}")
            if new is not None:
                yield item, new

    def _is_needed(self, item: _Import) -> bool:
        """Tell whether an import is there for others than the code of its module."""
        if item.scope is not self._top:
            return False
        is_offered = item.alias.asname is not None and get_full_name_for_node(item.alias.name) == item.local
        return (
            self._is_package
            or is_offered
            or item.local in _listed(self._module.wrapper.module)
            or item.local in names_taken(self._symbols).get(self._module.name, ())
        )


def _around(scope: Scope | None) -> Iterator[Scope]:
    """Yield the scopes whose names the code of a scope sees: those of a class only in its own body."""
    sees_class = True
    while scope is not None:
        if scope.kind != "class" or sees_class:
            yield scope
        sees_class = sees_class and scope.kind == "type_parameters"
        scope = scope.parent


def _last_name(node: libcst.BaseExpression) -> str:
    return (get_full_name_for_node(node) or "").rpartition(".")[2]


def _locals(statement: Statement) -> Iterator[tuple[libcst.ImportAlias, str]]:
    """Yield the names a statement binds, each with its alias; none for ``from module import *``."""
    if isinstance(statement.names, libcst.ImportStar):
        return
    for alias in statement.names:
        name = alias.evaluated_alias or alias.evaluated_name
        yield alias, name.partition(".")[0] if isinstance(statement, libcst.Import) else name


class _Finder(libcst.CSTVisitor):
    """Finds the import statements of a module, with the scope of each."""

    def __init__(self, symbols: SymbolIndex, scope: Scope) -> None:
        super().__init__()
        self.found: list[_Import] = []
        self._symbols = symbols
        self._scopes = [scope]
        self._typing: list[libcst.If] = []

    def on_visit_attribute(self, node: libcst.CSTNode, attribute: str) -> None:
        if attribute != "body":
            return
        if isinstance(node, libcst.FunctionDef | libcst.ClassDef):
            self._scopes.append(self._symbols.owners[node].scope)
        elif isinstance(node, libcst.If) and _last_name(node.test) == "TYPE_CHECKING":
            self._typing.append(node)

    def on_leave_attribute(self, original_node: libcst.CSTNode, attribute: str) -> None:
        if attribute != "body":
            return
        if isinstance(original_node, libcst.FunctionDef | libcst.ClassDef):
            self._scopes.pop()
        elif self._typing and self._typing[-1] is original_node:
            self._typing.pop()

    def _add(self, node: Statement) -> bool:
        self.found += [
            _Import(node, alias, local, self._scopes[-1], bool(self._typing)) for alias, local in _locals(node)
        ]
        return False

    def visit_Import(self, node: libcst.Import) -> bool:
        return self._add(node)

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> bool:
        return self._add(node)

    def visit_Expr(self, node: libcst.Expr) -> bool:  # noqa: ARG002
        return False


class _Uses(NameReader):
    """
    Counts the uses of the names that imports bind.

    A name in a function is that of the innermost one around it that imports the name itself, and else that of the
    module. Names in quotes count where a type may be, and so does any variable of the same name: when in doubt an
    import stays.
    """

    def __init__(self, imports: Iterable[_Import], statements: Mapping[Statement, Statement]) -> None:
        super().__init__()
        self.count: Counter[_Import] = Counter()
        self._by_statement: dict[Statement, list[_Import]] = {}
        for item in imports:
            if item.statement in statements:
                self._by_statement.setdefault(statements[item.statement], []).append(item)
        self._frames: list[dict[str, list[_Import]]] = []
        self._quoting = 0

    def _enter(self, node: libcst.CSTNode) -> None:
        own = _Own()
        for child in node.children:
            child.visit(own)
        frame: dict[str, list[_Import]] = {}
        for statement in own.found:
            for item in self._by_statement.get(statement, ()):
                frame.setdefault(item.local, []).append(item)
        self._frames.append(frame)

    def visit_Module(self, node: libcst.Module) -> None:
        self._enter(node)

    def visit_body(self, node: libcst.FunctionDef | libcst.ClassDef) -> None:
        if isinstance(node, libcst.ClassDef):
            super().visit_body(node)
            return
        self._enter(node.body)
        super().visit_body(node)
        self._frames.pop()

    def _read(self, name: str) -> None:
        frame = next((frame for frame in reversed(self._frames) if name in frame), {})
        self.count.update(frame.get(name, ()))

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        if isinstance(node, libcst.Name):
            self._read(node.value)

    # -- names in quotes ---------------------------------------------------------------------------------------

    def _visit_quoting(self, *nodes: libcst.CSTNode) -> None:
        self._quoting += 1
        for node in nodes:
            node.visit(self)
        self._quoting -= 1

    def visit_Annotation(self, node: libcst.Annotation) -> bool:
        self._visit_quoting(node.annotation)
        return False

    def visit_TypeAlias(self, node: libcst.TypeAlias) -> bool:
        self._visit_quoting(node.value)
        return False

    def visit_Subscript(self, node: libcst.Subscript) -> bool:
        node.value.visit(self)
        self._visit_quoting(*node.slice)
        return False

    def visit_Call(self, node: libcst.Call) -> bool:
        node.func.visit(self)
        is_quoting = _last_name(node.func) in QUOTING_CALLS
        if is_quoting:
            self._visit_quoting(*node.args)
        else:
            for arg in node.args:
                arg.visit(self)
        return False

    def visit_SimpleString(self, node: libcst.SimpleString) -> None:
        if self._quoting:
            for name in WORD.findall(node.raw_value):
                self._read(name)


class _Own(libcst.CSTVisitor):
    """Finds the import statements of a function or module, without those of the functions in it."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[Statement] = []

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:  # noqa: ARG002
        return False

    def visit_Expr(self, node: libcst.Expr) -> bool:  # noqa: ARG002
        return False

    def visit_Import(self, node: libcst.Import) -> None:
        self.found.append(node)

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> None:
        self.found.append(node)


def _listed(module: libcst.Module) -> set[str]:
    """Return the strings in the statements at the top of a module that say what ``__all__`` is or add to it."""
    found: set[str] = set()
    for line in module.body:
        for statement in line.body if isinstance(line, libcst.SimpleStatementLine) else ():
            strings = _Strings()
            statement.visit(strings)
            if strings.has_all:
                found |= strings.found
    return found


class _Strings(libcst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()
        self.has_all = False

    def visit_Name(self, node: libcst.Name) -> None:
        self.has_all = self.has_all or node.value == "__all__"

    def visit_SimpleString(self, node: libcst.SimpleString) -> None:
        self.found.add(node.raw_value)


def names_taken(symbols: SymbolIndex) -> Mapping[str, set[str]]:
    """Return the names of each module that other modules of the project import from it or read as its attributes."""
    if symbols.names_taken is None:
        found: dict[str, set[str]] = {}
        for module, name in (*_imported_names(symbols), *_names_read(symbols)):
            found.setdefault(module, set()).add(name)
        symbols.names_taken = found
    return symbols.names_taken


def _imported_names(symbols: SymbolIndex) -> Iterator[tuple[str, str]]:
    """Yield each name that a ``from`` import takes, with the module; ``*`` takes all."""
    scopes = [*symbols.module_scopes.values(), *(info.scope for info in symbols.owners.values())]
    for scope in scopes:
        for bindings in scope.bindings.values():
            for binding in bindings:
                if isinstance(binding, Imported) and binding.name is not None and binding.path is not None:
                    yield binding.path, binding.name
        for path, _ in scope.stars:
            if path in symbols.module_scopes:
                yield from ((path, name) for name in symbols.module_scopes[path].bindings)


def _names_read(symbols: SymbolIndex) -> Iterator[tuple[str, str]]:
    """Yield each name that is read as the attribute of a module, with the module."""
    imported = {
        name
        for scope in symbols.module_scopes.values()
        for name, bindings in scope.bindings.items()
        if any(isinstance(binding, Imported) for binding in bindings)
    }
    code = CallGraph.build(symbols).code
    called = ((site.node.func, site.scope) for site in code.calls)
    for node, scope in (*((site.node, site.scope) for site in code.reads), *called):
        if isinstance(node, libcst.Attribute) and node.attr.value in imported:
            module = symbols.resolve(node.value, scope)
            if module in symbols.module_scopes:
                yield module, node.attr.value
