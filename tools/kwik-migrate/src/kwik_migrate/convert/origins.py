"""
Whether a session, engine or connection is an async one once the project is converted.

The type does not say: ``Session`` in an annotation becomes ``AsyncSession``, and a call of ``create_session`` in a
converted function becomes one of ``create_async_session``, but the engine of ``sqlalchemy.create_engine``, a session
built by hand and kwik's sync fixtures stay what they are. The answer therefore follows a value to where it comes from.
"""

from __future__ import annotations

from itertools import takewhile
from typing import TYPE_CHECKING, Literal, cast

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import is_none, without_subscript
from kwik_migrate.convert.scopes import Assigned, Defined, Derived, Entered, Imported, Received
from kwik_migrate.convert.solver import NOTHING, Solver, join

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.symbols import SymbolIndex

Origin = Literal["async", "sync"]
View = Literal["local", "apart", "called"]
"""
Where an expression is read from: ``local`` is the function that contains it, and there a factory of kwik that is called
counts as async, since the two are converted together. ``apart`` is any other place, whose conversion does not follow.
``called`` is the same for the body of a function whose call is in sight: the call says which defaults are used.
"""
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

    The walk answers "async" only for what it understands. An object that is not proven async marks whatever it goes
    into: ``Holder(sync_session)`` holds it, so its ``session`` is not proven async, although the class says it is. An
    expression of a form that has no rule here carries the marks of all its parts, and a name bound to a part of a value
    those of the value.
    """

    def __init__(self, symbols: SymbolIndex) -> None:
        """Answer for the expressions of a project."""
        self._symbols = symbols
        self._solver = Solver()

    def of(self, expression: libcst.BaseExpression, scope: Scope) -> Origin | None:
        """Return whether the object ``expression`` gives in ``scope`` is async or sync, None when it is not proven."""
        return cast("Origin | None", self._origin(expression, scope, "local") or None)

    def holds_sync(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether ``expression`` is, or may be made from, a session or connection that is not proven async."""
        return self._mark(expression, scope, "local") == SYNC

    def factories(self, expression: libcst.BaseExpression, scope: Scope) -> tuple[libcst.Call, ...]:
        """Return the calls of kwik's sync factories in the function of ``scope`` that ``expression`` comes from."""
        found: dict[libcst.Call, None] = {}
        seen: set[object] = set()
        pending = [(expression, scope)]
        while pending:
            node, at = pending.pop()
            if isinstance(node, libcst.Name):
                binder, bindings = self._symbols.possible_bindings(node.value, at)
                if binder in {None, at} and (at, node.value) not in seen:
                    seen.add((at, node.value))
                    for binding in bindings:
                        source = _source(binding)
                        if source is not None:
                            # What ``async with`` enters is async already, but may be made from what is not.
                            entered = isinstance(binding, Entered) and binding.is_async
                            pending += [(part, binding.scope) for part in (_parts(source) if entered else [source])]
                continue
            if isinstance(node, libcst.Call):
                callee = self._symbols.resolve(without_subscript(node.func), at)
                if names.FACTORY_RESULTS.get(callee) in SYNC_CLASSES or callee in SYNC_CONTEXTS:
                    found[node] = None
            pending += [(part, at) for part in _parts(node)]
        return tuple(found)

    def _solve(self, question: tuple[object, ...], compute: Callable[[], str | None]) -> str | None:
        return self._solver.solve(question, compute)

    def _is_async(self, type_: str) -> bool:
        return any(self._symbols.is_subclass(type_, cls) for cls in ASYNC_CLASSES)

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of an expression when it is one of those followed here."""
        type_ = self._symbols.type_of(expression, scope)
        return type_ if type_ and (type_ in SYNC_CLASSES or self._is_async(type_)) else None

    def _sources(self, name: str, scope: Scope, view: View) -> tuple[object, Sequence[Binding], View]:
        """Return a key for the variable ``name`` is, what it may be bound to, and the view of those bindings."""
        binder, bindings = self._symbols.possible_bindings(name, scope)
        is_local = binder in {None, scope}
        is_known = binder is None or binder.kind == "function"
        if is_known and not any(isinstance(binding, Imported) for binding in bindings):
            return (binder, scope if name in scope.inner_names else None, name), bindings, view if is_local else "apart"
        definition = self._symbols.lookup(name, scope) or ""
        found = self._symbols.variable_bindings(definition)
        if not found and self._symbols.definitions_of(definition):
            found = [Defined(definition)]
        return definition or (binder, name), found or bindings, "apart"

    # Whether an object is async.

    def _origin(self, expression: libcst.BaseExpression, scope: Scope, view: View) -> str | None:
        type_ = self._type(expression, scope)
        if type_ is None:
            return None
        if isinstance(expression, libcst.Name):
            key, bindings, view = self._sources(expression.value, scope, view)
            if not bindings:
                return ASYNC if self._is_async(type_) else None
            return self._solve(("name", key, view), lambda: self._bound(bindings, type_, view))
        return self._solve(("value", expression, scope, view), lambda: self._value(expression, type_, scope, view))

    def _bound(self, bindings: Sequence[Binding], type_: str, view: View) -> str | None:
        """Return the origin all the bindings of a name of class ``type_`` agree on."""
        return join([self._binding(binding, type_, view) for binding in bindings])

    def _binding(self, binding: Binding, type_: str, view: View) -> str | None:  # noqa: PLR0911
        match binding:
            case Received(function=function, position=position):
                return self._received(function, position, type_, view)
            case Assigned(value=value, scope=scope, annotation=annotation):
                if annotation is None or (value is not None and self._type(value, scope) is not None):
                    return NOTHING if is_none(value) else self._origin(value, scope, view)
                if value is not None and self._mark(value, scope, view) == SYNC:
                    return None
                # The conversion does not change the variables of a module.
                return self._declared(type_) if scope.kind != "module" or self._is_async(type_) else None
            case Entered(context=context, scope=scope, is_async=is_async):
                return self._entered(context, type_, scope, view, is_async=is_async)
            case Defined(name=name):  # a property
                return self._returned(name, type_, "apart")
            case _:
                return None

    def _declared(self, type_: str) -> str | None:
        """Return the origin of what an annotation, or a fixture of kwik, says is a ``type_``."""
        return ASYNC if type_ in CONVERTED_ANNOTATIONS or self._is_async(type_) else None

    def _received(self, function: RawFunction, position: int, type_: str, view: View) -> str | None:
        """
        Return the origin of a parameter.

        It is that of what the fixture that fills it gives, else what its annotation says, unless its default says
        otherwise.
        """
        parameter = self._symbols.function_of[function.scope].parameters[position]
        if parameter.fixture in names.SYNC_FIXTURES:
            return SYNC
        if fixtures := self._symbols.fixtures_for(function, parameter.name):
            return join([self._given(fixture, type_) for fixture in fixtures])
        default = function.parameters[position][1].default
        if default is None or is_none(default) or view == "called":
            return self._declared(type_)
        if self._type(default, function.enclosing) is not None:
            return join([self._declared(type_), self._origin(default, function.enclosing, "apart")])
        return None if self._mark(default, function.enclosing, "apart") == SYNC else self._declared(type_)

    def _given(self, fixture: RawFunction | None, type_: str) -> str | None:
        """Return the origin of what a fixture of the project gives to a parameter annotated as a ``type_``."""
        if fixture is None:
            return None
        values = [*fixture.returned, *fixture.yielded]
        followed = [value for value in values if self._type(value, fixture.scope) is not None]
        if len(followed) == len(values) > 0:
            return join([self._origin(value, fixture.scope, "apart") for value in followed])
        marked = self._result_mark(fixture, "apart") == SYNC
        return ASYNC if self._is_async(type_) and not marked else None

    def _returned(self, name: str, type_: str, view: View) -> str | None:
        """
        Return the origin of what a function of the project gives, annotated as a ``type_``.

        The annotation decides only for the values nothing is known of.
        """

        def origin(value: libcst.BaseExpression, scope: Scope) -> str | None:
            if is_none(value):
                return NOTHING
            if self._type(value, scope) is not None:
                return self._origin(value, scope, view)
            return None if self._mark(value, scope, view) == SYNC else self._declared(type_)

        def compute() -> str | None:
            found = []
            for raw in self._symbols.definitions_of(name):
                values = raw.yielded if raw.is_generator else raw.returned
                found += [origin(value, raw.scope) for value in values] or [self._declared(type_)]
            return join(found)

        return self._solve(("result", name, view), compute)

    def _value(self, expression: libcst.BaseExpression, type_: str, scope: Scope, view: View) -> str | None:
        match expression:
            case libcst.NamedExpr(value=value):
                return self._origin(value, scope, view)
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                parts = [part for part in (left, right) if not is_none(part)]
                return join([self._origin(part, scope, view) for part in parts])
            case libcst.Attribute():
                return self._attribute(expression, type_, scope, view)
            case libcst.Call() | libcst.Await(expression=libcst.Call()):
                call = expression.expression if isinstance(expression, libcst.Await) else expression
                return self._call(call, type_, scope, view)
            case _:
                return self._unless_marked(ASYNC, _parts(expression), scope, view) if self._is_async(type_) else None

    def _unless_marked(
        self, origin: str | None, parts: Iterable[libcst.BaseExpression], scope: Scope, view: View
    ) -> str | None:
        """Return ``origin``, or None for an async one when a part of the expression is marked."""
        return None if origin == ASYNC and any(self._mark(part, scope, view) == SYNC for part in parts) else origin

    def _attribute(self, expression: libcst.Attribute, type_: str, scope: Scope, view: View) -> str | None:
        name, holder = expression.attr.value, expression.value
        last = holder.attr.value if isinstance(holder, libcst.Attribute) else None
        if type_ == names.SESSIONMAKER and (last, name) == names.APP_SESSION_FACTORY:
            return ASYNC  # ``Kwik`` creates it
        is_built = self._is_built(holder, scope)
        bindings = self._symbols.attribute_bindings(expression, scope)
        found = [
            self._binding(binding, type_, "called" if is_built and _is_in_constructor(binding) else "apart")
            for binding in bindings
        ]
        origin = join(found) if found else ASYNC if self._is_async(type_) else None
        return self._unless_marked(origin, [holder], scope, view)

    def _is_built(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression only gives objects whose constructor is called in sight."""
        seen: set[str] = set()
        pending = [expression]
        while pending:
            node = pending.pop()
            if isinstance(node, libcst.Name):
                binder, bindings = self._symbols.possible_bindings(node.value, scope)
                values = [binding.value for binding in bindings if isinstance(binding, Assigned)]
                if binder is not scope or len(values) != len(bindings) or None in values:
                    return False
                if node.value not in seen:
                    seen.add(node.value)
                    pending += values
            elif (
                not isinstance(node, libcst.Call)
                or self._symbols.resolve(node.func, scope) not in self._symbols.classes
            ):
                return False
        return True

    def _call(self, call: libcst.Call, type_: str, scope: Scope, view: View) -> str | None:  # noqa: PLR0911
        """Return the origin of what a call gives: that of what it calls, or of the object whose method it is."""
        func = call.func
        callee = self._symbols.resolve(without_subscript(func), scope) or ""
        if callee in names.LIBRARY_FACTORIES:
            return SYNC
        if callee in names.FACTORY_RESULTS:
            if self._is_async(type_):
                return ASYNC
            # The conversion leaves ``create_session_factory`` alone.
            made = ASYNC if view == "local" and callee != names.SESSION_FACTORY else None
            return self._from_arguments(call, scope, view, made)
        if self._type(func, scope) is not None:  # a session factory
            return self._from_arguments(call, scope, view, self._origin(func, scope, view))
        if self._symbols.definitions_of(callee):
            made = self._returned(callee, type_, "called")
            return None if made == ASYNC and self._value_mark(call, scope, view) == SYNC else made
        if callee == type_ or callee in self._symbols.classes:
            return ASYNC if self._is_async(type_) else self._from_arguments(call, scope, view, None)
        made = self._origin(func.value, scope, view) if isinstance(func, libcst.Attribute) else None
        return self._from_arguments(call, scope, view, made)

    def _from_arguments(self, call: libcst.Call, scope: Scope, view: View, otherwise: str | None) -> str | None:
        """Return the origin of what a call makes: sync when it is given a sync object, else ``otherwise``."""
        values = [arg.value for arg in call.args]
        origins = {self._origin(value, scope, view) for value in values if self._type(value, scope) is not None}
        if NOTHING in origins:
            return NOTHING
        return SYNC if SYNC in origins else self._unless_marked(otherwise, values, scope, view)

    def _entered(
        self, context: libcst.BaseExpression, type_: str, scope: Scope, view: View, *, is_async: bool
    ) -> str | None:
        """Return the origin of ``target`` in ``with context as target``, or in ``async with``."""
        call = context if isinstance(context, libcst.Call) else None
        callee = None if call is None else self._symbols.resolve(call.func, scope)
        if call is not None and callee not in names.SESSION_CONTEXTS and self._symbols.definitions_of(callee or ""):
            return self._call(call, type_, scope, view)
        if is_async:
            # Only an async object can be entered; what it is made from may still say that this one is not.
            parts = [context] if call is None else [*_receiver(call), *(arg.value for arg in call.args)]
            return self._unless_marked(ASYNC, parts, scope, view)
        if call is None or self._type(call, scope) is not None:
            return self._origin(context, scope, view)
        if callee in names.SESSION_CONTEXTS:
            for arg in call.args:
                if self._type(arg.value, scope) == names.SESSION:
                    return self._origin(arg.value, scope, view)
            return self._from_arguments(call, scope, view, ASYNC if view == "local" else None)
        # ``engine.begin()``: a connection of that engine.
        return self._origin(call.func.value, scope, view) if isinstance(call.func, libcst.Attribute) else None

    # Whether an object that is not async went into another one.

    def _mark(self, expression: libcst.BaseExpression, scope: Scope, view: View) -> str:
        """
        Return ``SYNC`` for an object that is not proven async or may hold one, else ``NOTHING``.

        An engine counts only when it is sync for certain: the session of a rewritten factory is async whatever the
        engine is.
        """
        type_ = self._type(expression, scope)
        if type_ is not None and type_ != names.ENGINE:
            return SYNC if self._origin(expression, scope, view) in {None, SYNC} else NOTHING
        if isinstance(expression, libcst.Name):
            key, bindings, view = self._sources(expression.value, scope, view)
            return self._solve(("mark", key, view), lambda: self._marks_of(bindings, view)) or NOTHING
        question = ("mark", expression, scope, view)
        return self._solve(question, lambda: self._value_mark(expression, scope, view)) or NOTHING

    def _marks_of(self, bindings: Iterable[Binding], view: View) -> str:
        return _any_sync(self._binding_mark(binding, view) for binding in bindings)

    def _binding_mark(self, binding: Binding, view: View) -> str:
        if isinstance(binding, Received):
            return self._received_mark(binding.function, binding.position, view)
        if isinstance(binding, Defined):
            return self._results_mark(binding.name, "apart")
        source = _source(binding)
        return NOTHING if source is None else self._mark(source, binding.scope, view)

    def _received_mark(self, function: RawFunction, position: int, view: View) -> str:
        parameter = self._symbols.function_of[function.scope].parameters[position]
        if parameter.fixture in names.SYNC_FIXTURES:
            return SYNC
        if fixtures := self._symbols.fixtures_for(function, parameter.name):
            return _any_sync(self._result_mark(fixture, "apart") for fixture in fixtures if fixture is not None)
        default = function.parameters[position][1].default
        return NOTHING if default is None or view == "called" else self._mark(default, function.enclosing, "apart")

    def _results_mark(self, name: str, view: View) -> str:
        """Return the mark of what a function of the project gives."""
        return _any_sync(self._result_mark(raw, view) for raw in self._symbols.definitions_of(name))

    def _result_mark(self, function: RawFunction, view: View) -> str:
        """Return the mark of what a definition returns or yields."""
        values = [*function.returned, *function.yielded]

        def compute() -> str:
            return _any_sync(self._mark(value, function.scope, view) for value in values)

        return self._solve(("mark", function, view), compute) or NOTHING

    def _value_mark(self, expression: libcst.BaseExpression, scope: Scope, view: View) -> str:
        own: str | None = None
        if isinstance(expression, libcst.Attribute):
            own = self._marks_of(self._symbols.attribute_bindings(expression, scope), "apart")
            own = own or self._results_mark(self._symbols.resolve(expression, scope) or "", "apart")
        elif isinstance(expression, libcst.Call):
            own = self._call_mark(expression, scope)
            callee = self._symbols.resolve(expression.func, scope) or ""
            if self._symbols.definitions_of(callee):
                # The call says which defaults are used, and the function is not otherwise a part of the result.
                parts = [*_receiver(expression), *(arg.value for arg in expression.args)]
                return own or _any_sync(self._mark(part, scope, view) for part in parts)
        return own or _any_sync(self._mark(part, scope, view) for part in _parts(expression))

    def _call_mark(self, call: libcst.Call, scope: Scope) -> str:
        """Return the mark of what a function gives by itself, and of the defaults the call leaves in use."""
        callee = self._symbols.resolve(without_subscript(call.func), scope) or ""
        if callee in names.LIBRARY_FACTORIES:
            return SYNC
        is_class = callee in self._symbols.classes
        function = self._symbols.find_method(callee, "__init__") if is_class else callee
        definitions = self._symbols.definitions_of(function or "")
        skipped = [is_class or not self._is_unbound(call.func, raw, scope) for raw in definitions]
        defaults = (
            (raw, default)
            for raw, is_given in zip(definitions, skipped, strict=True)
            for default in _defaults_in_use(call, raw, is_given=is_given)
        )
        own = _any_sync(self._mark(default, raw.enclosing, "apart") for raw, default in defaults)
        return own or (NOTHING if is_class else self._results_mark(callee, "called"))

    def _is_unbound(self, func: libcst.BaseExpression, function: RawFunction, scope: Scope) -> bool:
        """Tell whether ``func`` is a method read from its class, whose first argument is the instance."""
        if not isinstance(func, libcst.Attribute) or function.scope.receiver == "class":
            return False
        return self._symbols.type_of(func.value, scope) is None and self._symbols.super_class(func.value, scope) is None


