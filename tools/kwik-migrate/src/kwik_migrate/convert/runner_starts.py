"""
The places where code starts an event loop with a runner of kwik although one runs already.

A runner refuses that, and in a thread of AnyIO too, where FastAPI runs what is not ``async def``. A script, a worker of
Celery and any other thread have no loop, so there it is right, whatever the function that has the runner does besides.

Not seen: a function that a test gives to a thread of AnyIO, and one that code of the application only gives away.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.fixpoint import nearest, own_stay
from kwik_migrate.convert.roots import SERVED

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.sites import Site


def starts_in(sites: Iterable[Site[libcst.Call]], analysis: Analysis) -> Iterator[tuple[Site[libcst.Call], str]]:
    """
    Yield the calls that start a runner, each with the coroutine function that it runs: empty when not known.

    One in a lambda counts where what gets the lambda is known to call it there.
    """
    symbols = analysis.facts.symbols
    for site in sites:
        is_start = symbols.resolve(site.node.func, site.scope) in names.RUNNER_CALLS
        if is_start and not analysis.reach.is_apart(site, is_open=False):
            given = [arg.value for arg in site.node.args[:1]]
            run = [info.name for node in given for info in symbols.functions_behind(node, site.scope) if info.is_async]
            yield site, next(iter(run), "")


def with_runner(analysis: Analysis) -> dict[str, str]:
    """Return the functions that start a runner in their place, and are not ``async def``, each with what that runs."""
    facts, found = analysis.facts, dict[str, str]()
    for site, run in starts_in(facts.graph.code.calls, analysis):
        if site.caller in facts.symbols.functions and site.caller not in facts.asynchronous:
            found.setdefault(site.caller, run)
    return found


def served(analysis: Analysis) -> frozenset[str]:
    """
    Return the functions of the application that run where a loop does, whoever tests them.

    A module in ``async_roots`` says nothing of that: it may be one of a command line, whose functions call each other.
    """
    facts = analysis.facts
    starts = {name for name, reasons in facts.roots.async_reasons.items() if not SERVED.isdisjoint(reasons)}
    starts |= {name for name in facts.roots.async_roots if facts.config.names_async_root(name)}
    starts |= analysis.to_async | facts.asynchronous
    return frozenset(nearest({name: name for name in starts if not facts.is_test_code(name)}, facts.leads_directly_to))


def given_to_anyio(analysis: Analysis) -> Iterator[CallEdge]:
    """Yield the places in the application that give a function to a thread of AnyIO."""
    facts, symbols = analysis.facts, analysis.facts.symbols
    for edge in facts.graph.edges:
        if edge.kind == "thread" and edge.module not in facts.test_modules and isinstance(edge.node, libcst.Call):
            scope = symbols.scope_named(edge.caller, edge.module, edge.span)
            if symbols.resolve(edge.node.func, scope) in names.ANYIO_THREADS:
                yield edge


def for_tests(analysis: Analysis) -> tuple[dict[str, str], frozenset[str]]:
    """
    Return the functions of the application that start a runner when a test calls them, each with what that runs.

    One that only calls such a function is among them, unless it runs where a loop does without the test: then it has
    the entry itself. The second set has these, when nothing keeps them sync.
    """
    facts, found = analysis.facts, with_runner(analysis)
    starting = frozenset(found)
    apart = facts.asynchronous | served(analysis) if found else frozenset()
    callers: dict[str, set[str]] = {}
    for edge in facts.graph.edges:
        if edge.kind == "call" and not edge.within and edge.caller in facts.symbols.functions:
            callers.setdefault(edge.callee, set()).add(edge.caller)
    pending = [*found]
    while pending:
        name = pending.pop()
        for caller in callers.get(name, set()) - found.keys() - apart:
            found[caller] = found[name]
            pending.append(caller)
    leading = frozenset(
        name
        for name in found.keys() - starting
        if not any(own_stay(facts, one, facts.pinned) for one in facts.families.of(name))
    )
    return {name: run for name, run in found.items() if not facts.is_test_code(name)}, leading
