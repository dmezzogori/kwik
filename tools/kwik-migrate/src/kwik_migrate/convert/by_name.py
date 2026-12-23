"""
The methods and functions that code finds by a name which is made when it runs.

``getattr(self, f"on_{kind}")`` and ``dir(self)`` lead to methods that nothing in the source names, so a handler that
becomes a coroutine may be called from there without an ``await``. So do ``getattr(jobs, name)``, with a module, also
with ``sys.modules[__name__]``, and ``globals()[name]`` to functions. Of an object that is not known only the start of
the name says which methods it may be; and what is called there has to take the arguments.

Not seen: ``x.__dict__`` and ``vars(x)``, and code of a library that does it.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names, signatures
from kwik_migrate.convert.scopes import Assigned

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import SymbolIndex


@dataclass(frozen=True, eq=False)
class Read:
    """
    A call of ``getattr`` or ``dir``, or of an item of ``globals()``: ``start`` is how the names begin.

    ``classes`` may have the methods, None when they are not known; and ``module`` has the functions, if it is one that
    is read. ``is_any`` tells of ``getattr(x, name)``, which reads most often what an object has as data. ``is_bound``
    tells whether the calls of a method give it its object.
    """

    site: Site[libcst.Call]
    start: str
    classes: frozenset[str] | None = None
    module: str | None = None
    is_any: bool = False
    is_bound: bool = False


class ReadByName:
    """Finds the calls of a project that read methods and functions by such a name."""

    def __init__(self, symbols: SymbolIndex, code: Code, settled: Collection[libcst.CSTNode]) -> None:
        """Read the ``code`` of a project; ``settled`` has the calls whose coroutine something awaits or runs."""
        self._symbols = symbols
        self._code = code
        self._settled = settled

    def place_of(self, function: str) -> Site[libcst.Call] | None:
        """Return the first call that may read a function in this way and does not await it, None when there is none."""
        return next((read.site for read in self._reads_of(function) if not self._is_right(read)), None)

    def calls_of(self, function: str) -> dict[Site[libcst.Call], Read]:
        """Return the calls that may run a function which is found in this way, each with what finds it."""
        return {
            call: read
            for read in self._reads_of(function)
            for call in self._calls_of.get(read.site.node, ())
            if self._fits(call, function, read)
        }

    def _reads_of(self, function: str) -> Iterator[Read]:
        owner, _, name = function.rpartition(".")
        for read in self._reads:
            if not name.startswith(read.start):
                continue
            if read.module is not None:
                is_it = self._symbols.resolve(libcst.Name(name), self._symbols.module_scopes[read.module]) == function
            elif read.classes is None:
                is_it = bool(read.start) and owner in self._symbols.classes
            else:
                is_it = owner in self._symbols.classes and not read.classes.isdisjoint(self._symbols.family(owner))
            if is_it:
                yield read

    def _fits(self, call: Site[libcst.Call], function: str, read: Read) -> bool:
        info = self._symbols.functions[function]
        is_open = info.scope.receiver == "instance" and not read.is_bound and read.module is None
        return signatures.fits(call.node, info.parameters if is_open else signatures.of_function(info))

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
                module, is_any = self._module_of(holder, site.scope), not start and name == names.GETATTR
                if module in self._symbols.module_scopes:
                    found.append(Read(site, start, module=module, is_any=is_any))
                    continue
                is_bound = not self._symbols.reads_class(holder, site.scope)
                found.append(Read(site, start, self._classes_of(holder, site.scope), is_any=is_any, is_bound=is_bound))
        return found + [Read(site, start, module=site.module) for site, start in self._items_of_globals()]

    def _module_of(self, holder: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the name of the module that is read, also of ``sys.modules[__name__]``, which is the one around it."""
        if isinstance(holder, libcst.Name):
            _, bindings = self._symbols.possible_bindings(holder.value, scope)
            if len(bindings) == 1 and isinstance(only := bindings[0], Assigned) and only.value is not None:
                holder, scope = only.value, only.scope
        match holder:
            case libcst.Subscript(value=modules, slice=[libcst.SubscriptElement(slice=libcst.Index(value=key))]) if (
                self._symbols.resolve(modules, scope) == "sys.modules"
            ):
                if isinstance(key, libcst.SimpleString):
                    return str(key.evaluated_value)
                return scope.module if isinstance(key, libcst.Name) and key.value == "__name__" else None
        return self._symbols.resolve(holder, scope)

    def _items_of_globals(self) -> Iterator[tuple[Site[libcst.Call], str]]:
        """Yield the calls of ``globals()[name]``, also under another name, each with how the names begin."""
        for site in self._code.calls:
            for value in self._called(site):
                match value:
                    case libcst.Subscript(
                        value=libcst.Call(func=func, args=[]),
                        slice=[libcst.SubscriptElement(slice=libcst.Index(value=key))],
                    ) if self._symbols.resolve(func, site.scope) == names.GLOBALS and not site.is_quoted:
                        if (start := _start_of(key)) is not None:
                            yield site, start

    def _classes_of(self, holder: libcst.BaseExpression, scope: Scope) -> frozenset[str] | None:
        """Return the classes that an object, or a class itself, may be of; None when nothing says it."""
        symbols, cls = self._symbols, self._symbols.type_of(holder, scope)
        if isinstance(holder, libcst.Name) and holder.value == scope.self_name and scope.owner is not None:
            cls = scope.owner.name
        known = [cls] if cls is not None else symbols.classes_read(holder, scope)[0]
        return frozenset(one for name in known for one in symbols.family(name)) if known else None

    def _is_right(self, read: Read) -> bool:
        """Tell whether each call of what is read is awaited, or it is data: any name, and nothing calls it in sight."""
        calls = self._calls_of.get(read.site.node, ())
        return all(call.node in self._settled for call in calls) if calls else read.is_any

    @cached_property
    def _calls_of(self) -> dict[libcst.CSTNode, list[Site[libcst.Call]]]:
        """The calls of what each read gives, also under another name, by the call that reads it."""
        found: dict[libcst.CSTNode, list[Site[libcst.Call]]] = {}
        reads = {read.site.node for read in self._reads}
        for site in self._code.calls:
            if site.node in reads and not self._is_reader(site):  # it calls an item of ``globals()``
                found.setdefault(site.node, []).append(site)
            for value in self._called(site):
                if value in reads:
                    found.setdefault(value, []).append(site)
        return found

    def _is_reader(self, site: Site[libcst.Call]) -> bool:
        return self._symbols.resolve(site.node.func, site.scope) in {names.GETATTR, *names.LIST_ATTRIBUTES}

    def _called(self, site: Site[libcst.Call]) -> list[libcst.BaseExpression]:
        """Return what a call calls: the value of a variable, or what is written there."""
        func = site.node.func
        if not isinstance(func, libcst.Name):
            return [func]
        _, bindings = self._symbols.possible_bindings(func.value, site.scope)
        return [one.value for one in bindings if isinstance(one, Assigned) and one.value is not None]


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
