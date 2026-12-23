"""
Where the event loop and sync code enter a project.

An async root is a function that the framework, a test or the configuration says to run in the event loop, or that is
``async def`` already. A sync root is one that must stay sync. Each has its reason, a text that reports show.

A registration counts when both ends are proven: what it is made on is a router, an application, or another object of a
known class, and what it is given leads to a function. The others are listed in ``Roots.unfollowed``.

The scripts and entry points of ``pyproject.toml`` are no roots of either side. As a sync root, one would keep sync all
that it leads to, which async code may use as well. The analysis reports those that are converted, with
``runner.script`` as the way to start them.
"""

from __future__ import annotations

import sys
from dataclasses import astuple, dataclass, field
from typing import TYPE_CHECKING

import libcst
from libcst import matchers

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import CallableReader
from kwik_migrate.convert.calls import CONSTRUCTORS, CallGraph
from kwik_migrate.convert.hidden_names import HiddenNames
from kwik_migrate.convert.inference import AWAITING, TYPING, UNITTEST, UNKNOWN, argument, without_subscript
from kwik_migrate.convert.scopes import LOCALS, Assigned
from kwik_migrate.convert.symbols import ClassInfo

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, Span, SymbolIndex

ROUTE = "route handler"
WEBSOCKET = "websocket handler"
DEPENDENCY = "dependency"
LIFESPAN = "lifespan"
SEED = "database seeding"
EXCEPTION_HANDLER = "exception handler"
MIDDLEWARE = "middleware"
EVENT_HANDLER = "startup or shutdown handler"
BACKGROUND_TASK = "background task"
DROP_RESULTS = frozenset({ROUTE, WEBSOCKET, LIFESPAN, EXCEPTION_HANDLER, EVENT_HANDLER, BACKGROUND_TASK})
"""Why the framework calls a function of which no code gets the result: of a plain one, it awaits nothing."""
CONFIGURED = "async_roots setting"
TEST = "test"
FIXTURE = "test fixture"
ALREADY_ASYNC = "already async def"
REASONS = (
    ROUTE,
    WEBSOCKET,
    DEPENDENCY,
    LIFESPAN,
    SEED,
    EXCEPTION_HANDLER,
    MIDDLEWARE,
    EVENT_HANDLER,
    BACKGROUND_TASK,
    CONFIGURED,
    TEST,
    FIXTURE,
    ALREADY_ASYNC,
)
"""The reasons of async roots; a function that has several is reported with the first."""
SERVED = frozenset(REASONS[: REASONS.index(CONFIGURED)])
"""Those of what an application registers: it runs in the event loop, or in a thread that works for it."""

KEEP_SYNC = "keep_sync setting"
EXTERNAL_OVERRIDE = "override of external base"

UNKNOWN_RECEIVER = "registered on an object that is not known to be a router, an application or a set of tasks"
UNKNOWN_TARGET = "registers something that is not known to be a function"
LAMBDA = "registers a lambda"
PASSED_ON = "passes on, or gives another name to, what registers functions"
UNPACKED = "built from unpacked arguments, which may register functions"
UNKNOWN_BASE = "in a class with a base that is not known, which may run its tests in another way"
OUTSIDE_TESTS = "defined outside the path of the tests"

VERBS = frozenset({"get", "post", "put", "patch", "delete", "options", "head", "trace"})
DECORATORS = dict.fromkeys((*VERBS, "api_route", "route"), ROUTE) | {
    "websocket": WEBSOCKET,
    "websocket_route": WEBSOCKET,
    "exception_handler": EXCEPTION_HANDLER,
    "middleware": MIDDLEWARE,
    "on_event": EVENT_HANDLER,
}
"""The methods of routers and applications whose result registers a function."""

ADDERS = {
    "add_api_route": (ROUTE, 1, "endpoint"),
    "add_route": (ROUTE, 1, "endpoint", "route"),
    "add_api_websocket_route": (WEBSOCKET, 1, "endpoint"),
    "add_websocket_route": (WEBSOCKET, 1, "endpoint", "route"),
    "add_exception_handler": (EXCEPTION_HANDLER, 1, "handler"),
    "add_event_handler": (EVENT_HANDLER, 1, "func"),
    "add_middleware": (MIDDLEWARE, 0, "middleware_class"),
    "add_task": (BACKGROUND_TASK, 0, "func"),
}
"""The methods that register one of their arguments, with its position and its names."""

BUILDERS = {
    "starlette.background.BackgroundTask": (BACKGROUND_TASK, 0, "func"),
    "starlette.routing.Route": (ROUTE, 1, "endpoint"),
    "starlette.routing.WebSocketRoute": (WEBSOCKET, 1, "endpoint"),
    "fastapi.routing.APIRoute": (ROUTE, 1, "endpoint"),
    "fastapi.routing.APIWebSocketRoute": (WEBSOCKET, 1, "endpoint"),
    "starlette.middleware.Middleware": (MIDDLEWARE, 0, "cls"),
    "fastapi.middleware.Middleware": (MIDDLEWARE, 0, "cls"),
}
"""The classes whose constructor registers one of its arguments."""

