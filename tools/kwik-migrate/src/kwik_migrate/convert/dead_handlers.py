"""
The ``except IntegrityError`` around a method of ``crud_users`` that no longer raises it for a taken email (``CV046``).

In 2.0 the method raises ``DuplicatedEntityError``, and what the handler does for a taken email no longer happens. It is
a question, since the database may refuse a row for another reason, and that is an ``IntegrityError`` as before.

A handler is left out when it gets the new error as well, or when another one of its ``try`` names that. Not seen: a
handler of a wider class, as ``SQLAlchemyError``; ``contextlib.suppress``; a ``try`` around a function that calls the
method; and a class that derives from ``type(crud_users)``, which the index does not know.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.class_checks import classes_of
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.families import overridden_in_kwik
from kwik_migrate.convert.findings import quoted
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.uses import call_in_thread, code_of

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.report import Entry

OF_USERS = frozenset(f"kwik.crud.users._CRUDUsers.{method}" for method in ("create", "create_if_not_exist", "update"))
"""The methods that raise the new error for a taken email."""
BEFORE, NOW = "sqlalchemy.exc.IntegrityError", "kwik.exceptions.base.DuplicatedEntityError"
"""What they raised for it, and what they raise now."""
EVERY_ERROR = "builtins.BaseException"

NOT_REACHED = (
    "`{}` catches `IntegrityError` around {}, which {} `DuplicatedEntityError` for a taken email in 2.0: the handler "
    "does not get that"
)
CATCH_IT = (
    "if the handler is for a taken email, catch `DuplicatedEntityError`, of `kwik.exceptions`, too, or the client gets "
    "the 409 of kwik; only the write is rolled back then, so it needs no `rollback()`"
)


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """Return an entry for each of these handlers, in the order of the source."""
    symbols = analysis.facts.symbols
    around: dict[libcst.ExceptHandler | libcst.ExceptStarHandler, tuple[Site[libcst.Call], list[str]]] = {}
    for site in CallGraph.build(symbols).code.calls:
        call = call_in_thread(site.node, site.scope, symbols) or site.node
        if not site.is_quoted and _is_of_users(call, site, symbols):
            for handler in _not_reached(site, symbols):
                around.setdefault(handler, (site, []))[1].append(code_of(call.func))
    found = []
    for handler, (site, called) in around.items():
        methods = list(dict.fromkeys(called))
        message = NOT_REACHED.format(site.caller, quoted(methods), "raises" if len(methods) == 1 else "raise")
        path, line = symbols.index.modules[site.module].path, symbols.span_of(site.module, handler).line
        found.append(entry("CV046", path, line, message, CATCH_IT))
    return sorted(found)


def _is_of_users(call: libcst.Call, site: Site[libcst.Call], symbols: SymbolIndex) -> bool:
    """Tell whether a call is one of these methods, or of what a class of the project has in the place of one."""
    manifest = symbols.manifest
    target = resolve_call(call, module=site.module, function=site.owner, symbols=symbols, manifest=manifest)
    if not isinstance(target, Resolved):
        return False
    info = symbols.functions.get(target.target) if target.kind == "project" else None
    return (target.target if info is None else overridden_in_kwik(info, symbols, manifest)) in OF_USERS


def _not_reached(
    site: Site[libcst.Call], symbols: SymbolIndex
) -> Iterator[libcst.ExceptHandler | libcst.ExceptStarHandler]:
    """Yield the handlers around a call, in its function, that got the error of before and do not get the new one."""
    parents = symbols.index.modules[site.module].wrapper.resolve(ParentNodeProvider)
    node: libcst.CSTNode = site.node
    while not isinstance(node, libcst.FunctionDef | libcst.ClassDef | libcst.Lambda | libcst.Module):
        inner, node = node, parents[node]
        if not isinstance(node, libcst.Try | libcst.TryStar) or node.body is not inner:
            continue
        caught = {handler: _caught_by(handler, site.scope, symbols) for handler in node.handlers}
        if not any(NOW in names for names in caught.values()):
            yield from (
                handler for handler, names in caught.items() if BEFORE in names and not _gets_new(names, symbols)
            )
        if any(_gets_new(names, symbols) for names in caught.values()):
            return


def _caught_by(
    handler: libcst.ExceptHandler | libcst.ExceptStarHandler, scope: Scope, symbols: SymbolIndex
) -> list[str]:
    """Return the classes that a handler names: all errors when it names none."""
    found = [EVERY_ERROR] if handler.type is None else classes_of(handler.type, scope, symbols)
    known = symbols.manifest.symbols
    return [known[name].name if name in known else name for name in found]


def _gets_new(caught: list[str], symbols: SymbolIndex) -> bool:
    """Tell whether a handler of these classes gets the new error."""
    return EVERY_ERROR in caught or any(symbols.is_subclass(NOW, name) for name in caught)
