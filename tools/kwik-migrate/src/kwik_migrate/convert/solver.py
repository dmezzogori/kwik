"""
Answers to questions that depend on each other, as the least fixpoint of their equations.

An answer starts at the lowest one and only moves up, so the search ends. For names and types it is ``NOTHING`` (nothing
is known to give a value yet), one string, or None (unknown: no single answer), in that order; ``values`` has others.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, Iterable

RECURSION_LIMIT = 100_000
"""Questions nest as deep as names depend on each other: a few frames for each, and each is entered once."""

NOTHING = ""
"""No value: what a binding to None says about a name, and what a name says that is only bound to itself."""


def join(values: Iterable[str | None]) -> str | None:
    """Return the value all agree on, None when they differ or one is unknown, ``NOTHING`` when none says anything."""
    distinct = set(values) - {NOTHING}
    if not distinct:
        return NOTHING
    return distinct.pop() if len(distinct) == 1 else None


@dataclass(eq=False)
class _Provisional[Answer]:
    """
    An answer that depends on questions still being answered.

    ``lowest`` is the depth of the outermost of them. A later question that depends on this one may reach further out:
    it is then the ``container``, and its depth is the one that counts.
    """

    question: Hashable
    answer: Answer
    lowest: float
    container: _Provisional[Answer] | None = None

    def outermost(self) -> float:
        """Return the depth that counts for this answer."""
        top = self
        while top.container is not None:
            top = top.container
        entry = self
        while entry.container is not None:
            entry.container, entry = top, entry.container
        return top.lowest


class Solver[Answer]:
    """
    Solves only the questions that are asked, and those they depend on.

    The questions that depend on each other are found as they are asked, as the strongly connected components of
    Tarjan's algorithm. The first question of a component evaluates it in passes: a question still being answered counts
    with its answer of the previous pass, and every question is computed once per pass. The pass in which no such answer
    was outdated is the last. A component is kept as soon as it is complete, so the rest is never evaluated again.

    The answers do not depend on the order of the questions, as long as a computation that gets a later value for one of
    its questions does not itself go back to an earlier value.
    """

    def __init__(self, nothing: Answer, unite: Callable[[Iterable[Answer]], Answer]) -> None:
        """
        Start without answers.

        ``nothing`` is the answer every question starts from, and ``unite`` gives the least answer above several. An
        answer must not be able to move up without end.
        """
        self._nothing = nothing
        self._unite = unite
        self._answers: dict[Hashable, Answer] = {}
        self._active: dict[Hashable, int] = {}
        """The questions being answered, with their depth."""
        self._assumed: dict[Hashable, Answer] = {}
        """The latest answer of each question of an incomplete component."""
        self._read: dict[Hashable, Answer] = {}
        """The assumed answers this pass has used."""
        self._computed: dict[Hashable, _Provisional[Answer]] = {}
        """The answers of this pass."""
        self._uncontained: list[_Provisional[Answer]] = []
        self._lowest: float = math.inf
        self._outdated = False

    def solve(self, question: Hashable, compute: Callable[[], Answer]) -> Answer:
        """Return the answer to ``question``; ``compute`` gives it from the answers to other questions."""
        if question in self._answers:
            return self._answers[question]
        if question in self._computed:
            found = self._computed[question]
            self._lowest = min(self._lowest, found.outermost())
            return found.answer
        if question in self._active:
            self._lowest = min(self._lowest, self._active[question])
            return self._read.setdefault(question, self._assumed.get(question, self._nothing))
        if self._active:
            return self._evaluate(question, compute)
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(max(limit, RECURSION_LIMIT))
        try:
            return self._evaluate(question, compute)
        finally:
            sys.setrecursionlimit(limit)

    def is_answered(self, question: Hashable) -> bool:
        """
        Tell whether the answer to ``question`` is final.

        Within a computation that has just asked it, it is not when the two questions depend on each other.
        """
        return question in self._answers

    def _evaluate(self, question: Hashable, compute: Callable[[], Answer]) -> Answer:
        depth = self._active[question] = len(self._active)
        outer_lowest, outer_outdated = self._lowest, self._outdated
        first, first_uncontained = len(self._computed), len(self._uncontained)
        while True:
            self._lowest, self._outdated = math.inf, False
            answer = self._unite([self._assumed.get(question, self._nothing), compute()])
            self._outdated |= self._read.pop(question, answer) != answer
            if self._lowest < depth or not self._outdated:
                break
            self._assumed[question] = answer
            self._forget(first, first_uncontained)

        del self._active[question]
        if self._lowest < depth:
            self._assumed[question] = answer
            entry = self._computed[question] = _Provisional(question, answer, self._lowest)
            for contained in self._uncontained[first_uncontained:]:
                contained.container = entry
            self._uncontained[first_uncontained:] = [entry]
            self._lowest = min(outer_lowest, self._lowest)
            self._outdated |= outer_outdated
        else:
            for member in self._forget(first, first_uncontained):
                self._answers[member.question] = member.answer
                del self._assumed[member.question]
            self._assumed.pop(question, None)
            self._answers[question] = answer
            self._lowest, self._outdated = outer_lowest, outer_outdated
        return answer

    def _forget(self, first: int, first_uncontained: int) -> list[_Provisional[Answer]]:
        """Drop the answers this pass has given since those places, and return them."""
        del self._uncontained[first_uncontained:]
        return [self._computed.popitem()[1] for _ in range(len(self._computed) - first)]
