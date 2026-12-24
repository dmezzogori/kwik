"""
What is reported of the state of sessions, of names that 2.0 removes, and of code that stays sync.

Nothing is rewritten here, and what the analysis reports already is not reported again. Each rule says in its docstring
what it does not see. No rule reports anything of a function that works on a sync connection.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m
from libcst.helpers import get_absolute_module_from_package_for_import, get_full_name_for_node
from libcst.metadata import ExpressionContext, ExpressionContextProvider

from kwik_migrate.convert import findings, names
from kwik_migrate.convert.advice import FIXES
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.contexts import EVENT_HANDLER, RUN_SYNC, STORE_FACTORY, WITH_SYNC_SESSION
from kwik_migrate.convert.coroutines import Coroutines
from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.given_to_sync import context_session
from kwik_migrate.convert.held_reads import GET_PERMISSIONS, HeldReads
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.kept_rows import STREAMS
from kwik_migrate.convert.loading import dotted
from kwik_migrate.convert.models import DEFERRED, DYNAMIC, RAISE
from kwik_migrate.convert.objects import (
    WITH_QUERY,
    Expiration,
    LazyRead,
    NameRead,
    ObjectReader,
    RowsKept,
    StaleObject,
    StaleRead,
)
from kwik_migrate.convert.patches import GIVE_SYNC_THERE
from kwik_migrate.convert.resolve import Resolved, method_of, resolve_call
from kwik_migrate.convert.roots import EXTERNAL_OVERRIDE, OUTSIDE_TESTS
from kwik_migrate.convert.scopes import Assigned, bound_names
from kwik_migrate.convert.session_calls import ASYNC_SESSION, SessionCalls, is_inside, shown
from kwik_migrate.convert.session_dependencies import RUN_AT_ONCE
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.tables import parameter_given
from kwik_migrate.convert.tests_graph import FixtureGraph
from kwik_migrate.convert.uses import CallSite, call_in_thread, code_of

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.loaded import Entity
    from kwik_migrate.convert.loading import NewObject
    from kwik_migrate.convert.manifest import SessionMethod, Symbol
    from kwik_migrate.convert.objects import Found
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.session_calls import SessionCall
    from kwik_migrate.convert.session_dependencies import OtherUse
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.report import Entry

QUERY = "query"
FIXTURES = "kwik.testing.fixtures"
"""The module whose names are those of all fixtures of kwik."""
BEGIN = "begin"
OWN_FINDINGS = frozenset({"CV020", "CV022", "CV030", "CV031", "CV034", "CV054"})
"""The codes of what the analysis finds in a function: such a function has its finding."""

FACTORY = "`{}` is an `async_sessionmaker` in 2.0: what it makes is an `AsyncSession`"
CHECK_FACTORY = "check what the session it makes is used for: `async with` enters it, and its methods are awaited"
LEFT_QUERY = "`{}(...)` in `{}`: the session {} an `AsyncSession`, which has no `query`"
TRANSLATE = "write it with `select(...)`, as `kwik-migrate prepare query` does, and convert again"
OWN_SESSION = "give it a sync engine or session of its own: it cannot use one of the async code"
REFUSED = "makes a `Context`, which refuses a sync session in 2.0"
FROM, IS_SYNC = "it gets one from {}", "`{}` is one"
"""Which session that is, by what gives it, or by its own code."""
OTHER_OBJECT = (
    "make it `async def`, or give what it calls the session itself, or `types.SimpleNamespace(session=..., user=...)`, "
    "in the place of the context"
)
ASYNC_FOR_CONTEXT = (
    "give it an async one: in a script or a task that of `async with runner.transaction() as session:`, where `runner` "
    "is an `AsyncRunner(Settings)` of `kwik.runner`, and elsewhere one of `kwik.database.create_async_session` on an "
    "async engine"
)
NOTHING_TO_DO = "its session needs no change while it stays sync"
AS_SOURCE, REPLACED = "`{}` needs an async one of it", "`{}` gives an async one in its place"
AS_SOURCE_OF_EITHER = "`{}` gets an async one as well"
"""What is said of a function whose sync session another entry is about."""
MAKE_SOURCE_ASYNC = f"make its session an async one, {findings.AT_THE_SOURCE}; or {{}}"
GIVE_ANOTHER = "give `{}` a session of another function"
KEEP_APART = "do what `{}` does with this one in a function of its own"
NOT_STARTED = "the application does not start on kwik 2.0"
STOPS_START = (
    "`{}` gets the session of the request or the auth session store, and stays `def`, where nothing can be awaited: "
    f"{NOT_STARTED}"
)
MAKE_ASYNC = "make it `async def`, also when it only hands on what it gets"
EACH_DEFINITION = ", in each of its definitions (lines {})"
"""Added for a name with several: which of them a call runs is not known, so each call has to give a coroutine."""
STOPS_START_WITH_SYNC = (
    "`{}` gets the session of the request or the auth session store, and stays `def`, since it also works on a sync "
    f"engine or session, as in {{}}, which would block the event loop: {NOT_STARTED}"
)
KEEP_OUT_OF_LOOP = (
    "keep it `def`, and give it neither the session nor a context of kwik (`current_user` of `kwik.dependencies` gives "
    "the user alone), nor the auth session store; or make it `async def`{}, and `await run_blocking(...)` of "
    "`kwik.concurrency` for the work on that engine"
)
"""What to do about one that has another database beside that of the request."""
AWAIT_CALLS = ", and await each call of it", ", as that in `{}`, line {}"
AWAIT_WITHOUT_THREAD = ", and await a call of it in the place of each thread", ", as in `{}`, line {}"
AWAIT_GIVEN = ", once what gets it in `{}`, line {}, awaits it"
ONE_OF_SEVERAL = " (that of `{}` in `{}`, line {}, is one only if "
GIVEN_OF_SEVERAL = " (`{}` is it only if "
OF_FACTORY = "`{}` gives it there, which may also give {})"
OF_VALUE = "`{}` is it there, which may also be {})"
ADD_ROOT = "add it to `async_roots` when async code runs it"
ONLY_TASKS = "only tasks of Celery that stay sync lead to it"
AWAIT_THERE = (
    "add it to `async_roots`, await it there, with whatever then calls that code, and make what else is called there "
    f"`async def`, in tests as well; or {OWN_SESSION.partition(':')[0]}"
)
"""What to do about a function that may be given an async session: its entry has to be read, and is no question."""
SPLIT_THERE = (
    "write an `async def` version of it for that call, with the type of the session, as in `db: AsyncSession`, and "
    "await it there, and keep this one for `{}`"
)
"""What to do when it is given a sync one as well."""
OF_SQLALCHEMY = {EVENT_HANDLER: names.EVENT_LISTEN, RUN_SYNC: names.RUN_SYNC}
"""What gives a function the sync session inside an async one, by the reason that keeps it sync."""
REMOVE = "remove it, with what uses it"
WORKER_CLIENTS = "kwik.testing.fixtures.worker_client."
"""How the names start of what gave a test the client of a second application."""
OWN_CLIENT = (
    "for a client of another application than that of `kwik_app`, make a fixture that starts it with "
    "`LifespanTask(app)` of `kwik.testing.lifespan`, and gives a `KwikClient(app)` of `kwik.testing` inside "
    f"{findings.BIND_SESSIONS}; for any other use, remove it"
)
READS_BY_HAND = "`{}` uses `{}` without awaiting: {}"
READ_ASYNC = (
    "make `{}` an `async def` function, and read it with `async for` or `await anext(...)`, or enter it with "
    "`asynccontextmanager`; outside a request, `kwik.runner.AsyncRunner` gives a session"
)
SYNC_READERS = frozenset(
    f"builtins.{name}"
    for name in ("enumerate", "filter", "iter", "list", "map", "next", "set", "sorted", "tuple", "zip")
)
"""The functions that read a generator, and cannot read an async one."""
OF_GENERATORS = frozenset({"__next__", "close", "send", "throw"})
"""The methods that a generator has, and an async one has not."""

LAZY = "loads lazily, which an async session cannot do"
HOW_LOADED = {
    RAISE: 'is `lazy="raise"` in 2.0, so the read raises',
    WITH_QUERY: "only a query loads, and an async session sends none on access",
    DEFERRED: "is a deferred column, and an async session loads none on access",
}
"""What a message says of a relationship; ``LAZY`` for any other."""
READS = "`{}` reads `{}`"
WITHOUT = "{}, which {}: the object from line {} does not have it"
UNCERTAIN = "{}, which {}: it is not certain that the object from line {} has it"
OF_CONTEXT = "{}, which {}: kwik loads none of the relationships of the user of a context"
OF_GIVEN = "{}, which {}: it is not certain that the function gets the object with it"
OF_NEW = "{}, which {}: `{}` gives it an object that it has just made and flushed"
CLASS_UNKNOWN = (
    "`{}` may read a {} that is not loaded: some model has one of that name, and the class of the object "
    "from line {} is not known"
)
LOAD_WITH = "load it with the object: {}"
UNDER = "`.{}` on the option that loads `{}`, repeated if that one goes on,"
IN_OPTIONS = "the options of the statement or of `get`"
LOAD_BEFORE = "load it before, by its name: `{}`"
LOAD_THERE = "in `{}`, after the flush, load it by its name: `await {}`"
GIVE_VALUE = "or give the new object a value there, as `{}({}=...)`"
SESSION = "session"
WITH_FIXTURE = f", with the fixture `{SESSION}`"
"""What a test does that has no session."""
REFRESH = '{}.refresh({}, ["{}"])'
LOAD_EACH = "load the roles before, and then what each has: `{}`, and for each `role` of `{}.roles` `{}`"
CHECK_LOADED = "check that what loads the object loads `{}` with it"
QUERY_APART = "read the related objects with a `select(...)` of their own"

LEFT_EXPIRED = (
    "`{}` removes {}, and nothing here loads that again: an async session cannot load it where it is read later"
)
REFRESH_HERE = "load it again here, with `await {}` in its place"
BY_NAME = "`{}` raises when the name is that of a relationship or deferred column which is not loaded: {}"
ASK_CLASS = "ask the class, `hasattr(type({}), {})`, and load what is read"

STALE_OBJECT = (
    "`{}` reads the attributes of `{}` after `{}` on line {}, which may have removed their values: an async session "
    "cannot load them on access"
)
STALE = "`{}` is read after `{}` on line {}, which may {}: an async session cannot load it on access"
EXPIRED = "have removed its value"
FLUSHED = "leave the value that the database made there"
LOAD_AGAIN = "load it again before it is read, as with `{}`, or keep the value in a variable from before"
LOAD_FLUSHED = "load it after the flush, as with `{}`"

ROWS_KEPT = "`{}` runs a statement with `{}`, for which the server keeps the rows: an `{}` raises there"
STREAM_THEM = "use `{}` in the place of `{}`, and read what it gives with `async for`; or {}"
LEAVE_OUT = "leave `{}` out"

MAX_SHOWN = 60
"""How much of an expression a message shows."""


def report(analysis: Analysis, config: Config) -> list[Entry]:
    """Return the entries of the rules of this module, in the order of the source."""
    rules = _Rules(analysis, config)
    return sorted(
        [
            *rules.session_factories(),
            *rules.object_reads(),
            *rules.queries(),
            *rules.removed_names(),
            *rules.removed_fixtures(),
            *rules.generators_of_kwik(),
            *rules.kept_functions(),
            *rules.refused_contexts(),
        ]
    )


@dataclass(frozen=True)
class _Use:
    """
    A use of a session, with its code as ``text``.

    The session ``is_own`` when it is certainly a sync one that the function makes. One from the factory of the
    application is not: in 2.0 it is an async one, wherever it is made. ``shared`` has the calls of that factory. A use
    ``is_refused`` when it makes a ``Context`` of kwik with a sync session, which 2.0 refuses.
    """

    site: Site[libcst.BaseExpression]
    text: str
    is_own: bool
    shared: frozenset[CallSite] = frozenset()
    is_refused: bool = False


class _Rules:
    def __init__(self, analysis: Analysis, config: Config) -> None:
        self._analysis = analysis
        self._config = config
        self._facts = analysis.facts
        self._symbols = analysis.facts.symbols
        self._code = analysis.facts.graph.code
        self._sessions = SessionCalls(analysis)
        self._calls = list(self._sessions.all())

    def _entry(self, code: str, module: str, line: int, message: str, fix: str) -> Entry:
        return entry(code, self._symbols.index.modules[module].path, line, message, fix)

    def _line(self, module: str, node: libcst.CSTNode) -> int:
        return self._symbols.span_of(module, node).line

    def _shown(self, module: str, node: libcst.CSTNode) -> str:
        """Return the code of an expression, without its beginning when it is long."""
        text = shown(self._symbols.index.modules[module], node)
        return text if len(text) <= MAX_SHOWN else f"...{text[-MAX_SHOWN:]}"

    def _attributes(self) -> Iterator[Site[libcst.Attribute]]:
        """Yield the attributes in the code, called or not, and also those that are assigned."""
        yield from self._code.reads
        for site in self._code.calls:
            if isinstance(site.node.func, libcst.Attribute) and not site.is_quoted:
                yield _at(site, site.node.func)

    # -- the session factory of the application ----------------------------------------------------------------

    def session_factories(self) -> Iterator[Entry]:
        """
        Yield ``CV036`` for each read of ``app.state.SessionLocal``, also where it is called.

        One whose session ``async with`` enters, also through ``begin()`` or ``async_session_scope``, is as 2.0 has it
        already, or is once the project is converted. So is one that a function of the project gets, itself or with a
        session of it, when its annotation says so: the conversion follows what is done with it there. One whose call
        has a finding, or a method that is called on what it gives, as ``query``, has the entry of that. One that has a
        listener, whose ``begin()`` nothing enters, or that a listener of a commit reads, has that of the special
        rewrites, and one that gives the session of a function that stays sync has that of the function. The application
        is an object known to be a FastAPI one, or a name or attribute ``app``.

        Not seen: the state under a name of its own (``state = app.state``), ``getattr``, and an application of another
        name whose class nothing says.
        """
        entered = {
            site.node.func
            for site in self._code.calls
            if not site.is_quoted
            if site.node in self._code.awaited or self._place(site.module, site.node) in self._analysis.enter_sites
        }
        entered |= {func.value for func in entered if isinstance(func, libcst.Attribute) and func.attr.value == BEGIN}
        calls = {site.node.func: site.node for site in self._code.calls}
        used = {func.value: call for func, call in calls.items() if isinstance(func, libcst.Attribute)}
        reported = self._blocked | {self._place(site.module, site.node.value) for site in self._reported_queries}
        told = {(info, place) for info, uses in self._kept.items() for use in uses for place in use.shared}
        replaced = self._analysis.listeners.replaced
        for site in self._attributes():
            is_told = site.node in entered or site.node in self._told or replaced.has(site)
            if is_told or is_inside(site.caller, self._analysis.excluded):
                continue
            if self._symbols.is_app_session_factory(site.node, site.scope) and self._is_read(site):
                made = calls.get(site.node, site.node)
                own, *around = (self._place(site.module, node) for node in (made, used.get(made, made), *site.within))
                if (site.owner, own) in told or not reported.isdisjoint((own, *around)):
                    continue
                if self._is_followed(site.node, entered) or self._is_followed(made, entered):
                    continue
                message = FACTORY.format(self._shown(site.module, site.node))
                yield self._entry("CV036", site.module, self._line(site.module, site.node.attr), message, CHECK_FACTORY)

    def _is_followed(self, node: libcst.BaseExpression, entered: set[libcst.BaseExpression]) -> bool:
        """
        Tell whether a call gets a session factory, or a session, and the conversion knows what is done with it.

        That is ``async_session_scope``, which ``async with`` enters, and a function of the project with an annotation
        that names the async class then. When the function is a coroutine, something has to await it.
        """
        site = self._given_to.get(node)
        if site is None:
            return False
        if self._symbols.resolve(site.node.func, site.scope) in names.SESSION_SCOPES:
            return site.node.func in entered
        symbols, analysis = self._symbols, self._analysis
        call = call_in_thread(site.node, site.scope, symbols) or site.node
        target = resolve_call(call, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest)
        info = symbols.functions.get(target.target) if isinstance(target, Resolved) else None
        if info is None:
            return False
        place = self._place(site.module, site.node)
        is_awaited = site.node in self._code.awaited or place in analysis.await_sites or place in analysis.offload_sites
        if (info.is_async or info.name in analysis.to_async) and not is_awaited:
            return False
        parameter = parameter_given(symbols.raw_functions[info.scope], call, node, site.scope, symbols)
        is_async = info.local_types.get(parameter or "") in names.ASYNC_CLASSES.values()
        return is_async or parameter in analysis.retyped_functions.get(info.name, ())

    @cached_property
    def _blocked(self) -> set[CallSite]:
        """The places that the conversion leaves, each with an entry of its own."""
        return {item.site for item in self._analysis.blocked if item.code is not None}

    @cached_property
    def _given_to(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        """The calls that get an argument, by its value."""
        return {arg.value: site for site in self._code.calls for arg in site.node.args}

    @cached_property
    def _told(self) -> set[libcst.CSTNode]:
        """
        The session factories of which the special rewrites say what to do.

        One that is given to a function which puts a listener on it is one of them.
        """
        given = {arg.value for site in self._code.calls for arg in site.node.args}
        found: set[libcst.CSTNode] = {node for node in self._analysis.scoped_sessions.factories if node is not None}
        for site in self._code.calls:
            call, factory = site.node, None
            if self._symbols.resolve(call.func, site.scope) in names.LISTENER_FUNCTIONS:
                factory = argument(call, 0, "target")
                if factory is not None and self._place(site.module, call) in self._analysis.reported:
                    behind = self._analysis.transactions.flow.behind((factory, site.scope))
                    found |= given.intersection(node for node, _ in behind)
            elif isinstance(call.func, libcst.Attribute) and call in self._analysis.held_managers.reported:
                factory = call.func.value
            if factory is not None and self._analysis.is_async_value(factory, site.scope):
                found.add(factory)
        return found

    def _place(self, module: str, node: libcst.CSTNode) -> CallSite:
        return CallSite(module, *astuple(self._symbols.span_of(module, node)))

    def _is_read(self, site: Site[libcst.Attribute]) -> bool:
        contexts = self._symbols.index.modules[site.module].wrapper.resolve(ExpressionContextProvider)
        return contexts.get(site.node, ExpressionContext.LOAD) is ExpressionContext.LOAD

    # -- removed names -----------------------------------------------------------------------------------------

    def removed_names(self) -> Iterator[Entry]:
        """
        Yield ``CV080`` for each import of a name that 2.0 removes, and each place that reaches one in another way.

        Such a place reads it from its module (``autocrud._sort_query``), or from an object of a known class. A name of
        the project counts as its own, also in kwik itself. An import from a module of the project that has the name
        from kwik is not reported again: the import in that module is.

        Not seen: a name that ``import *`` brings in, and one in a string, as a quoted annotation, ``importlib`` or the
        target of a patch have.
        """
        removed = {name: symbol for name, symbol in self._symbols.manifest.symbols.items() if symbol.fate == "removed"}
        removed = {name: symbol for name, symbol in removed.items() if not self._is_own(name)}
        last_names = {name.rpartition(".")[2] for name in removed}
        for site in self._attributes():
            if site.node.attr.value not in last_names or is_inside(site.caller, self._analysis.excluded):
                continue
            name = self._symbols.resolve(site.node, site.scope) or ""
            if name in removed and removed[name].kind != "module":
                yield self._removed(site.module, site.node.attr, name, removed[name])
        sources = {*removed, *(name.rpartition(".")[0] for name in removed)}
        for module in self._symbols.index.iter_modules():
            if self._symbols.module_scopes[module.name].loaded.isdisjoint(sources):
                continue  # nothing in it imports from there
            package = module.name if module.path.name == "__init__.py" else module.name.rpartition(".")[0]
            finder = _Imports(package, removed)
            module.wrapper.module.visit(finder)
            for node, name in finder.found:
                yield self._removed(module.name, node, name, removed[name])

    def removed_fixtures(self) -> Iterator[Entry]:
        """
        Yield ``CV080`` for each test and fixture that requests a fixture which 2.0 removes, unless the project has one.

        It stands at the parameter, or at the function when a mark names the fixture. Not seen: ``getfixturevalue``.
        """
        graph, symbols = self._facts.fixtures, self._symbols
        rows = {name: symbols.manifest.symbols[f"{FIXTURES}.{name}"] for name in symbols.manifest.fixtures}
        removed = {name for name, row in rows.items() if row.fate == "removed" and not self._is_own(row.name)}
        for name, info in symbols.functions.items() if isinstance(graph, FixtureGraph) else ():
            raw = symbols.raw_functions[info.scope]
            if symbols.is_run_by_pytest(raw):
                parameters = {param.name.value: param for _, param in raw.parameters}
                for fixture in removed.intersection(graph.requests(name)):
                    if any(one is not None and one.kwik == fixture for one in graph.filling(name, fixture)):
                        node = parameters.get(fixture, info.node.name)
                        yield self._removed(info.module, node, fixture, rows[fixture])

    def generators_of_kwik(self) -> Iterator[Entry]:
        """
        Yield ``CV022`` for each function that reads a dependency for a session of kwik by hand, at the first call.

        It gives one to ``next``, a ``for``, ``yield from`` or the like, calls a method of it, or enters it by
        ``contextmanager``. Not seen: a generator that is passed on, or kept in an object.
        """
        said = set[str]()
        for site in self._code.calls:
            func, scope = site.node.func, site.scope
            given = argument(site.node, 0, "func") if self._name(func, scope) == names.CONTEXT_MANAGER else None
            name = self._name(func if given is None else given, scope)
            is_one = name in names.SESSION_GENERATORS and not self._is_own(name)
            if not is_one or site.caller in said or is_inside(site.caller, self._analysis.excluded):
                continue
            if given is not None or self._is_read_by_hand(site):
                said.add(site.caller)
                reason = findings.ITERATED if given is None else findings.MANAGED
                message, last = READS_BY_HAND.format(site.caller, name, reason), site.caller.rpartition(".")[2]
                line = self._line(site.module, site.node)
                yield self._entry("CV022", site.module, line, message, READ_ASYNC.format(last))

    def _name(self, node: libcst.BaseExpression, scope: Scope) -> str:
        return self._symbols.canonical(self._symbols.resolve(node, scope) or "")

    def _is_read_by_hand(self, site: Site[libcst.Call]) -> bool:
        """Tell whether the generator that a call makes is read as a sync one, there or through a variable."""
        body = self._symbols.index.modules[site.module].wrapper.module
        body = site.owner.node.body if isinstance(site.owner, FunctionInfo) else body
        made = m.MatchIfTrue(lambda value: value is site.node)
        found = m.findall(body, m.Assign(value=made) | m.AnnAssign(value=made))
        targets = [one.targets[0].target if isinstance(one, libcst.Assign) else one.target for one in found]
        variables = {name.value for target in targets for name in bound_names(target)}

        def is_it(node: libcst.CSTNode | None) -> bool:
            return node is site.node or (isinstance(node, libcst.Name) and node.value in variables)

        loops = m.findall(body, m.For(asynchronous=None) | m.CompFor(asynchronous=None))
        if any(is_it(loop.iter) for loop in loops) or any(is_it(one.item) for one in m.findall(body, m.From())):
            return True
        for call in m.findall(body, m.Call()):
            func = call.func
            if self._symbols.resolve(func, site.scope) in SYNC_READERS and any(is_it(arg.value) for arg in call.args):
                return True
            if isinstance(func, libcst.Attribute) and func.attr.value in OF_GENERATORS and is_it(func.value):
                return True
        return False

    def _is_own(self, name: str) -> bool:
        """Tell whether a dotted name is one of a module of the project."""
        parts = name.split(".")
        return any(".".join(parts[:count]) in self._symbols.module_scopes for count in range(1, len(parts) + 1))

    def _removed(self, module: str, node: libcst.CSTNode, name: str, symbol: Symbol) -> Entry:
        message, fix = f"`{name}` is removed in 2.0", OWN_CLIENT if symbol.name.startswith(WORKER_CLIENTS) else REMOVE
        if symbol.replacement:
            message, fix = f"{message}: `{symbol.replacement}` replaces it", f"use `{symbol.replacement}`"
        elif symbol.note:
            message = f"{message}: {symbol.note}"
        return self._entry("CV080", module, self._line(module, node), message, fix)

    # -- objects -----------------------------------------------------------------------------------------------

    def object_reads(self) -> Iterator[Entry]:
        """
        Yield an entry for each attribute that a function reads and an object does not have, once on each path.

        ``CV037`` is for a value that a ``flush`` or an expiration removed. After ``flush()``, that is one the database
        makes, of an object that the function added or changed: on update (``onupdate`` with SQL, ``server_onupdate``,
        ``Computed``), and on any flush for a ``column_property`` and for an attribute that was assigned SQL. An insert
        gives the other values back. When the class is not known, it is an attribute with the name of such a one of some
        model. After ``expire(x)`` or ``expire_all()``, it is any attribute that nothing loaded again, the primary key
        and relationships included, and a call of ``model_validate(x)`` reads all of them. In a test that is also an
        object from a fixture or a factory, an item of a tuple or a list of these, or of a tuple that a function gives,
        and there a request of kwik's client loads the columns again, and so does whatever gives an object of that
        class, or calls code that loads one: it may be the same, unless the call gets it by the ``id`` of another object
        or by another number. What a test gives to ``delete`` is no longer in the session, and an expiration leaves it
        as it is. A ``rollback()`` of the session removes the values as ``expire_all()`` does, but not those of what the
        function has added in that transaction, which leaves the session with them, nor of what the fixtures of kwik
        give a test. After a commit it does nothing until something may have begun another transaction. A relationship
        that ``expire(x, ["shelf"])`` names has its entry there when the function neither reads it nor loads it again:
        who reads it later cannot do it. Any object of the class that it gets with the relationship counts for that.

        ``CV045`` is for a relationship that the object was not loaded with, and ``CV038`` for one where that is not
        proven: the class of the object, or its options, are not in sight, or it is loaded on another path. An object is
        one that a method of an async session or of a CRUD class gives, or that the function makes and flushes, also
        where another function of the project makes or flushes it and gives it back. The CRUD classes of kwik apply
        ``select_options``; the methods of the project are read for what they load, with the functions that make their
        statements. To assign a collection reads the old one, and ``lazy="write_only"`` never loads. A deferred column
        is read like a relationship. A function or constructor that gets an object from the one that has just made and
        flushed it, also through others, has a ``CV045`` that is a review: no query has loaded anything with that
        object, whatever its mapping says, but others may give the function one that a query gave.

        The relationships of the models of kwik that are ``lazy="raise"`` in 2.0 count on any object whose class is
        certain, with a sync session too; ``User.permissions`` reads two of them. Kwik loads none with the user of a
        context, so this is a ``CV045`` when the function is given the context, and a ``CV038`` for any other object
        that comes from elsewhere. Tests are given objects by the fixtures of kwik, with everything loaded, and what a
        factory of kwik makes in a test or a fixture has the relationships that the API table names.

        A ``CV038`` also stands at ``hasattr(x, name)`` and ``getattr(x, name)`` whose name is not in sight, when the
        class of ``x`` is known and has such a relationship: the name may be that one, and then both raise. A name of a
        collection that is written out is in sight, and those of the columns of a table are no relationships.

        ``CV025`` is for a call that reads the rows of a statement at once, while an option of execution, ``yield_per``
        or ``stream_results``, has the server keep them: an async session, or connection, raises there. The statement
        may come from a variable, a function of the project or a caller, and the connection may have the option. A call
        that nothing can await has another entry: a sync engine, which that one may ask for, reads such rows as before.

        A ``CV045`` can stand at a read that works: where the session has the related object already, after
        ``awaitable_attrs``, and where a comprehension or a lambda loaded the relationship, or another function that of
        an object which is not made here. So can a ``CV037`` after ``refresh(x, ["shelf"])`` of an expired object, which
        loads its columns as well. Where the statement has ``lazyload(...)`` for a relationship, the option that the
        entry names has to replace it.

        Not seen: a relationship of the project on an object that comes from elsewhere, and ``user_count`` of such a
        role; one on a new object that a function flushes and does not give back, or has in a list, or that a test gives
        to the application, or gets from a fixture of the project. An object that another function expires, or all of
        them, as ``forget(session)`` or ``rename(book, context)`` may do. An object that is expired, or refreshed as a
        whole, under another name, or that is in a collection then; a value that a flush leaves out of an object in a
        collection. The objects of a list that a loop leaves out, unless what the loop goes over, or the assignment of
        its variable, has a slice or the condition of a comprehension, or an empty list. What is in a dictionary, as
        with ``by_id = {b.id: b for b in found}``, or put into a list without a name, as in ``(one if flag else
        two).append(book)``. In a test, an object of a fixture whose class is not known, and an expiration in a helper
        or a fixture. The way back over a one-to-one relationship whose key is not called ``<name>_id``. An object from
        ``session.merge``, ``partitions()`` or ``mappings()``, that ``delete`` of a CRUD class of kwik gives back, or
        that a relationship adds to the session; one that ``get`` finds there, where its options do nothing. What a
        response model reads, and ``model_validate(x)`` of an object that is not expired as a whole, an attribute of a
        subclass on an object loaded as its base, what ``load_only`` leaves out, what ``lazyload`` switches off,
        association proxies, and any other property or method that reads an attribute, which ``prepare lazy-loads``
        lists; ``getattr`` and a collection that ``setattr`` assigns. What an insert leaves out where the mapper has
        ``eager_defaults: False``. A model outside the project or inside a function, and a relationship made by
        ``backref`` or ``declared_attr``. A flush by a query, a commit, another function or a method of kwik, the
        ``rollback()`` of a savepoint or of another function, and any with a sync session, after which what raises has
        to be loaded again. An option of execution that a session, an engine or a factory is made with, or that comes
        from the settings. What ``first, *rest = ...`` binds, what ``map``, ``filter``, ``zip`` and ``+`` give, what is
        more than four relationships away, and a variable that may hold very many different values. The defaults,
        decorators and base classes of functions and classes inside the function, or what these read. What
        ``.query(...)`` gives has a code of its own. What a helper of the tests makes with a factory of kwik, and what a
        function expires by names that are not written out.
        """
        held = HeldReads(self._analysis)
        reader = ObjectReader(self._sessions, held)
        # To load the attribute after the request, as the entry for that says, does for whatever else is wrong there.
        unloaded = {site.node for site, _, _ in held.read()}
        for info in self._symbols.function_of.values():
            if is_inside(info.name, self._analysis.excluded):
                continue
            is_test, is_async = info.module in self._facts.test_modules, self._sessions.runs_in_loop(info.name)
            for read in reader.read(info):
                if read.node not in unloaded:
                    unloaded |= {read.node} if isinstance(read, LazyRead) else set()
                    yield from self._of_read(info, read, held, is_test=is_test, is_async=is_async)
        for info, given, read in reader.read_new():
            if read.node not in unloaded and not is_inside(info.name, self._analysis.excluded):
                unloaded.add(read.node)
                yield self._new_entry(info, given, read)

    def _of_read(
        self, info: FunctionInfo, read: Found, held: HeldReads, *, is_test: bool, is_async: bool
    ) -> Iterator[Entry]:
        """Yield the entry for what a function reads or leaves without a value."""
        match read:
            case StaleRead() | StaleObject() if not (
                read.may_have or held.is_loaded_again(info, read.cause, read.node)
            ):
                yield self._stale_entry(info, read)
            case Expiration() if info.pytest_role is None:
                yield self._expired_entry(info, read)
            case NameRead() if not is_test or not read.is_given:
                yield self._by_name_entry(info, read)
            case LazyRead() if not is_test or read.missing[0].stage != "given":
                yield self._lazy_entry(info, read, is_async=is_async)
            case RowsKept() if self._place(info.module, read.node) not in self._blocked:
                yield self._kept_entry(info, read)

    def _stale_entry(self, info: FunctionInfo, read: StaleRead | StaleObject) -> Entry:
        module, cause = info.module, read.cause
        effect, fix = (FLUSHED, LOAD_FLUSHED) if cause.is_flush else (EXPIRED, LOAD_AGAIN)
        place = f"{cause.line} of `{cause.function}`" if cause.function else cause.line
        session = self._one_session(info, set() if cause.function else self._sessions_named_in(info, cause.call))
        if isinstance(read, StaleObject):
            line, shown_ = self._line(module, read.node), (self._shown(module, one) for one in (read.node, read.given))
            message = STALE_OBJECT.format(*shown_, cause.code, place)
            call = f"{session}.refresh({dotted(read.given) or '...'})"
        else:
            line = self._line(module, read.node.attr)
            message = STALE.format(self._shown(module, read.node), cause.code, place, effect)
            call = REFRESH.format(session, dotted(read.node.value) or "...", read.node.attr.value)
        return self._entry("CV037", module, line, message, fix.format(f"await {call}"))

    def _kept_entry(self, info: FunctionInfo, read: RowsKept) -> Entry:
        func, fix = libcst.ensure_type(read.node.func, libcst.Attribute), LEAVE_OUT.format(read.option)
        if (method := STREAMS.get(func.attr.value)) is not None:
            fix = STREAM_THEM.format(method, func.attr.value, fix)
        cls = self._sessions.connected(read.node) or ASYNC_SESSION
        message = ROWS_KEPT.format(self._shown(info.module, func), read.option, cls)
        return self._entry("CV025", info.module, self._line(info.module, func.attr), message, fix)

    def _by_name_entry(self, info: FunctionInfo, read: NameRead) -> Entry:
        module, (one, name) = info.module, (arg.value for arg in read.node.args[:2])
        message = BY_NAME.format(self._shown(module, read.node), findings.quoted(read.relationships))
        fix = ASK_CLASS.format(self._shown(module, one), self._shown(module, name))
        return self._entry("CV038", module, self._line(module, read.node), message, fix)

    def _expired_entry(self, info: FunctionInfo, read: Expiration) -> Entry:
        module, func = info.module, libcst.ensure_type(read.node.func, libcst.Attribute)
        message = LEFT_EXPIRED.format(self._shown(module, read.node), findings.quoted(read.relationships))
        again = read.node.with_changes(func=func.with_changes(attr=libcst.Name("refresh")))
        return self._entry("CV037", module, self._line(module, read.node), message, REFRESH_HERE.format(code_of(again)))

    def _lazy_entry(self, info: FunctionInfo, read: LazyRead, *, is_async: bool) -> Entry:
        module, text, attribute = info.module, self._shown(info.module, read.node), read.node.attr.value
        lines = " or ".join(map(str, sorted({one.at[0] for one in read.missing if one.stage != "given"})))
        if read.doubt == "class":
            what = "deferred column" if read.lazy == DEFERRED else "relationship"
            message, fix = CLASS_UNKNOWN.format(text, what, lines), CHECK_LOADED.format(attribute)
        else:
            certain, uncertain = (WITHOUT, UNCERTAIN) if lines else (OF_CONTEXT, OF_GIVEN)
            template = certain if read.doubt is None else uncertain
            message = template.format(READS.format(text, read.relationship), HOW_LOADED.get(read.lazy, LAZY), lines)
            fix = QUERY_APART if read.lazy == DYNAMIC else self._load(info, read, is_async=is_async)
        code = "CV045" if read.doubt is None else "CV038"
        return self._entry(code, module, self._line(module, read.node.attr), message, fix)

    def _new_entry(self, info: FunctionInfo, given: NewObject, read: LazyRead) -> Entry:
        """
        Return the entry for what a function reads of an object that another one has just made, and gives it.

        What to do is for the one that made it: that has the session, and may have another name for the object.
        """
        reads = READS.format(self._shown(info.module, read.node), read.relationship)
        message = OF_NEW.format(reads, HOW_LOADED.get(read.lazy, LAZY), given.maker)
        cls, attribute = read.relationship.split(".")
        if read.is_far:
            fix = self._load(info, read, is_async=self._sessions.runs_in_loop(info.name))
        else:
            name, *rest = dotted(read.node.value).split(".")
            holder = ".".join((given.name, *rest)) if given.name and name == given.parameter else "..."
            session = self._one_session(self._symbols.functions[given.maker], set())
            fix = LOAD_THERE.format(given.maker, REFRESH.format(session, holder, attribute))
        if read.lazy != DEFERRED:  # the database may make its value
            fix = f"{fix}, {GIVE_VALUE.format(cls, attribute)}"
        found = self._entry("CV045", info.module, self._line(info.module, read.node.attr), message, fix)
        return replace(found, severity="review")

    def _load(self, info: FunctionInfo, read: LazyRead, *, is_async: bool) -> str:
        """Return what loads a relationship: the options of each object that has some, or else a refresh by name."""
        # Options do nothing for an object that is given, or that is expired since.
        places = {None if one.stage == "given" or one.under == len(one.via) else one.place for one in read.missing}
        if None not in places:
            # Of the statements of one line, that with the most options says on which one the others go.
            known = [one for one in read.missing if not one.via[-1].startswith(".")]
            objects = {(one.at, one.via): one for one in sorted(known, key=lambda one: one.under)}
            options = dict.fromkeys(_options_of(objects[key], read.lazy) for key in sorted(objects))
            return LOAD_WITH.format(" and ".join(options))
        session = self._one_session(info, set().union(*(self._sessions_with(info, one) for one in read.missing)))
        holder = dotted(read.node.value) or "..."
        if read.is_far and is_async:
            context = session.removesuffix(".session")
            has_context = context != session and self._session_in(info, libcst.parse_expression(context)) == session
            return GET_PERMISSIONS.format(holder, context if has_context else "...")
        if read.is_far:
            roles = REFRESH.format(session, holder, "roles")
            return LOAD_EACH.format(roles, holder, REFRESH.format(session, "role", "permissions"))
        call = REFRESH.format(session, holder, read.node.attr.value)
        is_missing = session == SESSION and SESSION not in info.scope.bindings
        is_requested = is_missing and self._symbols.is_run_by_pytest(self._symbols.raw_functions[info.scope])
        return LOAD_BEFORE.format(f"await {call}" if is_async else call) + WITH_FIXTURE * is_requested

    def _one_session(self, info: FunctionInfo, found: set[str]) -> str:
        """
        Return the session that has an object, by its name in a function, from those ``found`` where it comes from.

        When nothing is found it is the only one that the function has. It is ``session`` where that is not settled.
        """
        own = (self._session_in(info, libcst.Name(name)) for name in info.scope.bindings)
        only, *others = found or {name for name in own if name is not None} or {""}
        return "session" if others or not only else only

    def _sessions_with(self, info: FunctionInfo, one: Entity) -> set[str]:
        """Return the sessions that may have an object: that of the context whose user it is, or of what gives it."""
        context = (one.place or "").rpartition(".")[0] if one.stage == "given" else ""
        if context:
            name = self._session_in(info, libcst.parse_expression(context))
            return set() if name is None else {name}
        calls = self._calls_at.get((info.module, *one.at[:2]), ())
        return set().union(*(self._sessions_named_in(info, call) for call in calls))

    def _sessions_named_in(self, info: FunctionInfo, call: libcst.Call) -> set[str]:
        """Return the sessions that a call is made on or given, and those of the contexts that it is given."""
        parts = [call.func.value] if isinstance(call.func, libcst.Attribute) else []
        found = {self._session_in(info, part) for part in (*parts, *(arg.value for arg in call.args))}
        context = argument(call, None, "context")  # nothing may say its type
        if context is not None:
            found.add(_of_context(context))
        return {name for name in found if name is not None}

    def _session_in(self, info: FunctionInfo, node: libcst.BaseExpression) -> str | None:
        """Return the name of a session, or of that of a context: empty when it has none, None for anything else."""
        cls = self._symbols.type_of(node, info.scope)
        if self._is_session(cls):
            return dotted(node)
        return _of_context(node) if self._symbols.is_subclass(cls or "", names.CONTEXT) else None

    def _is_session(self, cls: str | None) -> bool:
        bases = (names.SESSION, names.ASYNC_SESSION)
        return cls is not None and any(self._symbols.is_subclass(cls, base) for base in bases)

    @cached_property
    def _calls_at(self) -> dict[tuple[str, int, int], list[libcst.Call]]:
        """The calls that begin at each place."""
        found: dict[tuple[str, int, int], list[libcst.Call]] = {}
        for site in self._code.calls:
            span = self._symbols.span_of(site.module, site.node)
            found.setdefault((site.module, span.line, span.column), []).append(site.node)
        return found

    # -- legacy queries ----------------------------------------------------------------------------------------

    def queries(self) -> Iterator[Entry]:
        """
        Yield ``CV039`` for each call of ``query`` on a session of code that runs in the event loop.

        It is reported whether or not the function is converted: a function, or the factory of its session, may stay
        sync only because the query is all that it does. Code of the sync side is not reported, where ``query`` still
        works, unless an earlier run made its session an async one. A session that nothing in the function shows to be
        one, as a parameter without annotation, counts where async code gives it. Not seen: ``session.query`` that is
        passed on, and the variable of a comprehension.
        """
        for site in self._reported_queries:
            is_async = self._symbols.origins.is_async_class(self._symbols.type_of(site.node.value, site.scope))
            verb = "is" if is_async else "becomes"
            message = LEFT_QUERY.format(self._shown(site.module, site.node), site.caller, verb)
            # What some callers give an async session is no matter of one side.
            is_kept = site.caller in self._facts.pinned and is_async
            is_test = site.module in self._facts.test_modules
            own = findings.fix_test(site.caller, self._symbols) if is_test else findings.OWN_SYNC
            line, fix = self._line(site.module, site.node.attr), own if is_kept else TRANSLATE
            yield self._entry("CV039", site.module, line, message, fix)

    @cached_property
    def _reported_queries(self) -> list[Site[libcst.Attribute]]:
        calls = [call.site for call in self._calls if call.method == QUERY and self._becomes_async(call)]
        missing = self._analysis.missing
        calls += (one for one in self._code.calls if one.node in missing and missing[one.node].target == QUERY)
        return [_at(site, libcst.ensure_type(site.node.func, libcst.Attribute)) for site in calls]

    def _becomes_async(self, call: SessionCall) -> bool:
        holder, facts = call.site.caller, self._facts
        if holder in facts.in_task or is_inside(holder, self._analysis.excluded):
            return False
        holder_of_query = libcst.ensure_type(call.site.node.func, libcst.Attribute).value
        is_async_today = self._symbols.origins.is_async_today(holder_of_query, call.site.scope)
        if holder in facts.pinned:  # what it does with that session has an entry, which speaks for this as well
            return is_async_today and holder not in {item.holder for item in self._analysis.blocked}
        if call.state != "unchanged":
            return call.state == "async"
        if is_async_today:
            return True
        if call.needs and self._sessions.is_rewritten(call.needs):
            return True
        return holder in self._analysis.in_event_loop and call.needs.isdisjoint(facts.failing)

    # -- functions that stay sync ------------------------------------------------------------------------------

    def kept_functions(self) -> Iterator[Entry]:
        """
        Yield ``CV021`` for each function that stays sync and uses a session, unless it has a finding already.

        To use a session is to enter it, or to call a method that ``AsyncSession`` lacks or makes a coroutine: with
        ``add`` and the like, or when it only gives a transaction, the function works with either session. A call whose
        coroutine something runs, as in ``bridge.wait(session.flush())``, is one of an async session, and right. A sync
        session that blocks the event loop has a finding of the special rewrites, and so has a method that is missing.
        One that code out of sight may give an async session loses what it does with it: its entry is one to correct,
        and no question, also when other code gives it a sync one. A function that SQLAlchemy, or the bridge of kwik,
        gives the sync session inside an async one is as it has to be, and so is one of the tests that has a sync
        session. A task of Celery that is not split has rules of its own, with the functions in it and those that only
        it leads to; one that is split is a coroutine function here.

        One that makes a ``Context`` with a sync session has a ``CV027`` in its place, whatever it does with the
        session, also in the tests: 2.0 refuses that.

        There is no entry for what the setting ``keep_sync`` names, when no session of async code comes to it: whoever
        wrote the setting knows that it stays sync. A context has none but an async one in 2.0, so one that takes a
        context keeps its entry.

        Not seen: a function that only makes a session, or passes one on, to code that is reported itself or that is
        not in the project; code of a module or class; engines and connections; a session that nothing in the function
        shows to be one; and the async session of an object whose method the bridge runs, as in
        ``call_sync(session, Library(session).run)``. A function that is ``async def`` already is not one that stays
        sync.
        """
        # The entry of a session factory on an async engine is where that is made.
        rewritten = self._analysis.factory_sites.keys() | self._analysis.maker_calls.keys()
        makers = [use for use in self._facts.uses.uses if use.kind == "maker"]
        wrong = {use.site for use in makers if use.is_today or (use.needs and use.needs <= rewritten)}
        on_async_engine = {
            site.caller
            for site in self._code.calls
            if any(self._place(module, value) in wrong for module, value in self._values_of(site.node.func, site.scope))
        }
        told, with_sync = set[str](), self._facts.session_dependencies.with_sync
        for info, uses in self._kept.items():
            has_own, is_async = all(use.is_own for use in uses), any(use.shared for use in uses)
            is_async = is_async or info.name in on_async_engine
            reason, fix = self._why_sync(info.name, has_own=has_own, is_async=is_async)
            is_told = reason == ONLY_TASKS and info.name in self._from_left_tasks
            if (is_told or info.name in self._facts.of_left_tasks) and not is_async:
                continue
            if fix.endswith(NOTHING_TO_DO) and info.name in self._asked_to_change and not uses[-1].is_refused:
                continue
            is_sure = info.name in self._analysis.out_of_sight or fix == findings.IN_STORE
            has_context = any(self._symbols.is_subclass(one.type or "", names.CONTEXT) for one in info.parameters)
            is_refused = any(use.is_refused for use in uses)
            if self._config.matches_keep_sync(info.name) and not (is_async or is_sure or has_context or is_refused):
                continue
            code, says = "CV021", f"uses a session, as in `{uses[0].text}`"
            if is_refused:
                code, says = "CV027", REFUSED
                fix = OTHER_OBJECT if fix.endswith(NOTHING_TO_DO) else f"{fix}; {OTHER_OBJECT}"
            asking = self._sources.get(info.name)
            if asking is None and code == "CV021" and fix == NOTHING_TO_DO and info.name in with_sync:
                continue  # it has the entry of a dependency
            if asking is not None and not is_sure and code == "CV021":
                says_so, instead = asking
                reason, fix = f"{reason}, and {says_so}", MAKE_SOURCE_ASYNC.format(instead)
            message = f"`{info.name}` stays sync and {says}: {reason}"
            found = self._entry(code, info.module, info.span.line, message, fix)
            told.add(info.name)
            yield replace(found, severity="edit") if is_sure or asking is not None else found
        yield from self._plain_dependencies(told)

    @cached_property
    def _refused(self) -> dict[str, tuple[Site[libcst.BaseExpression], list[str]]]:
        """
        The coroutine functions that give a ``Context`` a sync session, each with the first one and the sources of all.

        Where the session itself has an entry, and in tests, which have rules of their own, there is none.
        """
        found: dict[str, tuple[Site[libcst.BaseExpression], list[str]]] = {}
        for site in self._code.calls:
            info, value = site.owner, context_session(site, self._symbols)
            if value is None or not value.is_sync or not self._analysis.can_await(info) or info is None:
                continue
            session = argument(site.node, 0, names.CONTEXT_SESSION)
            if session is None or site.module in self._facts.test_modules:
                continue
            place = replace(site, node=session)
            if not self._is_of_reported(_Use(place, "", is_own=True)):
                _, sources = found.setdefault(info.name, (place, []))
                sources += self._analysis.transactions.flow.sync_sources(session, site.scope)
        return found

    @cached_property
    def _sources(self) -> dict[str, tuple[str, str]]:
        """The functions whose sync session has to be an async one: why, and what to do in another place."""
        own = self._analysis.own_apps
        given = {name: site.caller for site, name in reversed(own.given_to_sync.values())}
        found = {name: (REPLACED.format(test), f"in the test, {GIVE_SYNC_THERE}") for name, test in given.items()}
        users = {name: own.in_contexts[name] for _, name in own.replaced.values() if name in own.in_contexts}
        found |= {name: (AS_SOURCE.format(user), GIVE_ANOTHER.format(user)) for name, user in users.items()}
        needing = [(source, name) for name, (_, sources) in reversed(self._refused.items()) for source in sources]
        found |= {source: (AS_SOURCE.format(name), GIVE_ANOTHER.format(name)) for source, name in needing}
        for item in self._analysis.blocked:
            if item.sources and item.code is not None:
                user = item.holder if item.reason in findings.WITH_SOURCES else item.target  # or a class
                says = AS_SOURCE_OF_EITHER.format(user), KEEP_APART.format(user)
                found = dict.fromkeys(item.sources, says) | found
        return found

    def refused_contexts(self) -> Iterator[Entry]:
        """Yield ``CV027`` for each coroutine function that makes a ``Context`` with a sync session, at the call."""
        for name, (site, sources) in self._refused.items():
            given = findings.quoted(dict.fromkeys(sources)) if sources else ""
            which = FROM.format(given) if given else IS_SYNC.format(self._shown(site.module, site.node))
            line = self._line(site.module, site.anchor)
            yield self._entry("CV027", site.module, line, f"`{name}` {REFUSED}: {which}", ASYNC_FOR_CONTEXT)

    def _plain_dependencies(self, told: Collection[str]) -> Iterator[Entry]:
        """
        Yield ``CV021`` for each dependency or route that stays sync and gets the session or the store: an edit.

        One that has an entry already, or is ``told`` of, has none: what that asks for makes it a coroutine function, or
        says why it is none. kwik 2.0 refuses to start with it. One that works on a sync engine as well needs a thread
        for this work as a coroutine function.
        """
        analysis, facts = self._analysis, self._facts
        told = {*told, *analysis.split_needed}
        told |= {item.holder for item in analysis.blocked if item.code in OWN_FINDINGS}
        for name, others in facts.session_dependencies.others.items():
            if name in analysis.to_async or name in told:
                continue
            info, message, fix, more = self._symbols.functions[name], STOPS_START.format(name), MAKE_ASYNC, ""
            if others:
                more = self._about_first(others)
            elif (reason := analysis.sync_only.get(name)) in FIXES:
                more = f"; {FIXES[reason]}"
            if same := self._symbols.redefinitions.get(name):
                more = EACH_DEFINITION.format(findings.listed([str(one.span.line) for one in same])) + more
            if (work := facts.session_dependencies.with_sync.get(name)) is None:
                fix += more
            else:
                place = "" if work.caller == name else f" in `{work.caller}`"
                message = STOPS_START_WITH_SYNC.format(name, f"`{self._shown(work.module, work.node.func)}`{place}")
                fix = KEEP_OUT_OF_LOOP.format(more)
            yield replace(self._entry("CV021", info.module, info.span.line, message, fix), severity="edit")

    def _about_first(self, uses: Iterable[OtherUse]) -> str:
        """
        Return what else to do for the uses of a dependency that are not right once this is a coroutine function.

        It names the first call and the first one of a thread, and without both the first place that hands it on. A call
        is right when something awaits its coroutine already, but for that of a thread, which does not run it. Where
        there may be another function in its place, as when a factory gives one of several, it says what decides that.
        """
        first: dict[tuple[str, bool], OtherUse] = {}
        for use in uses:
            call = use.call
            key = "given" if call is None else "thread" if call.kind == "thread" else "call", use.doubt is None
            is_run = call is not None and call.kind in RUN_AT_ONCE
            if key not in first and not (is_run and self._fates.is_used(call.node, call.module, call.caller)):
                first[key] = use
        text = ""
        for kind, (what, where) in (("call", AWAIT_CALLS), ("thread", AWAIT_WITHOUT_THREAD)):
            certain, other = first.get((kind, True)), first.get((kind, False))
            text += what if certain or other else ""
            text += where.format(certain.holder, certain.line) if certain else ""
            text += self._if_it_is(ONE_OF_SEVERAL, other) if other else ""
        if not text and (use := first.get(("given", True)) or first.get(("given", False))):
            text = AWAIT_GIVEN.format(use.holder, use.line) + self._if_it_is(GIVEN_OF_SEVERAL, use)
        return text

    def _if_it_is(self, form: str, use: OtherUse) -> str:
        """Return what decides whether a place is about a function, nothing when it is for certain."""
        if (doubt := use.doubt) is None:
            return ""
        shown, others = self._shown(doubt.module, doubt.node), findings.listed(doubt.others)
        condition = OF_FACTORY.format(doubt.factory, others) if doubt.factory else OF_VALUE.format(shown, others)
        return form.format(shown, use.holder, use.line) + condition

    @cached_property
    def _fates(self) -> Coroutines:
        return Coroutines(self._facts, self._analysis.to_async)

    def _values_of(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[tuple[str, libcst.BaseExpression]]:
        """Yield what a variable or an attribute is assigned in sight, each with its module."""
        symbols, bindings = self._symbols, [*self._symbols.variable_bindings(self._symbols.resolve(node, scope))]
        if isinstance(node, libcst.Name):
            bindings += symbols.possible_bindings(node.value, scope)[1]
        elif isinstance(node, libcst.Attribute) and (cls := symbols.type_of(node.value, scope)) is not None:
            bindings += [binding for binding, _ in symbols.attribute_bindings(cls, node.attr.value)]
        for binding in bindings:
            if isinstance(binding, Assigned) and binding.value is not None:
                yield binding.scope.module, binding.value

    @cached_property
    def _kept(self) -> dict[FunctionInfo, list[_Use]]:
        """The functions that stay sync, use a session and have no finding, with what they do with it."""
        covered = {item.holder for item in self._analysis.blocked if item.code in OWN_FINDINGS}
        covered |= self._analysis.split_needed.keys() | {site.caller for site in self._reported_queries}
        covered |= {item.function for item in self._facts.roots.unfollowed if item.problem == OUTSIDE_TESTS}
        covered |= {user for made in self._analysis.sync_sessions.values() for user in made.users}
        # What an event handler gives the wrong session is right with the one that the handler is given.
        in_handlers = {item.target for item in self._analysis.blocked if item.reason == findings.OF_HANDLER}
        covered |= in_handlers - self._analysis.out_of_sight.keys()
        covered |= (self._calling_kept | self._analysis.giving_to_kept) - self._analysis.out_of_sight.keys()
        passed_on = self._analysis.passed_on
        covered |= {name for names in passed_on.values() for name in names} - self._analysis.out_of_sight.keys()
        covered |= self._analysis.unresolved.dropping | self._analysis.right_elsewhere
        # Of a method, the analysis may have an entry for what kwik or a library does with it.
        at = {(item.path, item.line) for item in self._analysis.entries if item.code in OWN_FINDINGS}
        found: dict[FunctionInfo, list[_Use]] = {}
        uses = self._session_uses()
        for use in uses:
            info = use.site.owner
            if not isinstance(info, FunctionInfo) or info.name in covered or not self._stays_sync(info):
                continue
            if info.name in self._told_by_tests:
                continue
            if (self._symbols.index.modules[info.module].path, info.span.line) in at:
                continue
            is_wrong = use.is_refused or not self._is_right(info, is_own=use.is_own)
            if is_wrong and not self._is_of_reported(use):
                found.setdefault(info, []).append(use)
        # Of one that only passes the session on, it is the first call that does.
        passing = {name: passed_on[name] for name in passed_on.keys() & self._analysis.out_of_sight.keys() - covered}
        nodes = {edge.node for edge in self._facts.graph.edges if edge.callee in passing.get(edge.caller, ())}
        for site in self._code.calls if nodes else ():
            info = site.owner
            if site.node in nodes and isinstance(info, FunctionInfo) and info not in found:
                found[info] = [_Use(site, self._shown(site.module, site.node.func), is_own=False, shared=frozenset())]
        # One that returns the function which uses the session calls none.
        for info in (self._symbols.functions[name] for name in sorted(passing)):
            if info not in found and (inner := [use for use in uses if use.site.caller in passing[info.name]]):
                found[info] = inner[:1]
        return found

    @cached_property
    def _calling_kept(self) -> frozenset[str]:
        """Those that call a coroutine function from a table have to change, as the entry of the table says."""
        return frozenset(site.caller for site in self._code.calls if site.node in self._analysis.of_kept)

    @cached_property
    def _asked_to_change(self) -> set[str]:
        """
        The functions that the entry of something else asks to change, whatever their session is.

        They call a coroutine from a table or an object, or enter a context manager that has to become an async one.
        """
        analysis, symbols = self._analysis, self._symbols
        managers = {item.holder for item in analysis.blocked if item.reason == findings.MANAGES and item.cause is None}
        found = {*self._calling_kept}
        for site in self._code.entered if managers else ():
            called = symbols.functions_behind(site.node.func, site.scope) if isinstance(site.node, libcst.Call) else ()
            found |= {site.caller for info in called if info.name in managers}
        return found

    @cached_property
    def _told_by_tests(self) -> frozenset[str]:
        """The functions of the tests that only tests with a ``CV054`` lead to, which says what to do about them."""
        facts, symbols = self._facts, self._symbols
        left = {item.holder for item in self._analysis.blocked if item.code == "CV054"} & facts.left.keys()
        run = {
            name
            for name, info in symbols.functions.items()
            if symbols.is_run_by_pytest(symbols.raw_functions[info.scope])
        }
        others = run - left
        return frozenset(filter(facts.is_test_code, self._reached_from(left) - self._reached_from(others)))

    def _is_of_reported(self, use: _Use) -> bool:
        """Tell whether a session is a sync one that has to be another one: the entry of what makes it says so."""
        made, node = self._analysis.sync_sessions, use.site.node
        if isinstance(node, libcst.Call) and isinstance(node.func, libcst.Attribute):
            node = node.func.value
        flow = self._analysis.transactions.flow
        behind = flow.behind((node, use.site.scope)) if made else ()
        return any(one in made for placed in behind for one, _ in (placed, *flow.entered_as(*placed)))

    def _session_uses(self) -> list[_Use]:
        """Return where a session is used, in the order of the source."""
        shared = {
            place
            for place, factory in self._facts.uses.factories.items()
            if isinstance(call := factory.code.node, libcst.Call)
            and any(
                self._symbols.is_app_session_factory(func, factory.code.scope)
                for func in (call.func, *(value for _, value in self._values_of(call.func, factory.code.scope)))
            )
        }

        def use(site: Site[libcst.BaseExpression], text: str, needs: frozenset[CallSite], *, is_sync: bool) -> _Use:
            return _Use(site, text, is_sync or (bool(needs) and needs.isdisjoint(shared)), needs & shared)

        found: list[_Use] = []
        told = {item.site for item in self._analysis.blocked if item.code == "CV011"}
        for call in self._calls:
            if call.site.node in self._facts.uses.run_by or self._place(call.site.module, call.site.node) in told:
                continue
            method = method_of(ASYNC_SESSION, call.method, self._symbols.manifest)
            is_used = method is None or method.awaitable or method.context_manager
            # What code of 2.0 keeps of an async session, and awaits elsewhere, is no use of a sync one.
            is_held = self._place(call.site.module, call.site.node) in self._analysis.run_sites
            if is_used and not is_held and not self._is_told(call, method):
                text = self._shown(call.site.module, call.site.node.func)
                needs = call.needs if call.state == "unchanged" else frozenset()
                found.append(use(call.site, text, needs, is_sync=call.state == "sync"))
        for site in self._code.entered:
            if self._enters_session(site):
                value = self._symbols.origins.entered(site.node, site.scope)
                text = f"with {self._shown(site.module, site.node)}"
                found.append(use(site, text, self._facts.uses.sites_of(value), is_sync=value.is_sync))
        found += [_Use(site, "", is_own=True, is_refused=True) for site in self._code.calls if self._is_refused(site)]
        return sorted(found, key=lambda use: (use.site.module, self._line(use.site.module, use.site.node), use.text))

    def _is_told(self, call: SessionCall, method: SessionMethod | None) -> bool:
        """
        Tell whether the special rewrites say what to do with a call, if anything.

        They do of a method that ``AsyncSession`` lacks, but for ``query``, and of a transaction that is begun here and
        that no ``with`` enters: the function then works with an async session, like one that calls ``add``.
        """
        site, analysis = call.site, self._analysis
        is_left = method is None or (method.context_manager and site.node not in self._entered)
        if call.state == "sync" or call.method == QUERY or not is_left or analysis.stays(site.owner, site.module):
            return False
        return analysis.is_async(libcst.ensure_type(site.node.func, libcst.Attribute).value, call.needs, site.scope)

    @cached_property
    def _entered(self) -> set[libcst.CSTNode]:
        return {site.node for site in self._code.entered}

    def _is_refused(self, site: Site[libcst.Call]) -> bool:
        """
        Tell whether a call makes a ``Context`` of kwik with a sync session.

        On the sync side each one is, and so is one from a factory of kwik that stays sync.
        """
        value = context_session(site, self._symbols)
        if value is None:
            return False
        is_pinned = isinstance(site.owner, FunctionInfo) and site.owner.name in self._facts.pinned
        needs = self._facts.uses.sites_of(value)
        return is_pinned or value.is_sync or (bool(needs) and not self._sessions.is_rewritten(needs))

    def _enters_session(self, site: Site[libcst.BaseExpression]) -> bool:
        if self._code.is_bound(site.node):
            return False
        node, symbols = site.node, self._symbols
        if isinstance(node, libcst.Call) and symbols.resolve(node.func, site.scope) in names.SESSION_CONTEXTS:
            return True
        return self._is_session(symbols.type_of(node, site.scope))

    def _stays_sync(self, info: FunctionInfo) -> bool:
        analysis = self._analysis
        is_left = info.name in self._facts.in_task or is_inside(info.name, analysis.excluded)
        return not analysis.can_await(info) and not is_left

    def _is_right(self, info: FunctionInfo, *, is_own: bool) -> bool:
        """Tell whether a function that stays sync has the sync session that a test, or SQLAlchemy, has to give it."""
        if info.module in self._facts.test_modules and (is_own or info.name in self._facts.pinned):
            return True
        return not is_own and info.name in self._lent

    def _reached_from(self, starts: Iterable[str]) -> frozenset[str]:
        return frozenset(nearest({name: name for name in starts}, self._facts.called))

    @cached_property
    def _lent(self) -> frozenset[str]:
        """The functions of the application that only SQLAlchemy gives a session: the sync one inside an async one."""
        facts, functions, analysis = self._facts, self._symbols.functions, self._analysis
        starts = {name for name, reason in analysis.sync_only.items() if reason in WITH_SYNC_SESSION}
        others = {name for name in facts.sync_roots if name not in functions or not facts.is_test_code(name)}
        others |= analysis.out_of_sight.keys() | analysis.given_away.keys()
        for item in facts.graph.references:
            if self._is_in_bridge(item):
                (others if self._is_handed_async(item) else starts).add(item.function)
        for edge in facts.graph.edges:
            if edge.node in facts.uses.in_run_sync:
                starts.add(edge.callee)
            elif edge.node in facts.uses.sync_calls and not facts.is_for_tests(edge.module, edge.callee):
                others.add(edge.callee)
        return self._reached_from(starts) - self._reached_from(others)

    def _is_in_bridge(self, item: ValueReference) -> bool:
        """Tell whether a function is the one that ``kwik.bridge.call_sync`` runs."""
        if item.receiver is None or argument(item.receiver, 1) not in (item.node, item.call):
            return False
        scope = self._symbols.scope_named(item.holder, item.module, item.span)
        return self._symbols.resolve(item.receiver.func, scope) == names.BRIDGE_CALL

    def _is_handed_async(self, item: ValueReference) -> bool:
        """Tell whether the bridge gives a function an async session or a context, and not the sync one inside it."""
        symbols, scope = self._symbols, self._symbols.scope_named(item.holder, item.module, item.span)
        in_partial = () if item.call in (None, item.receiver) else item.call.args[1:]
        given = [arg.value for arg in (*item.receiver.args[2:], *in_partial)]
        return any(
            not symbols.origins.value(node, scope).is_sync
            for node in given
            if self._is_session(cls := symbols.type_of(node, scope)) or symbols.is_subclass(cls or "", names.CONTEXT)
        )

    @cached_property
    def _from_tasks(self) -> frozenset[str]:
        """The functions that tasks of Celery lead to."""
        return self._reached_from(self._facts.tasks)

    @cached_property
    def _from_left_tasks(self) -> frozenset[str]:
        """Those that only tasks lead to which are left as they are: the entry of the task is about them too."""
        tasks = self._facts.tasks
        return self._from_tasks - self._reached_from(name for name in tasks if not self._analysis.is_in_left_task(name))

    def _why_sync(self, function: str, *, has_own: bool, is_async: bool) -> tuple[str, str]:  # noqa: PLR0911
        """
        Return why a function stays sync, and what to do: nothing when its sessions are sync ones of its own.

        With ``is_async`` one of them is on an async engine, or comes from the factory of the application.
        """
        has_own = has_own and not is_async
        facts, fix = self._facts, NOTHING_TO_DO if has_own else OWN_SESSION
        if self._config.matches_keep_sync(function):
            return "the `keep_sync` setting keeps it sync", fix
        label, reason = facts.pinned.get(function), self._analysis.out_of_sight.get(function)
        if facts.kept.get(function) == EXTERNAL_OVERRIDE:
            return "a library calls it without awaiting it" + ("" if reason is None else f", and {reason}"), fix
        kind = facts.sync_only.get(function)
        if kind == STORE_FACTORY:
            return f"it cannot await ({kind}), and kwik gives it an async session", findings.IN_STORE
        if kind is not None and (kind not in WITH_SYNC_SESSION or reason is None):
            return f"it cannot await ({kind})", fix
        if reason is not None:
            keeps = OF_SQLALCHEMY.get(kind or "", label)
            return reason, AWAIT_THERE if keeps is None else SPLIT_THERE.format(keeps)
        if label is not None:
            if label in facts.sync_roots:
                return f"it is reached from `{label}`, which stays sync", fix
            return f"`{label}` gives it, or what calls it, a sync session", OWN_SESSION if is_async else NOTHING_TO_DO
        if function in self._analysis.in_event_loop:
            return "its session is a sync one", fix
        if function in self._from_tasks:
            return ONLY_TASKS, fix
        root = f"{ADD_ROOT}: {NOTHING_TO_DO}" if has_own else f"{ADD_ROOT}, or {OWN_SESSION.partition(':')[0]}"
        return self._analysis.given_away.get(function, "nothing in sight runs it in the event loop"), root


def _of_context(node: libcst.BaseExpression) -> str:
    """Return the name of the session of a context, empty when the context has none."""
    name = dotted(node)
    return name and f"{name}.session"


def _options_of(missing: Entity, lazy: str) -> str:
    """Return the loader options that load what is missing, and where they go."""
    *way, last = missing.via[missing.under :]
    last = f"undefer({last})" if lazy == DEFERRED else f"selectinload({last})"
    text = ".".join([*(f"selectinload({step})" for step in way), last])
    text = UNDER.format(text, missing.via[missing.under - 1]) if missing.under else f"`{text}`"
    return f"{text} in {missing.place or IN_OPTIONS}"


def _at[Node: libcst.CSTNode](site: Site[libcst.Call], node: Node) -> Site[Node]:
    """Return the place of a part of a call."""
    return replace(site, node=node, anchor=node)  # type: ignore[return-value]


class _Imports(libcst.CSTVisitor):
    """Collects the imports of removed names in a module."""

    def __init__(self, package: str, removed: Mapping[str, Symbol]) -> None:
        super().__init__()
        self.found: list[tuple[libcst.CSTNode, str]] = []
        self._package = package
        self._removed = removed

    def _module(self, path: str) -> str | None:
        """Return the removed module that ``path`` is, or is in."""
        parts = path.split(".")
        prefixes = (".".join(parts[:count]) for count in range(len(parts), 0, -1))
        return next((name for name in prefixes if name in self._removed), None)

    def visit_Import(self, node: libcst.Import) -> bool:
        for alias in node.names:
            if (name := self._module(get_full_name_for_node(alias.name) or "")) is not None:
                self.found.append((alias, name))
        return False

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> bool:
        path = get_absolute_module_from_package_for_import(self._package, node) or ""
        if (module := self._module(path)) is not None:
            self.found.append((node, module))
        elif not isinstance(node.names, libcst.ImportStar):
            for alias in node.names:
                name = f"{path}.{get_full_name_for_node(alias.name)}"
                if name in self._removed:
                    self.found.append((alias, name))
        return False
