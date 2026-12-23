"""
Lists between brackets: the names of an import, the arguments of a type, the items of a ``with``; and parentheses.

An item is one with the comments about it: those on the lines above it, and the one at the end of its line. LibCST
keeps them in the white space after the comma before it, together with the layout of the list.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, cast

import libcst

if TYPE_CHECKING:
    from collections.abc import Sequence

    Space = libcst.BaseParenthesizableWhitespace

NO_SPACE = libcst.SimpleWhitespace("")
PRIMARIES = (libcst.Name, libcst.Attribute, libcst.Call, libcst.Subscript)
"""What can be called, or stand after ``await`` or before a dot, without parentheses."""
OPEN, CLOSE = libcst.LeftParen(), libcst.RightParen()


def primary(node: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return an expression with parentheses around it when it needs them to be called, awaited or read from."""
    return node if isinstance(node, PRIMARIES) or node.lpar else node.with_changes(lpar=[OPEN], rpar=[CLOSE])


@dataclass(frozen=True)
class Listed[Item: (libcst.ImportAlias, libcst.SubscriptElement, libcst.WithItem)]:
    """The items of a list; ``spaces`` has one more: what follows the opening bracket, and each item with its comma."""

    items: tuple[Item, ...]
    spaces: tuple[Space, ...]
    has_last_comma: bool

    @classmethod
    def of(cls, items: Sequence[Item], opening: object, closing: object) -> Self:
        """Return a list with the space in its brackets; what is no bracket has none."""
        last = items[-1].comma
        end = last.whitespace_after if isinstance(last, libcst.Comma) else NO_SPACE
        inner = [cast("libcst.Comma", item.comma).whitespace_after for item in items[:-1]]
        end = getattr(closing, "whitespace_before", NO_SPACE) if end.empty else end
        spaces = (getattr(opening, "whitespace_after", NO_SPACE), *inner, end)
        return cls(tuple(items), spaces, isinstance(last, libcst.Comma))

    def with_item(self, place: int, item: Item) -> Self:
        """Return the list with an item in the place of another, with the comments of that one."""
        return type(self)((*self.items[:place], item, *self.items[place + 1 :]), self.spaces, self.has_last_comma)

    def without(self, place: int) -> tuple[Self, list[libcst.Comment]]:
        """Return the list without an item, and the comments that go with it."""
        before, after = self.spaces[place : place + 2]
        comments = [*_above(before), *_at_end(after)]
        if _is_broken(after):
            space = after.with_changes(first_line=before.first_line if _is_broken(before) else _end_of_line(after))
        elif _is_broken(before):
            space = before.with_changes(empty_lines=[])
        else:
            space = after if place else before
        items = self.items[:place] + self.items[place + 1 :]
        return type(self)(
            items, (*self.spaces[:place], space, *self.spaces[place + 2 :]), self.has_last_comma
        ), comments

    def part(self, start: int, stop: int) -> Self:
        """Return the items from ``start`` to ``stop`` as a list of their own, with the layout of this one."""
        opening, closing = self.spaces[start], self.spaces[stop]
        if start and (_above(opening) or _is_broken(self.spaces[0])):
            model = opening if _is_broken(opening) else self.spaces[0]
            lines = opening.empty_lines if _is_broken(opening) else []
            opening = model.with_changes(first_line=_end_of_line(model), empty_lines=lines)
        elif start:
            opening = NO_SPACE
        has_comma = self.has_last_comma
        if stop < len(self.items):
            last = self.spaces[-1]
            if _is_broken(closing) and (_is_broken(last) or _at_end(closing)):
                model, has_comma = last if _is_broken(last) else closing, True
                closing = model.with_changes(first_line=closing.first_line, empty_lines=[])
            else:
                closing = NO_SPACE
        return type(self)(self.items[start:stop], (opening, *self.spaces[start + 1 : stop], closing), has_comma)

    def written(self) -> tuple[list[Item], Space, Space]:
        """Return the items with their commas, and the space after the opening bracket and before the closing one."""
        *others, end = self.spaces[1:]
        items = [_with_comma(item, space) for item, space in zip(self.items, others, strict=False)]
        last = self.items[-1]
        if self.has_last_comma:
            return [*items, _with_comma(last, end)], self.spaces[0], NO_SPACE
        return [*items, last.with_changes(comma=libcst.MaybeSentinel.DEFAULT)], self.spaces[0], end

    def comments(self) -> list[libcst.Comment]:
        """Return the comments that are left when no item is."""
        return [comment for space in self.spaces for comment in (*_at_end(space), *_above(space))]


def _with_comma[Item: (libcst.ImportAlias, libcst.SubscriptElement, libcst.WithItem)](item: Item, space: Space) -> Item:
    return item.with_changes(comma=cast("libcst.Comma", item.comma).with_changes(whitespace_after=space))


def _is_broken(space: Space) -> bool:
    """Tell whether a line ends in some white space."""
    return isinstance(space, libcst.ParenthesizedWhitespace)


def _above(space: Space) -> list[libcst.Comment]:
    """Return the comments on lines of their own."""
    lines = space.empty_lines if isinstance(space, libcst.ParenthesizedWhitespace) else ()
    return [line.comment for line in lines if line.comment is not None]


def _at_end(space: Space) -> list[libcst.Comment]:
    """Return the comment at the end of the first line."""
    comment = space.first_line.comment if isinstance(space, libcst.ParenthesizedWhitespace) else None
    return [] if comment is None else [comment]


def _end_of_line(space: Space) -> libcst.TrailingWhitespace:
    """Return the end of the first line without its comment."""
    return libcst.TrailingWhitespace(newline=cast("libcst.ParenthesizedWhitespace", space).first_line.newline)
