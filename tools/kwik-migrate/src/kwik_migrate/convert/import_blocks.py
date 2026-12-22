"""
How import statements are written: a new name takes the place of the old one, or has a statement beside it.

Nothing is sorted. The import sorter of the project does that afterwards, and joins the statements of one module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import libcst
from libcst.helpers import get_absolute_module_from_package_for_import

from kwik_migrate.convert.brackets import Listed
from kwik_migrate.convert.places import IMPORTS, WITHOUT_STATEMENTS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    Statement = libcst.Import | libcst.ImportFrom


@dataclass(frozen=True)
class NewImport:
    """``from module import name``, or ``name as alias``; it takes the place of the name ``old`` when that one goes."""

    module: str
    name: str
    alias: str | None = None
    old: str | None = None

    @classmethod
    def of(cls, path: str, local: str, old: str | None = None) -> NewImport:
        """Return the import that gives something at a dotted path the name ``local``."""
        module, _, name = path.rpartition(".")
        return cls(module, name, None if local == name else local, old)

    @property
    def names(self) -> dict[str, object]:
        """The parts of the ``ImportAlias``."""
        asname = None if self.alias is None else libcst.AsName(libcst.Name(self.alias))
        return {"name": libcst.Name(self.name), "asname": asname}


@dataclass
class Change:
    """What happens to one import statement; an old name is what ``bound_name`` gives for it."""

    removed: set[str] = field(default_factory=set)
    added: list[NewImport] = field(default_factory=list)


def bound_name(alias: libcst.ImportAlias) -> str:
    """Return the name that an import binds; for ``import a.b``, which binds ``a``, the whole path."""
    return alias.evaluated_alias or alias.evaluated_name


def with_imports[Node: (libcst.Module, libcst.FunctionDef)](node: Node, added: Iterable[NewImport]) -> Node:
    """Return a module or function that imports more names at its start, after the docstring and the imports there."""
    new = new_statements(added)
    block = node if isinstance(node, libcst.Module) else node.body
    lines = list(block.body)
    place = 1 if lines and _is_docstring(lines[0]) else 0
    is_first = place == len(lines) or not _is_import(lines[place])
    while place < len(lines) and _is_import(lines[place]):
        place += 1
    if isinstance(block, libcst.SimpleStatementSuite):
        return node.with_changes(body=block.with_changes(body=_joined([*lines[:place], *new, *lines[place:]])))
    above = [libcst.EmptyLine(indent=False)] if place and is_first and block is node else []
    first, *others = [libcst.SimpleStatementLine([statement]) for statement in new]
    body = [*lines[:place], first.with_changes(leading_lines=above), *others, *lines[place:]]
    changed = block.with_changes(body=body)
    return changed if block is node else node.with_changes(body=changed)


class ImportEditor(libcst.CSTTransformer):
    """Edits the import statements of a module, block by block."""

    def __init__(self, changes: Mapping[Statement, Change], package: str) -> None:
        """Take the changes by the statements of the module to visit; its relative imports start from ``package``."""
        super().__init__()
        self._changes = changes
        self._package = package

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Visit what may have statements in it, and nothing else: a statement that is not visited stays the same."""
        return not isinstance(node, WITHOUT_STATEMENTS | libcst.BaseSmallStatement | libcst.SimpleStatementLine)

    def leave_Module(self, original_node: libcst.Module, updated_node: libcst.Module) -> libcst.Module:  # noqa: ARG002
        """Edit the lines of the module."""
        return self._edited(updated_node)

    def leave_IndentedBlock(
        self,
        original_node: libcst.IndentedBlock,  # noqa: ARG002
        updated_node: libcst.IndentedBlock,
    ) -> libcst.IndentedBlock:
        """Edit the lines of a block."""
        return self._edited(updated_node)

    def leave_SimpleStatementSuite(
        self,
        original_node: libcst.SimpleStatementSuite,  # noqa: ARG002
        updated_node: libcst.SimpleStatementSuite,
    ) -> libcst.BaseSuite:
        """Edit the statements after a colon, on its line; a comment needs a line of its own."""
        if self._changes.keys().isdisjoint(updated_node.body):
            return updated_node
        body, comments = self._small(updated_node.body)
        if not comments:
            return updated_node.with_changes(body=_joined(body))
        line = libcst.SimpleStatementLine(_joined(body), comments, updated_node.trailing_whitespace)
        return libcst.IndentedBlock([line])

    def _edited[Block: libcst.Module | libcst.IndentedBlock](self, block: Block) -> Block:
        """Return a block with its import statements changed; what was above a line that goes is above the next."""
        body: list[libcst.BaseStatement] = []
        carried: list[libcst.EmptyLine] = []
        for line in block.body:
            if not isinstance(line, libcst.SimpleStatementLine) or self._changes.keys().isdisjoint(line.body):
                new = [line]
            else:
                new, left = self._line(line)
                carried += left
            if carried and new:
                new[0] = new[0].with_changes(leading_lines=[*carried, *new[0].leading_lines])  # type: ignore[attr-defined]
                carried = []
            body += new
        return block.with_changes(body=body, footer=[*carried, *block.footer])

    def _line(
        self, line: libcst.SimpleStatementLine
    ) -> tuple[list[libcst.SimpleStatementLine], Sequence[libcst.EmptyLine]]:
        """Return the lines that take the place of one, and, when there are none, what it had above it or at its end."""
        body, comments = self._small(line.body)
        above = [*line.leading_lines, *comments]
        if not body:
            end = line.trailing_whitespace.comment
            return [], [*above, *(libcst.EmptyLine(comment=one) for one in [end] if one is not None)]
        if len(line.body) > 1:
            return [line.with_changes(leading_lines=above, body=_joined(body))], []
        lines = [libcst.SimpleStatementLine([one]) for one in body[:-1]]
        first, *others = [*lines, line.with_changes(leading_lines=[], body=body[-1:])]
        return [first.with_changes(leading_lines=above), *others], []

    def _small(
        self, statements: Sequence[libcst.BaseSmallStatement]
    ) -> tuple[list[libcst.BaseSmallStatement], list[libcst.EmptyLine]]:
        """Return the statements of one line with each new one before the old one, and the comments that need a line."""
        body: list[libcst.BaseSmallStatement] = []
        comments: list[libcst.Comment] = []
        for statement in statements:
            if statement in self._changes:
                body += self._statement(statement, comments)  # type: ignore[arg-type]
            else:
                body.append(statement)
        return body, [libcst.EmptyLine(comment=comment) for comment in comments]

    def _statement(self, statement: Statement, comments: list[libcst.Comment]) -> list[Statement]:
        """Return the statements beside one, and itself when it has a name left; add the comments of what went."""
        change, own = self._changes[statement], self._module_of(statement)
        names = Listed.of(statement.names, getattr(statement, "lpar", None), getattr(statement, "rpar", None))  # type: ignore[arg-type]
        beside, place = list(change.added), 0
        for item in names.items:
            name = bound_name(item)
            new = next((new for new in beside if new.old == name and new.module == own), None)
            if name in change.removed and new is None:
                names, gone = names.without(place)
                comments += gone
                continue
            if name in change.removed and new is not None:
                beside.remove(new)
                names = names.with_item(place, item.with_changes(**new.names))
            place += 1
        if not names.items:
            comments += names.comments()
            return [*new_statements(beside)]
        written, opening, closing = names.written()
        changed: dict[str, object] = {"names": written}
        if isinstance(statement, libcst.ImportFrom) and statement.lpar is not None and statement.rpar is not None:
            changed["lpar"] = statement.lpar.with_changes(whitespace_after=opening)
            changed["rpar"] = statement.rpar.with_changes(whitespace_before=closing)
        return [*new_statements(beside), statement.with_changes(**changed)]

    def _module_of(self, statement: Statement) -> str | None:
        """Return the module that a statement imports names from, None for ``import a``."""
        if isinstance(statement, libcst.Import):
            return None
        return get_absolute_module_from_package_for_import(self._package, statement)


