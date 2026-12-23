"""
The places that ask whether an object is of a sync class of SQLAlchemy, or say it with ``cast``.

``isinstance(x, Session)``, ``type(x) is Session`` and ``case Session():`` ask it, and so does
``@save.register(Session)`` of what the first parameter of the function gets. Once ``x`` is async, the same code runs as
before only when the class is the async one too. Not seen are ``x.__class__``, the parts of a tuple or list in
``match``, and classes in a variable of another module or in one that gets more than one value.
"""

from __future__ import annotations

from dataclasses import astuple, replace
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.annotations import RETYPED
from kwik_migrate.convert.sync_objects import value_behind
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.annotations import Annotations
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import SymbolIndex

Check = tuple["Site[libcst.CSTNode]", libcst.BaseExpression | None, list[libcst.BaseExpression]]
"""Some code, the object it asks about, None when nothing says what that is, and the classes it asks for."""
SAME_CLASS = (libcst.Is, libcst.IsNot, libcst.Equal, libcst.NotEqual, libcst.In, libcst.NotIn)


def classes_named(node: libcst.BaseExpression) -> Iterator[libcst.BaseExpression]:
    """Yield the classes that ``isinstance`` is given: one, a tuple of them, or ``A | B``."""
    match node:
        case libcst.Name() | libcst.Attribute():
            yield node
        case libcst.Tuple(elements=elements) | libcst.List(elements=elements) | libcst.Set(elements=elements):
            for element in elements:
                yield from classes_named(element.value)
        case libcst.BinaryOperation(left=left, operator=libcst.BitOr(), right=right):
            yield from classes_named(left)
            yield from classes_named(right)


def class_checks(
    symbols: SymbolIndex, code: Code, annotations: Annotations
) -> tuple[list[CallSite], dict[CallSite, str]]:
    """
    Return the places of the classes that change because the object is async, and of those where that is not certain.

    The second ones come with the class. Neither has a place where the object stays sync for certain, is of another
    class, or where the code asks for the async class as well.
    """
    changed, open_ = [], {}

    def at(site: Site[libcst.CSTNode], node: libcst.CSTNode) -> CallSite:
        return CallSite(site.module, *astuple(symbols.span_of(site.module, node)))

    for site in code.calls:
        match site.node:
            case libcst.Call(func=func, args=[libcst.Arg(value=type_), _]) if symbols.resolve(
                func, site.scope
            ) == names.CAST and annotations.retyped_in(type_, site.scope):
                if annotations.changes(type_, site.node, site.scope, site.caller):
                    changed.append(at(site, type_))
    for site, subject, classes in _checks(symbols, code):
        asked = [(node, cls) for node in classes for cls in _classes_of(node, site.scope, symbols)]
        for node, cls in asked:
            if cls not in RETYPED or names.ASYNC_CLASSES[cls] in {one for _, one in asked}:
                continue
            verdict = annotations.is_of(subject, cls, site.scope, site.caller)
            # What a lambda gets may have the name of an async object around it, and a variable may be used elsewhere.
            is_certain = subject is not None and not code.is_bound(subject) and symbols.resolve(node, site.scope) == cls
            if verdict is None or (verdict and not is_certain):
                open_[at(site, node)] = cls
            elif verdict:
                changed.append(at(site, node))
    return changed, dict(sorted(open_.items()))


def _checks(symbols: SymbolIndex, code: Code) -> Iterator[Check]:
    for site in code.calls:
        match site.node:
            case libcst.Call(func=func, args=[libcst.Arg(value=subject), libcst.Arg(value=classes)]) if (
                symbols.resolve(func, site.scope) == "builtins.isinstance"
            ):
                yield site, subject, [*classes_named(classes)]
    yield from _registered(symbols, code)
    for site in code.comparisons:
        sides = [site.node.left, *(target.comparator for target in site.node.comparisons)]
        for left, target, right in zip(sides, site.node.comparisons, sides[1:], strict=False):
            for one, other in ((left, right), (right, left)) if isinstance(target.operator, SAME_CLASS) else ():
                if (subject := _whose_class(one, site.scope, symbols)) is not None:
                    yield site, subject, [*classes_named(other)]
    for site in code.matches:
        for case in site.node.cases:
            found: dict[libcst.BaseExpression, list[libcst.BaseExpression]] = {}
            for subject, cls in _in_pattern(case.pattern, site.node.subject):
                found.setdefault(subject, []).append(cls)
            yield from ((site, subject, classes) for subject, classes in found.items())


def _registered(symbols: SymbolIndex, code: Code) -> Iterator[Check]:
    """Yield the classes of ``@save.register(...)``, which run the function for a first argument of theirs."""
    for site, info in code.decorators:
        match site.node, [one for one in info.parameters if one.name != info.scope.self_name]:
            case (
                libcst.Call(
                    func=libcst.Attribute(value=dispatcher, attr=libcst.Name(value=names.REGISTER)),
                    args=[libcst.Arg(value=classes)],
                ),
                [first, *_],
            ):
                found = symbols.functions_behind(dispatcher, site.scope)
                if any(not names.DISPATCHERS.isdisjoint(one.decorators) for one in found):
                    subject = None if first.annotation is None else libcst.Name(first.name)
                    yield replace(site, scope=info.scope, owner=info), subject, [*classes_named(classes)]


def _classes_of(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> list[str]:
    """Return the class that a node names, or those in the tuple or ``A | B`` that is the only value of a variable."""
    value = value_behind(node, scope, symbols)
    named = [node] if isinstance(value, libcst.Name | libcst.Attribute) else classes_named(value)
    return [symbols.resolve(one, scope) or "" for one in named]


def _whose_class(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> libcst.BaseExpression | None:
    """Return ``x`` for ``type(x)``."""
    match node:
        case libcst.Call(func=func, args=[libcst.Arg(value=subject)]) if (
            symbols.resolve(func, scope) == "builtins.type"
        ):
            return subject
    return None


def _in_pattern(
    pattern: libcst.MatchPattern, subject: libcst.BaseExpression
) -> Iterator[tuple[libcst.BaseExpression, libcst.BaseExpression]]:
    """Yield the classes in a pattern, each with the part of the subject that has to be of it."""
    match pattern:
        case libcst.MatchClass(cls=cls):
            yield subject, cls
        case libcst.MatchAs(pattern=libcst.MatchPattern() as inner):
            yield from _in_pattern(inner, subject)
        case libcst.MatchOr(patterns=patterns):
            for one in patterns:
                yield from _in_pattern(one.pattern, subject)
