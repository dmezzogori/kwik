"""
Whether a session, engine or connection is an async one once the project is converted.

The type does not say: ``Session`` in an annotation becomes ``AsyncSession``, and a call of ``create_session`` that is
rewritten becomes one of ``create_async_session``, but the engine of ``sqlalchemy.create_engine``, a session built by
hand and kwik's sync fixtures stay what they are. The answer therefore follows a value to where it comes from, also
through the functions, classes, dependencies and fixtures of the project. It is one of three:

- sync for certain;
- async, once every call of a factory of kwik it comes from is rewritten: its conditions;
- not proven, when nothing is known of it or a sync object may be involved.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field, replace
from itertools import takewhile
from typing import TYPE_CHECKING, Any, Literal

import libcst
from libcst.metadata import PositionProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import (
    ASYNC_MANAGER,
    ENTER,
    ENTER_ASYNC,
    FIRST_ITEM,
    FIXTURE_DECORATORS,
    MARKS,
    PROPERTIES,
    TRANSPARENT_DECORATORS,
    argument,
    is_annotated,
    is_declaration,
    is_none,
    without_subscript,
)
from kwik_migrate.convert.scopes import GET_FIXTURE, Assigned, Defined, Derived, Entered, Imported, Received
from kwik_migrate.convert.solver import Solver
from kwik_migrate.convert.values import (
    ANYTHING,
    ASYNC,
    DICT,
    ITEM,
    LITERAL_NONE,
    MAX_DEPTH,
    NONE,
    PLAIN,
    SYNC,
    TUPLE,
    UNPROVEN,
    UNTOLD,
    Handed,
    Site,
    State,
    Value,
    build,
    contain,
    derive,
    hold,
    item_of,
    merge,
    pack,
    pack_by_key,
    put_back,
    rise,
    set_aside,
    unite,
    without_keys,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from kwik_migrate.convert.inference import FixtureAt
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.symbols import Span, SymbolIndex
    from kwik_migrate.convert.values import WithKind

    Given = tuple[tuple[str, Value], ...]
    """What a call passes to the function whose body is read, by parameter: empty when no call is in sight."""

Origin = Literal["async", "sync"]

MAX_KINDS = 64
"""
How many sets of values a function is read for. Functions that wrap what they are given and call each other have no
useful end of them; past the limit, what such a function gives is not proven.

