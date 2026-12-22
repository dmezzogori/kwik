"""Where the statements of a module are that give a name its value, and whether one has run when some code runs."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING

import libcst
from libcst.helpers import get_full_name_for_node

from kwik_migrate.convert.scopes import bound_names

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex

    Statement = libcst.Import | libcst.ImportFrom

BLOCKS = (libcst.Module, libcst.IndentedBlock, libcst.SimpleStatementSuite)
DEFINITIONS = (libcst.FunctionDef, libcst.ClassDef)
IMPORTS = (libcst.Import, libcst.ImportFrom)
WITHOUT_STATEMENTS = libcst.BaseExpression | libcst.Annotation | libcst.Decorator | libcst.Parameters

Place = tuple[tuple[libcst.CSTNode, tuple[int, int]], ...]
"""
The blocks around some code, from the module inwards, each with the statement in it that has the code: the position of
its line, and its own in the line. That of the start of a module or function is empty.
"""


def place_of(chain: Sequence[libcst.CSTNode]) -> Place:
    """Return the place of the last node of ``chain``, which starts with the module and has all that is around it."""
    steps: list[tuple[libcst.CSTNode, tuple[int, int]]] = []
    for node, inner in pairwise(chain):
        if isinstance(node, BLOCKS):
            steps.append((node, (node.body.index(inner), 0)))  # type: ignore[arg-type]
        elif isinstance(node, libcst.SimpleStatementLine) and inner in node.body:
            block, (line, _) = steps.pop()
            steps.append((block, (line, node.body.index(inner))))  # type: ignore[arg-type]
    return tuple(steps)


def _in_block_of(first: Place, then: Place) -> tuple[int, int] | None:
    """Return where in the block of ``first`` the code at ``then`` is, None when it is outside."""
    depth = len(first) - 1
    return then[depth][1] if depth < len(then) and then[depth][0] is first[depth][0] else None


def runs_before(first: Place, then: Place, *, is_later: bool = False) -> bool:
    """
    Tell whether the statement at ``first`` has run whenever the code at ``then`` runs.

    With ``is_later``, that code is in a function that nothing calls before the module has run.
    """
    if not first:
        return True
    position = _in_block_of(first, then)
    return position is not None and (is_later or first[-1][1] < position)


def run_together(first: Place, other: Place, then: Place) -> bool:
    """Tell whether two statements of one block have both run when the code at ``then``, outside the block, runs."""
    is_one_block = bool(first and other) and first[-1][0] is other[-1][0]
    return is_one_block and _in_block_of(first, then) is None


@dataclass(frozen=True, eq=False)
class ImportedName:
    """
    A name that an import statement binds in ``scope``.

    ``path`` is the name, or all of ``a.b`` for ``import a.b``, whose ``local`` name is ``a``. The import is
    ``is_typing`` when only a type checker runs it.
    """

    statement: Statement
    alias: libcst.ImportAlias
    local: str
    path: str
    scope: Scope
    place: Place
    is_typing: bool


class Bindings(libcst.CSTVisitor):
    """The imports of a module, and the places of all statements that bind a name to something with a name."""

    def __init__(self, symbols: SymbolIndex, module: str) -> None:
        """Start with an empty module: it has to be visited."""
        super().__init__()
        self.imports: list[ImportedName] = []
        self.places: dict[tuple[Scope, str], list[Place]] = {}
        self.stars: list[Place] = []
        self.deleted: set[str] = set()
        """The names that a ``del`` takes away, in any scope."""
        self._symbols = symbols
        self._top = symbols.module_scopes[module]
        self._chain: list[libcst.CSTNode] = []

    def places_of(self, scope: Scope, name: str) -> list[Place]:
        """Return the places of the statements that bind a name in a scope, the only ``import *`` among them."""
        if name in scope.bindings:
            return self.places.get((scope, name), [])
        return self.stars if len(self.stars) == 1 else []

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Note what a statement binds."""
        self._chain.append(node)
        match node:
            case libcst.FunctionDef(name=name) | libcst.ClassDef(name=name):
                self._bind(name.value)
            case libcst.Import(names=aliases) | libcst.ImportFrom(names=[*aliases]):
                self._add(node, aliases)  # type: ignore[arg-type]
            case libcst.ImportFrom():
                self.stars.append(place_of(self._chain))
            case libcst.Assign(targets=targets):
                for target in targets:
                    self._assign(target.target)
            case libcst.AnnAssign(target=target, value=value) if value is not None:
                self._assign(target)
            case libcst.Del(target=target):
                self.deleted.update(name.value for name in bound_names(target))
        return not isinstance(node, WITHOUT_STATEMENTS)

    def on_leave(self, original_node: libcst.CSTNode) -> None:  # noqa: ARG002
        """Leave a node."""
        self._chain.pop()

    def _scope(self) -> Scope:
        """Return the scope of the current statement: that of the body that it is in."""
        owner = next((node for node in reversed(self._chain[:-1]) if isinstance(node, DEFINITIONS)), None)
        return self._top if owner is None else self._symbols.owners[owner].scope

    def _bind(self, name: str) -> None:
        self.places.setdefault((self._scope(), name), []).append(place_of(self._chain))

    def _assign(self, target: libcst.BaseExpression) -> None:
        if isinstance(target, libcst.Name):
            self._bind(target.value)

    def _add(self, node: Statement, aliases: Sequence[libcst.ImportAlias]) -> None:
        scope, place = self._scope(), place_of(self._chain)
        is_typing = any(
            isinstance(outer, libcst.If)
            and inner is outer.body
            and (get_full_name_for_node(outer.test) or "").rpartition(".")[2] == "TYPE_CHECKING"
            for outer, inner in pairwise(self._chain)
        )
        for alias in aliases:
            path = alias.evaluated_alias or alias.evaluated_name
            local = path.partition(".")[0]
            self.places.setdefault((scope, local), []).append(place)
            self.imports.append(ImportedName(node, alias, local, path, scope, place, is_typing))
