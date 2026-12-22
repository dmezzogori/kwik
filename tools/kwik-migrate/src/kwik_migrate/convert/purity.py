"""
The sync dependencies that only compute, which become ``async def`` although they await nothing.

FastAPI runs a sync dependency in a thread, which costs more than what such a function does. In the event loop it must
not block, so everything it runs has to be known. One that is not pure stays ``def``, and is right as it is.
"""

from __future__ import annotations

import builtins
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.mentions import count_mentions
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.roots import CONFIGURED, DEPENDENCY

if TYPE_CHECKING:
    from collections.abc import Collection

    import libcst

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.report import Entry

ERRORS = frozenset(
    f"builtins.{name}"
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
)
PURE_BUILTINS = (
    names.PURE_CALLS
    | ERRORS
    | {
        *(f"builtins.{name}" for name in ("all", "any", "bytearray", "bytes", "chr", "complex", "divmod", "filter")),
        *(f"builtins.{name}" for name in ("format", "getattr", "hash", "id", "iter", "map", "next", "object", "ord")),
        *(f"builtins.{name}" for name in ("pow", "round", "slice")),
        *("fastapi.HTTPException", "fastapi.exceptions.HTTPException", "starlette.exceptions.HTTPException"),
        *("datetime.date", "datetime.datetime", "datetime.datetime.now", "datetime.timedelta", "decimal.Decimal"),
        *("uuid.UUID", "uuid.uuid4"),
    }
)
"""The functions and classes outside the project that compute, and wait for nothing."""
PURE_TYPES = tuple(
    f"builtins.{name}." for name in ("bytes", "dict", "float", "frozenset", "int", "list", "set", "str", "tuple")
)
"""The types whose methods are of the same kind."""

MADE_ASYNC = "`{}` only computes: it becomes `async def`, and no longer takes a thread for each request"


def is_pure(function: FunctionInfo, symbols: SymbolIndex, manifest: Manifest, config: Config) -> bool:
    """
    Tell whether a function, with all it runs, is known to compute and nothing more.

    Each call in it is one of another such function of the project or of ``PURE_BUILTINS``, and none is named by the
    ``blocking_modules`` setting or blocks by the API table. A ``with`` may wait, so there is none either.
    """
    return _Purity(symbols, manifest, config).is_pure(function)


def with_pure_dependencies(analysis: Analysis, config: Config) -> tuple[Analysis, list[Entry]]:
    """
    Return the analysis with the pure dependencies among the functions that become ``async def``, each with an entry.

    That is so only for a function that is registered and nothing else. What calls it, takes its place in a test or
    passes it on would get a coroutine; in a thread it is right for them too, and there is no entry.
    """
    facts = analysis.facts
    symbols, reasons = facts.symbols, facts.roots.async_reasons
    kept = analysis.to_async | facts.asynchronous | facts.kept.keys() | facts.in_task.keys() | analysis.excluded
    kept |= analysis.pinned.keys() | analysis.sync_only.keys() | symbols.redefinitions.keys()
    kept |= {name.replace(":", ".") for name in config.entry_points}
    found = [
        symbols.functions[name]
        for name, why in reasons.items()
        if DEPENDENCY in why and not set(why) - {DEPENDENCY, CONFIGURED} and name not in kept
    ]
    # What else calls a method, or a function that a decorator has taken, is not in sight.
    plain = {info.name: info for info in found if info.class_name is None and not info.decorators}
    registered = _registrations(symbols, plain.keys())
    mentioned = count_mentions(symbols, plain.keys())
    purity = _Purity(symbols, facts.manifest, config)
    pure = [info for name, info in plain.items() if mentioned[name] == registered[name] and purity.is_pure(info)]
    entries = [
        entry("CV001", symbols.index.modules[info.module].path, info.span.line, MADE_ASYNC.format(info.name))
        for info in pure
    ]
    return replace(analysis, to_async=analysis.to_async.union(info.name for info in pure)), entries


def _registrations(symbols: SymbolIndex, functions: Collection[str]) -> Counter[str]:
    """Count the ``Depends(...)`` that name each function."""
    found: Counter[str] = Counter()
    for site in CallGraph.build(symbols).code.calls:
        if symbols.resolve(site.node.func, site.scope) in names.DEPENDENCY_MARKERS:
            given = argument(site.node, 0, "dependency")
            name = None if given is None else symbols.resolve(given, site.scope)
            if name in functions:
                found[name] += 1
    return found


class _Purity:
    """Follows what functions run."""

    def __init__(self, symbols: SymbolIndex, manifest: Manifest, config: Config) -> None:
        self._symbols = symbols
        self._manifest = manifest
        self._blocking = tuple(config.blocking_modules)
        graph = CallGraph.build(symbols)
        self._graph = graph
        self._calls: dict[str, list[Site[libcst.Call]]] = {}
        for site in graph.code.calls:
            if not site.is_quoted:
                self._calls.setdefault(site.caller, []).append(site)
        self._named: dict[str, list[str]] = {}
        for reference in graph.references:
            self._named.setdefault(reference.holder, []).append(reference.function)
        self._enters = {site.caller for site in graph.code.entered}

    def is_pure(self, function: FunctionInfo) -> bool:
        """Tell whether a function and all that it leads to are pure; one that leads back to itself may be."""
        seen: set[str] = set()
        pending = [function.name]
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            if self._blocks(name) or name in self._enters or self._is_open(name):
                return False
            for site in self._calls.get(name, ()):
                callee = self._callee(site)
                if callee is None:
                    return False
                pending += [callee] if callee in self._symbols.functions else []
            # What it gives to a function such as ``sorted`` runs too, and so does a property that it reads.
            pending += self._named.get(name, ())
            pending += [edge.callee for edge in self._graph.edges_from(name)]
        return True

    def _is_open(self, name: str) -> bool:
        """Tell whether it is not certain what a function runs: it is a coroutine, or there are several of its name."""
        return self._symbols.functions[name].is_async or name in self._symbols.redefinitions

    def _callee(self, site: Site[libcst.Call]) -> str | None:
        """Return what a call runs, a function of the project or a pure one from outside; None for any other."""
        symbols = self._symbols
        found = resolve_call(
            site.node, module=site.module, function=site.owner, symbols=symbols, manifest=self._manifest
        )
        if isinstance(found, Resolved):
            return found.target if found.kind == "project" else None
        name = symbols.resolve(without_subscript(site.node.func), site.scope) or ""
        is_known = name in PURE_BUILTINS or name.startswith(PURE_TYPES)
        return name if is_known and not self._blocks(name) else None

    def _blocks(self, name: str) -> bool:
        return self._manifest.is_blocking(name) or any(
            name == prefix or name.startswith(f"{prefix}.") for prefix in self._blocking
        )