The sets that come first count, so past the limit an answer may depend on the questions asked before it: it is the right
one or "not proven", and ``holds_sync`` may miss a sync object. Ask in a fixed order to get the same answers each time.
"""

CONTEXT_SESSION = "session"
"""The attribute of a context of kwik that is its session."""
OTHERS = "*"
"""Stands for the parameter of what a call passes by position, or unpacked, to a constructor that is generated."""

ASYNC_CLASSES = (
    *(names.ASYNC_SESSION, names.ASYNC_ENGINE, names.ASYNC_CONNECTION, names.ASYNC_SESSIONMAKER),
    *(names.ASYNC_SESSION_TRANSACTION, names.ASYNC_TRANSACTION),
)
SYNC_CLASSES = frozenset(
    {
        *(names.SESSION, names.ENGINE, names.CONNECTION, names.SESSIONMAKER),
        *(names.SESSION_TRANSACTION, names.TRANSACTION),
    }
)
CONVERTED_ANNOTATIONS = frozenset({names.SESSION, names.SESSIONMAKER})
"""The sync classes that the conversion replaces in annotations."""
KINDS = {
    names.SESSION: names.SESSION,
    names.ENGINE: names.ENGINE,
    names.CONNECTION: names.CONNECTION,
    names.SESSIONMAKER: names.SESSIONMAKER,
    names.SESSION_TRANSACTION: names.SESSION_TRANSACTION,
    names.TRANSACTION: names.TRANSACTION,
    names.ASYNC_SESSION: names.SESSION,
    names.ASYNC_ENGINE: names.ENGINE,
    names.ASYNC_CONNECTION: names.CONNECTION,
    names.ASYNC_SESSIONMAKER: names.SESSIONMAKER,
    names.ASYNC_SESSION_TRANSACTION: names.SESSION_TRANSACTION,
    names.ASYNC_TRANSACTION: names.TRANSACTION,
}
"""The sync class that stands for either one of each pair."""
SYNC_CONTEXTS = frozenset(path for path, cls in names.SESSION_CONTEXTS.items() if cls == names.SESSION)
KEEP_RESULTS = frozenset().union(
    *(TRANSPARENT_DECORATORS, FIXTURE_DECORATORS, PROPERTIES, names.CACHES, names.COROUTINE_DECORATORS),
    (names.CONTEXT_MANAGER, ASYNC_MANAGER),
)
"""The decorators under which a call gives what the function does, or a context manager made of the generator."""
MANAGERS: dict[str, WithKind] = {names.CONTEXT_MANAGER: "sync", ASYNC_MANAGER: "async"}
"""The kind of ``with`` that enters what each of these decorators makes of a generator."""


@dataclass(frozen=True)
class Condition:
    """
    A call of a factory of kwik that must be rewritten for a session to be async.

    ``function`` is the qualified name of the function whose body has the call, None in the body of a module or class.
    ``factory`` is the qualified name of the factory; for a call of a session factory, that of the class
    ``sessionmaker``.
    """

    module: str
    function: str | None
    span: Span
    factory: str
    call: libcst.Call = field(repr=False)


class Origins:
    """
    Follows a value to its sources.

    A function is read once for each set of values its calls pass, and an object keeps what its constructor was given,
    so what a caller passes is not confused with what another one does. An expression of a form that has no rule here is
    made from all its parts.
    """

    def __init__(self, symbols: SymbolIndex) -> None:
        """Answer for the expressions of a project."""
        self._symbols = symbols
        self._solver = Solver(NONE, rise)
        self._kinds: dict[RawFunction, set[Given]] = {}
        self._leading: dict[str, str | None] = {}
        self._annotated: dict[tuple[libcst.BaseExpression, Scope], Value | None] = {}

    # -- the questions -----------------------------------------------------------------------------------------

    def of(self, expression: libcst.BaseExpression, scope: Scope) -> Origin | None:
        """
        Return whether the session, engine or connection ``expression`` gives in ``scope`` is async or sync.

        "sync" is certain; "async" holds once the ``conditions`` do; None is not proven.
        """
        state = self.value(expression, scope).state
        return "sync" if state == State.SYNC else "async" if state == State.ASYNC else None

    def holds_sync(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """
        Tell whether ``expression`` certainly is a sync session, engine or connection, or an object that has one.

        The object was made with one, or is built in sight and one of its methods or properties gives one.
        """
        value = self.value(expression, scope)
        return value.is_sync or self._gives_sync(value)

    def _gives_sync(self, value: Value) -> bool:
        """Tell whether a method of an object whose construction is in sight, or of one inside it, gives a sync one."""
        if value.cls is None or value.given is None:
            return False
        for name in self._symbols.defined_names(value.cls):
            for binding, is_certain in self._symbols.attribute_bindings(value.cls, name):
                if not is_certain or not isinstance(binding, Defined):
                    continue
                for raw in self._symbols.definitions_of(binding.name, rebound=True):
                    # What it gives for any object of the family comes first: it is asked once for all of them.
                    if self._result(raw, ()).state in {State.SYNC, State.DOUBT} and (
                        self._result(raw, _with_self(raw, value)).state == State.SYNC
                    ):
                        return True
        return any(self._gives_sync(inner) for _, inner in value.given)

    def is_async_today(self, expression: libcst.BaseExpression, scope: Scope, depth: int = MAX_DEPTH) -> bool:
        """
        Tell whether an object is one of an async class already, whatever this run converts and whoever calls the code.

        A parameter that names the class is not: what its callers give it is asked where they do. A variable or an
        attribute is one when all that it is assigned in sight are, up to ``depth`` of them away, also when its
        annotation still names the sync class. What a function without an annotation gives has no type, but where it
        comes from.
        """
        value, type_ = self.value(expression, scope), self._symbols.type_of(expression, scope)
        if value.state != State.ASYNC:
            return False
        is_made = type_ is None and value.kind in KINDS and not self._is_received(expression, scope)
        # The call of a factory that needs nothing else to be rewritten: that one gives async sessions by now.
        is_settled = all(isinstance(one, Site) and one.factory == names.SESSIONMAKER for one in value.conditions)
        if is_settled and (self.is_async_class(type_) or is_made):
            return True
        bindings: Sequence[Binding] = ()
        match expression:
            case libcst.Name(value=name) if depth:
                _, bindings = self._symbols.possible_bindings(name, scope)
            case libcst.Attribute(value=holder, attr=attr) if depth and (cls := self._symbols.type_of(holder, scope)):
                bindings = [binding for binding, _ in self._symbols.attribute_bindings(cls, attr.value)]

        def is_one(binding: Binding) -> bool:
            match binding:
                case Assigned(value=value, scope=at) if value is not None:
                    return self.is_async_today(value, at, depth - 1)
            return False

        return bool(bindings) and all(map(is_one, bindings))

    def _is_received(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a caller may give an object, itself or in a container that it is taken out of."""
        while True:
            match node:
                case (
                    libcst.Subscript(value=inner)
                    | libcst.Call(func=libcst.Attribute(value=inner, attr=libcst.Name(value="get")))
                ):
                    node = inner
                case libcst.Name(value=name):
                    _, bindings = self._symbols.possible_bindings(name, scope)
                    return any(isinstance(binding, Received) for binding in bindings)
                case _:
                    return False

    def may_be_async_today(self, expression: libcst.BaseExpression, scope: Scope, depth: int = MAX_DEPTH) -> bool:
        """Tell the same of one of the sources of an object, up to ``depth`` variables away."""
        match expression:
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                return any(self.may_be_async_today(one, scope, depth) for one in (left, right))
            case libcst.Name(value=name) if depth:
                _, bindings = self._symbols.possible_bindings(name, scope)
                values = [(one.value, one.scope) for one in bindings if isinstance(one, Assigned)]
                values += [(one.context, one.scope) for one in bindings if isinstance(one, Entered)]
                if any(one is not None and self.may_be_async_today(one, at, depth - 1) for one, at in values):
                    return True
        return self.is_async_today(expression, scope)

    def is_async_attribute(self, cls: str, name: str) -> bool:
        """Tell the same of an attribute of an object of a class."""
        return self.is_async_class(self._symbols.attribute_type(cls, name))

    def is_async_class(self, type_: str | None) -> bool:
        """Tell whether a class is one of the async sessions, engines, connections or session factories."""
        return type_ is not None and self._is_async(type_)

    def conditions(self, expression: libcst.BaseExpression, scope: Scope) -> tuple[Condition, ...]:
        """Return the calls of factories of kwik that ``expression`` comes from, wherever they are."""
        return self.conditions_of(self.value(expression, scope))

    def conditions_of(self, value: Value) -> tuple[Condition, ...]:
        """Return the conditions of a value in the order of the source."""
        found = [
            Condition(
                site.scope.module,
                site.scope.name if site.scope.kind == "function" else None,
                self._symbols.span_of(site.scope.module, site.call),
                site.factory,
                site.call,
            )
            for site in value.conditions
            if isinstance(site, Site)
        ]
        return tuple(sorted(found, key=lambda item: (item.module, astuple(item.span))))

    def value(self, expression: libcst.BaseExpression, scope: Scope) -> Value:
        """Return what is known of the value of ``expression`` in ``scope``, whoever calls the function."""
        return self._value(expression, scope, ())

    def passed(
        self, function: RawFunction, call: libcst.Call, scope: Scope, given: Given = ()
    ) -> tuple[tuple[str, Value], ...]:
        """
        Return what ``call`` passes to ``function``, by parameter, when its own function was ``given`` values.

        A constructor also gets the object, with all that it is made from: its own code reads that after it is set.
        """
        is_direct = isinstance(call.func, libcst.Attribute) and call.func.attr.value == function.node.name.value
        if function.node.name.value == "__init__" and not is_direct:
            return self._passed(call, function, scope, given, receiver=self._value(call, scope, given))
        return self._passed_to(function, call, scope, given)

    def value_for(self, expression: libcst.BaseExpression, scope: Scope, given: Given) -> Value:
        """Return what is known of the value of ``expression`` when a call has ``given`` the function these values."""
        return self._value(expression, scope, given)

    def result(self, function: RawFunction) -> Value:
        """Return what is known of the values a function returns, or of the items it yields, whoever calls it."""
        return self._result(function, ())

    def object_of(self, cls: str) -> Value:
        """Return an object that is known to be a ``cls``, and nothing more."""
        return replace(PLAIN, cls=cls)

    def made_by(self, call: libcst.Call, cls: str, scope: Scope, given: Given) -> Value:
        """Return the object that a call makes of a class of the project, whatever the call names."""
        return self._object(call, cls, scope, given)

    def may_have_session(self, cls: str) -> bool:
        """
        Tell whether an object of a class has a session or the like that becomes async, for what is known of it.

        It may be that of another object it has, such as a context.
        """
        return self._towards_session(cls) is not None

    def _towards_session(self, cls: str) -> str | None:
        """Return the attribute of an object of a class that is an async session, or the first of the fewest to one."""
        if cls in self._leading:
            return self._leading[cls]
        pending = [cls]
        before: dict[str, tuple[str, str] | None] = {cls: None}
        """How each class was found: from an attribute of an object of another one."""
        for current in pending:  # it grows
            known = dict.fromkeys([*self._symbols.declared_fields(current), *self._symbols.written_attributes(current)])
            own = (name for name in known if self.attribute(current, name).state == State.ASYNC)
            found = CONTEXT_SESSION if self._symbols.is_subclass(current, names.CONTEXT) else next(own, None)
            if found is not None:
                self._leading[current] = found
                while (step := before[current]) is not None:
                    current, self._leading[step[0]] = step  # noqa: PLW2901
                return self._leading[cls]
            for name in known:
                type_ = self._symbols.attribute_type(current, name)
                if type_ is not None and type_ not in before:
                    before[type_] = current, name
                    pending.append(type_)
        self._leading.update(dict.fromkeys(before))
        return None

    def sessions_in(self, value: Value, type_: str | None = None) -> Iterator[tuple[tuple[str, ...], Value]]:
        """
        Yield the sessions, engines and the like that a value is or has, each with the attributes that lead to it.

        Of an object whose construction is not in sight, that is the async one its class has, when there is one: the
        class is ``type_`` when the value does not say it.
        """
        return self._sessions_in(value, type_, (), frozenset())

    def _sessions_in(
        self, value: Value, type_: str | None, path: tuple[str, ...], around: frozenset[str]
    ) -> Iterator[tuple[tuple[str, ...], Value]]:
        """Yield them for a value at ``path``, inside objects that only their classes, ``around`` it, describe."""
        cls = value.cls or type_
        if value.state in {State.ASYNC, State.SYNC} or (value.state == State.DOUBT and value.kind in KINDS):
            yield path, value
        elif value.cls in {TUPLE, DICT}:
            for place, inner in value.given or ():
                yield from self._sessions_in(inner, None, (*path, place), around)
        elif value.item is not None:
            yield from self._sessions_in(value.item, None, (*path, ITEM), around)
        elif value.cls is not None and value.given is not None:
            known = [*self._symbols.declared_fields(value.cls), *self._symbols.written_attributes(value.cls)]
            for name in dict.fromkeys(
                [*known, *dict(value.given)] if value.cls not in self._symbols.classes else known
            ):
                own = self._symbols.attribute_type(value.cls, name)
                inner = self._attribute_of(value, name, self._followed(own), value.cls)
                if inner.depth < value.depth or inner.kind in KINDS:
                    yield from self._sessions_in(inner, own, (*path, name), around)
        elif cls is not None and cls not in around and (name := self._towards_session(cls)) is not None:
            own = self._symbols.attribute_type(cls, name)
            inner = self._typed(self._attribute_of(value, name, self._followed(own), cls), own)
            yield from self._sessions_in(inner, own, (*path, name), around | {cls})

    def attribute(self, cls: str, name: str) -> Value:
        """Return what is known of an attribute of an object that is known to be a ``cls``."""
        type_ = self._followed(self._symbols.attribute_type(cls, name))
        return self._attribute_of(PLAIN, name, type_, cls)

    def entered(self, context: libcst.BaseExpression, scope: Scope) -> Value:
        """Return what is known of what ``with context`` gives, which needs the rewrite of a context manager of kwik."""
        return self._entered(context, scope, (), is_async=False)

    # -- expressions -------------------------------------------------------------------------------------------

    def _solve(self, question: tuple[object, ...], compute: Callable[[], Value]) -> Value:
        return self._solver.solve(question, compute)

    def _is_async(self, type_: str) -> bool:
        return any(self._symbols.is_subclass(type_, cls) for cls in ASYNC_CLASSES)

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the class of an expression when it is one of those followed here."""
        return self._followed(self._symbols.type_of(expression, scope))

    def _followed(self, type_: str | None) -> str | None:
        return type_ if type_ and (type_ in SYNC_CLASSES or self._is_async(type_)) else None

    def _kind(self, type_: str | None) -> str | None:
        """Return the sync class that stands for a class of sessions, engines, connections or session factories."""
        return next((kind for cls, kind in KINDS.items() if type_ and self._symbols.is_subclass(type_, cls)), None)

    def _declared_items(
        self, annotation: libcst.BaseExpression | None, scope: Scope, depth: int = MAX_DEPTH
    ) -> Value | None:
        """
        Return the container or context manager an annotation gives, None when no sessions or the like are in it.

        One that is made of itself, as in ``JSON = dict[str, "JSON"] | str``, has no end: it is read ``depth`` deep.
        """
        found = []
        items, is_fixed, managed, others = [], False, None, []
        if annotation is not None and depth:
            items, is_fixed = self._symbols.annotated_items(annotation, scope)
            managed, others = (None, []) if items else self._symbols.annotated_given(annotation, scope)
        for item, at in items if managed is None else [managed]:
            inner = self._declared_items(item, at, depth - 1)
            type_ = self._followed(self._symbols.annotated_type(item, at))
            found.append(self._declared(PLAIN, type_) if inner is None else inner)
        is_known = any(item.state != State.PLAIN or item.item is not None for item in found)
        if not is_known:
            return None
        if managed is not None:
            itself = [self._declared(PLAIN, self._followed(self._symbols.annotated_type(*one))) for one in others]
            return unite([found[0].inside("sync"), *(one for one in itself if one.state != State.PLAIN)])
        return pack(found) if is_fixed else contain(found)

    def _with_items(self, value: Value, annotation: libcst.BaseExpression | None, scope: Scope) -> Value:
        """Return a value with the items that its annotation gives, when nothing else is known of them."""
        is_open = value.state == State.PLAIN and (value.item is None or value.item.state == State.NONE)
        if annotation is None or not is_open:
            return value
        if (annotation, scope) not in self._annotated:
            self._annotated[annotation, scope] = self._declared_items(annotation, scope)
        found = self._annotated[annotation, scope]
        return value if found is None else found.needing(value.conditions)

    def _declared(self, value: Value, type_: str | None) -> Value:
        """
        Return a value whose type an annotation gives: the annotation decides when nothing else is known of it.

        An object whose construction is in sight is of its own class, as a fake or a mock is.
        """
        if value.state != State.PLAIN or value.cls is not None or type_ is None:
            return value
        is_async = type_ in CONVERTED_ANNOTATIONS or self._is_async(type_)
        return ASYNC.needing(value.conditions).of_kind(self._kind(type_)) if is_async else value

    def _value(self, expression: libcst.BaseExpression, scope: Scope, given: Given) -> Value:
        if is_none(expression):
            return LITERAL_NONE
        if isinstance(expression, libcst.Name):
            found = self._variable(expression.value, scope, given)
        else:
            found = self._solve(("value", expression, scope, given), lambda: self._compute(expression, scope, given))
        return found if found.state != State.PLAIN else self._typed(found, self._type(expression, scope))

    def _typed(self, value: Value, type_: str | None) -> Value:
        """Return a value whose type is known: one of an async class decides when nothing else is known of it."""
        return self._declared(value, type_) if type_ and self._is_async(type_) else value

    def _values(self, expressions: Iterable[libcst.BaseExpression], scope: Scope, given: Given) -> list[Value]:
        return [self._value(expression, scope, given) for expression in expressions]

    def _compute(self, expression: libcst.BaseExpression, scope: Scope, given: Given) -> Value:
        match expression:
            case libcst.NamedExpr(value=value) | libcst.Await(expression=value):
                run = self._symbols.run_in_thread(value, scope) if isinstance(value, libcst.Call) else None
                return self._value(run or value, scope, given)
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                return unite(self._values((left, right), scope, given))
            case libcst.Attribute():
                return self._attribute(expression, scope, given)
            case libcst.Call():
                return self._call(expression, scope, given)
            case libcst.Lambda(body=body) if (made := _factory_of(self._value(body, scope, given))) is not None:
                return made
            case _:
                return self._of_containers(expression, scope, given) or derive(
                    self._values(_parts(expression), scope, given)
                )

    # -- containers --------------------------------------------------------------------------------------------

    def _of_containers(self, expression: libcst.BaseExpression, scope: Scope, given: Given) -> Value | None:
        """Return the container that an expression gives, or the item of one, None when it is about none."""
        match expression:
            case libcst.List() | libcst.Tuple() | libcst.Set() | libcst.Dict():
                return self._container(expression, scope, given)
            case (
                libcst.ListComp(elt=item)
                | libcst.SetComp(elt=item)
                | libcst.GeneratorExp(elt=item)
                | libcst.DictComp(value=item)
            ):
                return self._comprehension(expression, item, scope, given)
            case libcst.Subscript(value=holder, slice=[libcst.SubscriptElement(slice=part), *others]):
                value = self._value(holder, scope, given)
                if value.item is None or isinstance(part, libcst.Slice):
                    return None if value.item is None else replace(value, cls=None, given=None)
                is_one = isinstance(part, libcst.Index) and not others  # else a tuple is the key
                return item_of(value, _constant(part.value) if is_one else None)
            case libcst.BinaryOperation(left=left, right=right):
                containers = [value for value in self._values((left, right), scope, given) if value.item is not None]
                return unite(containers) if containers else None
        return None

    def _container(self, expression: libcst.BaseExpression, scope: Scope, given: Given) -> Value:
        """Return what is known of a container that is written out; an item of a dictionary is one of its values."""
        items: list[Value] = []
        others: list[Value] = []
        for element in expression.elements:  # type: ignore[attr-defined]
            value = self._value(element.value, scope, given)
            is_starred = isinstance(element, libcst.StarredElement | libcst.StarredDictElement)
            items.append(item_of(value) if is_starred else value)
            if isinstance(element, libcst.DictElement):
                key = self._value(element.key, scope, given)
                (items if key.state >= State.ASYNC else others).append(key)
        is_fixed = isinstance(expression, libcst.Tuple) and not any(
            isinstance(element, libcst.StarredElement) for element in expression.elements
        )
        keys = [_constant(getattr(element, "key", None)) for element in expression.elements]  # type: ignore[attr-defined]
        if keys and all(isinstance(key, str) for key in keys):
            return pack_by_key(zip(keys, items, strict=True))  # type: ignore[arg-type]
        return pack(items) if is_fixed else contain(items, others)

    def _comprehension(
        self, expression: libcst.BaseExpression, item: libcst.BaseExpression, scope: Scope, given: Given
    ) -> Value:
        """Return what is known of a comprehension, whose state is that of what it is made from."""
        found = contain([self._value(item, scope, given)])
        return replace(derive(self._values(_parts(expression), scope, given)), item=found.item)

    def _taken(self, binding: Derived, given: Given) -> Value:
        """Return what an unpacking, a loop or a pattern takes out of a value."""
        value = self._value(binding.source, binding.scope, given)
        for place in binding.path:
            value = item_of(value, place)
        return value

    def _collected(self, call: libcst.Call, callee: str, scope: Scope, given: Given) -> Value | None:
        """Return what a function of Python gives back, or makes of the items of others; else None."""
        args = [arg for arg in call.args if arg.keyword is None]
        if (same := self._given_back(call, callee, scope, given)) is not None:
            return same
        if callee in names.MAKES_TABLE and not call.args:
            return contain([])  # as ``{}``
        if callee in FIRST_ITEM and call.args:
            value = self._value(call.args[0].value, scope, given)
            return value.taken_out() if value.item is None else value.item
        if callee in names.SAME_ITEMS:
            args = args[names.SAME_ITEMS[callee] :][:1]
        elif callee not in names.JOINED_ITEMS and callee != names.CHAINED_ITEMS:
            return None
        values = self._values((arg.value for arg in args), scope, given)
        if not any(value.item is not None or value.state >= State.ASYNC for value in values):
            return None
        items = [item_of(value) for value in values]
        return contain([contain(items)] if callee in names.JOINED_ITEMS else items, values)

    # -- names -------------------------------------------------------------------------------------------------

    def _variable(self, name: str, scope: Scope, given: Given) -> Value:
        """Return what is known of a name, from everything it may be bound to."""
        binder, bindings = self._symbols.possible_bindings(name, scope)
        in_function = binder is None or binder.kind == "function"
        if not in_function or any(isinstance(binding, Imported) for binding in bindings):
            definition = self._symbols.lookup(name, scope)
            if definition is not None:
                return self._definition(definition)
        if given and binder not in {None, scope}:
            # What a call passes to an enclosing function is only known when it is given with the parameters.
            own = {param.name.value for _, param in self._symbols.raw_functions[scope].parameters}
            given = tuple((variable, value) for variable, value in given if variable not in own)
        key = ("name", binder, scope if name in scope.inner_names else None, name, given)
        added = [] if binder is None else binder.added.get(name, [])
        return self._solve(key, lambda: self._bound(bindings, added, given)) if bindings else PLAIN

    def _bound(self, bindings: Iterable[Binding], added: Sequence[Derived], given: Given) -> Value:
        """Return what is known of a variable from its ``bindings``, and from what is ``added`` to a container."""
        found = unite(self._binding(binding, given) for binding in bindings)
        if found.item is None or not added:
            return found
        more = contain(self._taken(binding, given) for binding in added)
        return without_keys(replace(unite([found, more]), cls=found.cls, given=found.given))

    def _definition(self, name: str) -> Value:
        """Return what is known of a variable, function or class of a module or class."""
        if bindings := self._symbols.variable_bindings(name):
            added = self._symbols.added_to(name)
            return self._solve(("variable", name), lambda: self._table(bindings, added))
        return self._function(name)

    def _table(self, bindings: Iterable[Binding], added: Sequence[Derived]) -> Value:
        """Return what is known of a variable of a module or class, with what any code adds to it as a container."""
        found = unite(self._binding(binding, ()) for binding in bindings)
        if found.item is None or not added:
            return found
        found = merge([found, *map(self._put_in, added)])
        is_mixed = found.item is not None and found.item.kind == UNTOLD
        return replace(found, item=found.item.of_kind(ANYTHING)) if is_mixed else found

    def _put_in(self, added: Derived) -> Value:
        """Return a container of what some code adds to another one, by key when the key is written out."""
        value, key = self._value(added.source, added.scope, ()), _constant(added.key)
        if added.path and added.key is None and value.item is not None:
            return value  # all the items of it
        taken = self._taken(added, ())
        return pack_by_key([(key, taken)]) if isinstance(key, str) else contain([taken])

    def _function(self, name: str) -> Value:
        """Return what is known of a function or class that is a value: a function that gives a session makes them."""
        found = self._results(name)
        is_plain = not any(
            raw.is_generator or raw.node.asynchronous or raw.node.decorators
            for raw in self._symbols.definitions_of(name, rebound=True)
        )
        return (_factory_of(found) if is_plain else None) or derive([found])

    def _binding(self, binding: Binding, given: Given) -> Value:  # noqa: PLR0911
        match binding:
            case Received(function=function, position=position):
                name = function.parameters[position][1].name.value
                passed = dict(given).get(name)
                return self._received(function, position).needing([Handed(function.name)]) if passed is None else passed
            case Assigned(value=value, scope=scope, annotation=annotation):
                found = PLAIN if value is None else self._value(value, scope, given)
                # The conversion does not change the annotations of the variables of a module.
                if annotation is None or scope.kind == "module":
                    return found
                type_ = self._followed(self._symbols.annotated_type(annotation, scope))
                found = self._declared(PLAIN if found.state == State.NONE else found, type_)
                return self._with_items(found, annotation, scope)
            case Entered(context=context, scope=scope, is_async=is_async):
                return self._entered(context, scope, given, is_async=is_async)
            case Derived():
                return self._taken(binding, given)
            case Defined(name=name):
                return self._function(name)
            case _:
                return PLAIN

    # -- parameters --------------------------------------------------------------------------------------------

    def _received(self, function: RawFunction, position: int) -> Value:
        """Return what is known of a parameter when the call is not in sight."""
        return self._solve(("parameter", function, position), lambda: self._filled(function, position))

    def _filled(self, function: RawFunction, position: int) -> Value:
        param = function.parameters[position][1]
        parameter = self._symbols.function_of[function.scope].parameters[position]
        type_ = self._followed(parameter.type)
        if parameter.name in self._symbols.fixture_parameters(function):
            if fixtures := self._symbols.fixtures_filling(function, parameter.name):
                found = unite(self._given_by(fixture, parameter.name) for fixture in fixtures)
                # The annotation of a test says nothing of what the fixture gives, unless it names an async class.
                return self._declared(found, type_) if type_ and self._is_async(type_) else found
            if parameter.fixture is not None:
                return self._given_by_kwik(parameter.fixture)
        annotation = None if param.annotation is None else param.annotation.annotation
        dependencies = self._dependencies(param.default, function.enclosing, annotation, function.outer)
        if dependencies is not None:
            return self._declared(dependencies, type_)
        declared = self._with_items(self._declared(PLAIN, type_), annotation, function.outer)
        if type_ == names.ENGINE and (makers := self._given_to_factories(function, parameter.name)):
            declared = ASYNC.needing(makers).of_kind(names.ENGINE)
        if param.default is not None:
            return unite([declared, self._declared(self._value(param.default, function.enclosing, ()), type_)])
        return contain([declared]) if function.parameters[position][0].startswith("var_") else declared

    def is_injected(self, function: RawFunction, position: int) -> bool:
        """Tell whether a dependency gives a function the parameter at a position, and not what calls it."""
        param = function.parameters[position][1]
        annotation = None if param.annotation is None else param.annotation.annotation
        return self._dependencies(param.default, function.enclosing, annotation, function.outer) is not None

    def _given_to_factories(self, function: RawFunction, name: str) -> list[Site]:
        """
        Return the factories of kwik that a function gives its parameter ``name`` to, also in its closures.

        Once they are rewritten, they need an async engine, so the callers give one.
        """
        found = []
        for call, scope in self._symbols.calls_below(function):
            factory = self._symbols.resolve(without_subscript(call.func), scope) or ""
            made = names.FACTORY_RESULTS.get(factory, "")
            if not made or self._is_async(made):
                continue
            for arg in call.args:
                if isinstance(arg.value, libcst.Name) and arg.value.value == name:
                    binder, bindings = self._symbols.possible_bindings(name, scope)
                    if binder is function.scope and len(bindings) == 1:
                        found.append(Site(scope, call, factory))
        return found

    def _given_by(self, fixture: FixtureAt | None, name: str) -> Value:
        """Return the value of a fixture that is requested as ``name``; None is one that is not known."""
        if fixture is not None and fixture.kwik is not None:
            return self._given_by_kwik(fixture.kwik)
        if fixture is None or fixture.function is None:
            return UNPROVEN if name in names.SYNC_FIXTURES else PLAIN  # it may be that of kwik
        found = self._result(fixture.function, ())
        # pytest reads a generator, and gives the context manager that a decorator below its own makes of one.
        decorators = self._symbols.function_of[fixture.function.scope].decorators
        made = next((MANAGERS[one] for one in decorators if one in MANAGERS), None)
        return found if made is None else found.inside(made)

    def _asked_by_name(self, call: libcst.Call, scope: Scope) -> Value | None:
        """
        Return what ``getfixturevalue`` gives a test or fixture, None for other calls and names not in sight.

        pytest gives it, as it gives the parameters of the function that has the ``request``: nothing in sight shows
        that it is async before this run.
        """
        symbols, func = self._symbols, call.func
        function = symbols.raw_functions.get(scope)
        if function is None or not (isinstance(func, libcst.Attribute) and func.attr.value == GET_FIXTURE):
            return None
        if not (asked := symbols.names_asked(function, call)):
            return None
        filling = {name: symbols.fixtures_filling(function, name) for name in asked}
        filling = {name: found or [symbols.kwik_fixture_at(name, function)] for name, found in filling.items()}
        found = unite(self._given_by(one, name) for name, fixtures in filling.items() for one in fixtures)
        request = func.value.value if isinstance(func.value, libcst.Name) else ""
        _, bindings = symbols.possible_bindings(request, scope)
        asking = next((one.function for one in bindings if isinstance(one, Received)), function)
        return found.needing([Handed(asking.name)])

    def _given_by_kwik(self, fixture: str) -> Value:
        """Return the value of a fixture of kwik, by its name in the API table."""
        if fixture in names.SYNC_FIXTURES:
            return SYNC.of_kind(names.SESSION if fixture == "sync_session" else names.ENGINE)
        type_ = self._symbols.fixture_type(fixture) or ""
        if self._symbols.is_subclass(type_, names.CONTEXT):
            return build(type_, [(names.CONTEXT_SESSION, ASYNC.of_kind(names.SESSION))])
        return self._declared(PLAIN, self._followed(type_))

    def _dependencies(
        self,
        default: libcst.BaseExpression | None,
        scope: Scope,
        annotation: libcst.BaseExpression | None,
        outer: Scope,
    ) -> Value | None:
        """
        Return what FastAPI fills a parameter or a field with, None when nothing says that it does.

        ``Depends`` in the default, evaluated in ``scope``, or in the annotation, evaluated in ``outer``, names what it
        calls; without an argument, that is the class in the annotation.
        """
        marked = [] if default is None else [(default, scope)]
        if annotation is not None:
            marked += self._symbols.annotation_metadata(annotation, outer)
        found = []
        for marker, evaluated in marked:
            if (
                isinstance(marker, libcst.Call)
                and self._symbols.resolve(marker.func, evaluated) in names.DEPENDENCY_MARKERS
            ):
                given = next((a for a in marker.args if a.keyword is None or a.keyword.value == "dependency"), None)
                if given is not None:
                    found.append(self._dependency(given.value, evaluated))
                elif annotation is not None:
                    found.append(self._injected(self._symbols.annotated_type(annotation, outer) or ""))
        return unite(found) if found else None

    def _dependency(self, target: libcst.BaseExpression, scope: Scope) -> Value:
        """Return what a call of a dependency gives: a function, a method, a class or an object with ``__call__``."""
        if isinstance(target, libcst.Lambda):
            return self._value(target.body, scope, ())
        name = self._symbols.resolve(target, scope) or ""
        if name in self._symbols.classes:
            return self._injected(name)
        holder = target.value if isinstance(target, libcst.Attribute) else None
        definitions = self._symbols.definitions_of(name, rebound=True)
        attribute = "" if holder is None else target.attr.value
        if not definitions and self._symbols.type_of(target, scope) is not None:
            holder, attribute = target, "__call__"
        if holder is not None:
            instance = self._instance(holder, scope, ())
            found = self._called_on(
                holder, attribute, scope, instance, lambda raw: self._result(raw, _with_self(raw, instance))
            )
            if found:
                return unite(found)
        if not definitions:
            return derive([self._value(target, scope, ())])
        return unite(self._result(raw, ()) for raw in definitions)

    def _injected(self, cls: str) -> Value:
        """Return the object FastAPI builds of a class, whose own parameters say what it is given."""
        if cls not in self._symbols.classes:
            return PLAIN
        constructor = self._constructor(cls)
        if constructor is None:
            filled = self._symbols.declared_fields(cls) if self._symbols.may_take_fields(cls) else ()
            types = {name: self._followed(self._symbols.attribute_type(cls, name)) for name in filled}
            return build(cls, [(name, self._read(name, types[name], build(cls, ()), (cls,))) for name in filled])
        named = [
            (param.name.value, self._received(constructor, position))
            for position, (kind, param) in enumerate(constructor.parameters)
            if position and not kind.startswith("var_")
        ]
        return self._built(cls, constructor, tuple(named))

    # -- functions ---------------------------------------------------------------------------------------------

    def _results(self, name: str) -> Value:
        """Return what a function of the project gives when the call is not in sight."""
        definitions = self._symbols.definitions_of(name, rebound=True)
        return unite(self._result(raw, ()) for raw in definitions) if definitions else PLAIN

    def _result(self, function: RawFunction, given: Given) -> Value:
        """Return what is known of the values a function returns, or of the items it yields."""
        values = function.yielded if function.is_generator else function.returned
        if not values:
            return PLAIN
        kept: dict[Any, Any] = {}
        passed = tuple((name, set_aside(value, (name,), kept)) for name, value in given)
        if not self._is_read_for(function, passed):
            return UNPROVEN

        def read() -> Value:
            found = zip(values, self._values(values, function.scope, passed), strict=True)
            return unite(value.taken_out() if node in function.delegated else value for node, value in found)

        return put_back(self._solve(("result", function, passed), read), kept)

    def _ran(self, function: RawFunction, given: Given) -> Value:
        """
        Return what a call of a function gives in the code: a generator, or a context manager, is around what it yields.

        That may also be so for one under a decorator that is not known, or whose name is bound to something else too.
        """
        from kwik_migrate.convert.decorators import gives_the_same  # noqa: PLC0415 - it reads what is made with this

        found = self._result(function, given)
        if function.is_generator:
            return found.inside("sync" if function.node.asynchronous is None else "async")
        symbols = self._symbols
        is_known = not symbols.variable_bindings(function.name) and all(
            name in KEEP_RESULTS or name.startswith(MARKS) or gives_the_same(one.decorator, function.enclosing, symbols)
            for name, one in zip(symbols.function_of[function.scope].decorators, function.node.decorators, strict=True)
        )
        return found if is_known else found.inside("unknown")

    def _is_read_for(self, function: RawFunction, given: Given) -> bool:
        """Tell whether the body of a function is read for these values, which it is not past ``MAX_KINDS``."""
        kinds = self._kinds.setdefault(function, set())
        if given not in kinds and len(kinds) < MAX_KINDS:
            kinds.add(given)
        return given in kinds

    def _passed(
        self, call: libcst.Call, function: RawFunction, scope: Scope, given: Given, *, receiver: Value | None = None
    ) -> Given:
        """
        Return what ``call`` passes to ``function``, by parameter.

        ``receiver`` is the first argument of a method when Python passes it. A parameter the call does not certainly
        pass may have its default, or an item of an unpacked argument. The annotation of a parameter says nothing of
        what a test passes, which may be a fake.
        """
        is_test = scope.module in self._symbols.test_modules
        positional = [*takewhile(lambda arg: not arg.star and arg.keyword is None, call.args)]
        by_position = [None] * (receiver is not None) + [arg.value for arg in positional]
        by_name = {arg.keyword.value: arg.value for arg in call.args if arg.keyword is not None}
        unpacked = [(self._value(arg.value, scope, given), arg.star) for arg in call.args if arg.star]
        found = []
        for position, (kind, param) in enumerate(function.parameters):
            name = param.name.value
            type_ = self._symbols.function_of[function.scope].parameters[position].type
            type_ = None if is_test else self._followed(type_)
            if kind.startswith("var_"):
                others = self._values((arg.value for arg in call.args), scope, given)
                own = by_position[position:] if kind == "var_positional" else self._unnamed(function, by_name)
                items = [receiver if value is None else self._value(value, scope, given) for value in own]
                stars = "*" if kind == "var_positional" else "**"
                items += [item_of(value) for value, star in unpacked if star == stars]
                found.append((name, contain((self._declared(item or PLAIN, type_) for item in items), others)))
            elif position < len(by_position) and kind != "keyword_only":
                value = by_position[position]
                known = receiver if value is None else self._value(value, scope, given)
                found.append((name, self._given_as(known or PLAIN, function, position, type_)))
            elif name in by_name:
                known = self._value(by_name[name], scope, given)
                found.append((name, self._given_as(known, function, position, type_)))
            else:
                possible = self._unpacked(unpacked, position - len(by_position), kind)
                if param.default is not None:
                    possible.append(LITERAL_NONE if is_none(param.default) else self._received(function, position))
                if possible:
                    found.append((name, self._declared(unite(possible), type_)))
        return tuple(found)

    def _unpacked(self, unpacked: Sequence[tuple[Value, str]], place: int, kind: str) -> list[Value]:
        """Return what unpacked arguments may give a parameter: ``place`` is that in the first one, if it is one."""
        stars = {"keyword_only": {"**"}, "positional_only": {"*"}}.get(kind, {"*", "**"})
        values = [(value, star) for value, star in unpacked if star in stars]
        is_first = bool(values) and values[0][1] == "*"
        found = [item_of(value, place if is_first and not index else None) for index, (value, _) in enumerate(values)]
        # What ``*args`` gives a parameter, ``**options`` cannot give it again: a plain value there is for another one.
        is_told = is_first and found[0] != PLAIN
        return [one for one, (_, star) in zip(found, values, strict=True) if not is_told or star == "*" or one != PLAIN]

    def _given_as(self, value: Value, function: RawFunction, position: int, type_: str | None) -> Value:
        """Return a value that is passed for a parameter, which may be all that says what it is."""
        annotation = function.parameters[position][1].annotation
        declared = self._declared(value, type_)
        return self._with_items(declared, None if annotation is None else annotation.annotation, function.outer)

    def _unnamed(self, function: RawFunction, by_name: dict[str, libcst.BaseExpression]) -> list[libcst.BaseExpression]:
        """Return the arguments with a name that no parameter of a function has."""
        own = {param.name.value for kind, param in function.parameters if not kind.startswith("var_")}
        return [value for name, value in by_name.items() if name not in own]

    # -- calls -------------------------------------------------------------------------------------------------

    def _call(self, call: libcst.Call, scope: Scope, given: Given) -> Value:  # noqa: C901, PLR0911, PLR0912
        func = call.func
        callee = self._symbols.resolve(without_subscript(func), scope) or ""
        type_ = self._type(call, scope)
        if callee in names.LIBRARY_FACTORIES:
            made = names.LIBRARY_FACTORIES[callee]
            return (ASYNC if self._is_async(made) else SYNC).of_kind(self._kind(made))
        if self._is_sync_class(callee, type_):
            return SYNC.of_kind(self._kind(type_))
        if callee in names.FACTORY_RESULTS:
            made = self._made(call, callee, call.args, scope, given)
            if type_ is not None and self._is_async(type_):  # with a sync engine, it makes nothing that works
                return UNPROVEN if made.state == State.SYNC else ASYNC.of_kind(self._kind(type_))
            return made.of_kind(self._kind(names.FACTORY_RESULTS[callee]))
        if callee in names.SESSION_CONTEXTS:
            return hold(self._values((arg.value for arg in call.args), scope, given))
        if (maker := self._type(func, scope)) is not None:
            return self._from_maker(call, maker, scope, given)
        taken = self._collected(call, callee, scope, given)
        if (taken := taken or self._asked_by_name(call, scope)) is not None:
            return taken
        if type_ is not None and self._is_async(type_) and callee not in self._symbols.functions:
            holder = PLAIN if callee in {type_, *self._symbols.classes} else self._holder(call, scope, given)
            return self._declared(holder, type_).of_kind(self._kind(type_))
        if callee in self._symbols.classes:
            classes, _ = self._symbols.classes_read(without_subscript(func), scope)
            return unite(self._object(call, cls, scope, given) for cls in classes or (callee,))
        # An attribute may have one that a call puts there, and only that says what it makes.
        is_attribute = isinstance(func, libcst.Attribute) and callee not in self._symbols.functions
        if is_attribute and self._value(func, scope, given).kind == names.SESSIONMAKER:
            return self._from_maker(call, names.SESSIONMAKER, scope, given)
        if run := self._run(call, callee, scope, given):
            return self._declared(unite(run), type_)
        symbol = self._symbols.manifest.symbols.get(callee)
        is_mock = callee in names.WITH_ATTRIBUTES or callee.startswith(names.MOCKS)
        if is_mock or (symbol is not None and symbol.kind == "class"):
            return self._of_library(call, callee, scope, given)
        if symbol is not None:
            return PLAIN  # a function of kwik gives data
        if isinstance(func, libcst.Attribute) and self._type(func.value, scope) is not None:
            return self._member(func, type_, scope, given)
        return self._by_kind(call, scope, given) or self._declared(
            derive(self._values(_parts(call), scope, given)), type_
        )

    def _given_back(self, call: libcst.Call, callee: str, scope: Scope, given: Given) -> Value | None:
        """Return what a function of Python gives that gives back what it gets, or a part of it; else None."""
        args = [arg.value for arg in call.args]
        match args:
            case [type_, value] if callee == names.CAST:
                cls = self._followed(self._symbols.annotated_type(type_, scope))
                found = self._declared(self._value(value, scope, given), cls).of_kind(self._kind(cls))
                return self._with_items(found, type_, scope)
            case [value] if callee == names.NULL_CONTEXT:
                return self._value(value, scope, given).inside("both")
            case [factory, *_] if callee == names.PARTIAL:
                name = self._symbols.resolve(factory, scope) or ""
                kind = names.FACTORY_RESULTS.get(name)
                if kind not in names.MAKERS:
                    return None
                made = ASYNC if self._is_async(kind) else self._made(call, name, call.args[1:], scope, given)
                return made.of_kind(names.SESSIONMAKER)
        return None

    def _of_library(self, call: libcst.Call, cls: str, scope: Scope, given: Given) -> Value:
        """Return an object of a class of kwik, or a mock: what it is given by name, and the session of a context."""
        named = {arg.keyword.value: arg.value for arg in call.args if arg.keyword}
        session = argument(call, 0) if self._symbols.is_subclass(cls, names.CONTEXT) else None
        if session is not None:
            named[CONTEXT_SESSION] = session
        others = self._values((arg.value for arg in call.args if not arg.keyword), scope, given)
        return build(cls, [(name, self._value(value, scope, given)) for name, value in named.items()], others)

    def _by_kind(self, call: libcst.Call, scope: Scope, given: Given) -> Value | None:
        """
        Return the session of a session factory, or connection of an engine, that only its origin shows to be one.

        A call that gives back an object made in sight, as ``update_wrapper(Fake(), other)``, gives that.
        """
        func, at = self._symbols.callee(call.func, scope)
        place = names.WRAPPER_ARGUMENTS.get(self._symbols.resolve(func, scope) or "")
        same = None if place is None else argument(call, place)
        if same is not None and (made := self._value(same, scope, given)).cls is not None:
            return made
        if isinstance(func, libcst.Attribute):
            holder, method = self._value(func.value, at, given if at is scope else ()), func.attr.value
            if holder.item is not None and method in names.ITEM_METHODS:
                return item_of(holder, _constant(call.args[0].value) if call.args else None)
            if holder.item is not None and method in {*names.SAME_ITEMS_METHODS, names.PAIR_METHOD}:
                return contain([holder]) if method == names.PAIR_METHOD else holder
            made = names.METHOD_RESULTS.get((holder.kind or "", method))
            return None if made is None else holder.of_kind(made)
        if self._value(func, scope, given).kind == names.SESSIONMAKER:
            return self._from_maker(call, names.SESSIONMAKER, scope, given)
        return None

    def _run(self, call: libcst.Call, callee: str, scope: Scope, given: Given) -> list[Value]:
        """Return what each function of the project that a call may run gives."""

        def ran(raw: RawFunction) -> Value:
            return self._ran(raw, self._passed_to(raw, call, scope, given))

        if isinstance(func := call.func, libcst.Attribute):
            instance = self._instance(func.value, scope, given)
            if found := self._called_on(func.value, func.attr.value, scope, instance, ran):
                return found
        return [ran(raw) for raw in self._symbols.definitions_of(callee, rebound=True)]

    def _is_sync_class(self, callee: str, type_: str | None) -> bool:
        """Tell whether a call builds a sync session or session factory of SQLAlchemy, or of a subclass, by hand."""
        if callee in {names.SESSION, names.SESSIONMAKER}:
            return callee == type_
        return callee in self._symbols.classes and self._symbols.is_subclass(callee, names.SESSION)

    def _holder(self, call: libcst.Call, scope: Scope, given: Given) -> Value:
        """Return the object whose method a call calls."""
        return self._value(call.func.value, scope, given) if isinstance(call.func, libcst.Attribute) else PLAIN

    def _made(self, call: libcst.Call, factory: str, args: Sequence[libcst.Arg], scope: Scope, given: Given) -> Value:
        """Return what a factory of kwik makes: async once the call is rewritten, unless it is given a sync object."""
        values = self._values((arg.value for arg in args), scope, given)
        if any(value.state == State.SYNC for value in values):
            return SYNC
        found = derive(values)
        made = found if found.state == State.DOUBT else ASYNC.needing(found.conditions)
        if self._is_quoted(call, scope):
            return replace(made, state=State.DOUBT)  # nothing rewrites the call there
        return made.needing([Site(scope, call, factory)])

    def _is_quoted(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call is in a quoted annotation, whose code has no place of its own in the source."""
        return call not in self._symbols.index.modules[scope.module].wrapper.resolve(PositionProvider)

    def _from_maker(
        self, call: libcst.Call, maker: str, scope: Scope, given: Given, *, is_async: bool = False
    ) -> Value:
        """Return the session a call of a session factory gives."""
        return self._made_by_maker(call, maker, scope, given, is_async=is_async).of_kind(names.SESSION)

    def _made_by_maker(self, call: libcst.Call, maker: str, scope: Scope, given: Given, *, is_async: bool) -> Value:
        factory = self._value(call.func, scope, given)
        bound = self._values((arg.value for arg in call.args), scope, given)
        if any(value.state == State.SYNC for value in (factory, *bound)):
            return SYNC
        if self._is_async(maker) or factory.state != State.ASYNC:
            return factory
        others = derive(bound)
        if others.state == State.DOUBT:
            return derive([factory, *bound])
        made = factory.needing(others.conditions)  # an async session needs an async engine
        if is_async or self._is_quoted(call, scope):
            return made
        return made.needing([Site(scope, call, names.SESSIONMAKER)])

    def _passed_to(self, function: RawFunction, call: libcst.Call, scope: Scope, given: Given) -> Given:
        """Return what a call of a function or method passes, with the object whose method it is."""
        func = call.func
        if function.scope.owner is None or not isinstance(func, libcst.Attribute):
            return self._passed(call, function, scope, given)
        is_unbound = function.scope.receiver == "instance" and self._symbols.reads_class(func.value, scope)
        if is_unbound and self._symbols.super_class(func.value, scope) is None:
            return self._passed(call, function, scope, given)
        return self._passed(call, function, scope, given, receiver=self._instance(func.value, scope, given))

    def _called_on(
        self,
        holder: libcst.BaseExpression,
        name: str,
        scope: Scope,
        instance: Value,
        gives: Callable[[RawFunction], Value],
    ) -> list[Value]:
        """
        Return what a call of the method ``name`` of ``holder`` may give, nothing when no class of it is known.

        An object built in sight has the methods of its class. Any other may be of a class that overrides them.
        """
        classes, after = self._symbols.classes_read(holder, scope)
        if instance.given is not None and instance.cls is not None:
            classes = (instance.cls,)
        elif not classes and (cls := self._symbols.type_of(holder, scope) or instance.cls) is not None:
            classes = self._symbols.family(cls)
        found: dict[tuple[Binding, bool], None] = {}
        for cls in classes:
            bindings = self._symbols.attribute_bindings(cls, name, after=after)
            defined = {binding.name.rpartition(".")[0] for binding, _ in bindings if isinstance(binding, Defined)}
            for binding, is_certain in bindings:
                # ``open = retry(open)`` in the class that defines it still gives what the method does.
                enclosing = binding.scope if isinstance(binding, Assigned) else None
                if enclosing is None or enclosing.kind != "class" or enclosing.name not in defined:
                    found[binding, is_certain] = None
        values = []
        for binding, is_certain in found:
            if isinstance(binding, Defined):
                definitions = self._symbols.definitions_of(binding.name, rebound=True)
                given = [gives(raw) for raw in definitions]
                values += given if is_certain else [derive([value]) for value in given]
            elif not is_declaration(binding):
                values.append(derive([self._binding(binding, ())]))
        return values

    def _instance(self, node: libcst.BaseExpression, scope: Scope, given: Given) -> Value:
        """Return the object a method is called on, which is ``self`` for ``super()``."""
        if self._symbols.super_class(node, scope) is not None and scope.self_name is not None:
            return self._variable(scope.self_name, scope, given)
        return PLAIN if self._symbols.reads_class(node, scope) else self._value(node, scope, given)

    # -- objects -----------------------------------------------------------------------------------------------

    def _object(self, call: libcst.Call, cls: str, scope: Scope, given: Given) -> Value:
        """Return a new object of a class of the project, with what its constructor is given."""
        constructor = self._constructor(cls)
        if constructor is not None:
            passed = self._passed(call, constructor, scope, given, receiver=PLAIN)
            return self._built(cls, constructor, passed[1:])
        named = [(arg.keyword.value, self._value(arg.value, scope, given)) for arg in call.args if arg.keyword]
        others = self._values((arg.value for arg in call.args if not arg.keyword), scope, given)
        fields = [] if any(arg.star for arg in call.args) else self.fields_by_place(cls)
        if len(others) <= len(fields):
            return build(cls, [*zip(fields, others, strict=False), *named])
        return build(cls, [*named, *([(OTHERS, derive(others))] if others else [])], others)

    def fields_by_place(self, cls: str) -> list[str]:
        """Return the fields of a dataclass in the order of its generated constructor, none when that is not certain."""
        infos = [self._symbols.classes[one] for one in self._symbols.mro(cls) if one in self._symbols.classes]
        fields = self._symbols.declared_fields(cls)
        for info in infos:
            options = [d.decorator for d in info.node.decorators if isinstance(d.decorator, libcst.Call)]
            named = {"" if arg.keyword is None else arg.keyword.value for call in options for arg in call.args}
            if info.decorators != (names.DATACLASS,) or not named <= names.HARMLESS_OPTIONS:
                return []
        bindings = [binding for info in infos for name in fields for binding in info.scope.bindings.get(name, [])]
        for binding in bindings:
            if (
                not isinstance(binding, Assigned)
                or binding.annotation is None
                or isinstance(binding.value, libcst.Call)
            ):
                return []
            if not names.NO_FIELDS.isdisjoint(self._symbols.classes_in(binding.annotation, binding.scope)):
                return []
        return fields

    def _built(self, cls: str, constructor: RawFunction, passed: Given) -> Value:
        """Return an object from what its constructor is given: it also holds what the constructors that run assign."""
        kept: dict[Any, Any] = {}
        own = set_aside(build(cls, passed), (), kept)
        if not self._is_read_for(constructor, own.given or ()):
            return UNPROVEN
        made = self._solve(("made", own), lambda: hold(self._made_by_constructors(own)))
        return build(cls, passed, [put_back(made, kept)])

    def _made_by_constructors(self, instance: Value) -> Iterator[Value]:
        """Yield what the constructors of a new object assign to each attribute, and pass to a class not known here."""
        cls = instance.cls or ""
        construction = self._construction(instance, cls)
        for name in self._symbols.written_attributes(cls):
            written = [
                self._binding(binding, given)
                for binding, _ in self._symbols.attribute_bindings(cls, name)
                for function, given in construction.runs
                if getattr(binding, "scope", None) is function.scope
            ]
            if written:
                yield unite(written)
        passed = []
        for call, scope, given in construction.outside:
            passed.append(hold(self._values((arg.value for arg in call.args), scope, given)))
        if passed:
            yield unite(passed)

    def _constructor(self, cls: str, *, after: str | None = None) -> RawFunction | None:
        definitions = self._symbols.definitions_of(self._symbols.find_method(cls, "__init__", after=after) or "")
        return definitions[0] if len(definitions) == 1 and definitions[0].parameters else None

    def _construction(self, instance: Value, cls: str) -> _Construction:
        """
        Return what runs when an object of exactly ``cls`` is made: each constructor with what it is given.

        The first one is given what the call that made the object passed, when it is known; the others, what the
        constructor of a subclass passes on.
        """
        first = self._constructor(cls)
        if first is None:
            return _Construction(is_open=True)
        found = _Construction()
        pending = [(first, (*_with_self(first, instance), *(instance.given or ())))]
        while pending:
            current, given = pending.pop(0)
            if (current, given) in found.runs:
                continue
            if len(found.runs) == MAX_KINDS:
                found.is_open = True
                break
            found.runs.append((current, given))
            owner = current.scope.owner
            for call in current.constructor_calls:
                holder = call.func.value
                following = self._symbols.super_class(holder, current.scope)
                if following is not None:
                    target = self._constructor(cls, after=following)
                else:
                    target = self._constructor(self._symbols.resolve(holder, current.scope) or "")
                if target is None or owner is None:
                    found.is_open = True
                    found.outside.append((call, current.scope, given))
                    continue
                receiver = None if following is None else instance
                pending.append((target, self._passed(call, target, current.scope, given, receiver=receiver)))
        return found

    def _attribute(self, expression: libcst.Attribute, scope: Scope, given: Given) -> Value:
        """Return what is known of an attribute, from the annotation and everything the project assigns to it."""
        name, holder = expression.attr.value, expression.value
        type_ = self._type(expression, scope)
        last = holder.attr.value if isinstance(holder, libcst.Attribute) else None
        if type_ == names.SESSIONMAKER and (last, name) == names.APP_SESSION_FACTORY:
            return ASYNC.of_kind(names.SESSIONMAKER)  # ``Kwik`` creates it
        classes, after = self._symbols.classes_read(holder, scope)
        if classes:
            return self._read(name, type_, None, classes, after=after)
        cls = self._symbols.type_of(holder, scope)
        if cls is None:
            definition = self._symbols.resolve(expression, scope) or ""
            is_defined = self._symbols.definitions_of(definition, rebound=True)
            if is_defined or self._symbols.variable_bindings(definition):
                return self._definition(definition)
        elif self._followed(cls) is not None:
            return self._member(expression, type_, scope, given)
        value = self._value(holder, scope, given)
        kind = names.MEMBERS.get((value.kind or "", name)) if cls is None else None
        return self._attribute_of(value, name, type_, cls) if kind is None else value.of_kind(kind)

    def _attribute_of(self, instance: Value, name: str, type_: str | None, cls: str | None) -> Value:
        """Return what is known of an attribute of an object, which is known to be a ``cls`` if nothing else."""
        if instance.state == State.NONE:
            return NONE
        if instance.given is None or instance.cls is None:
            if cls is None and instance.cls is not None:  # only what a caller passes says what it is
                own = self._symbols.attribute_type(instance.cls, name)
                found = self._read(name, self._followed(own), instance, self._symbols.family(instance.cls))
                found = self._typed(found, own)
                is_open = found.state == State.PLAIN and found.cls is None and found.item is None
                return replace(found, cls=own) if is_open else found
            return self._read(name, type_, instance, () if cls is None else self._symbols.family(cls))
        passed = dict(instance.given)
        if name in passed and self._constructor(instance.cls) is None:
            return self._declared(passed[name], type_)  # a dataclass, a model or a context
        return self._read(name, type_, instance, (instance.cls,))

    def _member(self, expression: libcst.Attribute, type_: str | None, scope: Scope, given: Given) -> Value:
        """Return what a member of a session, engine or connection gives: another of them, or data."""
        if expression.attr.value in names.SYNC_LINKS:
            return SYNC.of_kind(self._kind(type_))
        holder = self._value(expression.value, scope, given)
        kind = self._kind(type_) or names.MEMBERS.get((holder.kind or "", expression.attr.value))
        if kind is not None:
            return holder.of_kind(kind)
        return derive([holder]) if expression.attr.value in names.LINKS else PLAIN

    def _read(
        self, name: str, type_: str | None, instance: Value | None, classes: Sequence[str], *, after: str | None = None
    ) -> Value:
        """
        Return what is known of an attribute of an object, or of a class without ``instance``.

        The object may be of any of ``classes``, and each of them may give the attribute its value elsewhere.
        """
        kept: dict[Any, Any] = {}
        own = None if instance is None else set_aside(instance, (), kept)
        key = ("attribute", name, type_, own, tuple(classes), after)
        return put_back(self._solve(key, lambda: self._read_from(name, type_, own, classes, after)), kept)

    def _read_from(
        self, name: str, type_: str | None, instance: Value | None, classes: Sequence[str], after: str | None
    ) -> Value:
        members = {cls: self._symbols.attribute_bindings(cls, name, after=after) for cls in classes}
        is_declared = any(is_annotated(binding) for bindings in members.values() for binding, _ in bindings)
        found = []
        for cls, bindings in members.items():
            values = self._given_to(name, type_, instance, cls, bindings)
            found += [self._declared(value, type_) if is_declared else value for value in values]
        if not found:
            is_set = any(not is_declaration(binding) for bindings in members.values() for binding, _ in bindings)
            found = [NONE if is_set and not is_declared else PLAIN]
            found = [self._declared(value, type_) if is_declared else value for value in found]
        for binding in [binding for bindings in members.values() for binding, _ in bindings if is_annotated(binding)]:
            found = [self._with_items(value, binding.annotation, binding.scope) for value in found]
        found = [without_keys(value) for value in found]
        if instance is not None and (instance.given is None or self._constructor(instance.cls or "") is None):
            # How the object was made is not known: it may have been given anything it is made from.
            found = [value.needing(instance.conditions) for value in found]
            found += [instance] if instance.state == State.DOUBT else []
        return unite(found)

    def _given_to(
        self,
        name: str,
        type_: str | None,
        instance: Value | None,
        cls: str,
        bindings: Sequence[tuple[Binding, bool]],
    ) -> list[Value]:
        """
        Return the values the objects of exactly ``cls`` may have in an attribute; a declaration alone gives none.

        ``instance`` is the object, or None for the class itself, whose methods are read without what they are given.
        """
        construction = _Construction() if instance is None else self._construction(instance, cls)
        found = []
        for binding, is_certain in bindings:
            values = self._assigned(binding, type_, instance, construction)
            found += values if is_certain else [derive([value]) for value in values]
        if instance is None:
            return found
        # What is not passed by name may be the value of any field of a class.
        is_field = all(is_annotated(binding) and binding.scope.kind == "class" for binding, _ in bindings)
        if is_field and OTHERS in (passed := dict(instance.given or ())):
            found.append(passed[OTHERS])
        for call, scope, given in construction.outside:
            named = [arg.value for arg in call.args if arg.keyword is not None and arg.keyword.value == name]
            others = [arg.value for arg in call.args if arg.keyword is None or not bindings]
            if named:
                found += self._values(named, scope, given)
            elif not bindings or (others and is_field):
                found.append(derive(self._values(others, scope, given)))
        is_built = instance.given is not None or self._symbols.is_made_by_pytest(cls)
        if not construction.runs and not is_built and self._symbols.may_take_fields(cls):
            found.append(PLAIN)  # its constructor may be given the attribute, by a caller that is not in sight
        return found

    def _assigned(
        self, binding: Binding, type_: str | None, instance: Value | None, construction: _Construction
    ) -> list[Value]:
        """Return the values a binding in a class body or a method gives to an attribute, none when it never does."""
        if isinstance(binding, Defined):
            definitions = self._symbols.definitions_of(binding.name, rebound=True)
            own = PLAIN if instance is None else instance
            return [self._declared(self._ran(raw, _with_self(raw, own)), type_) for raw in definitions] or [PLAIN]
        writer = self._symbols.raw_functions.get(getattr(binding, "scope", None))
        if isinstance(binding, Assigned):
            if writer is None and not construction.runs:
                filled = self._dependencies(binding.value, binding.scope, binding.annotation, binding.scope)
                if filled is not None:
                    return [filled]
            if binding.value is None or is_none(binding.value):
                return []
        if writer is None or instance is None:
            return [self._binding(binding, ())]
        passed = [given for function, given in construction.runs if function is writer]
        if not passed and (construction.is_open or not writer.name.endswith(".__init__")):
            passed = [_with_self(writer, instance)]
        return [self._binding(binding, given) for given in passed]

    # -- context managers --------------------------------------------------------------------------------------

    def _given_by_object(
        self, context: libcst.BaseExpression, scope: Scope, given: Given, *, is_async: bool
    ) -> Value | None:
        """Return what ``with`` gives for an object of the project whose class has a method for it, None for others."""
        if (manager := self._symbols.async_manager(context, scope)) is not None:
            return self._value(*manager[:2], given)
        cls = self._symbols.type_of(context, scope)
        if cls is None or cls not in self._symbols.classes:
            return None
        method = ENTER_ASYNC if is_async or self._symbols.async_entry(cls) is not None else ENTER
        name = self._symbols.find_method(cls, method)
        if name not in self._symbols.functions or not name.endswith(f".{method}"):
            return None
        instance = self._value(context, scope, given)
        return unite(
            self._called_on(context, method, scope, instance, lambda raw: self._result(raw, _with_self(raw, instance)))
        )

    def _entered(self, context: libcst.BaseExpression, scope: Scope, given: Given, *, is_async: bool) -> Value:
        """Return what ``target`` is in ``with context as target``, or in ``async with``."""
        match context:
            case libcst.Call(func=func, args=[libcst.Arg(value=value)]) if (
                self._symbols.resolve(func, scope) in names.GIVE_THEIR_ARGUMENT
            ):
                found = self._value(value, scope, given)
            case _:
                found = self._given_by_object(context, scope, given, is_async=is_async)
        if found is not None or not isinstance(context, libcst.Call):
            return self._value(context, scope, given).taken_out() if found is None else found
        func = context.func
        callee = self._symbols.resolve(func, scope) or ""
        if callee in names.SESSION_CONTEXTS:
            # ``async with`` is what the rewrite of the others gives.
            sites = [] if is_async or callee not in SYNC_CONTEXTS else [Site(scope, context, callee)]
            if callee not in names.SESSION_SCOPES:
                made = self._made(context, callee, context.args, scope, given)
                others = Value(made.state, made.holds, made.conditions - {Site(scope, context, callee)})
                return others.of_kind(names.SESSION).needing(sites)
            named = [arg for arg in context.args if arg.keyword is not None and arg.keyword.value == "session"]
            values = self._values((arg.value for arg in named or context.args), scope, given)
            session = values[0] if named else derive(values)
            return self._declared(session, names.SESSION).needing(sites)
        maker = self._type(func, scope)
        if maker is not None:
            return self._from_maker(context, maker, scope, given, is_async=is_async)
        func, at = self._symbols.callee(func, scope)
        if isinstance(func, libcst.Attribute) and callee not in self._symbols.functions:
            holder = self._value(func.value, at, given if at is scope else ())
            kind = names.ENTERED_RESULTS.get((holder.kind or "", func.attr.value))  # ``engine.begin()``: a connection
            if kind is not None or (func is context.func and self._type(func.value, at) is not None):
                return holder.of_kind(UNTOLD if kind is None else kind)
        return self._value(context, scope, given).taken_out()