OPTIONS = {"lifespan": LIFESPAN, "seed_db": SEED}
"""The arguments of an application or router that are one function; only ``Kwik`` has the second one."""
OPTION_LISTS = {"on_startup": EVENT_HANDLER, "on_shutdown": EVENT_HANDLER, "exception_handlers": EXCEPTION_HANDLER}
"""Those that are a list of functions, or a dictionary with functions as values."""

CLASS_METHODS = {
    MIDDLEWARE: ("__call__", "dispatch"),
    ROUTE: (*CONSTRUCTORS, *sorted(VERBS)),
    WEBSOCKET: (*CONSTRUCTORS, "on_connect", "on_receive", "on_disconnect"),
}
"""What runs of a class that is registered, besides its constructor: routes may be the endpoint classes of Starlette."""

APPLICATIONS = (names.API_ROUTER, names.FASTAPI, names.STARLETTE, names.KWIK)
TASK_LISTS = (
    "fastapi.BackgroundTasks",
    "fastapi.background.BackgroundTasks",
    "starlette.background.BackgroundTasks",
)
HTTP_MIDDLEWARE = "starlette.middleware.base.BaseHTTPMiddleware"
MOCKS = ("unittest.mock.", "mock.")

KNOWN_CLASSES = names.EXTERNAL_CLASSES | {*APPLICATIONS, *TASK_LISTS}
OVERRIDES = "dependency_overrides"
"""The attribute of an application with the functions it calls in the place of its dependencies."""
COPIES = frozenset({"builtins.dict", "copy.copy", "copy.deepcopy"})
SETTERS = {"setdefault": (1, "default"), "setitem": (2, "value")}
"""The methods that put one function in it: of the dictionary, and of ``monkeypatch`` with the dictionary."""

PLAIN_BASES = frozenset(
    {
        *("pydantic.BaseModel", "pydantic.main.BaseModel", "pydantic.RootModel", "pydantic.root_model.RootModel"),
        *("pydantic.BaseSettings", "pydantic_settings.BaseSettings", "pydantic_settings.main.BaseSettings"),
        *(
            f"sqlalchemy.orm.{module}{name}"
            for module in ("", "decl_api.")
            for name in ("DeclarativeBase", "DeclarativeBaseNoMeta", "MappedAsDataclass")
        ),
        *("sqlalchemy.ext.asyncio.AsyncAttrs", names.DECLARATIVE_BASE),
    }
)
PLAIN_MODULES = ("builtins", "abc", "enum", "dataclasses", "collections", "kwik", *TYPING)
"""The modules, with their submodules, whose classes do not call the methods an application adds to them."""


@dataclass(frozen=True)
class Unfollowed:
    """
    A registration that gives no root, or not all of them.

    ``kind`` is the reason its functions would have, and ``problem`` one of the texts of this module. ``function`` is
    the innermost function around it, None in the body of a module or class.
    """

    kind: str
    problem: str
    module: str
    function: str | None
    span: Span


@dataclass(frozen=True)
class Roots:
    """The roots of a project, by qualified name and in alphabetical order. A function may be a root of both sides."""

    async_roots: dict[str, str]
    """Each async root with its first reason, in the order of ``REASONS``."""
    sync_roots: dict[str, str]
    async_reasons: dict[str, tuple[str, ...]]
    """Each async root with all its reasons."""
    unfollowed: tuple[Unfollowed, ...]
    """In the order of the source, module by module."""
    helpers: frozenset[str]
    """The private methods of classes with an external base that only other methods of the class use."""
    graph: CallGraph = field(repr=False, compare=False)


def find_roots(symbols: SymbolIndex, config: Config, manifest: Manifest) -> Roots:
    """Return the roots of the project ``symbols`` describes."""
    graph = CallGraph.build(symbols)
    bases = _Bases(symbols, manifest)
    found = _Registrations(symbols, graph, bases, config)
    for info in symbols.function_of.values():
        if config.matches_async_root(info.name):
            found.add(info.name, CONFIGURED)
        if info.pytest_role is not None and not _is_run_by_unittest(info, symbols):
            is_inside = info.module in symbols.test_modules or config.matches_async_root(info.name)
            _add_test(info, found, is_inside=is_inside)
        if info.is_async:
            found.add(info.name, ALREADY_ASYNC)
    found.unfollowed.update(_tests_with_an_unknown_base(symbols, found, bases))
    sync_roots: dict[str, str] = {}
    helpers = _find_helpers(symbols, graph, bases)
    for info in symbols.function_of.values():
        if config.matches_keep_sync(info.name):
            sync_roots[info.name] = KEEP_SYNC
        elif info.name in found.reasons or info.name in helpers:
            continue
        elif _is_run_from_outside(info, symbols, bases):
            sync_roots[info.name] = EXTERNAL_OVERRIDE
    reasons = {name: tuple(filter(found.reasons[name].__contains__, REASONS)) for name in sorted(found.reasons)}
    return Roots(
        async_roots={name: first for name, (first, *_) in reasons.items()},
        sync_roots=dict(sorted(sync_roots.items())),
        async_reasons=reasons,
        unfollowed=tuple(
            sorted(found.unfollowed, key=lambda item: (item.module, astuple(item.span), item.kind, item.problem))
        ),
        helpers=frozenset(helpers - sync_roots.keys()),
        graph=graph,
    )


