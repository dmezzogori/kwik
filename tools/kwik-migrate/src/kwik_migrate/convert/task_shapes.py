"""
The shape of the tasks of Celery that are split, and why another one is not.

A plain task makes an engine and a session, uses them in one scope, and has no other use of them::

    engine = create_engine(make_settings())
    try:
        s = create_session(engine)
        with session_scope(session=s, commit=True) as session:
            ...
    finally:
        engine.dispose()

``async with runner.transaction(commit=True) as session`` does the same as all of it but the body of the ``with``, which
stays. The ``try`` may be missing, or have handlers; the calls may be written inside each other; and other code may
stand before, between and after them. What the scope needs has to be made whenever the scope is entered, so none of it
is in a loop or a branch.

The settings may be in a variable of the task, which is assigned once. The runner makes its engine where the scope is
entered, so up to there the task may only read attributes of it.

The body then runs in an event loop. Where a function or lambda of the task uses its session, something has to await
it, so it may only be called by its name: given to a thread, it would lose what it writes without an error. The same
goes for a method of the session or of an object that has it. The session itself, such an object, or the engine of the
session may not be in a list, and only what is of the project, of kwik or of SQLAlchemy may be given it: a function, an
object that keeps it, or the method of an object that has it. An object made with data of such a one, as in
``Out(name=notes.names[0])`` for ``notes = Notes(db)``, counts as one that has the session too, and may be refused
without need: what the attributes of a dataclass get is not always known. Two things are not looked for:

- What a function of the project does with the session that it is given, such as starting a thread, or returning a list
  that has it.
- An ``except Exception`` around the scope that is there for the soft time limit as well. The runner cancels the
  coroutine then, and ``Exception`` does not catch that, so what the handler does is left out; the ``finally`` runs. The
  same goes for a handler that names the limit in a function that the task calls. One in the task itself is refused.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field
from typing import TYPE_CHECKING, NoReturn, override

import libcst
import libcst.matchers as m
from libcst.metadata import ExpressionContext, ExpressionContextProvider, ParentNodeProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.inference import PROPERTIES, argument, without_subscript
from kwik_migrate.convert.mentions import NameReader
from kwik_migrate.convert.resolve import Resolved, method_of, resolve_call
from kwik_migrate.convert.roots import has_foreign_base
from kwik_migrate.convert.runners import values_behind
from kwik_migrate.convert.scopes import Assigned
from kwik_migrate.convert.uses import CallSite
from kwik_migrate.convert.values import Site as FactorySite
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo, SymbolIndex
    from kwik_migrate.convert.values import Value

CREATE_ENGINE = "kwik.database.create_engine"
CREATE_SESSION = "kwik.database.create_session"
MAKERS = names.FACTORY_RESULTS.keys() | names.SESSION_CONTEXTS.keys()
"""What makes an engine or a session of kwik, or enters one."""
PARTS = (libcst.Arg, libcst.IfExp, libcst.BooleanOperation, libcst.NamedExpr)
"""What gives the value of an expression in it."""
LINK = m.Attribute(attr=m.Name(m.MatchIfTrue(names.LINKS.__contains__)))
"""Gives the engine of a session, or is called for it."""
SCOPE_ARGUMENTS = frozenset({"session", "commit"})
LOOK_AT = frozenset(f"builtins.{name}" for name in ("bool", "id", "isinstance", "len", "print", "repr", "str", "type"))
"""What only asks an object about itself: it neither keeps it nor gives it back."""
RAISES = m.SimpleStatementLine(body=[m.ZeroOrMore(), m.Raise()])

TRANSACTION = "`runner.transaction(...)`, with the same `commit`, and `commit=False` where the scope has none"
BY_HAND = (
    f"move its body to an `async def` that takes its session from {TRANSACTION}, and start it with `runner.run(...)` in"
    " the task"
)
BOUND = "is a bound task: what its body needs of `self` has to be passed on by hand"
BOUND_FIX = (
    "move its body to an `async def` that gets what it needs of `self` as arguments and its session from"
    f" {TRANSACTION}, and start it with `runner.run(...)` in the task"
)
OWN_LOOP = "starts an event loop itself, with `{}`"
OWN_LOOP_FIX = (
    "start the coroutine with `runner.run(function, ...)`, which gives it an engine for its event loop, and take the"
    f" session in it from {TRANSACTION}"
)
TIME_LIMIT = (
    "is not split: it names `SoftTimeLimitExceeded`, which its body would not see: the runner cancels the coroutine,"
    " and raises the exception itself"
)
TIME_LIMIT_FIX = (
    "take the handler out, convert again, and catch the exception in the task, around `runner.run(...)`, where the"
    " transaction has been rolled back"
)
UNUSUAL = (
    "is not split: it is not a function at the top of its module, is a generator, is defined more than once, gives its"
    " session to something else than a variable, or starts the runner itself"
)
UNUSUAL_FIX = f"{BY_HAND}; what it gives to the runner now is awaited in the `async def`"
NO_SCOPE = "is not split: it leads to a coroutine, and has no `with session_scope(...)` of its own"
MORE = "is not split: it makes more than one engine or session"
IN_BRANCH = "is not split: its `session_scope` is not in a `with` that it always runs once, but in a loop or a branch"
NOT_MADE = "is not split: it does not make its {} itself, with `{}` on a line of its own before the `session_scope`"
OPTIONS = "is not split: it calls `{}` with other arguments than the runner"
ENGINE_USED = "is not split: it uses its engine for more than its session and `engine.dispose()` on a line of its own"
SESSION_USED = "is not split: it uses its session outside the `session_scope`, or under two names"
REBOUND = "is not split: it binds the name of its session, `{}`, to something else as well"
IN_THREAD = "is not split: it gives its session to a thread, or a function that uses it, and nothing can await there"
IN_THREAD_FIX = (
    "give the thread plain data, or a function of the module that calls `runner.run(...)` with a transaction of its"
    " own, and convert again"
)
GIVEN_AWAY = (
    "is not split: it passes on a function or method that uses its session, or the session itself or its engine, in a"
    " list, to an attribute or item, or to a function, method or constructor that is not found in the project,"
    " kwik or SQLAlchemy, and nothing awaits what is called there"
)
GIVEN_AWAY_FIX = (
    "call the function by its name in the task, as in `[load(n) for n in rows]` for `map(load, rows)`, or"
    " `[load(db, n) for n in rows]` for `map(partial(load, db), rows)` and `pool.map(load, repeat(db), rows)`; annotate"
    " the object whose method uses the session, as in `book: Book = db.get(Book, 1)`; then convert again. Where a"
    f" library needs the session, split the task by hand: {BY_HAND}, and give the library the sync session, as in"
    " `await session.run_sync(lambda sync: read_sql(query, sync.connection()))`"
)


@dataclass(frozen=True)
class Plain:
    """A task that is split."""

    body: str
    """The name of the coroutine function that its body moves to, in the same module."""
    scope: CallSite
    """The call of ``session_scope``, in the place of which the transaction of the runner is entered."""
    session: str | None
    """The name of the session in the body; None when it has none."""
    dropped: tuple[CallSite, ...]
    """The statements that make the engine and the session and close them: the runner does that."""
    settings: libcst.BaseExpression | None = field(repr=False, compare=False)
    """What its engine is made with; None when the task may have changed it."""


@dataclass(frozen=True)
class Problem:
    """Why a task that reaches a coroutine is not split, with the code of its entry and the place it is given for."""

    code: str
    site: CallSite
    reason: str
    fix: str = BY_HAND


def read_task(
    info: FunctionInfo, symbols: SymbolIndex, followed: Collection[libcst.CSTNode] = frozenset()
) -> Plain | Problem:
    """
    Return the shape of a task that is plain, or what is different in another one.

    ``followed`` has calls of which it is known what they run, although their own code does not name it.
    """
    try:
        return _Reader(info, symbols, followed).read()
    except _NotPlainError as error:
        return error.problem


def site_of(node: libcst.CSTNode, module: str, symbols: SymbolIndex) -> CallSite:
    """Return the place of a node of an indexed module."""
    return CallSite(module, *astuple(symbols.span_of(module, node)))


class _NotPlainError(Exception):
    """Ends the reading of a task that is not plain."""

    def __init__(self, problem: Problem) -> None:
        super().__init__(problem.reason)
        self.problem = problem


@dataclass(frozen=True, eq=False)
class _Made:
    """What gives an engine, a session or the settings, with the statement and the variable when it has them."""

    value: libcst.BaseExpression | None
    line: libcst.SimpleStatementLine | None = None
    name: str | None = None


class _Reader:
    """Reads one task."""

    def __init__(self, info: FunctionInfo, symbols: SymbolIndex, followed: Collection[libcst.CSTNode]) -> None:
        self._info, self._symbols, self._followed = info, symbols, followed
        self._code = CallGraph.build(symbols).code
        self._calls = [site for site in self._code.calls if self._is_own(site)]
        self._called = {
            site.node: symbols.resolve(without_subscript(site.node.func), site.scope) or "" for site in self._calls
        }
        """What each call in the task and in its functions calls, empty when that is not known."""
        self._before: list[libcst.BaseStatement] = []
        """The statements that run before the scope is entered, whenever it is."""
        self._after: list[libcst.BaseStatement] = []
        """Those that run after it is left, or in the ``finally`` of a ``try`` around it."""
        self._raising: list[libcst.BaseStatement] = []
        """Those in the handlers around it that raise in the end."""
        self._parents = symbols.index.modules[info.module].wrapper.resolve(ParentNodeProvider)

    def _fail(
        self, node: libcst.CSTNode, reason: str, *details: str, code: str = "CV042", fix: str = BY_HAND
    ) -> NoReturn:
        raise _NotPlainError(Problem(code, self._at(node), reason.format(*details), fix))

    def read(self) -> Plain:
        """Return the shape of the task."""
        self._check_kind()
        scope = self._find_scope()
        statement = self._place(scope)
        given = {None if arg.keyword is None else arg.keyword.value for arg in scope.args}
        value = argument(scope, None, "session")
        if value is None or not given <= SCOPE_ARGUMENTS:
            self._fail(scope, OPTIONS, "session_scope")
        session = self._made(value, "session", CREATE_SESSION)
        value = self._only_argument(session.value, "engine")
        engine = self._made(value, "engine", CREATE_ENGINE)
        settings = self._settings(self._only_argument(engine.value, "settings"), scope)
        for node, called in self._called.items():
            if called in MAKERS and node not in {scope, session.value, engine.value}:
                self._fail(node, MORE)
            if called in names.RUNNER_CALLS:
                self._fail(node, UNUSUAL, fix=UNUSUAL_FIX)
        place = next(place for place, item in enumerate(statement.items) if item.item is scope)
        item, later = statement.items[place], statement.items[place + 1 :]
        name = self._session_name(item, session.name)
        variables = {session.name, name}
        ends = {(engine.name, "dispose"), *((variable, "close") for variable in variables)}
        closing = [line for line in (*self._after, *self._raising) if _calls_alone(line) in ends]
        # The scope has rolled back before.
        closing += [line for line in self._raising if _calls_alone(line) in {(one, "rollback") for one in variables}]
        dropped = [line for line in (settings.line, engine.line, session.line, *closing) if line is not None]
        allowed = names_in(*dropped, item)
        allowed |= {node: None for node in names_in(statement.body, *later) if node.value == name}
        self._check_names({engine.name: ENGINE_USED} | dict.fromkeys(variables, SESSION_USED), name, allowed)
        self._check_functions({one for one in (engine.name, *variables) if one is not None})
        return Plain(
            body=self._body_name(),
            scope=self._at(scope),
            session=name,
            dropped=tuple(sorted(self._at(line) for line in dropped)),
            settings=settings.value,
        )

    def _at(self, node: libcst.CSTNode) -> CallSite:
        return site_of(node, self._info.module, self._symbols)

    def _is_own(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether some code is in the task or in a function of it."""
        return site.module == self._info.module and f"{site.caller}.".startswith(f"{self._info.name}.")

    # -- the task ----------------------------------------------------------------------------------------------

    def _check_kind(self) -> None:
        """Refuse what no scope makes plain."""
        info, node = self._info, self._info.node
        for call, name in self._called.items():
            if starts_loop(call, name):
                method = name or libcst.Module([]).code_for_node(call.func)
                self._fail(call, OWN_LOOP, method, code="CV041", fix=OWN_LOOP_FIX)
        for mention in _mentions_in(node.body):
            if self._symbols.resolve(mention, info.scope) in names.SOFT_TIME_LIMITS:
                self._fail(mention, TIME_LIMIT, fix=TIME_LIMIT_FIX)
        for site, function in self._code.decorators:
            bind = argument(site.node, None, "bind") if isinstance(site.node, libcst.Call) else None
            if function is info and bind is not None and not m.matches(bind, m.Name("False")):
                self._fail(node, BOUND, code="CV040", fix=BOUND_FIX)
        is_at_top = info.name == f"{info.module}.{node.name.value}"
        if not is_at_top or info.name in self._symbols.redefinitions or info.is_generator:
            self._fail(node, UNUSUAL, fix=UNUSUAL_FIX)

    def _body_name(self) -> str:
        """Return the name of the new function, which nothing in the module and no parameter of the task has."""
        base = f"_{self._info.node.name.value}_body"
        top = self._symbols.module_scopes[self._info.module]
        name, number = base, 1
        while name in top.bindings or name in self._info.scope.bindings or self._symbols.lookup(name, top):
            number += 1
            name = f"{base}_{number}"
        return name

    # -- the scope ---------------------------------------------------------------------------------------------

    def _find_scope(self) -> libcst.Call:
        found = [node for node, name in self._called.items() if name in names.SESSION_SCOPES]
        if not found:
            self._fail(self._info.node, NO_SCOPE)
        if len(found) > 1:
            self._fail(found[1], MORE)
        return found[0]

    def _place(self, scope: libcst.Call) -> libcst.With:
        """Return the ``with`` that enters the scope, and note what runs before and after it."""
        block: libcst.BaseSuite = self._info.node.body
        while True:
            statements = block.body
            place = next((place for place, one in enumerate(statements) if _has(one, scope)), None)
            statement = None if place is None else statements[place]
            if place is None or not isinstance(statement, libcst.With | libcst.Try):
                self._fail(scope, IN_BRANCH)
            self._before += statements[:place]
            self._after += statements[place + 1 :]
            if isinstance(statement, libcst.With) and any(item.item is scope for item in statement.items):
                return statement
            if isinstance(statement, libcst.Try):
                self._note(statement)
            block = statement.body

    def _note(self, statement: libcst.Try) -> None:
        """Note what a ``try`` around the scope runs after it."""
        for handler in statement.handlers:
            if m.matches(handler.body.body[-1], RAISES):
                self._raising += handler.body.body
        final = None if statement.finalbody is None else statement.finalbody.body
        if final is not None and (isinstance(final, libcst.IndentedBlock) or len(final.body) == 1):
            self._after += final.body

    def _only_argument(self, call: libcst.Call, keyword: str) -> libcst.BaseExpression:
        found = argument(call, 0, keyword)
        if found is None or len(call.args) > 1:
            self._fail(call, OPTIONS, self._called[call].rpartition(".")[2])
        return found

    def _made(self, value: libcst.BaseExpression, what: str, factory: str) -> _Made:
        """Return the call of ``factory`` that gives ``value``, written there or in one statement before."""
        made = None
        if isinstance(value, libcst.Call):
            made = _Made(value)
        elif isinstance(value, libcst.Name):
            made = self._assigned_before(value.value)
        if made is None or self._called.get(made.value) != factory:
            self._fail(value, NOT_MADE, what, factory.rpartition(".")[2])
        return made

    def _assigned_before(self, name: str) -> _Made | None:
        """Return the first statement before the scope that gives a variable its value."""
        return next((made for made in map(_assigned, self._before) if made is not None and made.name == name), None)

    def _settings(self, value: libcst.BaseExpression, scope: libcst.Call) -> _Made:
        """Return what gives the settings, one step behind a variable; the statement only when nothing else reads it."""
        bindings = self._info.scope.bindings.get(value.value, ()) if isinstance(value, libcst.Name) else ()
        if not any(isinstance(binding, Assigned) for binding in bindings):
            return _Made(value)
        made = self._assigned_before(value.value)
        if made is None or len(bindings) > 1:
            return _Made(None)
        others = names_in(self._info.node.body).keys() - names_in(made.line).keys() - {value}
        uses = [node for node in others if node.value == made.name]
        if not all(self._is_read(node) for node in uses if self._at(node) < self._at(scope)):
            return _Made(None)
        return _Made(made.value, None if uses else made.line)

    def _is_read(self, name: libcst.Name) -> bool:
        """Tell whether a variable is there for one of its attributes, which is not changed, called or a method."""
        contexts = self._symbols.index.modules[self._info.module].wrapper.resolve(ExpressionContextProvider)
        node: libcst.CSTNode = name
        while isinstance(parent := self._parents[node], libcst.Attribute | libcst.Subscript):
            node = parent
        if node is name or (isinstance(parent, libcst.Call) and parent.func is node):
            return False
        return contexts.get(node) is ExpressionContext.LOAD and not self._leads_to_method(node, self._info.scope)

    # -- the names ---------------------------------------------------------------------------------------------

    def _session_name(self, item: libcst.WithItem, variable: str | None) -> str | None:
        """Return the name of the session in the ``with``: the one after ``as``, or that of its variable."""
        if item.asname is None:
            return variable
        if not isinstance(item.asname.name, libcst.Name):
            self._fail(item.asname.name, UNUSUAL, fix=UNUSUAL_FIX)
        return item.asname.name.value

    def _check_names(
        self, reasons: Mapping[str | None, str], session: str | None, allowed: Collection[libcst.Name]
    ) -> None:
        """Refuse a task that has a name of ``reasons`` where it is not ``allowed``, or binds ``session`` again."""
        for node in names_in(self._info.node.body):
            if node.value in reasons and node not in allowed:
                self._fail(node, reasons[node.value])
        for binding in self._info.scope.bindings.get(session or "", ()):
            given = binding.value if isinstance(binding, Assigned) else getattr(binding, "context", None)
            if self._called.get(given) not in {CREATE_SESSION, *names.SESSION_SCOPES}:
                self._fail(self._info.node, REBOUND, session or "")

    def _check_functions(self, own: set[str]) -> None:
        """Refuse a task that does something else with a function that uses the variables ``own`` than call it."""
        code = _Functions(self._info.scope, self._symbols.owners)
        self._info.node.body.visit(code)
        count = 0
        while count != len(own):  # a function that calls one of them is one as well
            count = len(own)
            own |= {name for name, node, scope in code.functions if self._has_session(own, scope, node)}
        for site in self._calls:
            if self._starts_thread(site) and self._has_session(own, site.scope, *site.node.args):
                self._fail(site.node, IN_THREAD, fix=IN_THREAD_FIX)
        for site in (*self._calls, *(site for site, _, _ in self._code.named if self._is_own(site))):
            if self._is_method(site, own) or self._is_passed_on(site) or self._gives_object(site):
                self._fail(site.node, GIVEN_AWAY, fix=GIVEN_AWAY_FIX)
        functions = {name for name, _, _ in code.functions}
        for node, scope in code.values:
            is_other = isinstance(node, libcst.Name) and node.value not in functions
            if not is_other and self._has_session(own, scope, node):
                self._fail(node, GIVEN_AWAY, fix=GIVEN_AWAY_FIX)

    def _has_session(self, own: Collection[str], scope: Scope, *nodes: libcst.CSTNode) -> bool:
        """Tell whether some code of the task has a name of ``own`` in it, or an object made with its session."""
        read = self._symbols.origins.value
        return any(node.value in own or self._is_made_here(read(node, scope)) for node in names_in(*nodes))

    def _is_made_here(self, value: Value) -> bool:
        """Tell whether a value depends on the session of the task."""
        return any(isinstance(need, FactorySite) and need.call in self._called for need in value.conditions)

    def _is_passed_on(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether the session, its engine or an object with it is in a list, or given to what is not converted."""
        node, symbols = site.node, self._symbols
        value = symbols.origins.value(node, site.scope)
        if not self._is_made_here(value):
            return False
        sources = [node, *(source for source, _ in values_behind(node, site.scope, symbols))]
        is_engine = any(m.matches(source, LINK | m.Call(func=LINK)) for source in sources)
        if value.state != State.ASYNC and value.cls is None and not is_engine:  # data made with it
            return False
        while isinstance(parent := self._parents.get(node), PARTS):
            node = parent
        if isinstance(parent, libcst.Call) and parent.func is not node:
            is_looked_at = value.cls is not None and self._called[parent] in LOOK_AT
            return not is_looked_at and not self._is_known(parent, site.scope)
        if isinstance(parent, libcst.Assign | libcst.AnnAssign):
            targets = [one.target for one in getattr(parent, "targets", [parent])]
            return not all(isinstance(one, libcst.Name) or self._is_typed(one, site.scope) for one in targets)
        return isinstance(parent, libcst.BaseElement | libcst.BaseDictElement | libcst.BaseComp)

    def _gives_object(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether a method that is not known is called on an object with the session, and so is given it."""
        node = site.node
        if not isinstance(node, libcst.Call) or not isinstance(node.func, libcst.Attribute):
            return False
        value = self._symbols.origins.value(node.func.value, site.scope)
        return value.cls is not None and self._is_made_here(value) and not self._is_known(node, site.scope)

    def _is_known(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call runs a function, method or constructor of the project, kwik or SQLAlchemy."""
        name, symbols = self._called[call], self._symbols
        if call in self._followed:
            return True
        if name in symbols.classes and has_foreign_base(name, symbols):
            return symbols.find_method(name, "__init__") in symbols.functions
        is_found = name in symbols.classes or name.startswith(("kwik.", "sqlalchemy."))
        return is_found or bool(symbols.functions_behind(call.func, scope))

    def _is_typed(self, target: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a target is an attribute of the project whose class is known, so that its calls are awaited."""
        cls = self._symbols.type_of(target.value, scope) if isinstance(target, libcst.Attribute) else None
        is_own = cls in self._symbols.classes and not has_foreign_base(cls, self._symbols)
        return is_own and self._symbols.type_of(target, scope) is not None

    def _is_method(self, site: Site[libcst.BaseExpression], own: Collection[str]) -> bool:
        """Tell whether a value is a method that is awaited where it is called: of the session, or an object with it."""
        node, symbols = site.node, self._symbols
        if not isinstance(node, libcst.Attribute):
            return False
        call, manifest = libcst.Call(node), symbols.manifest
        found = resolve_call(call, module=site.module, function=site.owner, symbols=symbols, manifest=manifest)
        if isinstance(found, Resolved) and found.owner is not None:
            method = method_of(found.owner, found.target, manifest)
            return method is not None and (method.awaitable or method.context_manager)
        return self._leads_to_method(node, site.scope) and self._has_session(own, site.scope, node)

    def _leads_to_method(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        functions = self._symbols.functions_behind(node, scope)
        return any(PROPERTIES.isdisjoint(info.decorators) for info in functions)

    def _starts_thread(self, site: Site[libcst.Call]) -> bool:
        func = site.node.func
        is_method = isinstance(func, libcst.Attribute) and func.attr.value in names.THREAD_CONSUMER_METHODS
        return is_method or self._called[site.node] in names.THREAD_OFFLOADS | names.THREAD_CONSUMERS


def starts_loop(call: libcst.Call, name: str | None) -> bool:
    """Tell whether a call of ``name`` starts an event loop, which fails in code that one runs already."""
    is_method = isinstance(call.func, libcst.Attribute) and call.func.attr.value == names.RUN_UNTIL_COMPLETE
    return is_method or name in names.LOOP_STARTERS


def _has(node: libcst.CSTNode, wanted: libcst.CSTNode) -> bool:
    return node is wanted or any(_has(child, wanted) for child in node.children)


def _assigned(line: libcst.BaseStatement) -> _Made | None:
    """Return what the only statement of a line assigns to one variable."""
    if not isinstance(line, libcst.SimpleStatementLine) or len(line.body) != 1:
        return None
    match line.body[0]:
        case (
            libcst.Assign(targets=[libcst.AssignTarget(target=libcst.Name(value=name))], value=value)
            | libcst.AnnAssign(target=libcst.Name(value=name), value=value)
        ) if value is not None:
            return _Made(value, line, name)
    return None


def _calls_alone(line: libcst.CSTNode) -> tuple[str, str] | None:
    """Return the variable and the method of a line that is ``<variable>.<method>()``, or of a ``finally`` with one."""
    match line.body[0] if isinstance(line, libcst.SimpleStatementLine) and len(line.body) == 1 else line:
        case libcst.Expr(
            value=libcst.Call(
                func=libcst.Attribute(value=libcst.Name(value=variable), attr=libcst.Name(value=method)), args=[]
            )
        ):
            return variable, method
    return None


class _Names(NameReader):
    def __init__(self) -> None:
        super().__init__()
        self.found: dict[libcst.Name | libcst.Attribute, None] = {}

    @override
    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        self.found[node] = None


def _mentions_in(*nodes: libcst.CSTNode) -> dict[libcst.Name | libcst.Attribute, None]:
    """Return the names, plain and dotted, that some code reads or assigns, in the order of the source."""
    names_ = _Names()
    for node in nodes:
        node.visit(names_)
    return names_.found


def names_in(*nodes: libcst.CSTNode) -> dict[libcst.Name, None]:
    """Return the plain names that some code reads or assigns, in the order of the source."""
    return {node: None for node in _mentions_in(*nodes) if isinstance(node, libcst.Name)}


class _Functions(NameReader):
    """Finds the functions in the code of a task, and the names and functions that it does not only call or define."""

    def __init__(self, scope: Scope, owners: Mapping[libcst.CSTNode, FunctionInfo | ClassInfo]) -> None:
        super().__init__()
        self.functions: list[tuple[str, libcst.CSTNode, Scope]] = []
        """The functions, classes and lambdas that have a name, each with the scope of what is in it."""
        self.values: list[tuple[libcst.CSTNode, Scope]] = []
        """The names that are not called, the other lambdas, the classes, and what is under a decorator."""
        self._scope, self._owners = scope, owners

    @override
    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        if isinstance(node, libcst.Name):
            self.values.append((node, self._scope))

    def visit_Call(self, node: libcst.Call) -> bool:
        for part in (*(() if isinstance(node.func, libcst.Name) else (node.func,)), *node.args):
            part.visit(self)
        return False

    def visit_Assign(self, node: libcst.Assign) -> bool:
        match node:
            case libcst.Assign(
                targets=[libcst.AssignTarget(target=libcst.Name(value=name))], value=libcst.Lambda() as value
            ):
                self.functions.append((name, value, self._scope))
                value.body.visit(self)
                return False
        return True

    def visit_Lambda(self, node: libcst.Lambda) -> None:
        self.values.append((node, self._scope))

    @override
    def visit_body(self, node: libcst.FunctionDef | libcst.ClassDef) -> None:
        outer, self._scope = self._scope, self._owners[node].scope
        self.functions.append((node.name.value, node, self._scope))
        if node.decorators or isinstance(node, libcst.ClassDef):
            self.values.append((node, self._scope))
        super().visit_body(node)
        self._scope = outer
