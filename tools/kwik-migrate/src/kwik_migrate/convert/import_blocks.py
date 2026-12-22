"""How import statements are written: names are added to them and taken out, with the layout and comments they have."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

import libcst
from libcst.helpers import get_absolute_module_from_package_for_import

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    Statement = libcst.Import | libcst.ImportFrom

ONE_SPACE = libcst.Comma(whitespace_after=libcst.SimpleWhitespace(" "))


@dataclass
class Change:
    """What happens to one import statement."""

    removed: set[str] = field(default_factory=set)
    """The names it no longer binds."""
    added: list[tuple[str, libcst.ImportAlias]] = field(default_factory=list)
    """What is imported beside it, each with its module, which may be another one."""


def new_import(name: str, alias: str | None) -> libcst.ImportAlias:
    """Return ``name``, or ``name as alias``."""
    asname = None if alias is None else libcst.AsName(libcst.Name(alias))
    return libcst.ImportAlias(libcst.Name(name), asname)


def edit_imports(module: libcst.Module, changes: Mapping[Statement, Change], package: str) -> libcst.Module:
    """Return a module with its import statements changed; ``package`` is what its relative imports start from."""
    return module.visit(_Editor(changes, package))


class _Editor(libcst.CSTTransformer):
    """Edits the import statements of a module, block by block."""

    def __init__(self, changes: Mapping[Statement, Change], package: str) -> None:
        """Take the changes by the statements of the module that is visited."""
        super().__init__()
        self._changes = changes
        self._package = package

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Visit what may have statements in it, and nothing else."""
        return not isinstance(node, libcst.BaseExpression | libcst.SimpleStatementLine | libcst.Decorator)

    def leave_Module(self, original_node: libcst.Module, updated_node: libcst.Module) -> libcst.Module:
        return self._edited(original_node, updated_node)

    def leave_IndentedBlock(
        self, original_node: libcst.IndentedBlock, updated_node: libcst.IndentedBlock
    ) -> libcst.IndentedBlock:
        return self._edited(original_node, updated_node)

    def leave_SimpleStatementSuite(
        self, original_node: libcst.SimpleStatementSuite, updated_node: libcst.SimpleStatementSuite
    ) -> libcst.SimpleStatementSuite:
        """Edit the statements after a colon, on its line."""
        body: list[libcst.BaseSmallStatement] = []
        for statement in original_node.body:
            change = self._changes.get(statement)  # type: ignore[call-overload]
            if change is None:
                body.append(statement)
                continue
            own, others = self._sorted_out(statement, change)
            body += [*self._rebuilt(statement, change.removed, own), *_statements(others)]
        return updated_node if body == list(original_node.body) else updated_node.with_changes(body=_joined(body))

    # -- a block -----------------------------------------------------------------------------------------------

    def _edited[Block: libcst.Module | libcst.IndentedBlock](self, original: Block, updated: Block) -> Block:
        """Return a block with its import statements changed."""
        lines = list(original.body)
        own, others = self._placed(lines)
        if not own:
            return updated
        body: list[libcst.BaseStatement] = []
        carried: list[libcst.EmptyLine] = []
        for place, line in enumerate(updated.body):
            new = self._line(lines[place], line, own, others.get(place, {}))
            if carried and new:
                new[0] = new[0].with_changes(leading_lines=[*carried, *new[0].leading_lines])
                carried = []
            elif not new:
                carried += line.leading_lines  # type: ignore[attr-defined]
            body += new
        return updated.with_changes(body=body, footer=[*carried, *updated.footer])

    def _placed(
        self, lines: Sequence[libcst.BaseStatement]
    ) -> tuple[dict[Statement, list[libcst.ImportAlias]], dict[int, dict[str, list[libcst.ImportAlias]]]]:
        """
        Return where the new names of a block go.

        They are first those that a statement gets: each that changes has an entry, and one of the lines of imports
        around it may get names of its module too. Then come those that need a new statement, by the line it is put
        beside and the module.
        """
        own: dict[Statement, list[libcst.ImportAlias]] = {}
        others: dict[int, dict[str, list[libcst.ImportAlias]]] = {}
        for place, statement in self._changed(lines):
            same, rest = self._sorted_out(statement, self._changes[statement])
            own.setdefault(statement, []).extend(same)
            for module, aliases in rest.items():
                if (neighbour := self._neighbour(lines, place, module)) is not None:
                    own.setdefault(neighbour, []).extend(aliases)
                    continue
                near = (new for new in others if module in others[new] and _are_imports(lines[new:place]))
                others.setdefault(next(near, place), {}).setdefault(module, []).extend(aliases)
        return own, others

    def _changed(self, lines: Sequence[libcst.BaseStatement]) -> list[tuple[int, Statement]]:
        return [
            (place, statement)
            for place, line in enumerate(lines)
            if isinstance(line, libcst.SimpleStatementLine)
            for statement in line.body
            if statement in self._changes
        ]  # type: ignore[return-value]

    def _sorted_out(
        self, statement: Statement, change: Change
    ) -> tuple[list[libcst.ImportAlias], dict[str, list[libcst.ImportAlias]]]:
        """Return what is added to the statement itself, and what comes from other modules."""
        others: dict[str, list[libcst.ImportAlias]] = {}
        for module, alias in change.added:
            others.setdefault(module, []).append(alias)
        return others.pop(self._module_of(statement) or "", []), others

    def _module_of(self, statement: libcst.CSTNode) -> str | None:
        """Return the module that a statement imports names from, None when it is not ``from ... import a, b``."""
        if not isinstance(statement, libcst.ImportFrom) or isinstance(statement.names, libcst.ImportStar):
            return None
        return get_absolute_module_from_package_for_import(self._package, statement)

    def _neighbour(self, lines: Sequence[libcst.BaseStatement], place: int, module: str) -> libcst.ImportFrom | None:
        """Return the statement for the names of ``module`` in the lines of imports around a place."""
        for step in (-1, 1):
            current = place + step
            while 0 <= current < len(lines) and _is_import(lines[current]):
                for statement in lines[current].body:  # type: ignore[union-attr]
                    if self._module_of(statement) == module:
                        return statement
                current += step
        return None

    def _line(
        self,
        original: libcst.BaseStatement,
        updated: libcst.BaseStatement,
        own: Mapping[Statement, Sequence[libcst.ImportAlias]],
        others: Mapping[str, Sequence[libcst.ImportAlias]],
    ) -> list[libcst.BaseStatement]:
        """Return the lines that take the place of one."""
        if not isinstance(original, libcst.SimpleStatementLine) or own.keys().isdisjoint(original.body):
            return [updated]
        body: list[libcst.BaseSmallStatement] = []
        for statement in original.body:
            removed = self._changes[statement].removed if statement in self._changes else set()
            body += self._rebuilt(statement, removed, own.get(statement, ()))
        new: list[libcst.BaseStatement] = [libcst.SimpleStatementLine([statement]) for statement in _statements(others)]
        if not body:
            return [original.with_changes(body=new[0].body), *new[1:]] if new else []
        line = original.with_changes(body=_joined(body))
        if not new or any(empty.comment for empty in line.leading_lines):
            return [line, *new]
        first = new[0].with_changes(leading_lines=line.leading_lines)
        return [first, *new[1:], line.with_changes(leading_lines=[])]

    @staticmethod
    def _rebuilt(
        statement: libcst.BaseSmallStatement, removed: set[str], added: Sequence[libcst.ImportAlias]
    ) -> list[libcst.BaseSmallStatement]:
        """Return a statement with other names, or nothing when it has none left."""
        if not removed and not added:
            return [statement]
        names = list(statement.names)  # type: ignore[attr-defined]
        is_sorted = [*map(_order, names)] == sorted(map(_order, names))
        new = list(added)
        for alias in [alias for alias in names if _local(statement, alias) in removed]:
            if new and (not is_sorted or _comment(alias.comma)):
                first = new.pop(0)
                names[names.index(alias)] = alias.with_changes(name=first.name, asname=first.asname)
            elif new:
                names = _without(_with(names, new.pop(0), getattr(statement, "lpar", None)), alias)
            else:
                names = _without(names, alias)
        for alias in new:
            names = _with(names, alias, getattr(statement, "lpar", None))
        return [statement.with_changes(names=names)] if names else []