def new_statements(added: Iterable[NewImport]) -> list[libcst.ImportFrom]:
    """Return a statement for each module."""
    modules: dict[str, list[libcst.ImportAlias]] = {}
    for new in added:
        modules.setdefault(new.module, []).append(libcst.ImportAlias(**new.names))
    return [libcst.ImportFrom(libcst.parse_expression(module), names) for module, names in modules.items()]  # type: ignore[arg-type]


def _joined(body: Sequence[libcst.BaseSmallStatement]) -> list[libcst.BaseSmallStatement]:
    """Return the statements of one line, with a semicolon between them and none that only stood before another."""
    *others, last = body or [libcst.Pass()]
    return [*others, last.with_changes(semicolon=libcst.MaybeSentinel.DEFAULT)]


def _is_import(line: libcst.CSTNode) -> bool:
    """Tell whether a statement, or each one of a line, is an import."""
    statements = line.body if isinstance(line, libcst.SimpleStatementLine) else [line]
    return all(isinstance(statement, IMPORTS) for statement in statements)


def _is_docstring(line: libcst.CSTNode) -> bool:
    first = line.body[0] if isinstance(line, libcst.SimpleStatementLine) else line
    return isinstance(first, libcst.Expr) and isinstance(first.value, libcst.SimpleString | libcst.ConcatenatedString)