def is_lost_in_unittest(info: FunctionInfo, symbols: SymbolIndex) -> bool:
    """
    Tell whether a function is a coroutine that ``unittest`` runs as a test, and does not await.

    That is not known of a class of another library, which may await its tests, as ``aiounittest`` does.
    """
    is_test = info.is_async and info.node.name.value.startswith("test") and _is_run_by_unittest(info, symbols)
    bases = _bases_of_unittest(info.class_name or "", symbols) if is_test else []
    return is_test and all(one.startswith("unittest.") and not one.endswith(AWAITING) for one in bases)


def _is_run_by_unittest(info: FunctionInfo, symbols: SymbolIndex) -> bool:
    """Tell whether a class of ``unittest`` runs a test or fixture, also of a base class: it does not await it."""
    is_test = info.pytest_role is not None or info.node.name.value.startswith("test")
    return is_test and info.class_name is not None and is_of_unittest(info.class_name, symbols)


def is_of_unittest(cls: str, symbols: SymbolIndex, *, base: str = UNITTEST) -> bool:
    """
    Tell whether a class of the project, or one that derives from it, is one of ``unittest``, by the names.

    ``base`` is how the name of the class of ``unittest`` ends: that of any, or of the one that awaits its tests.
    """
    return any(one.endswith(base) for one in _bases_of_unittest(cls, symbols))


def _bases_of_unittest(cls: str, symbols: SymbolIndex) -> list[str]:
    """Return the classes outside the project with such a name that a class, or one that derives from it, has."""
    order = (one for name in (cls, *symbols.subclasses(cls)) for one in symbols.order_behind(name))
    return [one for one in order if one not in symbols.classes and one.endswith(UNITTEST)]


def _is_run_from_outside(info: FunctionInfo, symbols: SymbolIndex, bases: _Bases) -> bool:
    """
    Tell whether code that is not of the project may call a method, which then has to stay sync.

    The other methods of a class of tests are helpers of the project, whatever base it has, but for ``unittest``.
    """
    cls = info.class_name
    if cls is None or not bases.has_foreign_base(cls):
        return _is_run_by_unittest(info, symbols)
    return is_of_unittest(cls, symbols) or not (_is_of_tests(cls, symbols) and info.module in symbols.test_modules)


def _find_helpers(symbols: SymbolIndex, graph: CallGraph, bases: _Bases) -> set[str]:
    """
    Return the private methods of classes with an external base that other methods of the class lead to.

    The library knows nothing of them, also when a method only names one, to give it to something that calls it. A
    private method that no other one uses may be one of its hooks, and so may all those of a circle that nothing else
    enters.
    """
    calls: dict[str, set[str]] = {}
    methods = {
        name: info.class_name
        for name, info in symbols.functions.items()
        if info.class_name is not None and bases.has_foreign_base(info.class_name)
    }
    used = [(edge.caller, edge.callee) for edge in graph.edges]
    used += [(reference.holder, reference.function) for reference in graph.references]
    for holder, callee in used:
        caller = holder.partition(f".{LOCALS}.")[0]
        cls, own = methods.get(caller), methods.get(callee)
        if caller != callee and cls and own and (own in symbols.order_behind(cls) or cls in symbols.order_behind(own)):
            calls.setdefault(caller, set()).update((callee, *graph.overrides.get(callee, ())))
    private = {name for name in methods if _is_private(name.rpartition(".")[2])}
    called = {callee for callees in calls.values() for callee in callees}
    found: set[str] = set()
    pending = [name for name in methods if name not in private or name not in called]
    while pending:
        following = calls.get(pending.pop(), set()) & private - found
        found |= following
        pending += following
    return found


def _is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _add_test(info: FunctionInfo, found: _Registrations, *, is_inside: bool) -> None:
    kind = TEST if info.pytest_role == "test" else FIXTURE
    if is_inside:
        found.add(info.name, kind)
    elif not info.is_async:
        found.unfollowed.add(Unfollowed(kind, OUTSIDE_TESTS, info.module, info.name, info.span))


def _is_of_tests(cls: str, symbols: SymbolIndex) -> bool:
    """Tell whether a class has the name of a class of tests, or one that derives from it does."""
    return any(name.rpartition(".")[2].startswith("Test") for name in (cls, *symbols.subclasses(cls)))