def _is_import(line: libcst.CSTNode) -> bool:
    return isinstance(line, libcst.SimpleStatementLine) and all(
        isinstance(statement, libcst.Import | libcst.ImportFrom) for statement in line.body
    )


def _are_imports(lines: Sequence[libcst.CSTNode]) -> bool:
    return all(map(_is_import, lines))


def _local(statement: libcst.CSTNode, alias: libcst.ImportAlias) -> str:
    name = alias.evaluated_alias or alias.evaluated_name
    return name.partition(".")[0] if isinstance(statement, libcst.Import) else name


def _statements(others: Mapping[str, Sequence[libcst.ImportAlias]]) -> list[libcst.ImportFrom]:
    """Return a new statement for each module."""
    found = []
    for module, aliases in others.items():
        names: list[libcst.ImportAlias] = []
        for alias in aliases:
            names = _with(names, alias, None)
        found.append(libcst.ImportFrom(libcst.parse_expression(module), names))  # type: ignore[arg-type]
    return found


def _joined(body: Sequence[libcst.BaseSmallStatement]) -> list[libcst.BaseSmallStatement]:
    """Return the statements of one line, with a semicolon between them and none that only stood before another."""
    *others, last = body or [libcst.Pass()]
    return [*others, last.with_changes(semicolon=libcst.MaybeSentinel.DEFAULT)]


