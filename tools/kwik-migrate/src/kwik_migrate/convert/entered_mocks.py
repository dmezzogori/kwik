"""
The mocks that a test configures for a plain ``with``, where the code that it runs enters with ``async with`` in 2.0.

A ``MagicMock`` has an ``__aenter__`` too, which gives another mock than ``__enter__``: nothing raises, and the test
fails at its own assertion, or not at all. Whether the code enters this very mock is not followed.
"""

from __future__ import annotations

from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.task_shapes import site_of
from kwik_migrate.convert.tests_graph import graph_of
from kwik_migrate.convert.uses import code_of

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.report import Entry

PLAIN = frozenset({"__enter__", "__exit__"})
ENTERED = "`{}` is what a plain `with` calls, and {} with `async with` in 2.0"
BY_FUNCTION, BY_REQUEST = "`{}` enters", "the code of a request enters"
CONFIGURE_ASYNC = (
    "when it enters this mock, configure `__aenter__` and `__aexit__`: what is awaited of what they give has to be an "
    "`AsyncMock`"
)


def entered_mocks(analysis: Analysis) -> Iterator[Entry]:
    """Yield an entry for each such mock of a test, a fixture, or a function or module that these use, once."""
    finder, said = _EnteredMocks(analysis), set[tuple[str, str]]()
    for code in graph_of(analysis).clients.code.values():
        for site, method, mock in _configured(code):
            if (site.caller, mock) not in said and (enters := finder.entering_for(site)) is not None:
                said.add((site.caller, mock))
                symbols = analysis.facts.symbols
                path, line = symbols.index.modules[site.module].path, symbols.span_of(site.module, site.node).line
                message = ENTERED.format(f"{mock}.{method}".removeprefix("."), enters)
                yield entry("CV050", path, line, message, CONFIGURE_ASYNC)


def _configured(code: Code) -> Iterator[tuple[Site[libcst.BaseExpression], str, str]]:
    """Yield where a test sets a method for a plain ``with``, or something of it, with the method and the mock."""
    for target, stored in code.stored:
        node = target
        while isinstance(node, libcst.Attribute | libcst.Call):
            if isinstance(node, libcst.Attribute) and node.attr.value in PLAIN:
                yield replace(stored, node=target), node.attr.value, code_of(node.value)
            node = node.value if isinstance(node, libcst.Attribute) else node.func
    for site in code.calls:
        for item in (one for arg in site.node.args if arg.star == "**" for one in getattr(arg.value, "elements", ())):
            key = item.key.evaluated_value if isinstance(getattr(item, "key", None), libcst.SimpleString) else ""
            if found := [name for name in str(key).split(".") if name in PLAIN]:
                yield site, found[0], ""  # ``MagicMock(**{"__enter__.return_value": 1})``


class _EnteredMocks:
    """Finds what the tests of a converted project enter."""

    def __init__(self, analysis: Analysis) -> None:
        self._facts, self._graph = analysis.facts, graph_of(analysis)
        code, symbols = analysis.facts.graph.code, analysis.facts.symbols
        self._entering = {
            one.caller
            for one in code.entered
            if one.node in code.awaited or site_of(one.node, one.module, symbols) in analysis.enter_sites
        }
        """The functions with an ``async with``, now or once the project is converted."""

    def entering_for(self, site: Site[libcst.BaseExpression]) -> str | None:
        """Return what enters with ``async with`` in a test that has the code of ``site``, None when nothing does."""
        for functions, module in self._tests if self._entering else ():
            if site.caller in functions or site.caller == module:
                if found := sorted(self._entering & functions):
                    return BY_FUNCTION.format(found[0])
                if not self._sending.isdisjoint(functions):
                    return BY_REQUEST
        return None

    @cached_property
    def _sending(self) -> set[str]:
        """The functions of the tests that send a request."""
        clients = self._graph.clients
        return {one.caller for code in clients.code.values() for one in code.calls if one.node in clients.responses}

    @cached_property
    def _tests(self) -> list[tuple[set[str], str]]:
        """The functions that each test runs, itself or through its fixtures and other functions, with its module."""
        symbols, found = self._facts.symbols, []
        for name, info in symbols.functions.items():
            if info.pytest_role != "test":
                continue
            fixtures = (one.function for one in self._graph.set_up_by(name))
            pending = [name, *(one for one in fixtures if one is not None)]
            functions = set[str]()
            while pending:
                if (function := pending.pop()) not in functions:
                    functions.add(function)
                    pending += [edge.callee for edge in self._facts.graph.edges_from(function)]
            found.append((functions, info.module))
        return found
