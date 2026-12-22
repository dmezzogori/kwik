"""The calls of libraries that need a sync engine, connection or session, and fail when they get an async one."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.scopes import Assigned
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex

ENTER_ASYNC = "use an `AsyncExitStack`, and write `await stack.enter_async_context(...)`"
"""What to do about a session that a stack of context managers enters."""


@dataclass(frozen=True)
class SyncNeed:
    """
    What a call needs a sync object for.

    A ``maker`` makes a sync session, or a factory of them, of whatever it is given; a ``consumer`` uses it. ``given``
    has the expressions that may be the object, and ``fix`` what to do about an async one, when its kind does not say.
    """

    kind: Literal["consumer", "maker"]
    target: str
    given: tuple[libcst.BaseExpression, ...]
    fix: str | None = None


def sync_need(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> SyncNeed | None:
    """Return what a call needs a sync object for, None when it is not known to need one."""
    func = call.func
    name = symbols.resolve(func, scope) or ""
    method = func.attr.value if isinstance(func, libcst.Attribute) else ""
    given = tuple(one for arg in call.args for one in _objects(arg.value, scope, symbols))
    if (made := _made(call, scope, symbols)) is not None:
        return SyncNeed("maker", made.rpartition(".")[2], given)
    if name in names.SYNC_OBJECT_FUNCTIONS:
        return SyncNeed("consumer", method or name.rpartition(".")[2], given)
    if name not in symbols.functions and isinstance(func, libcst.Attribute):
        is_of_table = method in names.TABLE_METHODS and _is_table(func.value, scope, symbols)
        if method in names.SYNC_OBJECT_METHODS or is_of_table:
            return SyncNeed("consumer", method, given)
        if method == names.CONFIGURE and _makes_sync_sessions(func.value, scope, symbols):
            return SyncNeed("maker", method, given)
        if method == names.ENTER_CONTEXT:
            sessions = tuple(one for one in given if symbols.origins.value(one, scope).kind == names.SESSION)
            return SyncNeed("consumer", method, sessions, ENTER_ASYNC)
    engine = argument(call, None, names.SYNC_OBJECT_KEYWORD)
    return None if engine is None else SyncNeed("consumer", method or name.rpartition(".")[2], (engine,))


def _made(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> str | None:
    """Return the class or factory that makes a sync session of what a call gives it, also through ``partial``."""
    name = symbols.resolve(without_subscript(call.func), scope) or ""
    if name == names.PARTIAL and call.args:
        name = symbols.resolve(call.args[0].value, scope) or ""
        if name == names.SESSION_FACTORY:  # it is rewritten only where it is called
            return name
    return name if any(symbols.is_subclass(name, maker) for maker in names.SYNC_MAKERS) else None


def _makes_sync_sessions(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether an object is a session factory of SQLAlchemy that stays one."""
    value = symbols.origins.value(node, scope)
    return value.state == State.SYNC and value.kind == names.SESSIONMAKER


def _assigned(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> libcst.BaseExpression:
    """Return the only value that a variable has, and any other expression itself."""
    if isinstance(node, libcst.Name):
        _, bindings = symbols.possible_bindings(node.value, scope)
        match bindings:
            case [Assigned(value=value)] if value is not None:
                return value
    return node


def _is_table(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether an expression is a table of SQLAlchemy: that of a model, or a variable with one."""
    match _assigned(node, scope, symbols):
        case libcst.Attribute(attr=libcst.Name(value=names.MODEL_TABLE)):
            return True
        case libcst.Call(func=func):
            return symbols.resolve(func, scope) in names.TABLES
    return False


def _objects(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> Iterator[libcst.BaseExpression]:
    """
    Yield an argument, and the session whose engine or connection it is.

    ``get_bind()`` of an async session gives a sync engine, but one that connects only inside ``run_sync``.
    """
    yield node
    match _assigned(node, scope, symbols):
        case (
            libcst.Call(func=libcst.Attribute(value=session, attr=libcst.Name(value="get_bind")))
            | libcst.Attribute(value=session, attr=libcst.Name(value="bind"))
        ):
            yield session
