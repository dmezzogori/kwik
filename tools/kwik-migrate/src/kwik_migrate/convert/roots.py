"""
Where the event loop and sync code enter a project.

An async root is a function that the framework, a test or the configuration says to run in the event loop, or that is
``async def`` already. A sync root is one that must stay sync. Each has its reason, a text that reports show.

A registration counts when both ends are proven: what it is made on is a router, an application, or another object of a
known class, and what it is given leads to a function. The others are listed in ``Roots.unfollowed``.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import CallableReader
from kwik_migrate.convert.calls import CONSTRUCTORS, CallGraph
from kwik_migrate.convert.inference import TYPING, UNKNOWN, without_subscript
from kwik_migrate.convert.scopes import Assigned

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo, Span, SymbolIndex

ROUTE = "route handler"
WEBSOCKET = "websocket handler"
DEPENDENCY = "dependency"
LIFESPAN = "lifespan"
SEED = "database seeding"
EXCEPTION_HANDLER = "exception handler"
MIDDLEWARE = "middleware"
EVENT_HANDLER = "startup or shutdown handler"
BACKGROUND_TASK = "background task"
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

KEEP_SYNC = "keep_sync setting"
EXTERNAL_OVERRIDE = "override of external base"

UNKNOWN_RECEIVER = "registered on an object that is not known to be a router, an application or a set of tasks"
UNKNOWN_TARGET = "registers something that is not known to be a function"
LAMBDA = "registers a lambda"
PASSED_ON = "the method that registers functions is not called here, but passed on or given another name"
UNPACKED = "built from unpacked arguments, which may register functions"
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
"""The arguments of an application or router that are one function."""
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
    graph: CallGraph = field(repr=False, compare=False)


def find_roots(symbols: SymbolIndex, config: Config, manifest: Manifest) -> Roots:
    """Return the roots of the project ``symbols`` describes."""
    graph = CallGraph.build(symbols)
    found = _Registrations(symbols, graph)
    bases = _Bases(symbols, manifest)
    tests = (config.root / config.tests_path).resolve()
    sync_roots: dict[str, str] = {}
    for info in symbols.function_of.values():
        if config.matches_async_root(info.name):
            found.add(info.name, CONFIGURED)
        if info.pytest_role is not None:
            _add_test(info, found, is_inside=symbols.index.modules[info.module].path.is_relative_to(tests), bases=bases)
        if info.is_async:
            found.add(info.name, ALREADY_ASYNC)
    for info in symbols.function_of.values():
        if config.matches_keep_sync(info.name):
            sync_roots[info.name] = KEEP_SYNC
        elif info.name not in found.reasons and info.class_name is not None and bases.has_foreign_base(info.class_name):
            sync_roots[info.name] = EXTERNAL_OVERRIDE
    reasons = {name: tuple(filter(found.reasons[name].__contains__, REASONS)) for name in sorted(found.reasons)}
    return Roots(
        async_roots={name: first for name, (first, *_) in reasons.items()},
        sync_roots=dict(sorted(sync_roots.items())),
        async_reasons=reasons,
        unfollowed=tuple(sorted(found.unfollowed, key=lambda item: (item.module, astuple(item.span), item.kind))),
        graph=graph,
    )


def _argument(call: libcst.Call, position: int | None, keywords: Sequence[str]) -> libcst.BaseExpression | None:
    """Return the argument of a call at ``position`` or with one of ``keywords``, if it is certain which one it is."""
    for index, arg in enumerate(call.args):
        if arg.star == "*":
            position = None
        elif not arg.star and (index == position if arg.keyword is None else arg.keyword.value in keywords):
            return arg.value
    return None


def _is_overrides(node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is the dictionary of the dependencies that an application replaces."""
    return isinstance(node, libcst.Attribute) and node.attr.value == "dependency_overrides"


def _add_test(info: FunctionInfo, found: _Registrations, *, is_inside: bool, bases: _Bases) -> None:
    """Add a test or fixture, unless a class such as ``unittest.TestCase`` runs it, which does not await it."""
    if info.class_name is not None and bases.has_foreign_base(info.class_name):
        return
    kind = TEST if info.pytest_role == "test" else FIXTURE
    if is_inside:
        found.add(info.name, kind)
    elif not info.is_async:
        found.unfollowed.add(Unfollowed(kind, OUTSIDE_TESTS, info.module, info.name, info.span))


