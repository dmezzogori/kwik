"""Where the imports of a module are, and whether one has run when some code runs."""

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

Place = tuple[tuple[libcst.CSTNode, int], ...]
"""
The blocks around some code, from the module inwards, each with the position of the line in it that has the code. That
of the start of a module or function is empty.
"""


def place_of(chain: Sequence[libcst.CSTNode]) -> Place:
    """Return the place of the last node of ``chain``, which starts with the module and has all that is around it."""
    blocks = ((node, inner) for node, inner in pairwise(chain) if isinstance(node, BLOCKS))
    return tuple((node, node.body.index(inner)) for node, inner in blocks)  # type: ignore[arg-type]


def _in_block_of(first: Place, then: Place) -> int | None:
    """Return where in the block of ``first`` the code at ``then`` is, None when it is outside."""
    depth = len(first) - 1
    return then[depth][1] if depth < len(then) and then[depth][0] is first[depth][0] else None


def is_direct(place: Place) -> bool:
    """Tell whether a statement is in no block of its module."""
    return len(place) <= 1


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
    return first[-1][0] is other[-1][0] and _in_block_of(first, then) is None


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
    """The imports of a module, and their places."""

    def __init__(self, symbols: SymbolIndex, module: str) -> None:
        """Start with an empty module: it has to be visited."""
        super().__init__()
        self.imports: list[ImportedName] = []
        self.stars: list[Place] = []
        self.taken_away: set[str] = set()
        """The names that a ``del`` or ``= None`` takes away, in any scope."""
        self.none: set[str] = set()
        """The names that are None in some scope for another reason than an import that failed."""
        self._offered: dict[tuple[str | None, str], bool] = {}
        """Whether ``import *`` of a module gives a name: finding out reads the whole of that module."""
        self._symbols = symbols
        self._top = symbols.module_scopes[module]
        self._chain: list[libcst.CSTNode] = []

    def places_of(self, scope: Scope, name: str) -> list[Place]:
        """Return the places of the imports of a name in a scope, or that of the only ``import *``, if it gives it."""
        if name in scope.bindings:
            return [item.place for item in self.imports if (item.scope, item.local) == (scope, name)]
        is_given = name in self._symbols.names_from_stars(scope) and self._symbols.lookup(name, scope) is not None
        if not is_given or len(self.stars) != 1:
            return []
        key = (scope.stars[0][0], name)
        if key not in self._offered:
            self._offered[key] = self._is_offered(*key)
        return self.stars if self._offered[key] else []

    def _is_offered(self, module: str | None, name: str) -> bool:
        """
        Tell whether ``import *`` of a module gives a name whenever it runs.

        The import of it there may stand in a block, as one for a type checker does, and an ``__all__`` that is more
        than one literal may leave it out. What a library has is known by the API table alone.
        """
        seen: set[str | None] = set()
        while module not in seen:
            seen.add(module)
            scope = self._symbols.module_scopes.get(module or "")
            if scope is None:
                return True
            if "__all__" in scope.bindings and self._symbols.listed(scope) is None:
                return False
            there = Bindings(self._symbols, scope.name)
            self._symbols.index.modules[scope.name].wrapper.module.visit(there)
            if name in scope.bindings:
                return any(map(is_direct, there.places_of(scope, name)))
            if len(there.stars) != 1 or not is_direct(there.stars[0]):
                return False
            module = scope.stars[0][0]
        return False

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Note what a statement binds."""
        self._chain.append(node)
        match node:
            case libcst.Import(names=aliases) | libcst.ImportFrom(names=[*aliases]):
                self._add(node, aliases)  # type: ignore[arg-type]
            case libcst.ImportFrom():
                self.stars.append(place_of(self._chain))
            case libcst.Del(target=target):
                self.taken_away.update(name.value for name in bound_names(target))
            case libcst.Assign(value=libcst.Name(value="None"), targets=targets):
                names = {name.value for one in targets for name in bound_names(one.target)}
                self.taken_away |= names
                self.none |= names if not any(isinstance(one, libcst.ExceptHandler) for one in self._chain) else set()
        return not isinstance(node, WITHOUT_STATEMENTS)

    def on_leave(self, original_node: libcst.CSTNode) -> None:  # noqa: ARG002
        """Leave a node."""
        self._chain.pop()

    def _scope(self) -> Scope:
        """Return the scope of the current statement: that of the body that it is in."""
        owner = next((node for node in reversed(self._chain[:-1]) if isinstance(node, DEFINITIONS)), None)
        return self._top if owner is None else self._symbols.owners[owner].scope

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
            self.imports.append(ImportedName(node, alias, local, path, scope, place, is_typing))
