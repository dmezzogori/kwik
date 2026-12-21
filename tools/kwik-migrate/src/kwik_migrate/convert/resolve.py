"""
What the target of a call provably is.

A target is a function or method the project defines, a row of the API table, or a method of a session, engine or
connection that is async after the conversion. ``SymbolIndex.resolve`` also gives names that define nothing, so a name
counts only when it is in one of the tables. Everything that is not proven is ``Unresolved``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import WITHOUT_MEMBERS
from kwik_migrate.convert.origins import SYNC
from kwik_migrate.convert.scopes import Received
from kwik_migrate.convert.symbols import FunctionInfo

if TYPE_CHECKING:
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.symbols import ClassInfo, SymbolIndex

TargetKind = Literal["kwik", "project", "session_awaitable", "session_sync", "session_unknown"]
Owner = Literal["AsyncSession", "AsyncEngine", "AsyncConnection"]

OWNERS: dict[str, Owner] = {
    names.ASYNC_SESSION: "AsyncSession",
    names.ASYNC_ENGINE: "AsyncEngine",
    names.ASYNC_CONNECTION: "AsyncConnection",
}
CONVERTED_OWNERS: dict[str, Owner] = {
    names.SESSION: "AsyncSession",
    names.ENGINE: "AsyncEngine",
    names.CONNECTION: "AsyncConnection",
}
"""The async class that takes the place of each sync one."""

PROTOCOLS = frozenset({"typing.Protocol", "typing_extensions.Protocol"})
OVERLOADS = frozenset({"typing.overload", "typing_extensions.overload"})
TRANSPARENT_DECORATORS = frozenset(
    {
        "builtins.staticmethod",
        "builtins.classmethod",
        "abc.abstractmethod",
        "functools.wraps",
        *(f"{module}.{name}" for module in ("typing", "typing_extensions") for name in ("final", "override")),
    }
)
"""Decorators after which a call still runs the function itself and gives its result."""
MARKS = "pytest.mark."


@dataclass(frozen=True)
class Resolved:
    """
    The target of a call.

    ``target`` is the qualified name of a function, method or class, for the kinds ``project`` and ``kwik``; for the
    others it is the name of the method, and ``owner`` the SQLAlchemy class that defines it. A method of an object that
    stays sync is ``session_sync`` without an owner.

    ``needs_factory`` holds the calls of kwik's sync factories (``create_engine``, ``create_session``,
    ``session_scope`` ...) that give the object of a method: it is async only once each of them is rewritten.
    """

    target: str
    kind: TargetKind
    owner: Owner | None = field(default=None, compare=False)
    needs_factory: tuple[libcst.Call, ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True)
class Unresolved:
    """A call whose target is not proven; ``method_name`` is the last name of the callee, None when it has none."""

    method_name: str | None


def resolve_call(
    call: libcst.Call,
    *,
    module: str,
    function: FunctionInfo | ClassInfo | None,
    symbols: SymbolIndex,
    manifest: Manifest,
) -> Resolved | Unresolved:
    """
    Return the target of ``call``, evaluated directly in the body of ``function``.

    ``function`` is the innermost function around the call, or class for a call in a class body, and None for a call at
    the top of ``module``. Decorators and default values belong to what encloses the function they are written on.
    """
    scope = symbols.module_scopes[module] if function is None else function.scope
    func = call.func
    if isinstance(func, libcst.Attribute):
        method = func.attr.value
        if _is_super(func.value, scope, symbols):
            found = _next_method(method, scope, symbols, manifest)
        else:
            found = _attribute_target(func, scope, symbols, manifest)
        return found or Unresolved(method)
    if isinstance(func, libcst.Name):
        return _definition(symbols.resolve(func, scope), symbols, manifest) or Unresolved(func.value)
    if isinstance(func, libcst.Subscript):
        # ``Generic[X](...)`` makes an instance; an item of an object is not known.
        name = symbols.resolve(func.value, scope)
        if _is_class(name, symbols, manifest):
            return _definition(name, symbols, manifest) or Unresolved(None)
    return Unresolved(None)


def run_sync_callback(
    call: libcst.Call, *, module: str, function: FunctionInfo | ClassInfo | None, symbols: SymbolIndex
) -> str | libcst.Lambda | None:
    """
    Return the function ``call`` makes a session or connection run with its sync counterpart, None for another call.

    It is the qualified name of a function of the project, also inside ``functools.partial``, or a lambda. The receiver
    of ``run_sync`` need not be proven to be a session: only the function of AnyIO is another one.
    """
    scope = symbols.module_scopes[module] if function is None else function.scope
    func = call.func
    if not isinstance(func, libcst.Attribute) or func.attr.value != names.RUN_SYNC:
        return None
    if symbols.resolve(func, scope) == names.THREAD_RUN_SYNC:
        return None
    given: libcst.BaseExpression = call
    while isinstance(given, libcst.Call):
        if given is not call and symbols.resolve(given.func, scope) != "functools.partial":
            return None
        first = next((arg for arg in given.args if arg.keyword is None or arg.keyword.value == "fn"), None)
        if first is None or first.star:
            return None
        given = first.value
    if isinstance(given, libcst.Lambda):
        return given
    name = symbols.resolve(given, scope)
    return name if name in symbols.functions else None


def _is_class(name: str | None, symbols: SymbolIndex, manifest: Manifest) -> bool:
    symbol = manifest.symbols.get(name or "")
    return name in symbols.classes or (symbol is not None and symbol.kind == "class")


def _attribute_target(
    func: libcst.Attribute, scope: Scope, symbols: SymbolIndex, manifest: Manifest
) -> Resolved | None:
    name = symbols.resolve(func, scope)
    if name in symbols.functions:
        return _definition(name, symbols, manifest)
    method = func.attr.value
    if _is_context_session(func.value, scope, symbols):
        return _session_method(method, "AsyncSession", manifest)
    type_ = symbols.type_of(func.value, scope)
    owner = None if type_ is None else CONVERTED_OWNERS.get(type_) or _async_owner(type_, method, symbols)
    if owner is None:
        return _definition(name, symbols, manifest)
    origin = symbols.origins.of(func.value, scope)
    if origin == SYNC:
        return Resolved(method, "session_sync")
    found = None if origin is None else _session_method(method, owner, manifest)
    return found and replace(found, needs_factory=symbols.origins.factories(func.value, scope))


# -- definitions -----------------------------------------------------------------------------------------------


def _definition(name: str | None, symbols: SymbolIndex, manifest: Manifest) -> Resolved | None:
    """Return the target a qualified name is, None when it names no function, method or class that is known."""
    if name is None:
        return None
    if name in symbols.functions:
        return Resolved(name, "project") if _is_certain(name, symbols) and not _is_stub(name, symbols) else None
    if name in symbols.classes:
        # Creating an instance runs ``__init__``; a class that does not define it runs nothing of the project.
        return _definition(symbols.find_method(name, "__init__"), symbols, manifest)
    owner, _, method = name.rpartition(".")
    if owner in symbols.classes or owner in symbols.module_scopes:
        return None  # a variable, or kwik itself is converted and does not define the name
    symbol = manifest.symbols.get(name)
    if symbol is not None:
        return Resolved(symbol.name, "kwik") if symbol.kind in {"function", "method", "class"} else None
    return Resolved(name, "kwik") if method in manifest.protocols.get(owner, ()) else None


def _is_certain(name: str, symbols: SymbolIndex) -> bool:
    """
    Tell whether calling ``name`` runs the function of that name and gives its result.

    It may not when a decorator replaces the function. When the name has several definitions, which of them runs is not
    known, and one may become a coroutine without the others: they must all be coroutines already.
    """
    definitions = [
        info
        for info in symbols.redefinitions.get(name, (symbols.functions[name],))
        if OVERLOADS.isdisjoint(info.decorators)
    ]
    if not all(_is_transparent(decorator, symbols) for info in definitions for decorator in info.decorators):
        return False
    if len(definitions) == 1:
        return True
    return bool(definitions) and all(
        isinstance(info, FunctionInfo) and info.is_async and not info.is_generator for info in definitions
    )


def _is_stub(name: str, symbols: SymbolIndex) -> bool:
    """Tell whether a function is a method of a protocol: what runs is a method of a class that may not name it."""
    cls = symbols.classes.get(symbols.functions[name].class_name or "")
    return cls is not None and not PROTOCOLS.isdisjoint(cls.bases)


def _is_transparent(decorator: str, symbols: SymbolIndex) -> bool:
    if decorator in TRANSPARENT_DECORATORS or decorator.startswith(MARKS):
        return True
    # ``@router.get(...)`` registers the function and gives it back.
    owner = decorator.rpartition(".")[0]
    return symbols.is_subclass(owner, names.API_ROUTER) or symbols.is_subclass(owner, names.FASTAPI)


# -- super() ---------------------------------------------------------------------------------------------------


def _is_super(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether ``node`` is a call of the builtin ``super`` for the class of the method and its first parameter."""
    if not isinstance(node, libcst.Call) or not isinstance(node.func, libcst.Name) or scope.owner is None:
        return False
    if node.func.value != "super" or symbols.bindings_of("super", scope) is not None:
        return False
    match [arg.value for arg in node.args]:
        case []:
            return True
        case [cls, libcst.Name(value=first)]:
            return symbols.resolve(cls, scope) == scope.owner.name and first == scope.self_name
        case _:
            return False


