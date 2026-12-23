"""
What the code of a project calls by a name: directly, through ``getattr``, or by giving it to something that calls it.

``asyncio.to_thread(x.load, 1)`` makes the call ``x.load(1)``, and so do executors, ``partial`` and ``map``. Any other
attribute that is given to a function is taken for data.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.signatures import ANY
from kwik_migrate.convert.uses import call_in_thread

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

Runs = Literal["offload", "thread", "later", "items"]
"""
How a function that is given is called: by one of ``names.THREAD_OFFLOADS``, by an executor or another ``thread``, with
more arguments ``later``, or with one of each iterable that follows (``items``).
"""

RUNNERS: dict[str, tuple[int | None, str, Runs]] = {
    names.PARTIAL: (0, "func", "later"),
    "builtins.map": (0, "func", "items"),
    "builtins.sorted": (None, "key", "items"),
    "threading.Thread": (1, "target", "thread"),
    "submit": (0, "fn", "thread"),
    "run_in_executor": (1, "func", "thread"),
    "map": (0, "fn", "items"),
}
"""
What calls a function that it is given, with the position and the name of that argument.

A name without a module is that of a method of executors and event loops, whatever the object is.
"""

MORE = (libcst.Arg(ANY, star="*"), libcst.Arg(ANY, star="**"))


@dataclass(frozen=True, eq=False)
class Called:
    """
    A call, most often of a name or an attribute.

    ``site`` is the place of ``call`` in the source: that of the call itself, or of the function that ``outer`` is given
    and calls. ``runs`` is None for a call that is written there.
    """

    site: Site[libcst.BaseExpression]
    call: libcst.Call
    outer: Site[libcst.Call]
    runs: Runs | None = None

    @property
    def is_written(self) -> bool:
        """Tell whether the source has the call itself."""
        return self.call is self.outer.node

    @property
    def func(self) -> libcst.BaseExpression:
        """What is called."""
        return self.call.func

    @property
    def method(self) -> str:
        """The last part of its name, which only a name and an attribute have."""
        match self.func:
            case libcst.Name(value=name) | libcst.Attribute(attr=libcst.Name(value=name)):
                return name
        return ""


def find_called(sites: Iterable[Site[libcst.Call]], symbols: SymbolIndex) -> Iterator[Called]:
    """Yield what each of the calls in ``sites`` calls; Python does not run those that are quoted."""
    offloaded: set[libcst.BaseExpression | None] = set()  # the ``partial`` in a thread is a part of that call
    for site in sites:
        if site.is_quoted:
            continue
        call, func = site.node, site.node.func
        if (named := _named(func, site.scope, symbols)) is not None:
            yield Called(site, call if named is func else libcst.Call(named, call.args), site)
        elif not (isinstance(func, libcst.Call) and symbols.resolve(func.func, site.scope) == names.PARTIAL):
            yield Called(site, call, site)  # what is given to ``partial`` has its own
        if (started := call_in_thread(call, site.scope, symbols)) is not None:
            offloaded.add(argument(call, 0, "func"))
            extra = names.THREAD_ONLY_KEYWORDS.get(symbols.resolve(func, site.scope) or "", ())
            args = [arg for arg in started.args if arg.keyword is None or arg.keyword.value not in extra]
            yield from _given(site, started.func, args, "offload", symbols)
        elif call not in offloaded:
            yield from _given_to_runner(site, symbols)


def runs_given(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether a call is one of ``RUNNERS`` that makes the calls which ``find_called`` yields for it, or a loop."""
    method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    found = RUNNERS.get(symbols.resolve(call.func, scope) or "") or RUNNERS.get(method)
    return found is not None and found[-1] != "later"


def _given_to_runner(site: Site[libcst.Call], symbols: SymbolIndex) -> Iterator[Called]:
    """Yield the functions that a call is given and calls, when it is one of ``RUNNERS``."""
    call, func = site.node, site.node.func
    name = symbols.resolve(func, site.scope) or ""
    method = func.attr.value if isinstance(func, libcst.Attribute) else ""
    position, keyword, runs = RUNNERS.get(name) or RUNNERS.get(method) or (None, "", "thread")
    if (given := argument(call, position, keyword)) is None:
        return
    rest = call.args if position is None else call.args[position:]
    others = [arg for arg in rest if arg.value is not given]
    if runs == "items":
        others = [libcst.Arg(ANY, star=arg.star) for arg in others if arg.keyword is None]
    elif runs == "later":
        by_name = [arg for arg in others if arg.keyword is not None or arg.star == "**"]
        others = [*(arg for arg in others if arg not in by_name), MORE[0], *by_name, MORE[1]]
    elif keyword == "target":
        others = [*MORE]  # a thread has them in a tuple and a dictionary
    yield from _given(site, given, others, runs, symbols)


def _given(
    site: Site[libcst.Call], given: libcst.BaseExpression, args: list[libcst.Arg], runs: Runs, symbols: SymbolIndex
) -> Iterator[Called]:
    """Yield the call of each function that an expression may give."""
    match given:
        case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
            for side in (left, right):
                yield from _given(site, side, args, runs, symbols)
        case _ if (named := _named(given, site.scope, symbols)) is not None:
            yield Called(replace(site, node=given, anchor=given), libcst.Call(named, args), site, runs)


def _named(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> libcst.Name | libcst.Attribute | None:
    """Return a name or an attribute, also for ``getattr`` with the name of one, and None for anything else."""
    match node:
        case libcst.Name() | libcst.Attribute():
            return node
        case libcst.Call(
            func=func, args=[libcst.Arg(value=holder), libcst.Arg(value=libcst.SimpleString() as text), *_]
        ):
            name = text.evaluated_value
            if isinstance(name, str) and name.isidentifier() and symbols.resolve(func, scope) == "builtins.getattr":
                return libcst.Attribute(holder, libcst.Name(name))
    return None