def reachable_from(
    roots: Roots | Iterable[str],
    symbols: SymbolIndex,
    *,
    graph: CallGraph | None = None,
    follow: Callable[[CallEdge], bool] = lambda _: True,
) -> dict[str, set[str]]:
    """
    Return the functions that run when ``roots`` do, each with those of them that lead to it directly.

    The callers of a function lead back to the roots, step by step. A method also leads to the methods that override
    it, whichever class the call names, and a decorated function to what its decorator returns. ``follow`` leaves out
    the calls it is False for.
    """
    if isinstance(roots, Roots):
        graph = graph or roots.graph
        roots = [*roots.async_roots, *roots.sync_roots]
    graph = graph or CallGraph.build(symbols)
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
            infos = [self._symbols.classes[cls], *self._symbols.redefinitions.get(cls, ())]
            self._known[cls] = any(
                self._is_foreign(info, position, base)
                for info in infos
                for position, base in enumerate(getattr(info, "bases", ()))
            )
        return self._known[cls]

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


class _Registrations:
    """The functions that the code of a project registers somewhere."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        self.reasons: dict[str, set[str]] = {}
        self.unfollowed: set[Unfollowed] = set()
        self._symbols = symbols
        self._annotations = graph.code.annotations
        self._reader = CallableReader(symbols, graph.callers)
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
            if isinstance(target, libcst.Subscript) and _is_overrides(target.value):
                self._register(DEPENDENCY, value.node, value)
            elif _is_overrides(target):
                self._register_items(DEPENDENCY, value.node, value)

    def add(self, function: str, kind: str) -> None:
        """Add a function with one of its reasons."""
        self.reasons.setdefault(function, set()).add(kind)

    def _report(self, kind: str, problem: str, site: Site[libcst.CSTNode]) -> None:
        function = None if site.owner is None or site.owner.name in self._symbols.classes else site.owner.name
        span = self._symbols.span_of(site.module, site.anchor)
        self.unfollowed.add(Unfollowed(kind, problem, site.module, function, span))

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
            elif thing.kind in {"lambda", "unknown"}:
                self._report(kind, LAMBDA if thing.kind == "lambda" else UNKNOWN_TARGET, site)

    def _register_class(self, kind: str, cls: str) -> None:
        for name in CLASS_METHODS.get(kind, CONSTRUCTORS):
            method = self._symbols.find_method(cls, name)
            if method in self._symbols.functions:
                self.add(method or "", kind)

    def _register_items(self, kind: str, value: libcst.BaseExpression, site: Site[libcst.CSTNode]) -> None:
        """Add the functions in a list, or those that are the values of a dictionary."""
        for item in self._items(value, site.scope):
            if item is None:
                self._report(kind, UNKNOWN_TARGET, site)
            else:
                self._register(kind, item[0], site, item[1])

    def _items(
        self, value: libcst.BaseExpression, scope: Scope
    ) -> Iterator[tuple[libcst.BaseExpression, Scope] | None]:
        """Yield the items of a list, or the values of a dictionary, and None for what is not known."""
        match value:
            case libcst.List(elements=elements) | libcst.Tuple(elements=elements) | libcst.Dict(elements=elements):
                for element in elements:
                    is_item = isinstance(element, libcst.Element | libcst.DictElement)
                    yield (element.value, scope) if is_item else None
            case libcst.Name(value="None"):
                return
            case libcst.Name() | libcst.Attribute():
                bindings: Sequence[object] = self._symbols.variable_bindings(self._symbols.resolve(value, scope))
                if not bindings and isinstance(value, libcst.Name):
                    _, bindings = self._symbols.possible_bindings(value.value, scope)
                match bindings:
                    case [Assigned(value=libcst.List() | libcst.Tuple() | libcst.Dict() as items, scope=evaluated)]:
                        yield from self._items(items, evaluated)
                    case _:
                        yield None
            case _:
                yield None

    # -- where it is registered --------------------------------------------------------------------------------

    def _is_one_of(self, classes: Sequence[str], node: libcst.BaseExpression, scope: Scope) -> bool | None:
        """Tell whether an object is of one of ``classes``, None when that is not known."""
        things = self._reader.read(node, scope)
        if any(self._derives(thing.name, classes) for thing in things if thing.kind in {"instance", "made"}):
            return True
        # Of a name of a library, only its case says that it is a class.
        is_known = all(
            thing.kind in {"class", "function", "instance"}
            or (thing.kind == "made" and thing.name.rpartition(".")[2][:1].isupper())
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
        for value, evaluated in self._sources(node, scope):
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
        for value, evaluated in self._sources(func, scope):
            yield from self._results(site, call, value, evaluated, seen)
        for raw in self._symbols.definitions_of(self._symbols.resolve(func, scope) or "", rebound=True):
            for value in raw.returned:
                yield from self._decorations(site, value, raw.scope, seen)

    def _sources(self, node: libcst.BaseExpression, scope: Scope) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return the values a name is assigned, when they may be a registering method or its result."""
        if not isinstance(node, libcst.Name):
            return []
        bindings = self._symbols.variable_bindings(self._symbols.resolve(node, scope))
        bindings = bindings or self._symbols.possible_bindings(node.value, scope)[1]
        return [
            (binding.value, binding.scope)
            for binding in bindings
            if isinstance(binding, Assigned) and isinstance(binding.value, libcst.Attribute | libcst.Call)
        ]

    def _looks_like_one(self, call: libcst.Call, func: libcst.Attribute, scope: Scope, *, is_decorator: bool) -> bool:
        """
        Tell whether a method of an unknown object may be that of a router: ``get`` and ``patch`` may be others.

        ``handlers.get(name)(event)`` takes a function from a dictionary; only a path tells it from a route.
        """
        if func.attr.value not in VERBS:
            return True
        if (self._symbols.resolve(func, scope) or "").startswith(MOCKS):
            return False
        path = _argument(call, 0, ("path",))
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
                self._register_argument(kind, position, keywords, site)
            elif is_known is None:
                self._report(kind, UNKNOWN_RECEIVER, site)
            return
        if self._read_override(site):
            return
        name = self._symbols.resolve(func, scope) or ""
        if name in names.DEPENDENCY_MARKERS:
            self._read_dependency(site)
        elif name in BUILDERS:
            kind, position, *keywords = BUILDERS[name]
            self._register_argument(kind, position, keywords, site)
        else:
            self._read_options(site, func)

    def _read_adder(self, site: Site[libcst.Attribute]) -> None:
        """Report a method that registers functions where it is not called, but passed on or given another name."""
        if site.node.attr.value in ADDERS:
            kind = ADDERS[site.node.attr.value][0]
            if self._is_one_of(TASK_LISTS if kind == BACKGROUND_TASK else APPLICATIONS, site.node.value, site.scope):
                self._report(kind, PASSED_ON, site)

    def _read_override(self, site: Site[libcst.Call]) -> bool:
        """Read ``app.dependency_overrides.update({...})`` and ``setitem(app.dependency_overrides, ...)``."""
        call, func = site.node, site.node.func
        if not isinstance(func, libcst.Attribute):
            return False
        if func.attr.value == "update" and _is_overrides(func.value) and call.args:
            self._register_items(DEPENDENCY, call.args[0].value, site)
            return True
        if func.attr.value == "setitem" and call.args and _is_overrides(call.args[0].value):
            self._register_argument(DEPENDENCY, 2, ("value",), site)
            return True
        return False

    def _register_argument(self, kind: str, position: int, keywords: Sequence[str], site: Site[libcst.Call]) -> None:
        value = _argument(site.node, position, keywords)
        things = [] if value is None or kind != MIDDLEWARE else self._reader.read(value, site.scope)
        if value is None or any(thing.kind == "function" for thing in things):
            # A function in the place of a middleware class only makes the middleware.
            self._report(kind, UNKNOWN_TARGET, site)
        else:
            self._register(kind, value, site)
        if kind == MIDDLEWARE:
            self._register(kind, _argument(site.node, None, ("dispatch",)), site)

    def _read_dependency(self, site: Site[libcst.Call]) -> None:
        """Add what ``Depends(...)`` calls: its argument, or the class of the parameter or field it is written on."""
        value = _argument(site.node, 0, ("dependency",))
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
        for name, kind in OPTIONS.items():
            self._register(kind, given.get(name), site)
        for name, kind in OPTION_LISTS.items():
            if name in given:
                self._register_items(kind, given[name], site)
        # The arguments that a subclass passes on are those of the calls that build it.
        if is_unpacked and parent is None:
            option = "seed_db" if self._derives(classes[0], (names.KWIK,)) else "lifespan"
            if option not in given:
                self._report(OPTIONS[option], UNPACKED, site)
