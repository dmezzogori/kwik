"""
Which calls block the thread they run in, by the setting ``blocking_modules`` and the API table.

A call counts by the dotted name of what it calls. For a method that is the class of the object, or what made it, with
the method: ``redis.Redis.get`` for ``cache.get(...)``, wherever ``cache`` was made. An object is followed through
variables, attributes, the ``state`` of an application, ``with``, the functions of the project that return or yield it,
the arguments of known callers and ``Depends``. The same way leads to objects of the project, whose methods
``blocking_reach`` follows.

Two kinds of names are not taken as they are:

- the setting has whole libraries, and most of what they define does no I/O: ``BLOCKING_MEMBERS`` and ``QUIET`` say what
  does in those of the default. A module that the project adds has no such list, so all its functions and methods count,
  but for exceptions, headers and what its name says is async;
- a function of the project that the setting names blocks as a whole: its calls count, and not what is inside it. One
  that is ``async def`` does not.

What a call gives is an object to follow when it is an instance of a class, or comes from a function of a module that
the project added (``boto3.client(...)``). What a method gives is data: ``cache.get(key).decode()`` is one call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import GIVEN_BACK, UNTYPED, LimitedReader
from kwik_migrate.convert.config import DEFAULT_BLOCKING_MODULES
from kwik_migrate.convert.inference import PROPERTIES, argument, without_subscript
from kwik_migrate.convert.roots import PLAIN_MODULES
from kwik_migrate.convert.scopes import Assigned, Entered, Received
from kwik_migrate.convert.wrappers import run_by

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex

_VERBS = frozenset({"delete", "get", "head", "options", "patch", "post", "put", "request"})
_POOL = frozenset({"request", "request_encode_body", "request_encode_url", "urlopen"})
_CURSOR = frozenset({"callproc", "copy", "copy_expert", "copy_from", "copy_to", "execute", "executemany", "stream"})

BLOCKING_MEMBERS: dict[str, frozenset[str]] = {
    "bcrypt": frozenset({"checkpw", "hashpw", "kdf"}),
    "ftplib": frozenset({"FTP", "FTP_TLS"}),
    "httpx": _VERBS | {"stream"},
    "httpx.Client": _VERBS | {"send", "stream"},
    "passlib": frozenset({"hash"}),
    "passlib.context.CryptContext": frozenset({"dummy_verify", "encrypt", "hash", "verify", "verify_and_update"}),
    "psycopg": frozenset({"connect"}),
    "psycopg.connect": frozenset({"commit", "execute", "rollback"}),
    "psycopg.connect.cursor": _CURSOR,
    "psycopg2": frozenset({"connect"}),
    "psycopg2.connect": frozenset({"commit", "rollback"}),
    "psycopg2.connect.cursor": _CURSOR,
    "psycopg2.extras": frozenset({"execute_batch", "execute_values"}),
    "psycopg2.pool": frozenset({"SimpleConnectionPool", "ThreadedConnectionPool"}),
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
    "sqlite3": frozenset({"connect"}),
    "sqlite3.connect": frozenset(
        {"backup", "commit", "execute", "executemany", "executescript", "iterdump", "rollback"}
    ),
    "sqlite3.connect.cursor": frozenset(
        {"execute", "executemany", "executescript", "fetchall", "fetchmany", "fetchone"}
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

MAILERS = ("ftplib.FTP", "ftplib.FTP_TLS", "smtplib.LMTP", "smtplib.SMTP", "smtplib.SMTP_SSL")
"""The clients that connect when they are made, unless they are given no host."""
SUB_CLIENTS = ("ft", "json", "lock", "pipeline", "pubsub", "ts")

QUIET = frozenset(
    {
        *("redis.Redis", "redis.from_url", "redis.ConnectionPool", "redis.BlockingConnectionPool"),
        *("redis.ConnectionPool.from_url", "redis.BlockingConnectionPool.from_url"),
        *(
            f"redis.Redis.{name}"
            for name in ("close", "from_url", "get_connection_kwargs", "get_encoder", *SUB_CLIENTS)
        ),
        *(f"redis.Redis.{name}" for name in ("register_script", "set_response_callback")),
        *(f"{name}.{method}" for name in MAILERS for method in ("close", "set_debuglevel")),
        *(f"smtplib.{name}.has_extn" for name in ("LMTP", "SMTP", "SMTP_SSL")),
    }
)
"""The other calls that send nothing: a client of Redis connects with its first command."""

ENTERED = frozenset({"redis.Redis.lock", "psycopg.connect.transaction"})
"""What makes an object that blocks when ``with`` enters it, and not before."""
HASHERS = "passlib.hash."
HASHES = frozenset({"encrypt", "genhash", "hash", "verify"})
"""What blocks of any algorithm of ``passlib.hash``."""

GIVEN = (
    {
        "psycopg.connect": "psycopg.Connection",
        "psycopg.connect.cursor": "psycopg.Cursor",
        "psycopg.connect.execute": "psycopg.Cursor",
        "psycopg2.connect": "psycopg2.extensions.connection",
        "psycopg2.connect.cursor": "psycopg2.extensions.cursor",
        "redis.from_url": "redis.Redis",
        "redis.Redis.from_url": "redis.Redis",
        "requests.session": "requests.Session",
        "socket.create_connection": "socket.socket",
        "socket.socket": "socket.socket",
        "sqlite3.connect": "sqlite3.Connection",
        "sqlite3.connect.cursor": "sqlite3.Cursor",
        "sqlite3.connect.cursor.execute": "sqlite3.Cursor",
        "sqlite3.connect.cursor.executemany": "sqlite3.Cursor",
        "sqlite3.connect.execute": "sqlite3.Cursor",
        "sqlite3.connect.executemany": "sqlite3.Cursor",
        "urllib.request.build_opener": "urllib.request.OpenerDirector",
        "urllib3.connection_from_url": "urllib3.HTTPConnectionPool",
    }
    | {f"redis.Redis.{name}": f"redis.Redis.{name}" for name in SUB_CLIENTS}
    | {
        f"pathlib.Path.{name}": "pathlib.Path"
        for name in (
            *("absolute", "cwd", "expanduser", "home", "joinpath", "parent", "relative_to", "rename", "replace"),
            *("resolve", "with_name", "with_stem", "with_suffix"),
        )
    }
)
"""The functions, and one attribute, that give an object whose methods may block, with its class."""

SPELLINGS = {
    "psycopg.Connection": "psycopg.connect",
    "psycopg.Connection.connect": "psycopg.connect",
    "psycopg.Cursor": "psycopg.connect.cursor",
    "psycopg2.extensions.connection": "psycopg2.connect",
    "psycopg2.extensions.cursor": "psycopg2.connect.cursor",
    "redis.StrictRedis": "redis.Redis",
    "redis.client.Redis": "redis.Redis",
    "redis.client.StrictRedis": "redis.Redis",
    "requests.api": "requests",
    "requests.sessions.Session": "requests.Session",
    "sqlite3.Connection": "sqlite3.connect",
    "sqlite3.Cursor": "sqlite3.connect.cursor",
    "urllib3.poolmanager.PoolManager": "urllib3.PoolManager",
    "urllib3.poolmanager.ProxyManager": "urllib3.ProxyManager",
}
"""Other names of the above: the class of a connection goes by the function that makes one."""

ERRORS = ("Error", "Exception", "Warning")
ASYNC_PARTS = ("aio", "async")
DATA = frozenset({"cookies", "headers"})
"""The attributes of responses and clients that hold data, in any library."""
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
    spelling = max((old for old in SPELLINGS if is_below(name, old)), key=len, default=None)
    return name if spelling is None else SPELLINGS[spelling] + name[len(spelling) :]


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
        self._reader = LimitedReader(symbols, graph.code, graph.callers)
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

    # -- the questions -----------------------------------------------------------------------------------------

    def target(self, site: Site[libcst.Call]) -> str | None:
        """Return the name of what a call runs when that blocks; one that is awaited, or gives a coroutine, does not."""
        call = site.node
        if call in self._code.in_annotations or self.gives_coroutine(site):
            return None
        if call in self._by_node:
            return self._by_node[call]
        found = min(filter(self._blocks, self._names(call.func, site.scope)), default=None)
        is_unconnected = not call.args and canonical(found or "") in MAILERS
        return None if is_unconnected else found

    def named(self, node: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the name of the function of a library that an argument names, also in ``partial``, when it blocks."""
        while isinstance(node, libcst.Call) and self._symbols.resolve(node.func, scope) in GIVEN_BACK:
            node = argument(node, 0) or node.func
        return min(filter(self._blocks, self._names(node, scope)), default=None)

    def entered(self, site: Site[libcst.BaseExpression]) -> str | None:
        """Return the name of what made an object that blocks when ``with`` enters it, None for any other."""
        node = site.node
        made = self._names(node.func, site.scope) if isinstance(node, libcst.Call) else self._objects(node, site.scope)
        return min((name for name in made if canonical(name) in ENTERED), default=None)

    def classes(self, node: libcst.BaseExpression, scope: Scope) -> list[str]:
        """Return the classes of the project that an object may be of, by where it was made."""
        return sorted({name for name in self._objects(node, scope) if name in self._symbols.classes})

    def returned(self, function: str) -> Iterator[str]:
        """Yield the names of what made the object that a function of the project returns, or yields."""
        return self._returned(function, set())

    def is_typed(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a type says what an object is; what takes the place of a protocol may be known otherwise."""
        cls = self._symbols.type_of(node, scope)
        return cls is not None and cls not in UNTYPED and not self._symbols.is_protocol(cls)

    def gives_coroutine(self, site: Site[libcst.Call]) -> bool:
        """Tell whether what a call gives is a coroutine, because it is awaited or by what it is given to."""
        if site.node in self._code.awaited:
            return True
        outer = self._code.receivers.get(site.node)
        run = () if outer is None else run_by(outer, site.scope, self._symbols)
        return any(arg.value is site.node for arg in run)

    # -- names -------------------------------------------------------------------------------------------------

    def _names(self, func: libcst.BaseExpression, scope: Scope) -> Iterator[str]:
        """Yield the names of what a callee may be, without the functions and classes of the project."""
        symbols, func = self._symbols, without_subscript(func)
        name = symbols.resolve(func, scope)
        info = symbols.functions.get(name or "")
        is_stub = info is not None and info.class_name is not None and symbols.is_protocol(info.class_name)
        if (info is not None and not is_stub) or name in symbols.classes:
            return
        if name is not None:
            yield name
        if not isinstance(func, libcst.Attribute):
            return
        for made in self._objects(func.value, scope):
            if made not in symbols.classes:
                yield f"{made}.{func.attr.value}"
            elif symbols.find_method(made, func.attr.value) is None:
                yield from (f"{base}.{func.attr.value}" for base in external_bases(made, symbols))

    def _blocks(self, name: str) -> bool:
        if self._manifest.is_blocking(name):
            return True
        name = canonical(name)
        found = [module for module in self._modules if is_below(name, module)]
        if not found or name in QUIET or name.endswith(ERRORS):
            return False
        if name.startswith(HASHERS):
            return name.rpartition(".")[2] in HASHES
        # The nearest module or class around it whose members are known.
        known = max((other for other in BLOCKING_MEMBERS if name.startswith(f"{other}.")), key=len, default="")
        if known and not any(module in self._added and module.startswith(f"{known}.") for module in found):
            return name.removeprefix(f"{known}.").partition(".")[0] in BLOCKING_MEMBERS[known]
        inside = name[len(max(found, key=len)) :].split(".")
        return DATA.isdisjoint(inside[:-1]) and not any(part.lower().startswith(ASYNC_PARTS) for part in inside)

    # -- what an object was made from --------------------------------------------------------------------------

    def _objects(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[str]:
        """
        Yield the names of what an object may be made by.

        That is a class of the project, or a class or function of a library.
        """
        return self._made_by(node, scope, set())

    def _made_by(self, node: libcst.BaseExpression, scope: Scope, seen: set[object]) -> Iterator[str]:
        if (node, scope) in seen or self._code.is_bound(node):
            return
        seen.add((node, scope))
        if (parent := self._symbols.super_class(node, scope)) is not None:
            yield from external_bases(parent, self._symbols)
            return
        cls = self._symbols.type_of(node, scope)
        if cls is not None and cls not in UNTYPED:
            yield cls
        if not self.is_typed(node, scope):
            yield from self._read(node, scope, seen)

    def _read(self, node: libcst.BaseExpression, scope: Scope, seen: set[object]) -> Iterator[str]:
        """Yield the same for an object whose type says nothing."""
        match node:
            case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
                yield from self._made_by(left, scope, seen)
                yield from self._made_by(right, scope, seen)
            case libcst.BinaryOperation(left=left, operator=libcst.Divide()):  # a path
                yield from self._made_by(left, scope, seen)
            case libcst.NamedExpr(value=value):
                yield from self._made_by(value, scope, seen)
            case libcst.Await(expression=libcst.Call(func=func) as call):
                offloaded = argument(call, 0) if self._symbols.resolve(func, scope) in names.THREADS else None
                yield from self._given(offloaded or func, scope, seen)
            case libcst.Call(func=func):
                yield from self._given(func, scope, seen)
            case libcst.Name() | libcst.Attribute():
                yield from self._named(node, scope, seen)

    def _named(self, node: libcst.Name | libcst.Attribute, scope: Scope, seen: set[object]) -> Iterator[str]:
        symbols = self._symbols
        name = symbols.resolve(node, scope) or ""
        info = symbols.functions.get(name)
        if info is not None and not PROPERTIES.isdisjoint(info.decorators):
            yield from self._returned(name, seen)
            return
        bindings = list(symbols.variable_bindings(name))
        if isinstance(node, libcst.Name):
            yield from self._bound(bindings or symbols.possible_bindings(node.value, scope)[1], seen)
            return
        for value in self._stored.get(node.attr.value, ()) if _is_state(node) else ():
            yield from self._made_by(value.node, value.scope, seen)
        for holder in list(self._made_by(node.value, scope, seen)):
            if holder in symbols.classes:
                bindings += [binding for binding, _ in symbols.attribute_bindings(holder, node.attr.value)]
            else:
                path = f"{holder}.{node.attr.value}"
                yield GIVEN.get(canonical(path), path)
        yield from self._bound(bindings, seen)

    def _bound(self, bindings: Iterable[Binding], seen: set[object]) -> Iterator[str]:
        for binding in dict.fromkeys(bindings):
            match binding:
                case Assigned(value=value, scope=scope) if value is not None:
                    yield from self._made_by(value, scope, seen)
                case Entered(context=context, scope=scope, is_async=False):
                    yield from self._given_by_with(context, scope, seen)
                case Entered(context=libcst.Call(func=func), scope=scope):
                    for info in self._symbols.functions_behind(func, scope):
                        if names.ASYNC_CONTEXT_MANAGER in info.decorators:
                            yield from self._returned(info.name, seen)
                case Received():
                    yield from self._received(binding, seen)

    def _given_by_with(self, context: libcst.BaseExpression, scope: Scope, seen: set[object]) -> Iterator[str]:
        """Yield the names of what ``with`` gives: an object of a library itself, one of the project what it returns."""
        for made in list(self._made_by(context, scope, seen)):
            enter = self._symbols.find_method(made, "__enter__") if made in self._symbols.classes else None
            if enter is None:
                yield made
            else:
                yield from self._returned(enter, seen)

    def _received(self, binding: Received, seen: set[object]) -> Iterator[str]:
        """Yield the names of what a parameter gets: from ``Depends``, or from the callers that are known."""
        function = binding.function
        _, param = function.parameters[binding.position]
        marks = [] if param.default is None else [(param.default, function.enclosing)]
        if param.annotation is not None:
            marks += self._symbols.annotation_metadata(param.annotation.annotation, function.outer)
        for mark, scope in marks:
            if isinstance(mark, libcst.Call) and self._symbols.resolve(mark.func, scope) in names.DEPENDENCY_MARKERS:
                dependency = argument(mark, 0, "dependency")
                if dependency is not None:
                    yield from self._given(dependency, scope, seen)
                return
        for thing in self._reader.read(param.name, function.scope):
            if thing.kind == "instance":
                yield thing.name
            elif thing.kind == "made":
                yield from self._made(thing.name, is_path=True)

    def _given(self, func: libcst.BaseExpression, scope: Scope, seen: set[object]) -> Iterator[str]:
        """Yield the names of what a call of ``func`` gives."""
        symbols, func = self._symbols, without_subscript(func)
        if functions := symbols.functions_behind(func, scope):
            for info in functions:
                yield from self._returned(info.name, seen)
            return
        name = symbols.resolve(func, scope)
        if (
            name is not None and name in symbols.classes
        ):  # one that is given to ``Depends``: the type of a call is known
            yield name
            return
        is_path = not isinstance(func, libcst.Attribute) or symbols.type_of(func.value, scope) is None
        if name is not None and self._reader.is_outside(name):
            yield from self._made(name, is_path=is_path)
        elif isinstance(func, libcst.Attribute):
            for made in self._made_by(func.value, scope, seen):
                yield from self._made(f"{made}.{func.attr.value}", is_path=False)

    def _returned(self, function: str, seen: set[object]) -> Iterator[str]:
        """Yield the names of what a function of the project returns, or yields to ``with`` or FastAPI."""
        for raw in self._symbols.definitions_of(function, rebound=True):
            if (cls := self._symbols.annotated_result(raw)) is not None:
                yield cls
            for value in raw.yielded if raw.is_generator else raw.returned:
                yield from self._made_by(value, raw.scope, seen)

    def _made(self, name: str, *, is_path: bool) -> Iterator[str]:
        """
        Yield the name of the object that a call of ``name`` gives, nothing when it gives data.

        ``is_path`` tells that the source has the name as a path from a module, and not as a method of an object.
        """
        known = canonical(name)
        if known in GIVEN:
            yield GIVEN[known]
        elif known.startswith(HASHERS) and known.endswith(".using"):
            yield known.removesuffix(".using")
        elif _is_class(name) or (is_path and any(is_below(name, module) for module in self._added)):
            yield name
