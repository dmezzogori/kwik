"""
What is known of the callers of the functions of a project, for the parameters that nothing else explains.

The callers in sight decide what a parameter is only when there can be no others.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.inference import PROPERTIES, TRANSPARENT_DECORATORS
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.callables import Passing
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.scopes import RawFunction


@dataclass(frozen=True)
class Callers:
    """The callers of the functions of a project."""

    passed: Mapping[RawFunction, Sequence[Passing]] = field(default_factory=dict)
    """What each function is given in sight."""
    elsewhere: frozenset[str] = frozenset()
    """The functions that may have other callers."""
    reported: frozenset[tuple[RawFunction, str]] = frozenset()
    """The functions that others are given, when the place where they are given has an entry."""


def find_callers(analysis: Analysis) -> Callers:
    """Return the callers of the functions of a project; what a test gives to the application may be a fake."""
    facts = analysis.facts
    passed = {
        function: [one for one in given if not facts.is_for_tests(one.scope.module, function.name)]
        for function, given in facts.graph.callers.items()
    }
    called = called_by_name(facts, {function.name for function in passed})
    elsewhere = given_away(facts) | _replacing(facts) | called | _made_by_name(facts)
    return Callers(passed, frozenset(elsewhere), frozenset(_reported(analysis, passed)))


def given_away(facts: Facts) -> set[str]:
    """
    Return the functions that something else may call.

    They are named without being called, or have a decorator that may register them, or put another function in their
    place.
    """
    references = facts.graph.references
    named = {one.function for one in references if not facts.is_for_tests(one.module, one.function)}
    known = TRANSPARENT_DECORATORS | PROPERTIES
    return named | {name for name, info in facts.symbols.functions.items() if not known.issuperset(info.decorators)}


def _replacing(facts: Facts) -> set[str]:
    """Return the methods with another one of their name in the same family: a call of either may run the other."""
    return {name for method, others in facts.graph.overrides.items() for name in (method, *others)}


def _made_by_name(facts: Facts) -> set[str]:
    """Return the constructors of the classes that are named without being called: what gets one may make objects."""
    sites = [site for site, _, _ in facts.graph.code.named if site.module not in facts.test_modules]
    classes = {cls for site in sites for cls in facts.symbols.classes_named(site.node, site.scope)}
    return {name for cls in classes if (name := facts.symbols.find_method(cls, "__init__")) is not None}


def called_by_name(facts: Facts, functions: Iterable[str], *, without: Iterable[libcst.CSTNode] = ()) -> set[str]:
    """Return the functions that a call on an object that is not known may run, by their names alone."""
    known = {*(edge.node for edge in facts.graph.edges), *(use.code.node for use in facts.uses.uses), *without}
    named = {
        (site.module in facts.test_modules, func.attr.value)
        for site in facts.graph.code.calls
        if isinstance(func := site.node.func, libcst.Attribute) and site.node not in known
        if facts.symbols.type_of(func.value, site.scope) is None
    }
    return {
        name
        for name in functions
        if any((of_tests, name.rpartition(".")[2]) in named for of_tests in {False, facts.is_test_code(name)})
    }


def _reported(analysis: Analysis, passed: Mapping[RawFunction, Sequence[Passing]]) -> Iterator[tuple[RawFunction, str]]:
    """Yield the functions that have an entry of the analysis where another function is given them."""
    places = {(item.site, item.target) for item in analysis.blocked if item.code is not None}
    given: dict[libcst.CSTNode, list[str]] = {}
    for one in analysis.facts.graph.references:
        if one.call is not None and (CallSite(one.module, *astuple(one.span)), one.function) in places:
            given.setdefault(one.call, []).append(one.function)
    for function, passings in passed.items():
        for passing in passings:
            if passing.call is not None:
                yield from ((function, name) for name in given.get(passing.call, ()))