def _tests_with_an_unknown_base(symbols: SymbolIndex, found: _Registrations, bases: _Bases) -> Iterator[Unfollowed]:
    """Yield the classes whose tests or fixtures are roots although nothing is known of one of their bases."""
    kinds: dict[str, set[str]] = {}
    for info in symbols.function_of.values():
        if info.class_name is not None:
            kinds.setdefault(info.class_name, set()).update(found.reasons.get(info.name, set()) & {TEST, FIXTURE})
    # The tests of a class also run in the classes that inherit them, which may bring the base in.
    for name in [name for name, reasons in kinds.items() if reasons]:
        for subclass in filter(symbols.is_collected, symbols.subclasses(name)):
            kinds.setdefault(subclass, set()).update(kinds[name])
    foreign = {name for name, reasons in kinds.items() if reasons and bases.has_foreign_base(name)}
    for name in foreign:
        if foreign.isdisjoint(set(symbols.order_behind(name)) - {name}):
            cls = symbols.classes[name]
            yield Unfollowed(TEST if TEST in kinds[name] else FIXTURE, UNKNOWN_BASE, cls.module, None, cls.span)


def reachable_from(
    roots: Roots | Iterable[str],
    symbols: SymbolIndex,
    *,
    follow: Callable[[CallEdge], bool] = lambda _: True,
) -> dict[str, set[str]]:
    """
    Return the functions that run when ``roots`` do, each with those of them that lead to it directly.

    The callers of a function lead back to the roots, step by step. A method also leads to the methods that override
    it, whichever class the call names, and a decorated function to what its decorator returns. ``follow`` leaves out
    the calls it is False for. The sets have no order: sort them before anything is written from them.
    """
    if isinstance(roots, Roots):
        roots = [*roots.async_roots, *roots.sync_roots]
    graph = CallGraph.build(symbols)
    found: dict[str, set[str]] = {name: set() for name in roots if name in symbols.functions}
    pending = list(found)
    while pending:
        caller = pending.pop()
        called = [edge.callee for edge in graph.edges_from(caller) if follow(edge)]
        for callee in (*called, *graph.overrides.get(caller, ()), *graph.wrappers.get(caller, ())):
            if callee not in found:
                found[callee] = set()
                pending.append(callee)
            found[callee].add(caller)
    return dict(sorted(found.items()))


