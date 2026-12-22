"""
Which calls block the thread they run in, by the setting ``blocking_modules`` and the API table.

A call counts by the dotted name of what it calls. For a method that is the class of the object, or what made it, with
the method: ``redis.Redis.get`` for ``cache.get(...)``, wherever ``cache`` was made. An object is followed through
variables, attributes, the ``state`` of an application, ``with``, the functions of the project that return or yield it,
the arguments of known callers, ``Depends`` and fixtures.

Two kinds of names are not taken as they are:

- the setting has whole libraries, and most of what they define does no I/O: ``BLOCKING_MEMBERS`` and ``QUIET`` say what
  does in those of the default. A module that the project adds has no such list, so all its functions and methods count,
  but for exceptions and for what its name says is async;
- a function of the project that the setting names blocks as a whole: its calls count, and not what is inside it. One
  that is ``async def`` does not.

What a call gives is an object to follow when it is an instance of a class, or comes from a function of a module that
the project added (``boto3.client(...)``). What a method gives is data: ``cache.get(key).decode()`` is one call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import CallableReader
from kwik_migrate.convert.config import DEFAULT_BLOCKING_MODULES
from kwik_migrate.convert.inference import PROPERTIES, argument, without_subscript
from kwik_migrate.convert.roots import PLAIN_MODULES
from kwik_migrate.convert.scopes import Assigned, Entered, Received

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

_VERBS = frozenset({"delete", "get", "head", "options", "patch", "post", "put", "request"})
_POOL = frozenset({"request", "request_encode_body", "request_encode_url", "urlopen"})

BLOCKING_MEMBERS: dict[str, frozenset[str]] = {
    "bcrypt": frozenset({"checkpw", "hashpw", "kdf"}),
    "ftplib": frozenset({"FTP", "FTP_TLS"}),
    "httpx": _VERBS | {"stream"},
    "httpx.Client": _VERBS | {"send", "stream"},
    "passlib": frozenset({"hash"}),
    "passlib.context.CryptContext": frozenset({"dummy_verify", "encrypt", "hash", "verify", "verify_and_update"}),
    "redis.Redis.pipeline": frozenset({"execute", "immediate_execute_command", "unwatch", "watch"}),
    "requests": _VERBS,
    "requests.Session": _VERBS | {"send"},
    "smtplib": frozenset({"LMTP", "SMTP", "SMTP_SSL"}),
    "socket": frozenset(
        {
            *("create_connection", "getaddrinfo", "getfqdn", "gethostbyaddr", "gethostbyname", "gethostbyname_ex"),
            "getnameinfo",
        }
    ),
    "socket.socket": frozenset(
        {
            *("accept", "connect", "connect_ex", "recv", "recv_into", "recvfrom", "recvfrom_into", "recvmsg"),
            *("recvmsg_into", "send", "sendall", "sendfile", "sendmsg", "sendto"),
        }
    ),
    "subprocess": frozenset({"Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput", "run"}),
    "subprocess.Popen": frozenset({"communicate", "stderr", "stdin", "stdout", "wait"}),
    "urllib.request": frozenset({"urlopen", "urlretrieve"}),
    "urllib.request.OpenerDirector": frozenset({"open"}),
    "urllib3": frozenset({"request"}),
    "urllib3.HTTPConnectionPool": _POOL,
    "urllib3.HTTPSConnectionPool": _POOL,
    "urllib3.PoolManager": _POOL,
    "urllib3.ProxyManager": _POOL,
}
"""What blocks of a module or class; the rest of it makes an object, reads a value or raises."""

QUIET = frozenset(
    {
        *("redis.Redis", "redis.from_url", "redis.ConnectionPool", "redis.BlockingConnectionPool"),
        *("redis.ConnectionPool.from_url", "redis.BlockingConnectionPool.from_url"),
        *(f"redis.Redis.{name}" for name in ("close", "from_url", "ft", "json", "pipeline", "pubsub")),
        *("redis.Redis.register_script", "redis.Redis.ts"),
    }
)
"""The calls of Redis that send nothing: a client connects with its first command."""

GIVEN = {
    "redis.from_url": "redis.Redis",
    "redis.Redis.from_url": "redis.Redis",
    "requests.session": "requests.Session",
    "socket.create_connection": "socket.socket",
    "socket.socket": "socket.socket",
    "urllib.request.build_opener": "urllib.request.OpenerDirector",
    "urllib3.connection_from_url": "urllib3.HTTPConnectionPool",
} | {f"redis.Redis.{name}": f"redis.Redis.{name}" for name in ("ft", "json", "lock", "pipeline", "pubsub", "ts")}
"""The functions whose result has methods that block, with the name it goes by here."""

SPELLINGS = {
    "redis.StrictRedis": "redis.Redis",
    "redis.client.Redis": "redis.Redis",
    "redis.client.StrictRedis": "redis.Redis",
    "requests.api": "requests",
    "requests.sessions.Session": "requests.Session",
    "urllib3.poolmanager.PoolManager": "urllib3.PoolManager",
    "urllib3.poolmanager.ProxyManager": "urllib3.ProxyManager",
}
"""Other paths of names above."""

ERRORS = ("Error", "Exception", "Warning")
ASYNC_PARTS = ("aio", "async")
STATE = "state"


def is_below(name: str, prefix: str) -> bool:
    """Tell whether a dotted name is ``prefix`` or in it: ``requests_mock`` is not in ``requests``."""
    return name == prefix or name.startswith(f"{prefix}.")


def external_bases(cls: str, symbols: SymbolIndex) -> list[str]:
    """Return the bases of a class of the project, direct or not, that are of a library and may define its methods."""
    return [
        base
        for base in symbols.order_behind(cls)
        if base not in symbols.classes and not any(is_below(base, module) for module in PLAIN_MODULES)
    ]


def canonical(name: str) -> str:
    """Return the one name used here for the class or function of a library."""
    return next((new + name[len(old) :] for old, new in SPELLINGS.items() if is_below(name, old)), name)


def _is_class(name: str) -> bool:
    return name.rpartition(".")[2].lstrip("_")[:1].isupper()


def _is_state(node: libcst.Attribute) -> bool:
    """Tell whether an expression is ``<something>.state.<name>``, where an application keeps its objects."""
    return isinstance(node.value, libcst.Attribute) and node.value.attr.value == STATE


class BlockingCalls:
    """Finds the calls that block among those of a project."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, config: Config) -> None:
        """Read the names that block from the configuration and the API table."""
        self._symbols = symbols
        self._code = graph.code
        self._manifest = symbols.manifest
        self._modules = config.blocking_modules
        self._added = tuple(
            name
            for name in self._modules
            if name not in DEFAULT_BLOCKING_MODULES and not self._manifest.is_blocking(name)
        )
        """The modules of the setting that are neither of its default nor of the API table."""
        self._reader = CallableReader(symbols, graph.code, graph.callers)
        self.functions = frozenset(
            name
            for name, info in symbols.functions.items()
            if not info.is_async and any(is_below(name, module) for module in self._added)
        )
        """The functions of the project that the setting names."""
        self._stored: dict[str, list[Site[libcst.BaseExpression]]] = {}
        """What is assigned to each attribute of the ``state`` of an application."""
        for stored, value in graph.code.stored:
            if isinstance(stored, libcst.Attribute) and _is_state(stored):
                self._stored.setdefault(stored.attr.value, []).append(value)
        self._by_node: dict[libcst.CSTNode, str] = {}
        for edge in graph.edges:
            if edge.callee in self.functions and edge.kind != "thread":
                self._by_node[edge.node] = min(edge.callee, self._by_node.get(edge.node, edge.callee))

    def target(self, site: Site[libcst.Call]) -> str | None:
        """Return the name of what a call runs when that blocks; one that is awaited, or gives a coroutine, does not."""
        call = site.node
        if call in self._code.in_annotations or call in self._code.awaited or self._is_run(site):
            return None
        if call in self._by_node:
            return self._by_node[call]
        return min(filter(self._blocks, self._names(call, site.scope)), default=None)

    def _is_run(self, site: Site[libcst.Call]) -> bool:
        """Tell whether what a call gives is a coroutine, by what it is given to."""
        outer = self._code.receivers.get(site.node)
        if outer is None:
            return False
        method = outer.func.attr.value if isinstance(outer.func, libcst.Attribute) else ""
        is_known = self._symbols.resolve(outer.func, site.scope) in names.COROUTINE_CONSUMERS
        return is_known or method in names.COROUTINE_CONSUMER_METHODS

    def _names(self, call: libcst.Call, scope: Scope) -> Iterator[str]:
        """Yield the names of what a call may run, without the functions and classes of the project."""
        func = without_subscript(call.func)
        name = self._symbols.resolve(func, scope)
        if name in self._symbols.functions or name in self._symbols.classes:
            return
        if name is not None:
            yield name
        if isinstance(func, libcst.Attribute):
            for made in self._objects(func.value, scope, set()):
                yield f"{made}.{func.attr.value}"

    def _blocks(self, name: str) -> bool:
        if self._manifest.is_blocking(name):
            return True
        name = canonical(name)
        found = [module for module in self._modules if is_below(name, module)]
        if not found or name in QUIET or name.endswith(ERRORS):
            return False
        # The nearest module or class around it whose members are known.
        known = max((other for other in BLOCKING_MEMBERS if name.startswith(f"{other}.")), key=len, default="")
        if known and not any(module in self._added and module.startswith(f"{known}.") for module in found):
            return name.removeprefix(f"{known}.").partition(".")[0] in BLOCKING_MEMBERS[known]
        inside = name[len(max(found, key=len)) :].lower().split(".")
        return not any(part.startswith(ASYNC_PARTS) for part in inside)

    # -- what an object was made from --------------------------------------------------------------------------

    def _objects(self, node: libcst.BaseExpression, scope: Scope, seen: set[object]) -> Iterator[str]:
        """Yield the names of the classes and functions of libraries that an object may be made by."""
        if (node, scope) in seen or self._code.is_bound(node):
            return
        seen.add((node, scope))
        if (cls := self._symbols.super_class(node, scope) or self._symbols.type_of(node, scope)) is not None:
            yield from self._of_class(cls)
            return
        match node:
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                yield from self._objects(left, scope, seen)
                yield from self._objects(right, scope, seen)
            case libcst.NamedExpr(value=value):
                yield from self._objects(value, scope, seen)
            case libcst.Await(expression=libcst.Call(func=func) as call):
                offloaded = argument(call, 0) if self._symbols.resolve(func, scope) in names.THREADS else None
                yield from self._given(offloaded or func, scope, seen)
            case libcst.Call(func=func):
                yield from self._given(func, scope, seen)
            case libcst.Name() | libcst.Attribute():
                yield from self._named(node, scope, seen)

    def _of_class(self, cls: str) -> list[str]:
        """Return the names for the methods of a class: those of its bases, for one of the project."""
        return external_bases(cls, self._symbols) if cls in self._symbols.classes else [cls]

    def _named(self, node: libcst.Name | libcst.Attribute, scope: Scope, seen: set[object]) -> Iterator[str]:
        symbols = self._symbols
        name = symbols.resolve(node, scope) or ""
        info = symbols.functions.get(name)
        if info is not None and not PROPERTIES.isdisjoint(info.decorators):
            yield from self._returned(name, seen)
            return
        bindings = list(symbols.variable_bindings(name))
        if isinstance(node, libcst.Name):
            bindings = bindings or list(symbols.possible_bindings(node.value, scope)[1])
        elif (holder := symbols.type_of(node.value, scope)) is not None:
            bindings += [binding for binding, _ in symbols.attribute_bindings(holder, node.attr.value)]
        for binding in dict.fromkeys(bindings):
            yield from self._bound(binding, seen)
        if bindings or isinstance(node, libcst.Name):
            return
        for value in self._stored.get(node.attr.value, ()) if _is_state(node) else ():
            yield from self._objects(value.node, value.scope, seen)
        for made in self._objects(node.value, scope, seen):
            yield f"{made}.{node.attr.value}"

    def _bound(self, binding: Binding, seen: set[object]) -> Iterator[str]:
        match binding:
            case Assigned(value=value, scope=scope) if value is not None:
                yield from self._objects(value, scope, seen)
            case Entered(context=context, scope=scope, is_async=False):  # a client gives itself
                yield from self._objects(context, scope, seen)
            case Received():
                yield from self._received(binding, seen)

    def _received(self, binding: Received, seen: set[object]) -> Iterator[str]:
        """Yield the names of what a parameter gets: from ``Depends``, a fixture or the callers that are known."""
        function = binding.function
        _, param = function.parameters[binding.position]
        match param.default:
            case libcst.Call(func=func) as call if (
                self._symbols.resolve(func, function.enclosing) in names.DEPENDENCY_MARKERS
            ):
                dependency = argument(call, 0, "dependency")
                if dependency is not None:
                    yield from self._given(dependency, function.enclosing, seen)
                return
        for fixture in self._symbols.fixtures_for(function, param.name.value):
            if fixture is not None:
                yield from self._returned(fixture.name, seen)
        for thing in self._reader.read(param.name, function.scope):
            if thing.kind == "instance":
                yield from self._of_class(thing.name)
            elif thing.kind == "made":
                yield from self._made(thing.name, is_path=True)

    def _given(self, func: libcst.BaseExpression, scope: Scope, seen: set[object]) -> Iterator[str]:
        """Yield the names of what a call of ``func`` gives."""
        func = without_subscript(func)
        if functions := self._symbols.functions_behind(func, scope):
            for info in functions:
                yield from self._returned(info.name, seen)
            return
        name = self._symbols.resolve(func, scope)
        if (
            name is not None and name in self._symbols.classes
        ):  # one that is given to ``Depends``: the type of a call is known
            yield from self._of_class(name)
            return
        is_path = not isinstance(func, libcst.Attribute) or self._symbols.type_of(func.value, scope) is None
        if name is not None and self._reader.is_outside(name):
            yield from self._made(name, is_path=is_path)
        elif isinstance(func, libcst.Attribute):
            for made in self._objects(func.value, scope, seen):
                yield from self._made(f"{made}.{func.attr.value}", is_path=False)

    def _returned(self, function: str, seen: set[object]) -> Iterator[str]:
        """Yield the names of what a function of the project returns, or yields to ``with``, FastAPI or pytest."""
        for raw in self._symbols.definitions_of(function, rebound=True):
            for value in raw.yielded if raw.is_generator else raw.returned:
                yield from self._objects(value, raw.scope, seen)

    def _made(self, name: str, *, is_path: bool) -> Iterator[str]:
        """
        Yield the name of the object that a call of ``name`` gives, nothing when it gives data.

        ``is_path`` tells that the source has the name as a path from a module, and not as a method of an object.
        """
        if (given := GIVEN.get(canonical(name))) is not None:
            yield given
        elif _is_class(name) or (is_path and any(is_below(name, module) for module in self._added)):
            yield name