def _next_method(method: str, scope: Scope, symbols: SymbolIndex, manifest: Manifest) -> Resolved | None:
    """Return the method ``super().<method>`` runs in a method of the class that owns ``scope``."""
    cls = scope.owner.name
    if found := symbols.find_method(cls, method, after=cls):
        return _definition(found, symbols, manifest)
    owner = _async_owner(cls, method, symbols, after=cls)
    return None if owner is None else _session_method(method, owner, manifest)


# -- sessions, engines and connections -------------------------------------------------------------------------


def _is_context_session(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether ``node`` is ``ctx.session`` or ``context.session``, for a parameter that only has its name."""
    match node:
        case libcst.Attribute(value=libcst.Name(value=name) as holder, attr=libcst.Name(value="session")):
            if name not in names.CONTEXT_NAMES or symbols.type_of(holder, scope) is not None:
                return False
            _, bindings = symbols.bindings_of(name, scope) or (None, [])
            return (
                bool(bindings)
                and all(map(_is_bare_parameter, bindings))
                and not symbols.origins.holds_sync(holder, scope)
            )
    return False


def _is_bare_parameter(binding: Binding) -> bool:
    if not isinstance(binding, Received):
        return False
    kind, param = binding.function.parameters[binding.position]
    return param.annotation is None and not kind.startswith("var_")


def _async_owner(cls: str, method: str, symbols: SymbolIndex, *, after: str | None = None) -> Owner | None:
    """Return the async class of SQLAlchemy that gives ``method`` to ``cls``, if no class before it may define it."""
    order = symbols.mro(cls)
    for current in order if after is None else order[order.index(after) + 1 :]:
        if current in OWNERS:
            return OWNERS[current]
        info = symbols.classes.get(current)
        if info is not None:
            if method in info.scope.bindings or method in info.attributes or method in info.unknown_attributes:
                return None
        elif current not in symbols.manifest.symbols and current not in WITHOUT_MEMBERS:
            return None
    return None


def _session_method(method: str, owner: Owner, manifest: Manifest) -> Resolved | None:
    """Return the target a method of ``owner`` is; the table does not list the special methods, which stay sync."""
    known = manifest.session_methods.get((owner, method))
    if known is None and method.startswith("__"):
        return None
    if known is None:
        return Resolved(method, "session_unknown", owner)
    return Resolved(method, "session_awaitable" if known.awaitable else "session_sync", owner)