class _Bases:
    """Tells the classes that a framework outside the project may call."""

    def __init__(self, symbols: SymbolIndex, manifest: Manifest) -> None:
        self._symbols = symbols
        self._manifest = manifest
        self._known: dict[str, bool] = {}

    def has_foreign_base(self, cls: str) -> bool:
        """Tell whether a class of the project has a base that is neither its own, nor kwik's, nor a plain one."""
        if cls not in self._known:
            self._known[cls] = False  # a class that derives from itself has no other base this way
            # A name that is defined again may be a function in one place and a class in another.
            infos = [self._symbols.classes[cls], *self._symbols.redefinitions.get(cls, ())]
            self._known[cls] = any(
                self._is_foreign(info, position, base)
                for info in infos
                if isinstance(info, ClassInfo)
                for position, base in enumerate(info.bases)
            )
        return self._known[cls]

    def is_known(self, cls: str) -> bool:
        """Tell whether a class is known well enough to say that it is no router: not so for one of a library."""
        if cls in self._symbols.classes:
            others = [base for base in self._symbols.order_behind(cls) if base not in self._symbols.classes]
            return UNKNOWN not in self._symbols.mro(cls) and all(map(self.is_known, others))
        symbol = self._manifest.symbols.get(cls)
        is_listed = cls in KNOWN_CLASSES or self._is_plain(cls) or cls.partition(".")[0] in sys.stdlib_module_names
        return is_listed if symbol is None else symbol.kind == "class"

    def _is_foreign(self, info: ClassInfo, position: int, base: str) -> bool:
        if base in self._symbols.classes:
            return self.has_foreign_base(base)
        if base != UNKNOWN and not self._symbols.variable_bindings(base):
            return not self._is_plain(base)
        node, scope = info.node.bases[position].value, info.scope.parent or info.scope
        classes = self._symbols.classes_named(node, scope)
        if classes:  # the name of a class that is bound again
            return any(map(self.has_foreign_base, classes))
        return not self._makes_plain(node, scope)

    def _is_plain(self, name: str) -> bool:
        is_listed = name in PLAIN_BASES or name in self._manifest.symbols
        return is_listed or name.startswith(tuple(f"{module}." for module in PLAIN_MODULES))

    def _makes_plain(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a base is the result of a call that makes a plain class, directly or through a variable."""
        if isinstance(node, libcst.Call):
            is_registry = isinstance(node.func, libcst.Attribute) and node.func.attr.value == "generate_base"
            return is_registry or self._is_plain(self._symbols.resolve(node.func, scope) or "")
        bindings = self._symbols.variable_bindings(self._symbols.resolve(node, scope))
        if not bindings and isinstance(node, libcst.Name):
            _, bindings = self._symbols.possible_bindings(node.value, scope)
        return bool(bindings) and all(
            isinstance(binding, Assigned)
            and isinstance(binding.value, libcst.Call)
            and self._makes_plain(binding.value, binding.scope)
            for binding in bindings
        )


def has_foreign_base(cls: str, symbols: SymbolIndex) -> bool:
    """Tell whether a class of the project derives from one of another library, whose code runs with its objects."""
    return _Bases(symbols, symbols.manifest).has_foreign_base(cls)


class _Registrations:
    """The functions that the code of a project registers somewhere."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, bases: _Bases, config: Config) -> None:
        self.reasons: dict[str, set[str]] = {}
        self.unfollowed: set[Unfollowed] = set()
        self._symbols = symbols
        self._bases = bases
        self._config = config
        self._decorated = {site.node: info.name for site, info in graph.code.decorators}
        self._annotations = graph.code.annotations
        self._code = graph.code
        self._reader = CallableReader(symbols, graph.code, graph.callers)
        self._hidden = HiddenNames(symbols)
        for info in symbols.functions.values():
            is_dispatch = info.class_name is not None and info.node.name.value == "dispatch"
            if is_dispatch and symbols.is_subclass(info.class_name or "", HTTP_MIDDLEWARE):
                self.add(info.name, MIDDLEWARE)
        for site, info in graph.code.decorators:
            for kind in self._decorations(site, site.node, site.scope, set()):
                self.add(info.name, kind)
        for site in graph.code.calls:
            self._read_call(site)
        for site in graph.code.reads:
            self._read_adder(site)
        for target, value in graph.code.stored:
            if isinstance(target, libcst.Subscript) and self._is_overrides(target.value, value.scope):
                self._register(DEPENDENCY, value.node, value)
            elif self._is_overrides(target, value.scope):
                self._register_items(DEPENDENCY, value.node, value)

    def add(self, function: str, kind: str) -> None:
        """Add a function with one of its reasons."""
        self.reasons.setdefault(function, set()).add(kind)

    def _report(self, kind: str, problem: str, site: Site[libcst.CSTNode]) -> None:
        """Note a registration that is not followed, unless a star import has the entry that says why."""
        given = [arg.value for arg in site.node.args] if isinstance(site.node, libcst.Call) else []
        if problem != LAMBDA and any(self._hidden.is_behind(node, site.scope) for node in (site.node, *given)):
            return
        if problem == UNKNOWN_RECEIVER and self._is_told(site):
            return
        function = None if site.owner is None or site.owner.name in self._symbols.classes else site.owner.name
        span = self._symbols.span_of(site.module, site.anchor)
        self.unfollowed.add(Unfollowed(kind, problem, site.module, function, span))

    def _is_told(self, site: Site[libcst.CSTNode]) -> bool:
        """Tell whether the ``async_roots`` setting names each function that a decorator or a call registers."""
        if site.node in self._decorated:
            return self._config.matches_async_root(self._decorated[site.node])
        args = site.node.args if isinstance(site.node, libcst.Call) else ()
        things = [thing for arg in args for thing in self._reader.read(arg.value, site.scope)]
        given = [thing.name for thing in things if thing.kind == "function"]
        return bool(given) and all(map(self._config.matches_async_root, given))

    # -- what is registered ------------------------------------------------------------------------------------

    def _register(
        self,
        kind: str,
        value: libcst.BaseExpression | None,
        site: Site[libcst.CSTNode],
        scope: Scope | None = None,
    ) -> None:
        """Add the functions that run when what ``value`` stands for is called, by default in the scope of ``site``."""
        things = [] if value is None else self._reader.read(value, scope or site.scope)
        for thing in things:
            if thing.kind == "function":
                self.add(thing.name, kind)
            elif thing.kind == "class":
                self._register_class(kind, thing.name)
            elif thing.kind == "instance" and thing.name in self._symbols.classes:
                called = self._symbols.find_method(thing.name, "__call__")
                if called in self._symbols.functions:
                    self.add(called or "", kind)
                else:
                    self._report(kind, UNKNOWN_TARGET, site)
            elif thing.kind == "unknown":
                self._report(kind, UNKNOWN_TARGET, site)
            elif thing.kind == "lambda" and (kind == SEED or not self._is_harmless(kind, value, scope or site.scope)):
                self._report(kind, LAMBDA, site)

    def _is_harmless(self, kind: str, value: libcst.BaseExpression | None, scope: Scope) -> bool:
        """
        Tell whether a lambda gives no coroutine that is lost: written here, it calls at most ``print`` and the like.

        One for a dependency has nothing to follow: a coroutine in it is a finding of its own.
        """
        if kind == DEPENDENCY or not isinstance(value, libcst.Lambda):
            return kind == DEPENDENCY
        calls = matchers.findall(value.body, matchers.Call())
        return all(self._symbols.resolve(call.func, scope) in names.ONLY_NEED_VALUES for call in calls)  # type: ignore[attr-defined]

    def _register_class(self, kind: str, cls: str) -> None:
        for name in CLASS_METHODS.get(kind, CONSTRUCTORS):
            method = self._symbols.find_method(cls, name)
            if method in self._symbols.functions:
                self.add(method or "", kind)

    def _register_items(self, kind: str, value: libcst.BaseExpression, site: Site[libcst.CSTNode]) -> None:
        """Add the functions in a list, or those that are the values of a dictionary."""
        for item in self._items(value, site.scope, set()):
            if item is None:
                self._report(kind, UNKNOWN_TARGET, site)
            else:
                self._register(kind, item[0], site, item[1])

    def _items(
        self, value: libcst.BaseExpression, scope: Scope, seen: set[object]
    ) -> Iterator[tuple[libcst.BaseExpression, Scope] | None]:
        """
        Yield the items of a list, or the values of a dictionary, and None for what is not known.

        One that is made of itself, as in ``row = [*row, f]``, is read once: ``seen`` has what was.
        """
        if (value, scope) in seen:
            return
        seen.add((value, scope))
        match value:
            case libcst.List(elements=elements) | libcst.Tuple(elements=elements) | libcst.Dict(elements=elements):
                for element in elements:
                    if isinstance(element, libcst.Element | libcst.DictElement):
                        yield element.value, scope
                    else:
                        yield from self._items(element.value, scope, seen)
                return
            case libcst.Name(value="None"):
                return
            case libcst.Name() | libcst.Attribute():
                match self._assigned(value, scope):
                    case [(libcst.List() | libcst.Tuple() | libcst.Dict() as items, evaluated)]:
                        yield from self._items(items, evaluated, seen)
                        return
        if not self._is_overrides(value, scope):  # what is put back was registered where it was put in
            yield None

    def _is_overrides(  # noqa: PLR0911
        self, node: libcst.BaseExpression, scope: Scope, seen: set[object] | None = None
    ) -> bool:
        """
        Tell whether an expression is the dictionary of what an application overrides, or was made from it.

        ``seen`` has all that was read for the question: once is enough, whatever way leads there.
        """
        seen = set() if seen is None else seen
        if (node, scope) in seen:
            return False
        seen.add((node, scope))
        match node:
            case libcst.Attribute(attr=libcst.Name(value=name)) if name == OVERRIDES:
                return True
            case libcst.Dict(elements=elements):
                starred = (item.value for item in elements if isinstance(item, libcst.StarredDictElement))
                return any(self._is_overrides(value, scope, seen) for value in starred)
            case libcst.Call(func=libcst.Attribute(value=holder, attr=libcst.Name(value="copy")), args=[]):
                return self._is_overrides(holder, scope, seen)
            case libcst.Call(func=func, args=[first, *_]) if self._symbols.resolve(func, scope) in COPIES:
                return self._is_overrides(first.value, scope, seen)
            case libcst.Name() | libcst.Attribute():
                return any(self._is_overrides(*source, seen) for source in self._assigned(node, scope))
        return False

    def _assigned(self, node: libcst.BaseExpression, scope: Scope) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return the values that are assigned to a variable, each with its scope."""
        if self._code.is_bound(node):
            return []
        bindings = self._symbols.variable_bindings(self._symbols.resolve(node, scope))
        if not bindings and isinstance(node, libcst.Name):
            _, bindings = self._symbols.possible_bindings(node.value, scope)
        elif not bindings and isinstance(node, libcst.Attribute):
            holder = self._symbols.type_of(node.value, scope)
            found = [] if holder is None else self._symbols.attribute_bindings(holder, node.attr.value)
            bindings = [binding for binding, _ in found]
        return [
            (binding.value, binding.scope)
            for binding in bindings
            if isinstance(binding, Assigned) and binding.value is not None
        ]

    # -- where it is registered --------------------------------------------------------------------------------

    def _is_one_of(self, classes: Sequence[str], node: libcst.BaseExpression, scope: Scope) -> bool | None:
        """Tell whether an object is of one of ``classes``, None when that is not known."""
        things = self._reader.read(node, scope)
        if any(self._derives(thing.name, classes) for thing in things if thing.kind in {"instance", "made"}):
            return True
        is_known = all(
            thing.kind in {"class", "function"}
            or (thing.kind in {"instance", "made"} and self._bases.is_known(thing.name))
            for thing in things
        )
        return False if is_known else None

    def _derives(self, cls: str, classes: Sequence[str]) -> bool:
        return any(self._symbols.is_subclass(cls, base) for base in classes)

    def _decorations(
        self, site: Site[libcst.CSTNode], node: libcst.BaseExpression, scope: Scope, seen: set[object]
    ) -> Iterator[str]:
        """
        Yield what a function becomes when ``node`` is called with it.

        ``node`` is ``router.get(...)``, or a name of its result. It may also call another name of the method, or a
        function of the project that returns such a result.
        """
        if (node, scope) in seen:
            return
        seen.add((node, scope))
        if isinstance(node, libcst.Call):
            yield from self._results(site, node, node.func, scope, seen)
            return
        for value, evaluated in self._assigned(node, scope):
            yield from self._decorations(site, value, evaluated, seen)

    def _results(
        self,
        site: Site[libcst.CSTNode],
        call: libcst.Call,
        func: libcst.BaseExpression,
        scope: Scope,
        seen: set[object],
    ) -> Iterator[str]:
        """Yield the same for the result of ``call``, whose callee is ``func`` under any of its names."""
        if (call, func) in seen:
            return
        seen.add((call, func))
        if isinstance(func, libcst.Attribute) and func.attr.value in DECORATORS:
            kind = DECORATORS[func.attr.value]
            is_known = self._is_one_of(APPLICATIONS, func.value, scope)
            if is_known:
                yield kind
            elif is_known is None and self._looks_like_one(call, func, scope, is_decorator=site.node is call):
                self._report(kind, UNKNOWN_RECEIVER, site)
            return
        if isinstance(func, libcst.Call) and self._symbols.resolve(func.func, scope) == names.PARTIAL and func.args:
            yield from self._results(site, call, func.args[0].value, scope, seen)
            return
        for value, evaluated in self._assigned(func, scope):
            yield from self._results(site, call, value, evaluated, seen)
        for raw in self._symbols.definitions_of(self._symbols.resolve(func, scope) or "", rebound=True):
            for value in raw.returned:
                yield from self._decorations(site, value, raw.scope, seen)

    def _looks_like_one(self, call: libcst.Call, func: libcst.Attribute, scope: Scope, *, is_decorator: bool) -> bool:
        """
        Tell whether a method of an unknown object may be that of a router: ``get`` and ``patch`` may be others.

        ``handlers.get(name)(event)`` takes a function from a dictionary; only a path tells it from a route.
        """
        if func.attr.value not in VERBS:
            return True
        if (self._symbols.resolve(func, scope) or "").startswith(MOCKS):
            return False
        path = argument(call, 0, "path")
        is_text = isinstance(path, libcst.SimpleString) and isinstance(path.evaluated_value, str)
        return path.evaluated_value[:1] in {"", "/"} if is_text else is_decorator

    # -- calls -------------------------------------------------------------------------------------------------

    def _read_call(self, site: Site[libcst.Call]) -> None:
        call, scope = site.node, site.scope
        func = without_subscript(call.func)
        if isinstance(func, libcst.Call):
            # ``app.exception_handler(ValueError)(on_error)``
            for kind in self._decorations(site, func, scope, set()) if len(call.args) == 1 else ():
                self._register(kind, call.args[0].value, site)
            return
        if isinstance(func, libcst.Attribute) and func.attr.value in ADDERS:
            kind, position, *keywords = ADDERS[func.attr.value]
            is_known = self._is_one_of(TASK_LISTS if kind == BACKGROUND_TASK else APPLICATIONS, func.value, scope)
            if is_known:
                self._register_argument(kind, position, *keywords, site=site)
            elif is_known is None and (kind != BACKGROUND_TASK or self._may_be_a_task(site, func.value)):
                self._report(kind, UNKNOWN_RECEIVER, site)
            return
        if self._read_override(site):
            return
        name = self._symbols.resolve(func, scope) or ""
        if name in names.DEPENDENCY_MARKERS:
            self._read_dependency(site)
        elif name in BUILDERS:
            kind, position, *keywords = BUILDERS[name]
            self._register_argument(kind, position, *keywords, site=site)
        else:
            self._read_options(site, func)

    def _may_be_a_task(self, site: Site[libcst.Call], receiver: libcst.BaseExpression) -> bool:
        """
        Tell whether ``add_task`` of an object that is not known may be that of background tasks.

        Other libraries have a method of that name: the object must not be of a class that is known by its name, and
        what it is given must be a function.
        """
        objects = self._reader.read(receiver, site.scope)
        if any(thing.kind == "instance" or thing.name.rpartition(".")[2][:1].isupper() for thing in objects):
            return False
        value = argument(site.node, 0, "func")
        given = [] if value is None else self._reader.read(value, site.scope)
        return any(thing.kind in {"function", "lambda"} for thing in given)

    def _read_adder(self, site: Site[libcst.Attribute]) -> None:
        """Report a method that registers functions where it is not called, but passed on or given another name."""
        if site.node.attr.value in ADDERS:
            kind = ADDERS[site.node.attr.value][0]
            if self._is_one_of(TASK_LISTS if kind == BACKGROUND_TASK else APPLICATIONS, site.node.value, site.scope):
                self._report(kind, PASSED_ON, site)

    def _read_override(self, site: Site[libcst.Call]) -> bool:
        """
        Read a call that has the dictionary of what an application overrides.

        That is one of its methods, or it is given to ``setitem`` or ``setattr`` of ``monkeypatch`` or to ``patch.dict``
        or ``patch.object`` of ``mock``, also by its dotted name in a string. A function that asserts something only
        reads it. Any other function it is given to may register what it likes.
        """
        call, scope = site.node, site.scope
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        name = argument(call, 1, "name", "attribute")
        target = argument(call, 0, "target", "in_dict")
        is_patch = method in {"dict", "setattr"} or self._last_name(call.func) == "patch"
        if (
            is_patch
            and isinstance(target, libcst.SimpleString)
            and str(target.evaluated_value).endswith(f".{OVERRIDES}")
        ):
            self._register_all(argument(call, 1, "values", "value", "new"), site)
            return True
        if (
            method in {"setattr", "object"}
            and isinstance(name, libcst.SimpleString)
            and name.evaluated_value == OVERRIDES
        ):
            self._register_all(argument(call, 2, "value", "new"), site)
            return True
        if isinstance(call.func, libcst.Attribute) and self._is_overrides(call.func.value, scope):
            if method == "update":
                self._register_all(argument(call, 0), site)
            elif method in SETTERS:
                self._register_argument(DEPENDENCY, *SETTERS[method], site=site)
            return True
        if not any(self._is_overrides(arg.value, scope) for arg in call.args):
            return False
        if method == "dict":
            self._register_all(argument(call, 1, "values"), site)
        elif method == "setitem":
            self._register_argument(DEPENDENCY, *SETTERS[method], site=site)
        elif not self._only_reads(call.func, scope):
            self._report(DEPENDENCY, PASSED_ON, site)
        return True

    @staticmethod
    def _last_name(func: libcst.BaseExpression) -> str:
        last = func.attr if isinstance(func, libcst.Attribute) else func
        return last.value if isinstance(last, libcst.Name) else ""

    def _only_reads(self, func: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a function that is given a dictionary puts no function in it."""
        name = self._last_name(func)
        is_builtin = (self._symbols.resolve(func, scope) or "").startswith(("builtins.", "copy."))
        return is_builtin or name == "delitem" or name.startswith("assert")

    def _register_all(self, values: libcst.BaseExpression | None, site: Site[libcst.Call]) -> None:
        if values is not None:
            self._register_items(DEPENDENCY, values, site)

    def _register_argument(self, kind: str, position: int, *keywords: str, site: Site[libcst.Call]) -> None:
        value = argument(site.node, position, *keywords)
        things = [] if value is None or kind != MIDDLEWARE else self._reader.read(value, site.scope)
        if value is None or any(thing.kind == "function" for thing in things):
            # A function in the place of a middleware class only makes the middleware.
            self._report(kind, UNKNOWN_TARGET, site)
        else:
            self._register(kind, value, site)
        if kind == MIDDLEWARE:
            self._register(kind, argument(site.node, None, "dispatch"), site)

    def _read_dependency(self, site: Site[libcst.Call]) -> None:
        """Add what ``Depends(...)`` calls: its argument, or the class of the parameter or field it is written on."""
        value = argument(site.node, 0, "dependency")
        if value is not None:
            self._register(DEPENDENCY, value, site)
            return
        cls = None
        if (site.node, site.scope) in self._annotations:
            cls = self._symbols.annotated_type(*self._annotations[site.node, site.scope])
        if cls is None:
            self._report(DEPENDENCY, UNKNOWN_TARGET, site)
        elif cls in self._symbols.classes:
            self._register_class(DEPENDENCY, cls)

    def _read_options(self, site: Site[libcst.Call], func: libcst.BaseExpression) -> None:
        """Add the functions given to the constructor of an application or router."""
        call, scope = site.node, site.scope
        given = {arg.keyword.value: arg.value for arg in call.args if arg.keyword is not None}
        is_unpacked = any(arg.star == "**" for arg in call.args)
        if not is_unpacked and given.keys().isdisjoint({*OPTIONS, *OPTION_LISTS}):
            return
        parent = None
        if isinstance(func, libcst.Attribute) and func.attr.value == "__init__":
            parent = self._symbols.super_class(func.value, scope)
        built = [thing.name for thing in self._reader.read(func, scope) if thing.kind in {"class", "outside"}]
        classes = [cls for cls in (parent, *built) if cls is not None and self._derives(cls, APPLICATIONS)]
        if not classes:
            return
        is_kwik = self._derives(classes[0], (names.KWIK,))
        for name, kind in OPTIONS.items():
            if kind != SEED or is_kwik:
                self._register(kind, given.get(name), site)
        for name, kind in OPTION_LISTS.items():
            if name in given:
                self._register_items(kind, given[name], site)
        # The arguments that a subclass passes on are those of the calls that build it.
        if is_unpacked and parent is None:
            option = "seed_db" if is_kwik else "lifespan"
            if option not in given:
                self._report(OPTIONS[option], UNPACKED, site)
