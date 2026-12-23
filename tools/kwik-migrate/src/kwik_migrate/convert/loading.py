"""
What the calls in a function give, as far as they load objects of models.

A session gets objects and runs statements, a CRUD class does both with its ``select_options``, and functions of
SQLAlchemy make the statements and their loader options. Results and collections give what is in them. ``objects`` reads
everything else in a function.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from functools import partial, reduce
from typing import TYPE_CHECKING

import libcst
from libcst.matchers import Assign, Attribute, Call, Name, OneOf, Return, findall, matches

from kwik_migrate.convert import names
from kwik_migrate.convert.held_reads import as_assigned
from kwik_migrate.convert.inference import _string, _strings, argument, is_none
from kwik_migrate.convert.kept_rows import ENDS_TRANSACTION, READ_AT_ONCE, kept_by, options_given
from kwik_migrate.convert.loaded import (
    EARLIER,
    ITEMS,
    MADE_HERE,
    NAMES,
    NOTHING,
    UNDONE,
    UNSEEN,
    Cause,
    Entity,
    Fixed,
    Keeping,
    Loads,
    Many,
    Model,
    Option,
    Rows,
    State,
    Statement,
    Track,
    change,
    change_some,
    entities,
    fixed,
    iterate,
    keys_in,
    load,
    many,
    merged,
    objects_in,
    united,
    without_entities,
)
from kwik_migrate.convert.models import MODEL, SELECT_OPTIONS, SQLALCHEMY
from kwik_migrate.convert.scopes import Assigned, Received
from kwik_migrate.convert.session_calls import ASYNC_SESSION, shown
from kwik_migrate.convert.tables import parameter_given

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from kwik_migrate.convert.loaded import Key, Step, Value, Values
    from kwik_migrate.convert.objects import ObjectReader
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.session_calls import SessionCall

SELECT = "select"
WRITES = frozenset({"insert", "update", "delete"})
"""The statements that give objects only with ``returning``."""
WITHOUT_OBJECTS = frozenset({"text", "union", "union_all", "intersect", "except_"})
"""The functions that make a statement whose rows are no objects."""
ALIASED = "aliased"
KEEP_ROWS = frozenset(
    {
        *("where", "filter", "filter_by", "order_by", "group_by", "having", "limit", "offset", "distinct", "fetch"),
        *("join", "outerjoin", "join_from", "outerjoin_from", "select_from", "from_statement", "with_for_update"),
        *("execution_options", "correlate", "correlate_except", "prefix_with", "suffix_with", "with_hint", "slice"),
        *("params", "values", "on_conflict_do_update", "on_conflict_do_nothing", "add_cte"),
    }
)
"""The methods of a statement after which its rows have the same columns."""

UNDEFER = "undefer"
LOADERS = frozenset({"selectinload", "joinedload", "subqueryload", "contains_eager", "immediateload", UNDEFER})
NOT_LOADING = frozenset({"defaultload", "lazyload"})
"""Options for a relationship that do not load it."""
REFUSING = frozenset({"raiseload", "noload"})
"""Those after which reading it loads nothing either: it fails or is empty today, too."""
OTHER_OPTIONS = frozenset(
    {
        *("load_only", "defer", "undefer_group", "with_expression", "with_loader_criteria"),
        *("selectin_polymorphic", "Load"),
    }
)

SESSION_GETS = frozenset({"get", "get_one"})
RESULTS: dict[str, Callable[[Rows], Values]] = {
    **dict.fromkeys(("scalars", "stream_scalars"), lambda rows: many(rows.first)),
    **dict.fromkeys(("execute", "stream"), lambda rows: frozenset({rows})),
    "scalar": lambda rows: rows.first,
}
"""What the methods of a session that run a statement take from its rows."""
CREATE = "create"
READS_ALL = "model_validate"
"""The method of a schema of Pydantic that reads the attributes of the object that it is given."""
BY_KEY = SESSION_GETS | {"get_if_exist", "update"}
"""The methods of sessions and of CRUD classes that get one object by its primary key."""
KEY = "id"
"""The name of the primary key, by which the CRUD classes of kwik get an object."""
CRUD_ONE = frozenset({"get", "get_if_exist", CREATE, "create_if_not_exist", "update"})
CRUD_MANY = "get_multi"
SHARED = (
    "the `select_options` of `{}`, unless they have it, which the statement of `{}` has to apply: "
    "`.options(*self.select_options)`"
)

WITHOUT_LOADING = frozenset({"append", "add", "extend", "add_all", "remove"})
"""The methods of a relationship with ``lazy="dynamic"`` that send no query."""

SAME = frozenset({"unique", "yield_per", "tuples"})
ALL = frozenset({"all", "fetchall", "fetchmany", "copy"})
ONE = frozenset({"one", "one_or_none", "first", "fetchone", "pop"})
SCALAR = frozenset({"scalar", "scalar_one", "scalar_one_or_none"})
FILLS = frozenset({"append", "add", "insert", "extend"})
"""The methods that put something into a list or set."""
LISTS = frozenset({"list", "tuple", "set", "frozenset", "reversed", "iter"})
CHOOSERS = frozenset({"sorted", "min", "max"})
"""The functions that give a ``key`` each item."""
SAME_ITEMS = LISTS | {"sorted"}
COLUMNS = frozenset({"columns", "c", "column_attrs"})
"""What has the columns of a table or mapper, by their names."""

ON_CONNECTIONS = READ_AT_ONCE["AsyncConnection"] | {names.OPTIONS, "connect", "begin"}
"""The methods of engines and connections that run a statement, or give one with the same options."""

MAX_DEPTH = 3
"""How many functions and constants are followed from one to the other."""


@dataclass(frozen=True)
class NewObject:
    """
    An object of a class that ``maker`` has just made and flushed, and that ``function`` gets as a ``parameter``.

    ``name`` is what the object is called in ``maker``, empty when it has no name there.
    """

    function: str
    parameter: str
    maker: str
    name: str
    cls: str | None


class CallReader(ABC):
    """Reads the calls of one function; the expressions in them are for the class that derives from it."""

    def __init__(self, reader: ObjectReader, scope: Scope, depth: int, receiver: str | None = None) -> None:
        """
        Read a function of the project of ``reader``, or code of a module when ``scope`` is that of one.

        ``receiver`` is the class of the object that a method is called on.
        """
        self._reader = reader
        self._sessions = reader.sessions
        self._symbols = reader.symbols
        self._models = reader.models
        self._scope = scope
        self._depth = depth
        self._receiver = receiver
        function = reader.symbols.function_of.get(scope)
        self._runs_in_loop = function is not None and reader.sessions.runs_in_loop(function.name)
        self._state: State | None = State()
        """None where the function does not get."""
        self._begun: list[State] = []
        """What holds where a call begins a transaction, in which it may fail."""
        self._expired: dict[tuple[str, str], tuple[libcst.Call, str]] = {}
        """The relationships that were expired by their names, by that of the object: the call, and its class."""
        self._is_test = scope.module in reader.symbols.test_modules
        self.loads: set[tuple[str, frozenset[Key]]] = set()
        """The classes of what the function loads, also through others that it calls, with what tells which object."""
        self._loaded: dict[Cause, set[tuple[str, frozenset[Key]]]] = {}
        """The same of what a test loads after each expiration, which may be the objects that this one expired."""
        self._got_by: dict[Key, frozenset[Key]] = {}
        """What tells which object it was that a query gave a test; empty for one that may be any."""
        self._sources: dict[tuple[tuple[int, int], str], libcst.BaseExpression] = {}
        """What gives a test an object from elsewhere, by the place and the name that the object has."""
        self._keys_read: dict[libcst.Attribute, frozenset[Key]] = {}
        """What tells the object whose primary key a test has read at each place; empty for one that may be any."""
        self._deleted: set[str] = set()
        """The names that a test gives to a method ``delete``: an expiration leaves what is no longer in the session."""
        self._created: frozenset[Key] = frozenset()
        """What a CRUD class has created for the function, or a factory of kwik for a test: they flush it."""
        self.own: dict[Key, str] = {}
        """The objects that the function has made, with an empty text, or got as new ones, with their parameter."""
        self._notes_given = True
        """Whether what it gives to others is of interest, which it is where the function is read for itself."""
        self._named: dict[str, libcst.BaseExpression] = {}
        """What the loop goes over whose items a variable has."""
        fixtures = self._symbols.manifest.fixtures.values()
        self._factory_models = {spec.value_type for spec in fixtures if spec.loads is not None}
        """The classes of what the factories of kwik make for the tests."""

    @property
    def state(self) -> State:
        """What holds at this point; what comes after a ``return`` is not read."""
        return self._state or State()

    @property
    @abstractmethod
    def _is_in_loop(self) -> bool: ...

    @abstractmethod
    def value(self, node: libcst.BaseExpression) -> Values:
        """Read an expression, and return what it may give."""

    @abstractmethod
    def _attribute(self, node: libcst.Attribute, method: str | None = None) -> Values: ...

    @abstractmethod
    def _lambda(self, node: libcst.Lambda, first: Values = NOTHING) -> Values: ...

    @abstractmethod
    def _read_by_name(self, node: libcst.Call, objects: Sequence[Entity], names: set[str] | None) -> None: ...

    @abstractmethod
    def _read_all(self, node: libcst.Call, given: dict[libcst.CSTNode, Values]) -> None: ...

    @abstractmethod
    def _refuse(self, node: libcst.Call, option: str) -> None: ...

    @abstractmethod
    def _write(self, holder: libcst.Name, attribute: str | None, value: libcst.BaseExpression | None) -> None: ...

    # -- calls -------------------------------------------------------------------------------------------------

    def _call(self, node: libcst.Call) -> Values:
        func = node.func
        if self._is_test and isinstance(func, libcst.Attribute) and func.attr.value == "delete":
            self._deleted |= {name.value for arg in node.args for name in findall(arg.value, Name())}
        if (session := self._sessions.read(node)) is not None:
            return self._on_session(node, session)
        if (self.state.is_idle or self.state.fresh) and self._may_use_session(node):
            self.state.begin()
            self._begun.append(self.state.copy())
        if (connected := self._connection_call(node)) is not None:
            return connected
        if isinstance(func, libcst.Attribute):
            method = func.attr.value
            if (found := self._crud_call(node, func)) is not None:
                given = self._arguments(node)
                return self._given_back(node, given, has_own=False) or found
            is_attribute = isinstance(func.value, libcst.Attribute)
            holder = self._attribute(func.value, method) if is_attribute else self.value(func.value)
            if is_attribute and method in WITHOUT_LOADING:
                self._relate(node.args)
            if not all(isinstance(value, Model | Entity) for value in holder):
                given = self._arguments(node, iterate(holder))
                if method in FILLS and isinstance(func.value, libcst.Name):
                    self._fill(func.value.value, method, given)
                known = self._method(node, method, holder, given)
                return self._passed_on(given) if known is None else known
        return self._function_call(node, func)

    def _may_use_session(self, node: libcst.Call) -> bool:
        """
        Tell whether a call gets a session, or an object that has one, or is a method of such an object.

        That is enough, whatever the function does with it: ``self._note(title)`` counts for a service with a session.
        """
        symbols, func = self._symbols, node.func
        for one in (*([func.value] if isinstance(func, libcst.Attribute) else ()), *(arg.value for arg in node.args)):
            cls = self._type(one) or ""
            if cls in names.ASYNC_CLASSES or cls in names.ASYNC_CLASSES.values() or self._models.is_crud(cls):
                return True
            if symbols.origins.value(one, self._scope).kind == names.SESSION or symbols.origins.may_have_session(cls):
                return True
        return False

    def _on_session(self, node: libcst.Call, call: SessionCall) -> Values:
        """Return what the call of a method of a session gives."""
        self.value(node.func.value)  # type: ignore[attr-defined]
        given = self._arguments(node, skip_lambdas=call.method == names.RUN_SYNC)
        is_async = call.state == "async"
        found = self._session_call(node, call.method, given, is_async=is_async)
        if is_async:
            return found | self._use_connection(node, call.method, given)
        return change(found, lambda one: replace(one, on_access=True))

    def _connection_call(self, node: libcst.Call) -> Values | None:
        """
        Return what a method of an async engine or connection gives, as far as it has options for its statements.

        None for any other call.
        """
        method = node.func.attr.value if isinstance(node.func, libcst.Attribute) else ""
        owner = self._sessions.connected(node) if method in ON_CONNECTIONS else None
        if owner is None:
            return None
        holder, given = self.value(node.func.value), self._arguments(node)  # type: ignore[attr-defined]
        if method in READ_AT_ONCE.get(owner, ()):
            self._check_rows(node, given, holder)
            return NOTHING
        option = kept_by(node, self._scope, self._symbols) if method == names.OPTIONS else None
        return holder if option is None else frozenset({Keeping(option)})

    def _check_rows(self, node: libcst.Call, given: dict[libcst.CSTNode, Values], connection: Values) -> None:
        """Note a call that reads the rows of a statement at once, when an option has the server keep them."""
        statement = argument(node, 0, "statement")
        known = [one for one in (*given.get(statement, NOTHING), *connection) if isinstance(one, Statement | Keeping)]
        option = kept_by(options_given(node), self._scope, self._symbols)
        if option is None and known:
            option = max(one.kept_by for one in known)
        elif option is None and statement is not None:
            option = self._sessions.kept_by_callers(statement, self._scope)
        if option:
            self._refuse(node, option)

    def _function_call(self, node: libcst.Call, func: libcst.BaseExpression) -> Values:
        """Return what a function or class gives that is no method of a value which is followed."""
        name = self._symbols.resolve(func, self._scope) or ""
        if name.startswith("builtins."):
            return self._builtin(node, name.removeprefix("builtins."))
        is_run_sync = isinstance(func, libcst.Attribute) and func.attr.value == names.RUN_SYNC
        given = self._arguments(node, skip_lambdas=is_run_sync)
        if isinstance(func, libcst.Name) and (made := self._made_by_factory(node, func.value)):
            return made
        if name in self._symbols.functions:
            found = without_entities(self._reader.given_by(name, self._depth))
            self._note_loaded(self._reader.loaded_by(name, self._depth))
            return found or self._given_back(node, given) or self._passed_on(given)
        if name.startswith(SQLALCHEMY):
            found = self._sqlalchemy(node, name, given)
            return self._passed_on(given) if found is None else found
        for one in self._other_attribute(func, NOTHING) if isinstance(func, libcst.Attribute) else self.value(func):
            if isinstance(one, Model) and (one.cls is None or self._models.is_mapped(one.cls)):
                return frozenset({self._made(node, one.cls)})
        return self._given_back(node, given) or self._passed_on(given) or self._with_options(node, func)

    def _with_options(self, node: libcst.Call, func: libcst.BaseExpression) -> Values:
        """Return a statement of which nothing is known but the option that the call gives it."""
        is_set = isinstance(func, libcst.Attribute) and func.attr.value == names.OPTIONS
        option = kept_by(node, self._scope, self._symbols) if is_set else None
        return frozenset({Statement(None, UNSEEN, option)}) if option else NOTHING

    def _made_by_factory(self, node: libcst.Call, name: str) -> Values:
        """Return the object that a call gives when a test requests a factory of kwik under the name that is called."""
        spec, (_, bindings) = (
            self._symbols.manifest.fixtures.get(name),
            self._symbols.possible_bindings(name, self._scope),
        )
        if spec is None or spec.loads is None or not self._runs_in_loop:
            return NOTHING
        match bindings:
            case [Received(function=function)] if name in self._symbols.fixture_parameters(function):
                if self._symbols.fixtures_filling(function, name):
                    return NOTHING  # one of the project
                loads = Loads(frozenset(tuple((None, step) for step in path.split(".")) for path in spec.loads))
                [one] = entities(self._objects(frozenset({Model(spec.value_type)}), loads, node, None))
                # The CRUD classes that make it load the deferred columns as well.
                deferred = {f"{path}{column}" for path in ("", "roles.") for _, column in names.KWIK_DEFERRED}
                self._created |= {one.key}
                return frozenset({replace(one, held=one.held | deferred)})
        return NOTHING

    def _made(self, node: libcst.Call, cls: str | None) -> Entity:
        """Return the object that the call of a model makes."""
        self._relate(node.args)
        given = {arg.keyword.value: arg.value for arg in node.args if arg.keyword is not None}
        computed = frozenset(name for name, value in given.items() if self._models.is_sql(value, self._scope))
        loads = Loads(is_open=any(arg.star for arg in node.args))
        one = Entity(cls, self._at(node), loads, None, held=frozenset(given), stage="new", computed=computed)
        self._make_again(one.key)
        self.own.setdefault(one.key, "")
        return one

    def _make_again(self, key: Key) -> None:
        """Note that code makes an object with a key, which is another one than what it has made and written before."""
        state = self.state
        if key in state.saved | state.fresh:
            earlier = self._set_apart(key, EARLIER)
            state.saved, state.fresh = (state.saved - {key}) | earlier, state.fresh - {key}

    def _set_apart(self, key: Key, mark: str) -> set[Key]:
        """Give what the function has made another key, under every name, and return that."""
        found = self.state.set_apart(key, mark)
        self.own |= dict.fromkeys(found if key in self.own else (), "")
        return found

    def _relate(self, nodes: Iterable[libcst.CSTNode]) -> None:
        """Note that new objects in ``nodes`` get related to another one, which may fill a relationship of theirs."""
        named, values = {name.value for node in nodes for name in findall(node, Name())}, self.state.values
        if keys := set().union(*(keys_in(values.get(name, NOTHING)) for name in named)):
            for name in values:
                values[name] = change_some(values[name], keys, lambda one: replace(one, loads=UNSEEN))

    def _defined(self, node: libcst.Name | libcst.Attribute) -> Values:
        """Return what a definition of the project or an import gives."""
        name = self._symbols.resolve(node, self._scope)
        if name is None:
            return NOTHING
        if self._symbols.variable_bindings(name):
            return self._reader.constant(name, self._depth)
        return frozenset({Model(name)})

    def _other_attribute(self, node: libcst.Attribute, values: Values) -> Values:
        """Return what an attribute of anything but a loaded object gives: an entity of a row, a class, a constant."""
        name = node.attr.value
        rows = [value for value in values if isinstance(value, Fixed)]
        if rows:
            return frozenset(
                one
                for row in rows
                for item in row.items
                for one in item
                if isinstance(one, Entity) and (one.cls or "").rpartition(".")[2] == name
            )
        holder = self._type(node.value)
        if name in {MODEL, SELECT_OPTIONS} and self._models.is_crud(holder):
            given = Model(self._models.model_of(holder)) if name == MODEL else Option(self._select_options(holder))
            return frozenset({given})
        if found := self._defined(node):
            return found
        value = None if holder is None or self._depth >= MAX_DEPTH else self._models.value_of(holder, name)
        return NOTHING if value is None else self._reader.evaluate(*value, self._depth)

    def _arguments(
        self, node: libcst.Call, first: Values = NOTHING, *, skip_lambdas: bool = False
    ) -> dict[libcst.CSTNode, Values]:
        """Read the arguments of a call; a lambda comes last, and gets ``first``."""
        given = {arg.value: self.value(arg.value) for arg in node.args if not isinstance(arg.value, libcst.Lambda)}
        self._note_given_on(node, given)
        if isinstance(node.func, libcst.Attribute) and node.func.attr.value == READS_ALL:
            self._read_all(node, given)
        for arg in node.args if not skip_lambdas else ():
            if isinstance(arg.value, libcst.Lambda):
                given[arg.value] = self._lambda(arg.value, first)
        return given

    def _note_given_on(self, node: libcst.Call, given: dict[libcst.CSTNode, Values]) -> None:
        """Note the functions that get an object which this one has just made: no query loaded anything with it."""
        made = {
            arg: one
            for arg, values in given.items()
            for one in entities(values)
            if one.stage == "made" and not one.via and not one.on_access
        }
        tests = self._symbols.test_modules
        for function in self._run_by(node) if made and self._notes_given else ():
            for arg, one in made.items() if function.scope.module in tests or not self._is_test else ():
                if (parameter := parameter_given(function, node, arg, self._scope, self._symbols)) is not None:
                    # What is reported here is loaded by what the entry asks for.
                    held = one.held.union(name for keys, name in self.state.noted if one.key in keys)
                    maker, name = self._reader.maker or (self._scope.name, dotted(arg))  # type: ignore[arg-type]
                    given_on = NewObject(function.name, parameter, maker, name, one.cls)
                    self._reader.note_new(given_on, replace(one, held=held))

    def _run_by(self, node: libcst.Call) -> Iterator[RawFunction]:
        """Yield the functions that a call may run, or the constructor."""
        symbols = self._symbols
        yield from symbols.definitions_behind(node.func, self._scope)
        for cls in symbols.classes_named(node.func, self._scope):
            yield from symbols.definitions_of(symbols.find_method(cls, "__init__") or "")

    def _given_back(self, node: libcst.Call, given: dict[libcst.CSTNode, Values], *, has_own: bool = True) -> Values:
        """
        Return the objects that a function of the project gives, when one is new: made by it, or by this one before.

        What it did to an object of this one is so here too. Of any other that it may give only the class is known, as
        after every call. Without ``has_own``, what the function makes itself is known from elsewhere.
        """
        name, cls = self._function_behind(node.func)
        info = self._symbols.functions.get(name)
        if info is None or (self._sessions.runs_in_loop(name) and not self._runs_in_loop):
            return NOTHING
        new = self._new_among(node, given, self._symbols.raw_functions[info.scope])
        if not (new or has_own):
            return NOTHING
        back, at = self._reader.given_back(name, self._depth, new, cls), self._at(node)

        def here(one: Entity) -> Entity:
            parameter = back.own.get(one.key)
            if parameter is None or one.expired is not None:
                return Entity(one.cls, at, UNSEEN, stage="given", on_access=True)
            return replace(one, at=new[parameter].at if parameter else at)

        found = change(back.values, here)
        known = {one for one in objects_in(found) if one.stage != "given" and (has_own or one.at != at)}
        given_back = {one.key for one in known}
        for parameter, one in new.items():
            match [*back.left.get(parameter, ())]:
                case [Entity(expired=None) as other] if one.stage != "new" or one.key in given_back:
                    self.state.become(one, here(other))
        if not known:
            return NOTHING
        self._note_source(node)
        for key in {one.key for one in known if one.at == at}:
            self._make_again(key)
        self._own(given_back, {here(one).key for one in objects_in(back.values) if one.key in back.saved})
        added = {here(one) for one in objects_in(back.values) if one.key in back.added and one.key in back.own}
        if added:
            self.state.values[name := f"{ITEMS}{at}"] = frozenset(added)
            self.state.tracks[name] = Track(is_added=True)
        return found

    def _own(self, keys: set[Key], saved: set[Key]) -> None:
        """Note what the function has from another one, which has committed what is ``saved``: the last transaction."""
        for key in keys:
            self.own.setdefault(key, "")
        self.state.fresh |= keys & saved

    def _note_source(self, node: libcst.Call) -> None:
        """Note the call that gives a test an object which one place makes: an attribute may have that object too."""
        held = self._reader.held
        if self._is_test and held is not None and held.made_at(node, self._scope) is not None:
            self._sources[self._at(node), ""] = node

    def _new_among(
        self, node: libcst.Call, given: dict[libcst.CSTNode, Values], function: RawFunction
    ) -> dict[str, Entity]:
        """Return the objects made here that a call gives a function, by their parameter."""
        found: dict[str, Entity] = {}
        for arg, values in given.items():
            match [*values]:
                case [Entity(stage="new" | "made", via=(), expired=None, on_access=False) as one]:
                    if (parameter := parameter_given(function, node, arg, self._scope, self._symbols)) is not None:
                        found[parameter] = one
        return found

    def _function_behind(self, func: libcst.BaseExpression) -> tuple[str, str | None]:
        """Return the name of the function that is called, with the class of the object whose method it is."""
        symbols, name = self._symbols, self._symbols.resolve(func, self._scope) or ""
        if name in symbols.functions or not isinstance(func, libcst.Attribute):
            return name, None
        parent = symbols.super_class(func.value, self._scope)
        cls = self._type(func.value) if parent is None else self._receiver or parent
        return "" if cls is None else symbols.find_method(cls, func.attr.value, after=parent) or "", cls

    @staticmethod
    def _passed_on(given: dict[libcst.CSTNode, Values]) -> Values:
        """Return what a function that is not known gives: with a statement, another one, with at least its options."""
        loads = [value.loads for values in given.values() for value in values if isinstance(value, Statement)]
        return frozenset({Statement(None, reduce(Loads.__or__, loads, UNSEEN))}) if loads else NOTHING

    def _at(self, node: libcst.CSTNode) -> tuple[int, int]:
        span = self._symbols.span_of(self._scope.module, node)
        return (span.line, span.column)

    def _cause(self, node: libcst.Call, *, is_flush: bool = False) -> Cause:
        return Cause(node, shown(self._symbols.index.modules[self._scope.module], node), self._at(node)[0], is_flush)

    # Sessions.

    def _session_call(
        self, node: libcst.Call, method: str, given: dict[libcst.CSTNode, Values], *, is_async: bool
    ) -> Values:
        """Return what a method of a session gives; in a sync one, what an expiration or a flush removes loads again."""
        if method in SESSION_GETS:
            options = argument(node, None, "options")
            is_unpacked = any(arg.star for arg in node.args)
            loads = UNSEEN if options is None and is_unpacked else self._options([options], given)
            entity = argument(node, 0, "entity")
            return self._objects(self._model(entity, given), loads, node)
        match method:
            case _ if method in RESULTS:
                rows = self._rows(node, given.get(argument(node, 0, "statement"), NOTHING))
                return NOTHING.union(*map(RESULTS[method], rows))
            case "add" | "add_all":
                self._add(node)
            case "flush":
                self._flush(node, is_async=is_async)
            case "refresh":
                self._reload(node, given, is_refresh=True)
            case "expire" if is_async:
                self._reload(node, given, is_refresh=False)
            case "expire_all" if is_async:
                self._expire_all(node, lambda one: one.stage == "new")
        return NOTHING

    def _use_connection(self, node: libcst.Call, method: str, given: dict[libcst.CSTNode, Values]) -> Values:
        """Read what a method of an async session does in its transaction; return the connection for ``connection``."""
        session, state, values = dotted(node.func.value), self.state, self.state.values  # type: ignore[attr-defined]
        name = f"{session}.connection()"
        connection = values.get(name, NOTHING)
        if method in READ_AT_ONCE[ASYNC_SESSION]:
            self._check_rows(node, given, connection)
        if method == "commit":
            self._commit()
        elif method == "rollback":
            self._roll_back(node)
        elif method != "refresh" or not state.fresh:  # after a commit it reads what is written, and nothing fails
            state.begin()
        if method in ENDS_TRANSACTION:
            values.pop(name, None)
        if method != "connection":
            return NOTHING
        if (option := kept_by(options_given(node, 1), self._scope, self._symbols)) is not None:
            connection = frozenset({Keeping(option)})
        if session:
            values[name] = connection
        return connection

    def _model(self, node: libcst.BaseExpression | None, given: dict[libcst.CSTNode, Values]) -> Values:
        """Return the model that ``node`` loads: nothing for a column, and one that is not known for a variable."""
        if node is None:
            return frozenset({Model(None)})
        found = frozenset(value for value in given.get(node, NOTHING) if isinstance(value, Model))
        if found or not isinstance(node, libcst.Name | libcst.Attribute):
            return found
        if isinstance(node, libcst.Attribute):
            holder = self._symbols.resolve(node.value, self._scope)
            if holder is not None and self._models.is_mapped(holder):
                return NOTHING
        return frozenset({Model(None)})

    def _objects(self, models: Values, loads: Loads, node: libcst.Call, place: str | None = "") -> Values:
        """Return an object of each of some models."""
        at, is_created = self._at(node), isinstance(node.func, libcst.Attribute) and node.func.attr.value == CREATE
        if not is_created:
            key = self._key_of(node) if self._is_test else frozenset()
            if isinstance(node.func, libcst.Attribute):  # a factory makes a new one
                self._got_by[at, place, ()] = key
            classes = {model.cls for model in models if isinstance(model, Model) and model.cls is not None}
            self._note_loaded(classes, key)
        for (name, attribute), (_, cls) in [*self._expired.items()]:
            loading = [one for one in models if isinstance(one, Model) and self._reader.is_related(one.cls or "", cls)]
            is_eager = self._models.lazy(cls, attribute) is None
            is_loaded = is_eager or loads.cover(cls, attribute, self._reader.is_related)
            if loading and is_loaded and self._may_be(name, node):
                del self._expired[name, attribute]
        found = frozenset(
            Entity(model.cls, at, loads, None if model.is_alias else place)
            for model in models
            if isinstance(model, Model)
        )
        if is_created:
            self._created |= keys_in(found)
            for one in entities(found):
                self._make_again(one.key)
        return found

    def _may_be(self, name: str, node: libcst.Call) -> bool:
        """Tell whether a call may load the object of a name: it uses it, gives its value to it, or is returned."""
        raw = self._symbols.raw_functions.get(self._scope)
        if raw is None or name.partition(".")[0] in {one.value for one in findall(node, Name())}:
            return True
        for one in findall(raw.node.body, OneOf(Assign(), Return())):
            if one.value is not None and any(inner is node for inner in findall(one.value, Call())):
                return isinstance(one, libcst.Return) or name in {dotted(target.target) for target in one.targets}
        return False

    def _rows(self, node: libcst.Call, values: Values) -> Iterator[Rows]:
        """Yield what a session gives that runs each statement among some values: any other value may be one."""
        for statement in [one for one in values if isinstance(one, Statement)] or [Statement(None, UNSEEN)]:
            unknown = self._objects(frozenset({Model(None)}), statement.loads, node)
            items = statement.items
            yield Rows(items and tuple(self._objects(item, statement.loads, node) for item in items), unknown)

    def _flush(self, node: libcst.Call, *, is_async: bool) -> None:
        cause, state = self._cause(node, is_flush=True), self.state
        added = state.added()
        for name, track in state.tracks.items():
            is_new, is_added = state.is_new(name), track.is_added or not added.isdisjoint(state.keys(name))
            if is_new and not is_added:
                continue
            is_update = track.is_changed and not is_new
            classes = self._classes_under(name) if is_added or is_update else ()
            made = frozenset().union(*(self._models.made_by_database(cls, is_update=is_update) for cls in classes))
            if is_async:
                state.tracks[name] = track.flush(made, cause)
                state.forget(state.keys(name), made | track.computed)
        # An object has its row under every name, and in a list.
        written = partial(replace, stage="made", on_access=not is_async)
        state.values = {name: change_some(values, added, written) for name, values in state.values.items()}

    def _classes_under(self, name: str) -> set[str | None]:
        """
        Return the classes of the objects that a name may hold, None among them for one that is not known.

        An object of a class of the project that is no model has no row, as a service with ``self.session``.
        """
        if known := {one.cls for one in self.state.objects(name)}:
            return known
        cls = self._symbols.type_of(libcst.parse_expression(name), self._scope)
        return set() if cls in self._symbols.classes and not self._models.is_mapped(cls) else {cls}

    def _expire_all(self, node: libcst.Call, is_left: Callable[[Entity], bool]) -> None:
        """Remove the values of all objects of the session but those that are left as they are."""
        cause, state = self._cause(node), self.state
        self._loaded[cause] = set()
        left = {name for name in (*state.values, *state.tracks) if name.partition(".")[0] in self._deleted}
        for name in state.tracks:
            objects = state.objects(name)
            if not (objects and all(map(is_left, objects))) and name not in left:
                state.tracks[name] = Track(expired=cause)
        for name, values in state.values.items():
            if name not in left:
                state.values[name] = change(
                    values, lambda one: one if is_left(one) else replace(one, held=NAMES, expired=cause)
                )
        state.noted, state.expired = frozenset(), cause

    def _commit(self) -> None:
        """Note what the function has made and is written now: the next transaction does not undo that."""
        state, added = self.state, self.state.added()
        written = {
            one.key
            for values in state.values.values()
            for one in objects_in(values)
            # A refresh loads what is made here, and that is written before.
            if one.stage == "made" or one.key in (added if one.stage == "new" else self.own)
        }
        state.fresh, state.is_idle = self._created | written, True

    def _roll_back(self, node: libcst.Call) -> None:
        """
        Remove the values of all objects that were in the database before the transaction.

        What the transaction has added leaves the session, and is like a new one: it keeps its values, and loads
        nothing. In a test that is also what its fixtures give.

        Which statement of a ``try`` has failed is not known. One that comes after ``commit()`` may have, so a new
        object has an entry in the handler then, also when only the commit fails; so do the objects of a chunk that a
        loop writes at once and empties. There is no entry after ``commit()``, ``refresh(x)`` and ``rollback()`` in a
        row, or for what a function commits and does not give back.
        """
        state = self.state
        if state.is_idle:
            return

        def is_left(one: Entity) -> bool:
            is_own = one.stage in MADE_HERE or one.key in self._created or one.key in self.own
            return (is_own or (self._is_test and one.stage == "given")) and one.key not in state.saved

        def undone(one: Entity) -> Entity:
            is_mine = one.stage == "made" or one.key in self.own or one.key in self._created
            return replace(one, stage="new") if is_mine and is_left(one) else one

        for name, track in state.tracks.items():
            state.tracks[name] = replace(track, is_added=False)
        for name, values in state.values.items():
            state.values[name] = change_some(values, state.saved, lambda one: replace(one, stage="made"))
        self._expire_all(node, is_left)
        for name, values in state.values.items():
            state.values[name] = change(values, undone)
        if self._is_in_loop:  # the next round makes other ones
            for key in {*self._created, *(key for key, parameter in self.own.items() if not parameter)} - state.saved:
                self._set_apart(key, UNDONE)
        if self._is_test:
            state.expired = None
        state.fresh, state.is_idle = frozenset(), True

    def _key_of(self, node: libcst.Call) -> frozenset[Key]:
        """
        Return what tells which object a call gets by its primary key: the object with that ``id``, or a number or text.

        It is empty for any other key, as one that a test is given, and for any other call: these may get every object.
        A variable has the ``id`` that the object had where it was read, which is not read again here.
        """
        method = node.func.attr.value if isinstance(node.func, libcst.Attribute) else ""
        key = (argument(node, None, "entity_id") or argument(node, 1, "ident")) if method in BY_KEY else None
        if isinstance(key, libcst.Name):
            match [as_assigned(binding) for binding in self._scope.bindings.get(key.value, ())]:
                case [Assigned(value=libcst.Attribute() as read)]:
                    return self._keys_read.get(read, frozenset())
                case [Assigned(value=value)]:
                    key = value
        match key:
            case libcst.Attribute(value=holder, attr=libcst.Name(value=attribute)) if attribute == KEY:
                return self._identity(entities(self.value(holder)))
            case libcst.Integer() | libcst.SimpleString():
                return frozenset({repr(key.evaluated_value)})
        return frozenset()

    def _note_key(self, node: libcst.Attribute, objects: Sequence[Entity]) -> None:
        """Note which objects a test reads the primary key of; in a loop, the same code may read that of several."""
        before, found = self._keys_read.get(node), self._identity(objects)
        self._keys_read[node] = found if before is None else before | found if before and found else frozenset()

    def _identity(self, objects: Iterable[Entity]) -> frozenset[Key]:
        """
        Return what tells some objects in a test from all others, whatever names these have: empty when one may be any.

        That is the place which makes an object, in the test or in what gives it, or the number or text that is its key.
        """
        found = [self._identity_of(one) for one in objects]
        return frozenset().union(*found) if all(found) else frozenset()

    def _identity_of(self, one: Entity) -> frozenset[Key]:
        if one.key in self._got_by:
            return self._got_by[one.key]
        name, *indexes = (one.place or "").split("[")
        source, held = self._sources.get((one.at, name)), self._reader.held
        if source is not None and held is not None and not one.via:
            made = held.made_at(source, self._scope, tuple(int(index.removesuffix("]")) for index in indexes))
            return frozenset() if made is None else frozenset({made})
        return frozenset() if one.via or one.stage == "given" else frozenset({((self._scope.name, *one.at),)})

    def _note_loaded(self, classes: set[str], key: frozenset[Key] = frozenset()) -> None:
        found = {(cls, key) for cls in classes}
        self.loads |= found
        for loaded in self._loaded.values() if self._is_test else ():
            loaded.update(found)

    def _may_have_loaded(self, cause: Cause, cls: str | None, attribute: str, objects: Iterable[Entity]) -> bool:
        """
        Tell whether a test got an object of a class since an expiration, which has an attribute with a value then.

        It may be the same as one of some ``objects``, which the session loads again, unless both are made in sight, in
        two places, or their keys are two numbers; a relationship takes a loader option for that.
        """
        loaded = self._loaded.get(cause, ()) if cls is not None and self._models.lazy(cls, attribute) is None else ()
        keys = [key for one, key in loaded if self._reader.is_related(one, cls or "")]
        own = self._identity(objects) if keys and all(keys) else frozenset()

        def is_other(key: frozenset[Key]) -> bool:
            is_known = any(isinstance(one, str) == isinstance(other, str) for one in key for other in own)
            return is_known and not any(_ends_alike(one, other) for one in key for other in own)

        return not all(map(is_other, keys))

    def _reload(self, node: libcst.Call, given: dict[libcst.CSTNode, Values], *, is_refresh: bool) -> None:
        """Read ``refresh(x)`` or ``expire(x)``, of some attributes or of all."""
        holder, attributes = argument(node, 0, "instance"), argument(node, 1, "attribute_names")
        names, state, cause = _strings(attributes), self.state, self._cause(node)
        if not is_refresh:
            self._loaded[cause] = set()
        name, objects = dotted(holder), given.get(holder, NOTHING)
        keys = {one.key for one in entities(objects)}
        if is_refresh and names is not None:
            for other, values in state.values.items():
                # Another name may stand for the object, or for another one that the same place gives.
                before = NOTHING if f"{name}.".startswith(f"{other}.") else values
                if not other.startswith(ITEMS):
                    state.values[other] = united(before | load(values, keys, names))
        if not name:
            return
        self._note_expired(node, name, names, is_all=attributes is None or names is None, is_refresh=is_refresh)
        # Names that are not in sight may be those of relationships.
        loads = Loads(is_open=attributes is not None)

        def changed(one: Entity) -> Entity:
            if names is not None:
                return replace(one, held=one.held.union(names) if is_refresh else one.held.difference(names))
            expired, stage = None if is_refresh else cause, "given" if one.stage == "given" else "loaded"
            return replace(one, loads=one.loads | loads, held=NAMES, expired=expired, stage=stage)

        # An object that the function is given is the same one under every name.
        is_named = all(one.stage == "given" and one.place and not one.via for one in entities(objects))
        for other in {name, *(other for other in state.values if is_named and state.keys(other) == keys)}:
            state.forget(state.keys(other), names)
            state.change(other, changed)
            track = state.tracks.get(other, Track())
            state.tracks[other] = track.refresh(names) if is_refresh else track.expire(names, cause)

    def _note_expired(
        self, node: libcst.Call, name: str, attributes: list[str] | None, *, is_all: bool, is_refresh: bool
    ) -> None:
        """Note the relationships that ``expire(name, attributes)`` removes, and those that ``refresh`` loads again."""
        if is_refresh:
            loaded = {(name, attribute) for attribute in attributes or ()}
            left = self._expired.items()
            self._expired = {one: how for one, how in left if one not in loaded and not (is_all and one[0] == name)}
            return
        for attribute in attributes or ():
            for cls in self._classes_under(name):
                if cls is not None and self._models.target(cls, attribute) is not None:
                    self._expired[name, attribute] = node, cls

    def _add(self, node: libcst.Call) -> None:
        given, state = argument(node, 0, "instance", "instances"), self.state
        is_many = isinstance(given, libcst.List | libcst.Tuple | libcst.Set)
        for one in [element.value for element in given.elements] if is_many else [given]:
            if isinstance(one, libcst.Name) and all(item.stage != "loaded" for item in state.objects(one.value)):
                state.tracks[one.value] = replace(state.tracks.get(one.value, Track()), is_added=True)

    # CRUD classes.

    def _type(self, node: libcst.BaseExpression) -> str | None:
        """Return the class of an expression: that of ``self`` is the one that the method is called on."""
        is_self = self._receiver is not None and isinstance(node, libcst.Name) and node.value == self._scope.self_name
        return self._receiver if is_self else self._symbols.type_of(node, self._scope)

    def _crud_call(self, node: libcst.Call, func: libcst.Attribute) -> Values | None:
        """Return what a method of a CRUD class gives, None when that is nothing of interest, and for any other call."""
        method, symbols = func.attr.value, self._symbols
        parent = symbols.super_class(func.value, self._scope)
        cls = self._type(func.value) if parent is None else self._receiver or parent
        if not self._models.is_crud(cls):
            return None
        target = symbols.find_method(cls, method, after=parent) or ""
        is_own, is_of_kwik = target in symbols.functions, target.startswith("kwik.")
        if not self._runs_in_loop and (not is_own or self._sessions.runs_in_loop(target)):
            return NOTHING  # the call of a coroutine in sync code, which has an entry of its own
        if is_own:
            return self._method_call(node, target, cls) or None
        parameter = names.CRUD_GIVES_BACK.get(method) if is_of_kwik else None
        kept = None if parameter is None else argument(node, 0, parameter)
        if not (kept or method in {*CRUD_ONE, CRUD_MANY} or (is_of_kwik and method in names.CRUD_READS)):
            return None
        # Where it is not that of kwik, a base that is not known may have a method of that name.
        loads = self._select_options(cls) if is_of_kwik else UNSEEN
        model, place = names.CRUD_READS.get(method), None
        if method in names.CRUD_READS:
            loads = Loads(is_open=loads != Loads() and model is None)
        elif cls in symbols.classes:
            place = f"the `{SELECT_OPTIONS}` of `{cls.rpartition('.')[2]}`"
        models = frozenset({Model(model or self._models.model_of(cls))})
        one = self.value(kept) if kept else self._objects(models, loads, node, place)
        if not names.CRUD_MODELS.keys().isdisjoint(symbols.mro(cls)):  # these load the deferred columns as well
            one = change(one, lambda one: replace(one, held=one.held.union(name for _, name in names.KWIK_DEFERRED)))
        if method == CRUD_MANY:
            return fixed((NOTHING, many(one)))
        return one if model is None else many(one)

    def _method_call(self, node: libcst.Call, method: str, cls: str) -> Values:
        """
        Return what a method of the project gives when it is called on a CRUD object of ``cls``.

        Where its code does not say the class of an object, its annotation does, or else the model of ``cls``: also when
        that is a class of the annotated one, which may be the bound of a type parameter.
        """
        info, at, place = self._symbols.functions[method], self._at(node), f"the statement of `{method}`"
        declared, model = self._models.declared(info), self._models.model_of(cls)
        # A statement of a base for several models cannot name one of them in its options.
        is_shared = self._models.model_of(method.rpartition(".")[0]) != model
        shared = SHARED.format(cls.rpartition(".")[2], method)
        if declared is not None and (model is None or not self._symbols.is_subclass(model, declared.cls or "")):
            model = declared.cls
        made = self._reader.given_by(method, self._depth, cls)
        self._note_loaded(self._reader.loaded_by(method, self._depth))
        given = frozenset(value for value in made if not isinstance(value, Model))
        parameters = {info.local_types.get(parameter.name) for parameter in info.parameters}
        if not given and declared is not None and declared.cls not in parameters:
            one = self._objects(frozenset({Model(model)}), UNSEEN, node)
            given = many(one) if declared.is_many else one

        # What the method has expired is so since the call, for who reads it here.
        cause = self._cause(node)
        self._loaded[cause] = set()

        def called(one: Entity) -> Entity:
            cls = one.cls if one.cls or one.via else model
            root = one.via[0].partition(".")[0] if one.via else (cls or "").rpartition(".")[2]
            where = shared if is_shared and root == (model or "").rpartition(".")[2] else place
            expired = None if one.expired is None else cause
            back = None if one.back is None else (one.back[0], called(one.back[1]))
            place_ = where if one.place == "" else one.place
            found = replace(one, cls=cls, at=at, place=place_, expired=expired, back=back)
            if found.stage not in MADE_HERE:
                self._got_by[found.key] = frozenset()  # what the method gets may be any
            return found

        return change(given, called)

    def _select_options(self, cls: str) -> Loads:
        value = self._models.value_of(cls, SELECT_OPTIONS)
        if value is not None and self._depth < MAX_DEPTH:
            return merged(self._reader.evaluate(*value, self._depth))
        return UNSEEN if self._symbols.attribute_bindings(cls, SELECT_OPTIONS) else Loads()

    # SQLAlchemy.

    def _sqlalchemy(self, node: libcst.Call, name: str, given: dict[libcst.CSTNode, Values]) -> Values | None:
        """Return what a function of SQLAlchemy gives: a statement, a loader option, or None for any other."""
        last = name.rpartition(".")[2]
        if last == SELECT:
            if any(arg.star for arg in node.args):
                return frozenset({Statement(None)})
            return frozenset({Statement(tuple(self._model(arg.value, given) for arg in node.args))})
        if last == ALIASED:
            return frozenset(Model(one.cls, is_alias=True) for one in self._model(argument(node, 0, "element"), given))
        if last in WRITES | WITHOUT_OBJECTS:
            return frozenset({Statement(())})
        if last in LOADERS | NOT_LOADING | REFUSING | OTHER_OPTIONS:
            return self._loader(node, last, Loads(), ())
        return None

    def _loader(self, node: libcst.Call, option: str, before: Loads, prefix: tuple[Step, ...]) -> Values:
        """Return the options after ``option(...)``, which stands on its own or follows those for ``prefix``."""
        if option == "undefer_group":
            groups = {_string(arg.value) for arg in node.args}
            deferred = self._models.deferred.items()
            columns = {column for column, group in deferred if not groups.isdisjoint({None, group})}
            return frozenset({Option(before | Loads(frozenset((*prefix, column) for column in columns)), prefix)})
        if option == "load_only":  # each argument is a column of the same object
            steps = {self._step(arg.value) for arg in node.args if arg.keyword is None}
            paths = frozenset((*prefix, step) for step in steps if step is not None)
            return frozenset({Option(before | Loads(paths, is_open=None in steps), prefix)})
        if option not in LOADERS | NOT_LOADING | REFUSING:
            return frozenset({Option(before, prefix)})
        loads, path = before, prefix
        for arg in node.args:
            if arg.keyword is not None:
                continue
            if isinstance(arg.value, libcst.SimpleString):
                loads |= Loads(has_all=option not in NOT_LOADING and option != UNDEFER, is_open=option == UNDEFER)
                return frozenset({Option(loads, path)})
            step = self._step(arg.value)
            if step is None:
                return frozenset({Option(replace(loads, is_open=True), path)})
            path = (*path, step)
        if option not in NOT_LOADING:
            loads |= Loads(frozenset({path}))
        return frozenset({Option(loads, path)})

    def _step(self, node: libcst.BaseExpression) -> Step | None:
        """Return the attribute that a loader option is given: ``Book.shelf``, also with ``and_`` or ``of_type``."""
        while isinstance(node, libcst.Call) and isinstance(node.func, libcst.Attribute):
            node = node.func.value
        if not isinstance(node, libcst.Attribute):
            return None
        models = [value.cls for value in self.value(node.value) if isinstance(value, Model)]
        return (models[0] if len(models) == 1 else None, node.attr.value)

    def _options(self, nodes: Iterable[libcst.BaseExpression | None], given: dict[libcst.CSTNode, Values]) -> Loads:
        """Return what the loader options in some arguments load together."""
        loads = Loads()
        for node in nodes:
            if node is not None and not is_none(node):
                loads |= merged(given.get(node, NOTHING))
        return loads

    # Methods of what is followed.

    def _method(  # noqa: C901
        self, node: libcst.Call, method: str, holder: Values, given: dict[libcst.CSTNode, Values]
    ) -> Values | None:
        """Return what a method of a statement, an option, a result or a collection gives; None for any other."""
        found: set[Value] = set()
        for value in holder:
            match value:
                case Statement():
                    after = self._statement_method(node, method, value, given)
                    if after is None:
                        return None
                    found.add(after)
                case Option(loads=loads, path=path):
                    if method == "options":
                        inner = [merged(values) for values in given.values()]
                        for one in inner:
                            loads |= one.after(path)
                        found.add(Option(loads, path))
                    else:
                        found |= self._loader(node, method, loads, path)
                case Rows():
                    found |= _of_rows(value, method)
                case Many(items=items):
                    if method in ALL | SAME:
                        found.add(value)
                    elif method in ONE:
                        found |= items
        return frozenset(found)

    def _statement_method(
        self, node: libcst.Call, method: str, statement: Statement, given: dict[libcst.CSTNode, Values]
    ) -> Statement | None:
        if method == "options":
            return replace(statement, loads=statement.loads | self._options([arg.value for arg in node.args], given))
        if method == names.OPTIONS and (option := kept_by(node, self._scope, self._symbols)) is not None:
            return replace(statement, kept_by=option)
        if method in KEEP_ROWS:
            return statement
        if method in {"add_columns", "with_only_columns", "returning"}:
            added = tuple(self._model(arg.value, given) for arg in node.args if arg.keyword is None)
            before = statement.items if method == "add_columns" else ()
            is_known = before is not None and not any(arg.star for arg in node.args)
            return replace(statement, items=(*(before or ()), *added) if is_known else None)
        return None

    def _fill(self, name: str, method: str, given: dict[libcst.CSTNode, Values]) -> None:
        """Put what ``append`` and the like are given into a list that is followed under a name."""
        *_, added = (NOTHING, *given.values())
        # What is not known may be a loader option.
        added = (iterate(added) if method == "extend" else added) or frozenset({Option(UNSEEN)})
        lists = [frozenset({one}) for one in self.state.values.get(name, NOTHING) if isinstance(one, Many | Fixed)]
        self.state.values[name] = united(NOTHING.union(*(many(iterate(one) | added) for one in lists)))

    # Functions of Python.

    def _builtin(self, node: libcst.Call, name: str) -> Values:
        if name in CHOOSERS:
            values = [self.value(arg.value) for arg in node.args if arg.keyword is None]
            source = iterate(values[0]) if len(values) == 1 else NOTHING.union(*values)
            self._arguments(node, source)
            return many(source) if name == "sorted" else source
        values = list(self._arguments(node).values())
        first = values[0] if values else NOTHING
        if name in LISTS:
            return many(iterate(first)) if values else fixed(())
        if name == "next":
            return iterate(first) | NOTHING.union(*values[1:])
        if name == "enumerate":
            return many(fixed((NOTHING, iterate(first))))
        if name == "setattr" and node.args and isinstance(node.args[0].value, libcst.Name):
            named, value = argument(node, 1), argument(node, 2)
            self._write(node.args[0].value, None if named is None else _string(named), value)
        # What has a ``name`` is a column, or a member of an enumeration.
        is_open = name in {"hasattr", "getattr"} and not matches(argument(node, 1), Attribute(attr=Name("name")))
        if is_open and _string(argument(node, 1)) is None:
            self._read_by_name(node, entities(first), self._names_for(argument(node, 1)))
        return NOTHING

    def _names_for(self, node: libcst.BaseExpression | None) -> set[str] | None:
        """Return the names that a variable may be, where a loop goes over them or it has one: None if not in sight."""
        if not isinstance(node, libcst.Name):
            return None
        if (items := self._named.get(node.value)) is not None:
            return self._strings_in(items, self._scope)
        match self._symbols.possible_bindings(node.value, self._scope):
            case _, [Assigned(value=libcst.SimpleString() as value)]:
                return {str(value.evaluated_value)}
        return None

    def _strings_in(self, node: libcst.BaseExpression, scope: Scope, depth: int = 0) -> set[str] | None:
        """Return the strings in a collection that is written out, there or in the value of a variable."""
        match node:
            case libcst.Tuple(elements=elements) | libcst.List(elements=elements) | libcst.Set(elements=elements):
                texts = [_string(element.value) for element in elements]
                return None if None in texts else {text for text in texts if text is not None}
            case libcst.Call(func=libcst.Attribute(value=libcst.Attribute(attr=held), attr=libcst.Name(value="keys"))):
                return set() if held.value in COLUMNS else None
            case libcst.Call(func=libcst.Name(value=name), args=[libcst.Arg(value=inner)]) if name in SAME_ITEMS:
                return self._strings_in(inner, scope, depth)
            case libcst.Name(value=name) if depth < MAX_DEPTH and not self._is_filled(name):
                bindings = self._symbols.variable_bindings(self._symbols.resolve(node, scope))
                match bindings or self._symbols.possible_bindings(name, scope)[1]:
                    case [Assigned(value=value, scope=at)] if value is not None:
                        return self._strings_in(value, at, depth + 1)
        return None

    def _is_filled(self, name: str) -> bool:
        """Tell whether the function puts something into a collection that it has under a name."""
        raw = self._symbols.raw_functions.get(self._scope)
        fills = Attribute(value=Name(name), attr=OneOf(*map(Name, sorted(FILLS))))
        return raw is not None and bool(findall(raw.node.body, fills))


def dotted(node: libcst.BaseExpression | None) -> str:
    """Return the name that an expression is, as ``ctx.user``, empty for any other."""
    match node:
        case libcst.Name(value=name):
            return name
        case libcst.Attribute(value=holder, attr=libcst.Name(value=attribute)) if name := dotted(holder):
            return f"{name}.{attribute}"
    return ""


def _ends_alike(one: Key, other: Key) -> bool:
    """Tell whether two keys may be of one object: a place is without its call where an attribute has the object."""
    if isinstance(one, str) or isinstance(other, str):
        return one == other
    size = min(len(one), len(other))
    return one[-size:] == other[-size:]


def _of_rows(rows: Rows, method: str) -> Values:
    """Return what a method of a result gives."""
    if method in SAME:
        return frozenset({rows})
    if method == "scalars":
        return many(rows.first)
    if method in ALL:
        return many(rows.row)
    if method in ONE:
        return rows.row
    return rows.first if method in SCALAR else NOTHING