def _defaults_in_use(call: libcst.Call, function: RawFunction, *, is_given: bool) -> Iterator[libcst.BaseExpression]:
    """
    Yield the default of each parameter that ``call`` does not certainly pass.

    ``is_given`` tells whether Python itself passes the first parameter of a method.
    """
    passed = {arg.keyword.value for arg in call.args if arg.keyword is not None}
    certain = takewhile(lambda arg: not arg.star and arg.keyword is None, call.args)
    positional = len(list(certain)) + (function.scope.owner is not None and is_given)
    for position, (kind, param) in enumerate(function.parameters):
        by_position = kind in {"positional_only", "positional"} and position < positional
        if param.default is not None and not by_position and param.name.value not in passed:
            yield param.default


def _source(binding: Binding) -> libcst.BaseExpression | None:
    """Return the expression a binding takes its value from, or a part of it."""
    match binding:
        case Assigned(value=source) | Entered(context=source) | Derived(source=source):
            return source
    return None


def _is_in_constructor(binding: Binding) -> bool:
    return isinstance(binding, Assigned) and binding.scope.name.endswith(".__init__")


def _receiver(call: libcst.Call) -> list[libcst.BaseExpression]:
    return [call.func.value] if isinstance(call.func, libcst.Attribute) else []


def _parts(node: libcst.CSTNode) -> Iterator[libcst.BaseExpression]:
    """Yield the outermost expressions inside a node that are values: not the names it binds or gives to a keyword."""
    match node:
        case libcst.Attribute(value=value) | libcst.NamedExpr(value=value) | libcst.Arg(value=value):
            yield value
        case libcst.Param(default=default):
            if default is not None:
                yield default
        case _:
            for child in node.children:
                if isinstance(child, libcst.BaseExpression):
                    yield child
                else:
                    yield from _parts(child)


def _any_sync(marks: Iterable[str]) -> str:
    return SYNC if SYNC in marks else NOTHING
