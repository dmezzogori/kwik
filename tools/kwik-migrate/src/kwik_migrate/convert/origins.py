"""
Whether a session, engine or connection is an async one once the project is converted.

The type does not say: ``Session`` in an annotation becomes ``AsyncSession``, and a call of ``create_session`` in a
converted function becomes one of ``create_async_session``, but the engine of ``sqlalchemy.create_engine``, a session
built by hand and kwik's sync fixtures stay what they are. The answer therefore follows a value to where it comes from.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, cast

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import is_none, without_subscript
from kwik_migrate.convert.scopes import Assigned, Entered, Received
from kwik_migrate.convert.solver import NOTHING, Solver, join

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.symbols import SymbolIndex

Origin = Literal["async", "sync"]
ASYNC: Origin = "async"
SYNC: Origin = "sync"

ASYNC_CLASSES = (names.ASYNC_SESSION, names.ASYNC_ENGINE, names.ASYNC_CONNECTION, names.ASYNC_SESSIONMAKER)
SYNC_CLASSES = frozenset({names.SESSION, names.ENGINE, names.CONNECTION, names.SESSIONMAKER})
CONVERTED_ANNOTATIONS = frozenset({names.SESSION, names.SESSIONMAKER})
"""The sync classes that the conversion replaces in annotations."""


class Origins:
    """
    Follows sessions, engines, connections and session factories to their origin.

    Each question has a ``here``: whether a factory of kwik that is called counts as async. It does for a local
    variable of the function that uses it, since the two are converted together. It does not for an attribute, a
    variable of a module or one of an enclosing function: that call may be in code that stays sync.
    """

    def __init__(self, symbols: SymbolIndex) -> None:
        """Answer for the expressions of a project."""
        self._symbols = symbols
        self._solver = Solver()

    def of(self, expression: libcst.BaseExpression, scope: Scope) -> Origin | None:
        """Return whether the object ``expression`` gives in ``scope`` is async or sync, None when it is not proven."""
        return cast("Origin | None", self._origin(expression, scope, here=True) or None)

    def _solve(self, question: tuple[object, ...], compute: Callable[[], str | None]) -> str | None:
        return self._solver.solve(question, compute)

    def _is_async(self, type_: str) -> bool:
        return any(self._symbols.is_subclass(type_, cls) for cls in ASYNC_CLASSES)

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of an expression when it is one of those followed here."""
        type_ = self._symbols.type_of(expression, scope)
        return type_ if type_ and (type_ in SYNC_CLASSES or self._is_async(type_)) else None

    def _origin(self, expression: libcst.BaseExpression, scope: Scope, *, here: bool) -> str | None:
        type_ = self._type(expression, scope)
        if type_ is None:
            return None
        if isinstance(expression, libcst.Name):
            return self._name(expression.value, type_, scope, here=here)
        if self._is_async(type_):
            return ASYNC
        return self._solve(("value", expression, scope, here), lambda: self._value(expression, type_, scope, here=here))

    def _name(self, name: str, type_: str, scope: Scope, *, here: bool) -> str | None:
        found = self._symbols.bindings_of(name, scope)
        if found is None:
            return None
        binder, bindings = found
        if binder.kind != "function":
            return ASYNC if self._is_async(type_) else None
        here = here and binder is scope
        return self._solve(("name", name, binder, here), lambda: self._bound(bindings, type_, here=here))

    def _bound(self, bindings: Sequence[Binding], type_: str, *, here: bool) -> str | None:
        """Return the origin all the bindings of a name or attribute of class ``type_`` agree on."""
        return join([self._binding(binding, type_, here=here) for binding in bindings])

    def _binding(self, binding: Binding, type_: str, *, here: bool) -> str | None:  # noqa: PLR0911
        match binding:
            case Received(function=function, position=position):
                if self._symbols.function_of[function.scope].parameters[position].fixture in names.SYNC_FIXTURES:
                    return SYNC
                return self._declared(type_)
            case Assigned(value=value, scope=scope, annotation=annotation):
                if value is not None and self._type(value, scope) is not None:
                    return self._origin(value, scope, here=here)
                if annotation is not None:
                    return self._declared(type_)
                return NOTHING if is_none(value) else None
            case Entered(is_async=True):
                return ASYNC
            case Entered(context=context, scope=scope):
                return self._entered(context, scope, here=here)
            case _:
                return ASYNC if self._is_async(type_) else None

    def _declared(self, type_: str) -> str | None:
        """Return the origin of what an annotation, or a fixture of kwik, says is a ``type_``."""
        return ASYNC if type_ in CONVERTED_ANNOTATIONS or self._is_async(type_) else None

    def _value(self, expression: libcst.BaseExpression, type_: str, scope: Scope, *, here: bool) -> str | None:
        match expression:
            case libcst.NamedExpr(value=value):
                return self._origin(value, scope, here=here)
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                parts = [part for part in (left, right) if not is_none(part)]
                return join([self._origin(part, scope, here=here) for part in parts])
            case libcst.Attribute():
                return self._attribute(expression, type_, scope)
            case libcst.Call():
                return self._made(expression, scope, here=here)
            case _:
                return None

    def _attribute(self, expression: libcst.Attribute, type_: str, scope: Scope) -> str | None:
        name, holder = expression.attr.value, expression.value
        last = holder.attr.value if isinstance(holder, libcst.Attribute) else None
        if type_ == names.SESSIONMAKER and (last, name) == names.APP_SESSION_FACTORY:
            return ASYNC  # ``Kwik`` creates it
        cls = self._symbols.type_of(holder, scope)
        bindings = self._symbols.attribute_bindings(cls, name) if cls else []
        return self._bound(bindings, type_, here=False) if bindings else None

    def _is_given_sync(self, call: libcst.Call, scope: Scope) -> bool:
        return any(self._origin(arg.value, scope, here=True) == SYNC for arg in call.args)

    def _made(self, call: libcst.Call, scope: Scope, *, here: bool) -> str | None:
        """Return the origin of what a call gives: that of the factory, or of the object whose method it is."""
        callee = self._symbols.resolve(without_subscript(call.func), scope)
        if callee in names.LIBRARY_FACTORIES or self._is_given_sync(call, scope):
            return SYNC
        if callee in names.FACTORY_RESULTS:
            # The conversion leaves ``create_session_factory`` alone.
            return ASYNC if here and callee != names.SESSION_FACTORY else None
        if self._type(call.func, scope) is not None:
            return self._origin(call.func, scope, here=here)
        return self._origin(call.func.value, scope, here=here) if isinstance(call.func, libcst.Attribute) else None

    def _entered(self, context: libcst.BaseExpression, scope: Scope, *, here: bool) -> str | None:
        """Return the origin of ``target`` in ``with context as target``."""
        if not isinstance(context, libcst.Call) or self._type(context, scope) is not None:
            return self._origin(context, scope, here=here)
        if self._symbols.resolve(context.func, scope) in names.SESSION_CONTEXTS:
            if self._is_given_sync(context, scope):
                return SYNC
            for arg in context.args:
                if self._type(arg.value, scope) == names.SESSION:
                    return self._origin(arg.value, scope, here=here)
            return ASYNC if here else None
        # ``engine.begin()``: a connection of that engine.
        func = context.func
        return self._origin(func.value, scope, here=here) if isinstance(func, libcst.Attribute) else None
