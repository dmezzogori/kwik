"""
The annotations that name a sync session, engine, connection or session factory where the object becomes async.

Each is decided by where its object comes from, also in a function that is not converted: one with two sessions may have
one of either kind. What is sync for certain, or not proven to be async, keeps its annotation. So does a function that
is reported and not converted: its author has to choose, and a new annotation would make the next run convert it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.scopes import LOCALS
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.uses import CallSite
    from kwik_migrate.convert.values import Value

RETYPED = frozenset({names.SESSION, names.SESSIONMAKER, names.ENGINE, names.CONNECTION})
"""The classes whose annotations change when the object becomes async."""
RETURN = "return"
"""Stands for the annotation of what a function returns, or of the items it yields."""


class Annotations:
    """Finds the annotations that change, for one conversion."""

    def __init__(
        self,
        facts: Facts,
        *,
        running: AbstractSet[str],
        converted: AbstractSet[str],
        rewritten: AbstractSet[CallSite],
        reported: AbstractSet[str],
    ) -> None:
        """
        Take what the conversion does.

        ``running`` has the functions that run in the event loop, ``rewritten`` the factories that become async, and
        ``reported`` the functions, classes and modules with a finding for something that is not awaited.
        """
        self._facts = facts
        self._running = running - facts.pinned.keys()
        self._rewritten = rewritten
        may_await = converted | facts.asynchronous
        # What is ``async def`` already is not reported where it is used in vain, but was, if it is so since the last
        # run, which left the function then.
        named = {ref.holder for ref in facts.graph.references if ref.function in facts.asynchronous}
        reported = (
            reported
            | named
            | {
                use.holder
                for use in facts.uses.uses
                if use.kind == "project" and use.target in facts.asynchronous and not use.is_done and use.runner is None
            }
        )
        left = {name for holder in reported for name in _enclosing(holder) if name not in may_await}
        self._left = left | facts.excluded | facts.in_task.keys()

    def functions(self) -> dict[str, tuple[str, ...]]:
        """Return, for each function, the parameters whose annotation changes, and ``RETURN`` when that one does."""
        symbols = self._facts.symbols
        found: dict[str, tuple[str, ...]] = {}
        for name in sorted(symbols.functions.keys() - self._left):
            # The same names are in the same place in every definition; what only some of them have changes there.
            definitions = [
                info
                for info in symbols.redefinitions.get(name, (symbols.functions[name],))
                if isinstance(info, FunctionInfo)
            ]
            changed = {one for info in definitions for one in self._of(info)}
            kept = {one for info in definitions for one in self._annotated(info) if one not in self._of(info)}
            if changed - kept:
                found[name] = tuple(sorted(changed - kept))
        return found

    def _annotated(self, info: FunctionInfo) -> list[str]:
        """Return the parameters of a function, and ``RETURN``, whose annotation is one of the classes."""
        found = [parameter.name for parameter in info.parameters if parameter.annotation in RETYPED]
        returned = self._facts.symbols.annotated_result(self._facts.symbols.raw_functions[info.scope])
        return [*found, RETURN] if returned in RETYPED else found

    def _of(self, info: FunctionInfo) -> set[str]:
        origins = self._facts.symbols.origins
        is_running = info.name in self._running
        found = set()
        for name in self._annotated(info):
            if name == RETURN:
                value = origins.result(self._facts.symbols.raw_functions[info.scope])
                # What it makes is async whoever calls it; what it is given, only in the event loop.
                is_async = self._is_async(value) and (is_running or bool(value.conditions))
            else:
                is_async = is_running and self._is_async(origins.value(libcst.Name(name), info.scope))
            if is_async:
                found.add(name)
        return found

    def _is_async(self, value: Value) -> bool:
        return value.state == State.ASYNC and self._facts.uses.sites_of(value) <= self._rewritten

    def attributes(self) -> dict[str, tuple[str, ...]]:
        """
        Return, for each class, the attributes in its body whose annotation changes.

        Only the classes that code in the event loop uses count, and none that has an object with a sync session.
        """
        facts, symbols = self._facts, self._facts.symbols
        in_loop = [symbols.functions[name] for name in self._running]
        used = {cls for info in in_loop for cls in (info.class_name, *info.local_types.values()) if cls}
        used |= {base for cls in used if cls in symbols.classes for base in symbols.order_behind(cls)}
        mixed = {symbols.functions[name].class_name for name in facts.pinned}
        found = {}
        for cls in sorted(used & symbols.classes.keys() - mixed):
            attributes = [name for name, type_ in symbols.classes[cls].annotations.items() if type_ in RETYPED]
            kept = tuple(name for name in sorted(attributes) if self._is_async(symbols.origins.attribute(cls, name)))
            if kept:
                found[cls] = kept
        return found


def _enclosing(name: str) -> list[str]:
    """Return a name and those of the functions it is defined in, whose variables its code may use."""
    parts = name.split(f".{LOCALS}.")
    return [f".{LOCALS}.".join(parts[:count]) for count in range(1, len(parts) + 1)]