# -- the names of a statement ----------------------------------------------------------------------------------


def _order(alias: libcst.ImportAlias) -> tuple[int, str]:
    """Return what import sorters compare: constants come first, then classes, then the rest."""
    name = alias.evaluated_name
    kind = 0 if name.isupper() and len(name) > 1 else 1 if name[0].isupper() else 2
    return kind, name.lower()


def _with(
    names: Sequence[libcst.ImportAlias], alias: libcst.ImportAlias, lpar: libcst.LeftParen | None
) -> list[libcst.ImportAlias]:
    """Return the names with one more, before the first that comes after it."""
    place = next((place for place, other in enumerate(names) if _order(other) > _order(alias)), len(names))
    between = _separator(names, lpar)
    if place < len(names):
        return [*names[:place], alias.with_changes(comma=between), *names[place:]]
    if not names:
        return [alias]
    *others, last = names
    if not isinstance(last.comma, libcst.Comma):
        return [*others, last.with_changes(comma=between), alias]
    end = last.comma.with_changes(whitespace_after=without_comments(last.comma.whitespace_after))
    return [*others, last.with_changes(comma=_following(last.comma, between)), alias.with_changes(comma=end)]


def _without(names: Sequence[libcst.ImportAlias], alias: libcst.ImportAlias) -> list[libcst.ImportAlias]:
    """Return the names without one; what ended the list still does."""
    place = names.index(alias)
    others = [*names[:place], *names[place + 1 :]]
    if place < len(names) - 1 or not others:
        return others
    *first, last = others
    has_end = isinstance(alias.comma, libcst.Comma)
    comma = _following(last.comma, alias.comma) if has_end or _comment(last.comma) else libcst.MaybeSentinel.DEFAULT
    return [*first, last.with_changes(comma=comma)]


def _separator(names: Sequence[libcst.ImportAlias], lpar: libcst.LeftParen | None) -> libcst.Comma:
    """Return the comma between two names of a statement, with the line break it has there."""
    if len(names) > 1:
        space = cast("libcst.Comma", names[0].comma).whitespace_after
    else:
        space = None if lpar is None else lpar.whitespace_after
    return libcst.Comma(whitespace_after=without_comments(space)) if _breaks(space) else ONE_SPACE


def _breaks(space: libcst.CSTNode | None) -> bool:
    return isinstance(space, libcst.ParenthesizedWhitespace)


def without_comments(space: libcst.BaseParenthesizableWhitespace) -> libcst.BaseParenthesizableWhitespace:
    """Return white space, with its line break, without the comments in it."""
    if not isinstance(space, libcst.ParenthesizedWhitespace):
        return space
    return space.with_changes(first_line=libcst.TrailingWhitespace(newline=space.first_line.newline), empty_lines=[])


def _comment(comma: libcst.Comma | libcst.MaybeSentinel) -> bool:
    space = comma.whitespace_after if isinstance(comma, libcst.Comma) else None
    return isinstance(space, libcst.ParenthesizedWhitespace) and space.first_line.comment is not None


def _following(
    comma: libcst.Comma | libcst.MaybeSentinel, model: libcst.Comma | libcst.MaybeSentinel
) -> libcst.Comma | libcst.MaybeSentinel:
    """Return ``model``, with the comment that ``comma`` has at the end of its line."""
    if not _comment(comma):
        return (
            model.with_changes(whitespace_after=without_comments(model.whitespace_after)) if _comment(model) else model
        )  # type: ignore[union-attr]
    space = model.whitespace_after if isinstance(model, libcst.Comma) else None
    if not isinstance(space, libcst.ParenthesizedWhitespace):
        return comma
    return comma.with_changes(whitespace_after=space.with_changes(first_line=comma.whitespace_after.first_line))  # type: ignore[union-attr]
