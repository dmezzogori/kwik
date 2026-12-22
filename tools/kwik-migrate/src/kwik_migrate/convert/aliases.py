"""
The annotations that change besides those of parameters, results and attributes: of variables, and in type aliases.

An alias such as ``SessionDep = Annotated[Session, Depends(get_db)]`` is one annotation for many places. It changes
when each of them has an async object, and nothing else is done with it: a place that has a sync session, that is not
proven to have an async one, or that is no annotation (``cast(SessionDep, x)``) keeps it as it is.
"""

from __future__ import annotations

from dataclasses import astuple
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.annotations import RETURN, RETYPED
from kwik_migrate.convert.mentions import count_mentions
from kwik_migrate.convert.scopes import Assigned, TypeAliased
from kwik_migrate.convert.symbols import ClassInfo
from kwik_migrate.convert.type_names import all_type_names
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from kwik_migrate.convert.annotations import Annotations
    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex


def retyped_elsewhere(symbols: SymbolIndex, graph: CallGraph, annotations: Annotations) -> tuple[CallSite, ...]:
    """Return the places of the annotations of variables, and of the values of aliases, that change."""
    return _Elsewhere(symbols, graph, annotations).places()


class _Elsewhere:
    def __init__(self, symbols: SymbolIndex, graph: CallGraph, annotations: Annotations) -> None:
        self._symbols = symbols
        self._annotations = annotations
        self._declared = graph.code.declared
        self._aliases = dict(self._find_aliases())

    def places(self) -> tuple[CallSite, ...]:
        """Return the places in the order of the source."""
        found = [
            self._at(site.module, site.node.annotation.annotation)
            for site in self._declared
            if not isinstance(site.owner, ClassInfo)
            and self._names_class(annotation := site.node.annotation.annotation, site.scope)
            and self._annotations.changes(annotation, site.node.target, site.scope, site.caller)
        ]
        for name in self._changed_aliases() if self._aliases else ():
            value, scope = self._aliases[name]
            if self._names_class(value, scope):
                found.append(self._at(scope.module, value))
        return tuple(sorted(found))

    def _at(self, module: str, node: libcst.CSTNode) -> CallSite:
        return CallSite(module, *astuple(self._symbols.span_of(module, node)))

    def _names_class(self, annotation: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an annotation has the name of one of the classes itself, and not only that of an alias."""
        found = all_type_names(annotation, scope, self._symbols)
        return any(self._symbols.resolve(name, scope) in RETYPED for name in found)

    def _is_async(self, site: Site[libcst.AnnAssign]) -> bool:
        """Tell whether an annotated variable or attribute has an async object."""
        target, owner = site.node.target, site.owner
        if isinstance(owner, ClassInfo):
            return isinstance(target, libcst.Name) and self._annotations.has_async(owner.name, target.value)
        return self._annotations.holds_async(target, site.scope, site.caller)

    # -- aliases -----------------------------------------------------------------------------------------------

    def _find_aliases(self) -> Iterator[tuple[str, tuple[libcst.BaseExpression, Scope]]]:
        """
        Yield the aliases that modules define, by name, each with its value and the scope of it.

        ``DbSession = Session`` never changes: its name stands for the class itself, and is replaced where it is used.
        """
        for module, scope in self._symbols.module_scopes.items():
            for name, bindings in scope.bindings.items():
                match bindings:
                    case [Assigned(value=value) | TypeAliased(value=value) as binding] if value is not None:
                        if self._symbols.annotated_type(libcst.Name(name), scope) in RETYPED:
                            yield f"{module}.{name}", (value, binding.scope)

    def _changed_aliases(self) -> set[str]:
        """Return the largest set of aliases of which each stands for async objects alone, and has some."""
        verdicts: dict[str, list[bool | str]] = {name: [] for name in self._aliases}
        for annotation, scope, verdict in self._annotated():
            for name in all_type_names(annotation, scope, self._symbols):
                if (alias := self._symbols.resolve(name, scope)) in verdicts:
                    verdicts[alias].append(verdict)
        mentions: Mapping[str, int] = count_mentions(self._symbols, verdicts.keys())
        # The definition names it once.
        changed = {name for name, found in verdicts.items() if found and len(found) + 1 == mentions[name]}
        while failing := {
            name
            for name in changed
            if not all(verdict in changed if isinstance(verdict, str) else verdict for verdict in verdicts[name])
        }:
            changed -= failing
        return changed

    def _annotated(self) -> Iterator[tuple[libcst.BaseExpression, Scope, bool | str]]:
        """Yield each annotation with its scope and whether what it is on is async; for an alias, its name."""
        symbols, annotations = self._symbols, self._annotations
        for info in symbols.function_of.values():
            raw = symbols.raw_functions[info.scope]
            for _, param in raw.parameters:
                if param.annotation is not None:
                    yield param.annotation.annotation, raw.outer, annotations.is_async(info, param.name.value)
            if info.node.returns is not None:
                yield info.node.returns.annotation, raw.outer, annotations.is_async(info, RETURN)
        for site in self._declared:
            yield site.node.annotation.annotation, site.scope, self._is_async(site)
        for name, (value, scope) in self._aliases.items():
            yield value, scope, name
