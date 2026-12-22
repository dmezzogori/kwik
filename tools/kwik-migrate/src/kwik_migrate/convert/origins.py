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
from kwik_migrate.convert.scopes import Assigned, Defined, Entered, Imported, Received
from kwik_migrate.convert.solver import NOTHING, Solver, join

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.symbols import SymbolIndex

Origin = Literal["async", "sync"]
ASYNC: Origin = "async"
SYNC: Origin = "sync"

ASYNC_CLASSES = (names.ASYNC_SESSION, names.ASYNC_ENGINE, names.ASYNC_CONNECTION, names.ASYNC_SESSIONMAKER)
SYNC_CLASSES = frozenset({names.SESSION, names.ENGINE, names.CONNECTION, names.SESSIONMAKER})
CONVERTED_ANNOTATIONS = frozenset({names.SESSION, names.SESSIONMAKER})
"""The sync classes that the conversion replaces in annotations."""
SYNC_CONTEXTS = frozenset(path for path, cls in names.SESSION_CONTEXTS.items() if cls == names.SESSION)


class Origins:
    """
    Follows sessions, engines, connections and session factories to their origin.

    Each question has a ``here``: whether a factory of kwik that is called counts as async. It does for a local
    variable of the function that uses it, since the two are converted together. It does not for an attribute, a
    variable of a module or one of an enclosing function: that call may be in code that stays sync.

    An object that is not proven async also marks whatever is made from it: ``Holder(sync_session)`` holds it, so its
    ``session`` is not proven async either, although the class says it is.
    """

    def __init__(self, symbols: SymbolIndex) -> None:
        """Answer for the expressions of a project."""
        self._symbols = symbols
        self._solver = Solver()

    def of(self, expression: libcst.BaseExpression, scope: Scope) -> Origin | None:
        """Return whether the object ``expression`` gives in ``scope`` is async or sync, None when it is not proven."""
        return cast("Origin | None", self._origin(expression, scope, here=True) or None)

    def holds_sync(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether ``expression`` is, or may be made from, a session or connection that is not proven async."""
        return self._mark(expression, scope, here=True) == SYNC

    def factories(self, expression: libcst.BaseExpression, scope: Scope) -> tuple[libcst.Call, ...]:
        """Return the calls of kwik's sync factories in the function of ``scope`` that ``expression`` comes from."""
        found: dict[libcst.Call, None] = {}
        seen: set[object] = set()
        pending = [(expression, scope)]
        while pending:
            node, at = pending.pop()
            match node:
                case libcst.Name(value=name):
                    key, bindings, is_local = self._sources(name, at) or (name, (), False)
                    if is_local and key not in seen:
                        seen.add(key)
                        pending += [(source, b.scope) for b in bindings if (source := _source(b)) is not None]
                case libcst.NamedExpr(value=value):
                    pending.append((value, at))
                case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                    pending += [(left, at), (right, at)]
                case libcst.Call(func=func):
                    callee = self._symbols.resolve(without_subscript(func), at)
                    if names.FACTORY_RESULTS.get(callee) in SYNC_CLASSES or callee in SYNC_CONTEXTS:
                        found[node] = None
                    pending.append((func, at))
                    pending += [(arg.value, at) for arg in node.args]
                case libcst.Attribute(value=holder):
                    pending.append((holder, at))
        return tuple(found)

    def _solve(self, question: tuple[object, ...], compute: Callable[[], str | None]) -> str | None:
        return self._solver.solve(question, compute)

    def _is_async(self, type_: str) -> bool:
        return any(self._symbols.is_subclass(type_, cls) for cls in ASYNC_CLASSES)

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of an expression when it is one of those followed here."""
        type_ = self._symbols.type_of(expression, scope)
        return type_ if type_ and (type_ in SYNC_CLASSES or self._is_async(type_)) else None

    def _sources(self, name: str, scope: Scope) -> tuple[object, Sequence[Binding], bool] | None:
        """Return a key for the variable ``name`` is, its bindings, and whether it is a local of ``scope`` itself."""
        found = self._symbols.bindings_of(name, scope)
        if found is None:
            return None
        binder, bindings = found
        if binder.kind == "function" and not any(isinstance(binding, Imported) for binding in bindings):
            return (binder, name), bindings, binder is scope
        definition = self._symbols.lookup(name, scope)
        bindings = self._symbols.variable_bindings(definition)
        return (definition, bindings, False) if bindings else None

    # Whether an object is async.

    def _origin(self, expression: libcst.BaseExpression, scope: Scope, *, here: bool) -> str | None:
        type_ = self._type(expression, scope)
        if type_ is None:
            return None
        if isinstance(expression, libcst.Name):
            found = self._sources(expression.value, scope)
            if found is None:
                return ASYNC if self._is_async(type_) else None
            key, bindings, is_local = found
            here = here and is_local
            return self._solve(("name", key, here), lambda: self._bound(bindings, type_, here=here))
        return self._solve(("value", expression, scope, here), lambda: self._value(expression, type_, scope, here=here))

    def _bound(self, bindings: Sequence[Binding], type_: str, *, here: bool) -> str | None:
        """Return the origin all the bindings of a name or attribute of class ``type_`` agree on."""
        return join([self._binding(binding, type_, here=here) for binding in bindings])

    def _binding(self, binding: Binding, type_: str, *, here: bool) -> str | None:  # noqa: PLR0911
        match binding:
            case Received(function=function, position=position):
                return self._received(function, position, type_)
            case Assigned(value=value, scope=scope, annotation=annotation):
                if value is not None and self._type(value, scope) is not None:
                    return self._origin(value, scope, here=here)
                if annotation is not None:
                    if value is not None and self._mark(value, scope, here=here) == SYNC:
                        return None
                    # The conversion does not change the variables of a module.
                    return self._declared(type_) if scope.kind != "module" or self._is_async(type_) else None
                return NOTHING if is_none(value) else None
            case Entered(is_async=True):
                return ASYNC
            case Entered(context=context, scope=scope):
                return self._entered(context, type_, scope, here=here)
            case Defined(name=name):  # a property
                return self._returned(name, type_)
            case _:
                return ASYNC if self._is_async(type_) else None

    def _declared(self, type_: str) -> str | None:
        """Return the origin of what an annotation, or a fixture of kwik, says is a ``type_``."""
        return ASYNC if type_ in CONVERTED_ANNOTATIONS or self._is_async(type_) else None

    def _received(self, function: RawFunction, position: int, type_: str) -> str | None:
        """Return the origin of a parameter: what the fixture that fills it gives, else what its annotation says."""
        parameter = self._symbols.function_of[function.scope].parameters[position]
        if parameter.fixture in names.SYNC_FIXTURES:
            return SYNC
        fixtures = self._symbols.fixtures_for(function, parameter.name)
        return join([self._given(fixture, type_) for fixture in fixtures]) if fixtures else self._declared(type_)

    def _given(self, fixture: RawFunction | None, type_: str) -> str | None:
        """Return the origin of what a fixture of the project gives to a parameter annotated as a ``type_``."""
        if fixture is None:
            return None
        values = [*fixture.returned, *fixture.yielded]
        followed = [value for value in values if self._type(value, fixture.scope) is not None]
        if len(followed) == len(values) > 0:
            return join([self._origin(value, fixture.scope, here=False) for value in followed])
        marked = any(self._mark(value, fixture.scope, here=False) == SYNC for value in values)
        return ASYNC if self._is_async(type_) and not marked else None

    def _returned(self, name: str, type_: str) -> str | None:
        """
        Return the origin of what a function of the project gives, annotated as a ``type_``.

        The annotation decides only for the values nothing is known of.
        """

        def origin(value: libcst.BaseExpression, scope: Scope) -> str | None:
            if is_none(value):
                return NOTHING
            if self._type(value, scope) is not None:
                return self._origin(value, scope, here=False)
            return None if self._mark(value, scope, here=False) == SYNC else self._declared(type_)

        def compute() -> str | None:
            found = []
            for raw in self._symbols.definitions_of(name):
                values = raw.yielded if raw.is_generator else raw.returned
                found += [origin(value, raw.scope) for value in values] or [self._declared(type_)]
            return join(found)

        return self._solve(("result", name), compute)

    def _value(  # noqa: PLR0911
        self, expression: libcst.BaseExpression, type_: str, scope: Scope, *, here: bool
    ) -> str | None:
        match expression:
            case libcst.NamedExpr(value=value):
                return self._origin(value, scope, here=here)
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                parts = [part for part in (left, right) if not is_none(part)]
                return join([self._origin(part, scope, here=here) for part in parts])
            case libcst.Attribute():
                return self._attribute(expression, type_, scope, here=here)
            case libcst.Call(func=func) | libcst.Await(expression=libcst.Call(func=func)) if self._is_function(
                func, scope
            ):
                call = expression.expression if isinstance(expression, libcst.Await) else expression
                return self._called(call, type_, scope, here=here)
            case _ if self._is_async(type_):
                return ASYNC
            case libcst.Call():
                return self._made(expression, scope, here=here)
            case _:
                return None

    def _attribute(self, expression: libcst.Attribute, type_: str, scope: Scope, *, here: bool) -> str | None:
        name, holder = expression.attr.value, expression.value
        last = holder.attr.value if isinstance(holder, libcst.Attribute) else None
        if type_ == names.SESSIONMAKER and (last, name) == names.APP_SESSION_FACTORY:
            return ASYNC  # ``Kwik`` creates it
        found = (
            self._bound(bindings, type_, here=False)
            if (bindings := self._attribute_sources(expression, scope))
            else None
        )
        if found is None and self._is_async(type_):
            found = ASYNC
        return None if found == ASYNC and self._mark(holder, scope, here=here) == SYNC else found

    def _attribute_sources(self, expression: libcst.Attribute, scope: Scope) -> Sequence[Binding]:
        """Return the bindings of a variable read from a module or class, or of an attribute of an instance."""
        cls = self._symbols.type_of(expression.value, scope)
        if cls is not None:
            return self._symbols.attribute_bindings(cls, expression.attr.value)
        return self._symbols.variable_bindings(self._symbols.resolve(expression, scope))

    def _from_arguments(self, call: libcst.Call, scope: Scope, otherwise: str | None) -> str | None:
        """Return the origin of what a call makes: sync when it is given a sync object, else ``otherwise``."""
        followed = [arg.value for arg in call.args if self._type(arg.value, scope) is not None]
        origins = {self._origin(value, scope, here=True) for value in followed}
        if NOTHING in origins:
            return NOTHING
        if SYNC in origins:
            return SYNC
        return None if any(self._mark(arg.value, scope, here=True) == SYNC for arg in call.args) else otherwise

    def _is_function(self, func: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a callee is a function of the project, and not a property that holds a session factory."""
        name = self._symbols.resolve(func, scope)
        is_factory = name in names.FACTORY_RESULTS or name in names.SESSION_CONTEXTS
        return name in self._symbols.functions and not is_factory and self._type(func, scope) is None

    def _called(self, call: libcst.Call, type_: str, scope: Scope, *, here: bool) -> str | None:
        """Return the origin of what a call of a function of the project gives; it may give back what it is given."""
        found = self._returned(self._symbols.resolve(call.func, scope) or "", type_)
        return None if found == ASYNC and self._mark_of_parts(call, scope, here=here) == SYNC else found

    def _made(self, call: libcst.Call, scope: Scope, *, here: bool) -> str | None:
        """Return the origin of what a call gives: that of the factory, or of the object whose method it is."""
        func = call.func
        callee = self._symbols.resolve(without_subscript(func), scope)
        if callee in names.LIBRARY_FACTORIES:
            return SYNC
        if callee in names.FACTORY_RESULTS:
            # The conversion leaves ``create_session_factory`` alone.
            made = ASYNC if here and callee != names.SESSION_FACTORY else None
        elif self._type(func, scope) is not None:
            made = self._origin(func, scope, here=here)
        else:
            made = self._origin(func.value, scope, here=here) if isinstance(func, libcst.Attribute) else None
        return self._from_arguments(call, scope, made)

    def _entered(self, context: libcst.BaseExpression, type_: str, scope: Scope, *, here: bool) -> str | None:
        """Return the origin of ``target`` in ``with context as target``."""
        if not isinstance(context, libcst.Call) or self._type(context, scope) is not None:
            return self._origin(context, scope, here=here)
        if self._symbols.resolve(context.func, scope) in names.SESSION_CONTEXTS:
            for arg in context.args:
                if self._type(arg.value, scope) == names.SESSION:
                    return self._origin(arg.value, scope, here=here)
            return self._from_arguments(context, scope, ASYNC if here else None)
        if self._is_function(context.func, scope):
            return self._called(context, type_, scope, here=here)
        # ``engine.begin()``: a connection of that engine.
        func = context.func
        return self._origin(func.value, scope, here=here) if isinstance(func, libcst.Attribute) else None

    # Whether an object that is not async went into another one.

    def _mark(self, expression: libcst.BaseExpression, scope: Scope, *, here: bool) -> str:
        """
        Return ``SYNC`` for an object that is not proven async or may hold one, else ``NOTHING``.

        An engine counts only when it is sync for certain: the session of a rewritten factory is async whatever the
        engine is.
        """
        type_ = self._type(expression, scope)
        if type_ is not None and type_ != names.ENGINE:
            return SYNC if self._origin(expression, scope, here=here) in {None, SYNC} else NOTHING
        if isinstance(expression, libcst.Name):
            found = self._sources(expression.value, scope)
            if found is None:
                return NOTHING
            key, bindings, is_local = found
            here = here and is_local
            return self._solve(("mark", key, here), lambda: self._marks_of(bindings, here=here)) or NOTHING
        question = ("mark", expression, scope, here)
        return self._solve(question, lambda: self._value_mark(expression, scope, here=here)) or NOTHING

    def _marks_of(self, bindings: Sequence[Binding], *, here: bool) -> str:
        return _any_sync(self._binding_mark(binding, here=here) for binding in bindings)

    def _binding_mark(self, binding: Binding, *, here: bool) -> str:
        if isinstance(binding, Received):
            parameter = self._symbols.function_of[binding.function.scope].parameters[binding.position]
            if parameter.fixture in names.SYNC_FIXTURES:
                return SYNC
            fixtures = self._symbols.fixtures_for(binding.function, parameter.name)
            return _any_sync(self._result_mark(fixture) for fixture in fixtures if fixture is not None)
        if isinstance(binding, Defined):
            return _any_sync(map(self._result_mark, self._symbols.definitions_of(binding.name)))
        source = _source(binding)
        return NOTHING if source is None else self._mark(source, binding.scope, here=here)

    def _result_mark(self, function: RawFunction) -> str:
        """Return the mark of what a function returns or yields."""
        values = [*function.returned, *function.yielded]
        return (
            self._solve(
                ("mark", function), lambda: _any_sync(self._mark(value, function.scope, here=False) for value in values)
            )
            or NOTHING
        )

    def _value_mark(self, expression: libcst.BaseExpression, scope: Scope, *, here: bool) -> str:
        match expression:
            case libcst.NamedExpr(value=value) | libcst.Await(expression=value):
                return self._mark(value, scope, here=here)
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                return _any_sync(self._mark(part, scope, here=here) for part in (left, right))
            case libcst.Attribute(value=holder):
                own = self._marks_of(self._attribute_sources(expression, scope), here=False)
                return own or self._mark(holder, scope, here=here)
            case libcst.Call(func=func):
                callee = self._symbols.resolve(func, scope)
                if callee in names.LIBRARY_FACTORIES:
                    return SYNC
                results = map(self._result_mark, self._symbols.definitions_of(callee or ""))
                return self._mark_of_parts(expression, scope, here=here) or _any_sync(results)
            case _:
                return NOTHING

    def _mark_of_parts(self, call: libcst.Call, scope: Scope, *, here: bool) -> str:
        """Return the mark of the arguments of a call and of the object whose method it calls."""
        parts = [arg.value for arg in call.args]
        if isinstance(call.func, libcst.Attribute):
            parts.append(call.func.value)
        return _any_sync(self._mark(part, scope, here=here) for part in parts)


def _source(binding: Binding) -> libcst.BaseExpression | None:
    """Return the expression a binding takes its value from; what ``async with`` enters is async already."""
    match binding:
        case Assigned(value=value):
            return value
        case Entered(context=context, is_async=False):
            return context
    return None


def _any_sync(marks: Iterable[str]) -> str:
    return SYNC if SYNC in marks else NOTHING
