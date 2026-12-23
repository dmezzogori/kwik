"""
The methods that code finds by a name which is made when it runs.

``getattr(self, f"on_{kind}")`` and ``dir(self)`` lead to methods that nothing in the source names, so a handler that
becomes a coroutine may be called from there without an ``await``. Of an object that is not known only the start of the
name says which methods it may be.

Not seen: functions of a module that are found in this way, ``x.__dict__``, and code of a library that does it.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.scopes import Assigned

if TYPE_CHECKING:
    from collections.abc import Collection

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import SymbolIndex


@dataclass(frozen=True, eq=False)
class Read:
    """
    A call of ``getattr`` or ``dir``: ``start`` is how the names begin, and ``classes`` may have the methods.

    ``is_any`` tells of ``getattr(x, name)``, which reads most often what an object has as data.
    """

    site: Site[libcst.Call]
    start: str
    classes: frozenset[str] | None
    is_any: bool


class ReadByName:
    """Finds the calls of a project that read methods by such a name."""

    def __init__(self, symbols: SymbolIndex, code: Code, settled: Collection[libcst.CSTNode]) -> None:
        """Read the ``code`` of a project; ``settled`` has the calls whose coroutine something awaits or runs."""
        self._symbols = symbols
        self._code = code
        self._settled = settled

    def place_of(self, method: str) -> Site[libcst.Call] | None:
        """Return the first call that may read a method in this way and does not await it, None when there is none."""
        cls, _, name = method.rpartition(".")
        family = {*self._symbols.family(cls)}
        for read in self._reads:
            is_of_class = bool(read.start) if read.classes is None else not family.isdisjoint(read.classes)
            if is_of_class and name.startswith(read.start) and not self._is_right(read):
                return read.site
        return None

    @cached_property
    def _reads(self) -> list[Read]:
        found = []
        for site in self._code.calls:
            name = self._symbols.resolve(site.node.func, site.scope)
            match site.node.args:
                case [libcst.Arg(value=holder), libcst.Arg(value=key), *_] if name == names.GETATTR:
                    start = _start_of(key)
                case [libcst.Arg(value=holder), *_] if name in names.LIST_ATTRIBUTES:
                    start = ""
                case _:
                    continue
            if start is not None and not site.is_quoted:
                is_any = not start and name == names.GETATTR
                found.append(Read(site, start, self._classes_of(holder, site.scope), is_any))
        return found

    def _classes_of(self, holder: libcst.BaseExpression, scope: Scope) -> frozenset[str] | None:
        """Return the classes that an object, or a class itself, may be of; None when nothing says it."""
        symbols, cls = self._symbols, self._symbols.type_of(holder, scope)
        if isinstance(holder, libcst.Name) and holder.value == scope.self_name and scope.owner is not None:
            cls = scope.owner.name
        known = [cls] if cls is not None else symbols.classes_read(holder, scope)[0]
        return frozenset(one for name in known for one in symbols.family(name)) if known else None

    def _is_right(self, read: Read) -> bool:
        """Tell whether each call of what is read is awaited, or it is data: any name, and nothing calls it in sight."""
        calls = [site.node for site in self._code.calls if self._is_of(site, read.site.node)]
        return all(call in self._settled for call in calls) if calls else read.is_any

    def _is_of(self, site: Site[libcst.Call], read: libcst.Call) -> bool:
        """Tell whether a call is one of what ``getattr`` gives, also under another name."""
        func = site.node.func
        if not isinstance(func, libcst.Name):
            return func is read
        _, bindings = self._symbols.possible_bindings(func.value, site.scope)
        return any(isinstance(binding, Assigned) and binding.value is read for binding in bindings)


def _start_of(key: libcst.BaseExpression) -> str | None:
    """Return how a name begins that is made when the code runs, None for one that is written out."""
    match key:
        case libcst.SimpleString() | libcst.ConcatenatedString():
            return None
        case libcst.FormattedString(parts=[libcst.FormattedStringText(value=text), *_]):
            return str(text)
        case libcst.BinaryOperation(left=libcst.SimpleString() as left, operator=libcst.Add()):
            return str(left.evaluated_value)
    return ""


__all__ = ["ReadByName"]
