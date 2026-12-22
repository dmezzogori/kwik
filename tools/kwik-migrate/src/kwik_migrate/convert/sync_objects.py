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
    is_method = isinstance(func, libcst.Attribute) and name not in symbols.functions
    found = _need_of_method(func, given, scope, symbols) if is_method else None
    engine = argument(call, None, names.SYNC_OBJECT_KEYWORD)
    if found is not None or engine is None:
        return found
    return SyncNeed("consumer", method or name.rpartition(".")[2], (engine,))


def listened(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> libcst.BaseExpression | None:
    """
    Return the object that a call of a function for listeners is about, None for any other call.

    None also for a variable that some code gives the sync object inside an async one: it knows of both.
    """
    if symbols.resolve(call.func, scope) not in names.LISTENER_FUNCTIONS:
        return None
    target = argument(call, 0, "target")
    if isinstance(target, libcst.Name):
        _, bindings = symbols.possible_bindings(target.value, scope)
        values = [binding.value for binding in bindings if isinstance(binding, Assigned)]
        if any(isinstance(one, libcst.Attribute) and one.attr.value in names.SYNC_LINKS for one in values):
            return None
    return target


def _need_of_method(
    func: libcst.Attribute, given: tuple[libcst.BaseExpression, ...], scope: Scope, symbols: SymbolIndex
) -> SyncNeed | None:
    """Return the same for a call of a method of a library."""
    method, holder = func.attr.value, func.value
    is_of_table = method in names.TABLE_METHODS and _is_table(holder, scope, symbols)
    if method in names.SYNC_OBJECT_METHODS or is_of_table:
        return SyncNeed("consumer", method, given)
    if method in names.CONNECTING and (sessions := (*_objects(holder, scope, symbols),)[1:]):
        return SyncNeed("consumer", method, sessions)
    if method == names.CONFIGURE and _makes_sync_sessions(holder, scope, symbols):
        return SyncNeed("maker", method, given)
    if method == names.ENTER_CONTEXT:
        sessions = tuple(one for one in given if symbols.origins.value(one, scope).kind == names.SESSION)
        return SyncNeed("consumer", method, sessions, ENTER_ASYNC)
    return None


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
    Yield an expression, and the session whose engine or connection it is.

    ``get_bind()`` of an async session gives a sync engine, but one that connects only inside ``run_sync``.
    """
    yield node
    match _assigned(node, scope, symbols):
        case libcst.Call(func=libcst.Attribute(value=session, attr=libcst.Name(value="get_bind"))):
            yield session