@dataclass
class _Construction:
    """
    What runs when an object is made.

    ``runs`` holds each constructor of the project with what it is given. ``outside`` holds the calls of a constructor
    that is not found, with the scope of the call: those of kwik and of libraries, and generated ones. ``is_open`` tells
    that constructors not in ``runs`` may run too.
    """

    runs: list[tuple[RawFunction, Given]] = field(default_factory=list)
    outside: list[tuple[libcst.Call, Scope, Given]] = field(default_factory=list)
    is_open: bool = False


def _with_self(function: RawFunction, instance: Value) -> Given:
    name = function.scope.self_name
    return () if name is None or function.scope.receiver != "instance" else ((name, instance),)


def _factory_of(value: Value) -> Value | None:
    """Return the factory of a session that a function gives, None when it gives something else."""
    if value == NONE:
        return value  # nothing is known of what it gives yet
    if value.kind != names.SESSION:
        return None
    return Value(value.state, conditions=value.conditions, around=value.around).of_kind(names.SESSIONMAKER)


def _constant(node: libcst.CSTNode | None) -> int | str | None:
    """Return the number or string that an expression is, None for any other one."""
    found = node.evaluated_value if isinstance(node, libcst.Integer | libcst.SimpleString) else None
    return found if isinstance(found, int | str) else None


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
