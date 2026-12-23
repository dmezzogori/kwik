"""
The lambdas that give nothing to await, with the calls of them: ``with_retry(lambda: 1)``.

Once ``with_retry`` awaits what it gets, as the entry of another caller asks, a lambda like this fails there. So does
one that a test puts into a table whose functions the application awaits.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst
from libcst import matchers

from kwik_migrate.convert.calls import ValueReference
from kwik_migrate.convert.coroutines import WRITTEN_OUT
from kwik_migrate.convert.inference import is_none
from kwik_migrate.convert.scopes import Assigned

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.sites import Site

SET_ITEM = "setitem"
"""The method of ``monkeypatch`` that puts something into a table, which comes first."""


def plain_lambdas(
    facts: Facts, is_plain: Callable[[str], bool]
) -> Iterator[tuple[Site[libcst.Call], libcst.Lambda, list[Site[libcst.Call]]]]:
    """
    Yield each lambda whose value is written out or that of a function which ``is_plain``.

    It comes with the call that gets it, and the calls of it that are in sight.
    """
    symbols = facts.symbols
    for site in facts.graph.code.calls:
        for node in (arg.value for arg in site.node.args if isinstance(arg.value, libcst.Lambda)):
            called = symbols.resolve(node.body.func, site.scope) if isinstance(node.body, libcst.Call) else None
            # What is called in a list or the like may give a coroutine, which has an entry of its own.
            is_written = matchers.matches(node.body, WRITTEN_OUT) and not matchers.findall(node.body, matchers.Call())
            is_written = is_written or is_none(node.body)
            if is_written or (called in symbols.functions and is_plain(called or "")):
                yield site, node, [*_calls_of(facts, site, node)]


def _calls_of(facts: Facts, site: Site[libcst.Call], node: libcst.Lambda) -> Iterator[Site[libcst.Call]]:
    symbols, tables, func = facts.symbols, facts.references.tables, site.node.func
    if isinstance(func, libcst.Attribute) and func.attr.value == SET_ITEM:
        for one in symbols.variable_bindings(symbols.resolve(site.node.args[0].value, site.scope)):
            if isinstance(one, Assigned) and one.value is not None:
                yield from (call for name in tables.put_in(one.value) for call in tables.calls_of(name))
        return
    span = symbols.span_of(site.module, node)
    given = ValueReference("", site.caller, site.module, span, "argument", node, site.node, site.node)
    yield from facts.calls_from(given)
