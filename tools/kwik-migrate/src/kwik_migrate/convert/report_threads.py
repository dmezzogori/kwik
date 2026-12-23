"""
Code that counts on a thread for each request: its locks (``CV073``), and its values per thread (``CV074``).

In 1.x a route runs in a thread of its own. Once it is a coroutine, all requests share the thread of the event loop, and
another one goes on wherever it awaits. Neither fault shows as long as there is one request after the other.

**CV073** is for a lock of ``threading`` that code of the event loop holds while it awaits something. The next request
that takes it stops the thread, and with it the event loop, so nothing ever gets back to release it. A thread can take
an ``RLock`` again, so that one lets the next request in and protects nothing. There is one entry for each ``with`` that
has such a lock and an ``await`` in its block, also where a dependency or a context manager yields while it holds one;
and one for ``lock.acquire()`` with an ``await`` or such a ``yield`` before the last ``lock.release()`` of the same
function, or that ``__enter__`` leaves for ``__exit__``, and ``__aenter__`` for ``__aexit__``. The lock may be that of a
module, a class or an object, one of those in a dictionary, or one in the ``state`` of the application.

**CV074** is for ``threading.local()``, or an object of a class with that base, in a variable of a module, a class or an
object: one entry for each that code of the event loop reads or sets. A request finds there what another one has set.

What the event loop runs is what ``blocking_reach`` finds. So there is nothing for code that stays sync, for tests, nor
for what only a script or a task of Celery runs: their event loop has no other request to go on with. Nor is there
anything for a lock whose block awaits nothing: no other request runs meanwhile.

**What is not seen**, and so not reported:

- a lock that one function acquires and another one releases, such as the start and the end of a request in a
  middleware, or a method that ``__enter__`` calls, but for the methods that ``with`` calls themselves; and one under an
  object that nothing shows to be a lock;
- an ``Event``, a ``Barrier`` or a ``Queue`` whose ``wait()``, ``get()`` or ``join()`` stops the event loop, and the
  locks of ``multiprocessing``, of a library or of a file;
- a value per thread that another object has by then (``local = self._local``), or that a function is given, and one
  that a dictionary has by the number of the thread (``threading.get_ident()``) or that a library keeps, as
  ``scoped_session`` does, which has an entry of its own.
"""

from __future__ import annotations

import re
from dataclasses import astuple, dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.findings import MANY, listed
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.scopes import Assigned, Imported
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.uses import CallSite, code_of

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import Span
    from kwik_migrate.report import Entry

LOCKS = {
    "threading.Lock": "asyncio.Lock",
    "threading.RLock": "asyncio.Lock",
    "threading.Semaphore": "asyncio.Semaphore",
    "threading.BoundedSemaphore": "asyncio.BoundedSemaphore",
    "threading.Condition": "asyncio.Condition",
}
"""What takes the place of each lock in a coroutine."""
OF_STATE = re.compile(r"\.state\.\w+$")
"""The end of what reads a lock from the state of an application, of which nothing shows what it is."""
MAKES_EACH = {"collections.defaultdict": 0, "dataclasses.field": None}
"""What makes a lock later, by the function that it is given, with the position of that."""
ACQUIRE, RELEASE = "acquire", "release"
ASYNC_ENTER, ASYNC_EXIT = "__aenter__", "__aexit__"

HOLDS = "`{}` holds `{}`, a `{}`, around {}: "
STOPS = "the next request that takes it stops the event loop, which then never gets back to release it"
SHARES = "all requests share one thread, so the next one takes it as well, and it keeps none of them apart"
REENTRANT = frozenset({"threading.RLock", "threading.Condition"})
"""The locks that a thread which holds them can take again; a ``Condition`` has an ``RLock`` inside."""
AROUND = {
    "await": "the `await` in line {}",
    "exit": "the `await` in line {} of `{}`",
    "yield": "the `yield` in line {}, and the request goes on from there",
    "block": "the block of `{}`, which awaits in line {}",
}
MAKE_ASYNC = "make it an `{}`, once, {}, and take it with `async with` wherever it is used"
ACQUIRE_ASYNC = ", or with `await {}.acquire()`"
ACQUIRE_IN_TIME = (
    ", or here with `await asyncio.wait_for({}.acquire(), {})`, which raises `TimeoutError` where this gives `False`"
)
FOREVER = (None, "None", "-1")
"""The values of ``timeout`` with which a lock is waited for as long as it takes."""
MAKE_MANAGER = "; for that, make `{}` an `@asynccontextmanager`"
MAKE_ENTER = (
    "; for that, write `__aenter__` and `__aexit__` in the place of `{}` and `__exit__`, and convert again, which "
    "enters the object with `async with`"
)
MAKE_COROUTINES = "; for that, make {} `async def`, and await what calls {}"
NOT_AGAIN = "; code that holds it cannot take it again"
AWAIT_WAIT = "; await its `wait()`"
HOLD_BOTH = (
    "make an `{0}` beside it, once; hold that around the whole block, with `async with`, wherever a coroutine takes "
    "this one, and this one inside it only around code that awaits nothing: {1} it outside the event loop, where an "
    "`{0}` does not work"
)
DO_IN_ONE = (
    "; what this one guards can change between two such blocks, so do in one what belongs together, as to read a list "
    "and to clear it"
)

LOCAL = "threading.local"
READS = frozenset(f"builtins.{name}" for name in ("delattr", "getattr", "hasattr", "setattr", "vars"))
"""What reads or sets an attribute of its first argument."""
IN_THREAD = (
    "`{}` has a value for each thread, and {} {} it in the event loop, where all requests share one: each finds there "
    "what another one has set"
)
MAKE_VARIABLE = (
    "keep {} in a `contextvars.ContextVar`, which has one for each request, at the level of a module{}, and use its "
    "`set(...)` and `get()`; set it in an `async def` function: what a `def` dependency sets is lost; for what "
    "requests may share, such as a client, a plain variable is enough"
)
AS_IN = ', as in `{0} = ContextVar("{0}", default=None)`'


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """Return the entries of this module, in the order of the source."""
    return sorted([*_Locks(analysis).entries(), *_Locals(analysis).entries()])


@dataclass(frozen=True)
class _Lock:
    """A lock by its class, with the places where it may be made: none when only an annotation says what it is."""

    cls: str
    made: tuple[tuple[libcst.BaseExpression, Scope], ...]


@dataclass(frozen=True, eq=False)
class _Taken:
    """A place where a lock is taken: what ``with`` enters, or the object whose ``acquire`` is called."""

    lock: _Lock
    node: libcst.BaseExpression
    site: Site[libcst.BaseExpression]
    around: str | None
    """What awaits while the lock is held, as a part of a sentence."""


class _Pauses(libcst.CSTVisitor):
    """Finds where a piece of code waits for something, and lets other code run."""

    def __init__(self, awaited: AbstractSet[libcst.CSTNode], *, with_yields: bool) -> None:
        super().__init__()
        self.found: list[libcst.CSTNode] = []
        self._awaited, self._with_yields = awaited, with_yields

    def on_visit(self, node: libcst.CSTNode) -> bool:
        if isinstance(node, libcst.FunctionDef | libcst.ClassDef):
            return False
        is_async = getattr(node, "asynchronous", None) is not None  # ``with``, ``for`` or a comprehension
        is_yield = self._with_yields and isinstance(node, libcst.Yield)
        if is_async or is_yield or isinstance(node, libcst.Await) or node in self._awaited:
            self.found.append(node)
        return True


class _Locks:
    """Finds the locks that coroutines hold while they await."""

    def __init__(self, analysis: Analysis) -> None:
        self._analysis, self._facts = analysis, analysis.facts
        self._symbols, self._code = analysis.facts.symbols, analysis.facts.graph.code
        self._flow, self._reach = analysis.transactions.flow, analysis.reach

    def _span(self, module: str, node: libcst.CSTNode) -> Span:
        return self._symbols.span_of(module, node)

    # -- the locks ---------------------------------------------------------------------------------------------

    def _lock(self, node: libcst.BaseExpression, scope: Scope) -> _Lock | None:
        """Return the lock that an expression gives, None when nothing shows that it is one."""
        found: dict[libcst.BaseExpression, tuple[str, Scope]] = {}
        pending, seen = [(node, scope)], set()
        while pending:
            behind = [placed for placed in self._flow.behind(*pending) if placed not in seen]
            seen.update(behind)
            pending = []
            for made, at in behind:
                if isinstance(made, libcst.Attribute):
                    pending += self._in_state(made)
                if not isinstance(made, libcst.Call):
                    continue
                if (cls := self._class_made(made, at)) is not None:
                    found[made] = cls, at
                elif isinstance(made.func, libcst.Attribute) and made.func.attr.value in names.ITEM_METHODS:
                    # A container gives one of its items, or what it is given for a key that it lacks.
                    pending += [(made.func.value, at), *((arg.value, at) for arg in made.args)]
        declared = self._symbols.type_of(node, scope)
        if declared not in LOCKS:
            declared = next((cls for cls, _ in found.values()), None)
        return None if declared is None else _Lock(declared, tuple((made, at) for made, (_, at) in found.items()))

    def _in_state(self, node: libcst.Attribute) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield what the project puts in the ``state`` of an application, or in a container there, by its name."""
        if (end := OF_STATE.search(code_of(node))) is not None:
            for target, value in self._code.stored:
                if code_of(without_subscript(target)).endswith(end[0]):
                    yield value.node, value.scope

    def _class_made(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the class of the lock that a call makes, at once or for each new key or object."""
        name = self._symbols.resolve(without_subscript(call.func), scope) or ""
        if name in MAKES_EACH:
            given = argument(call, MAKES_EACH[name], "default_factory")
            name = "" if given is None else self._symbols.resolve(given, scope) or ""
        return next((cls for cls in LOCKS if self._symbols.is_subclass(name, cls)), None)

    @cached_property
    def _awaited(self) -> set[libcst.CSTNode]:
        """What the conversion awaits, or enters with ``async with``."""
        analysis = self._analysis
        places = {*analysis.await_sites, *analysis.enter_sites, *analysis.loop_sites}
        sites = (*self._code.calls, *self._code.entered)
        return {
            site.node for site in sites if CallSite(site.module, *astuple(self._span(site.module, site.node))) in places
        }

    def _taken(self) -> Iterator[_Taken]:
        """Yield each place where code of the application takes a lock."""
        for site in self._code.entered:
            if self._counts(site) and (lock := self._lock(site.node, site.scope)) is not None:
                yield _Taken(lock, site.node, site, self._around_block(site) if self._reach.runs(site) else None)
        for site in self._code.calls:
            func = site.node.func
            if not isinstance(func, libcst.Attribute) or func.attr.value != ACQUIRE or not self._counts(site):
                continue
            waits = argument(site.node, 0, "blocking")
            if isinstance(waits, libcst.Name) and waits.value == "False":
                continue
            if (lock := self._lock(func.value, site.scope)) is not None:
                around = self._around_release(site, func.value) if self._reach.runs(site) else None
                yield _Taken(lock, func.value, site, around)

    def _counts(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether code of the application takes a lock of a thread: what it awaits is one of ``asyncio``."""
        is_run = not site.is_quoted and site.node not in self._code.awaited
        return is_run and site.module not in self._facts.test_modules

    # -- what awaits while a lock is held ----------------------------------------------------------------------

    def _pauses(
        self, site: Site[libcst.BaseExpression], parts: Iterable[libcst.CSTNode], *, with_yields: bool | None = None
    ) -> list[libcst.CSTNode]:
        """Return where some parts of the code around ``site`` let other code run, in their order."""
        is_async = self._analysis.can_await(site.owner)
        finder = _Pauses(self._awaited, with_yields=is_async if with_yields is None else with_yields)
        for part in parts:
            part.visit(finder)
        return finder.found

    def _told(self, module: str, pause: libcst.CSTNode) -> str:
        kind = "yield" if isinstance(pause, libcst.Yield) else "await"
        return AROUND[kind].format(self._span(module, pause).line)

    def _parents(self, module: str) -> Mapping[libcst.CSTNode, libcst.CSTNode]:
        return self._symbols.index.modules[module].wrapper.resolve(ParentNodeProvider)

    def _block_of(self, site: Site[libcst.BaseExpression]) -> tuple[libcst.CSTNode, ...]:
        """Return what runs once a ``with`` has entered one of its items: the items after it, and the block."""
        parents = self._parents(site.module)
        item = parents[site.node]
        block = libcst.ensure_type(parents[item], libcst.With)
        place = next(place for place, one in enumerate(block.items) if one is item)
        return (*block.items[place + 1 :], block.body)

    def _around_block(self, site: Site[libcst.BaseExpression]) -> str | None:
        """Return what awaits in the block of a ``with``, or in that of code to which a context manager yields."""
        block = self._block_of(site)
        if pauses := self._pauses(site, block):
            return self._told(site.module, pauses[0])
        return self._around_entered(site) if self._pauses(site, block, with_yields=True) else None

    def _around_entered(self, site: Site[libcst.BaseExpression]) -> str | None:
        """Return what awaits in the block of code that enters what a function gives, or an object by its method."""
        for outer in self._entered_by.get(site.caller, ()):
            if self._reach.runs(outer) and (pauses := self._pauses(outer, self._block_of(outer))):
                return AROUND["block"].format(outer.caller, self._span(outer.module, pauses[0]).line)
        return None

    def _around_release(self, site: Site[libcst.Call], holder: libcst.BaseExpression) -> str | None:
        """
        Return what awaits after ``lock.acquire()``, and before the same function releases it for the last time.

        What it releases after it has acquired the lock once more belongs to that call. One that ``__enter__`` leaves
        for ``__exit__`` is held around the block of a ``with``, and so is one that a context manager has as it yields.
        """
        if not isinstance(site.owner, FunctionInfo):
            return None
        start, module = self._span(site.module, site.node), site.module
        later = [
            (_begin(self._span(module, call.node)), func.attr.value)
            for call in self._code.calls
            if call.owner is site.owner and isinstance(func := call.node.func, libcst.Attribute)
            if func.attr.value in {ACQUIRE, RELEASE} and func.value.deep_equals(holder)
        ]
        end = _begin(start)
        for place, method in sorted(one for one in later if one[0] > end):
            if method == RELEASE:
                end = place
            elif end != _begin(start):
                break
        is_left = end == _begin(start)
        if is_left and site.owner.node.name.value != ASYNC_ENTER:
            return self._around_entered(site)
        pauses = self._pauses(site, [site.owner.node.body], with_yields=True)
        places = {node: _begin(self._span(module, node)) for node in pauses}
        between = [node for node, place in places.items() if _begin(start) < place and (is_left or place < end)]
        if not between:
            return (self._around_entered(site) or self._around_exit(site, holder)) if is_left else None
        if not self._analysis.can_await(site.owner):
            return self._around_entered(site)
        return self._told(module, min(between, key=places.__getitem__))

    def _around_exit(self, site: Site[libcst.Call], holder: libcst.BaseExpression) -> str | None:
        """Return what ``__aexit__`` awaits before it releases, for the last time, the lock of ``__aenter__``."""
        info = self._symbols.functions.get(self._symbols.find_method(site.caller.rpartition(".")[0], ASYNC_EXIT) or "")
        calls = [call for call in self._code.calls if info is not None and call.owner is info]
        released = [
            _begin(self._span(call.module, call.node))
            for call in calls
            if isinstance(func := call.node.func, libcst.Attribute)
            if func.attr.value == RELEASE and func.value.deep_equals(holder)
        ]
        if info is None or not released or not self._entered_by.get(site.caller):
            return None
        lines = [self._span(info.module, pause) for pause in self._pauses(calls[0], [info.node.body])]
        return next((AROUND["exit"].format(one.line, info.name) for one in lines if _begin(one) < max(released)), None)

    @cached_property
    def _entered_by(self) -> dict[str, list[Site[libcst.BaseExpression]]]:
        """Where ``with`` enters what each context manager of the project gives, or an object by each method for it."""
        found: dict[str, list[Site[libcst.BaseExpression]]] = {}
        for site in self._code.entered:
            if site.is_quoted or site.module in self._facts.test_modules:
                continue
            cls = self._symbols.type_of(site.node, site.scope)
            is_async = site.node in self._code.awaited or site.node in self._awaited
            method = ASYNC_ENTER if is_async else names.PLAIN_ENTER
            entries = [self._symbols.find_method(cls, method)] if cls is not None else []
            if isinstance(site.node, libcst.Call):
                entries += [info.name for info in self._symbols.functions_behind(site.node.func, site.scope)]
            for name in filter(None, entries):
                found.setdefault(name, []).append(site)
        return found

    # -- the entries -------------------------------------------------------------------------------------------

    def entries(self) -> Iterator[Entry]:
        """Yield an entry for each block that awaits while it holds a lock."""
        words = {name.rpartition(".")[2] for name in LOCKS}
        if all(found.isdisjoint(words) for found in self._code.words.values()):
            return
        taken, told = [*self._taken()], set()
        for one in taken:
            block = one.site.node
            if one.site.node is one.node:
                parents = self._parents(one.site.module)
                block = parents[parents[one.node]]
            if one.around is None or block in told:
                continue
            told.add(block)
            message = HOLDS.format(one.site.caller, code_of(one.node), one.lock.cls, one.around)
            message += SHARES if one.lock.cls in REENTRANT else STOPS
            path = self._symbols.index.modules[one.site.module].path
            line = self._span(one.site.module, one.node).line
            yield entry("CV073", path, line, message, self._fix(one, taken))

    def _fix(self, one: _Taken, taken: Iterable[_Taken]) -> str:
        """Return what to do about a lock, with what else takes it."""
        made = {node for node, _ in one.lock.made}
        others = [other for other in taken if any(node in made for node, _ in other.lock.made)]
        plain = {other.site.caller: other for other in others if not self._analysis.can_await(other.site.owner)}
        apart = [f"`{name}`" for name, other in plain.items() if not self._may_be_coroutine(other.site)]
        again = NOT_AGAIN if one.lock.cls in REENTRANT else ""
        if apart:
            takers = f"{listed(apart)} {'take' if apart[1:] else 'takes'}"
            return HOLD_BOTH.format(LOCKS[one.lock.cls], takers) + again + DO_IN_ONE
        fix = MAKE_ASYNC.format(LOCKS[one.lock.cls], self._where_made(one))
        if isinstance(one.site.node, libcst.Call) and one.site.node is not one.node:
            limit = argument(one.site.node, 1, "timeout")
            seconds = None if limit is None else code_of(limit)
            fix += (ACQUIRE_ASYNC if seconds in FOREVER else ACQUIRE_IN_TIME).format(code_of(one.node), seconds)
        managers = [name for name in plain if self._is_manager(name) or name.endswith(f".{names.PLAIN_ENTER}")]
        functions = [f"`{name}`" for name in plain if name not in managers]
        fix += "".join((MAKE_MANAGER if self._is_manager(name) else MAKE_ENTER).format(name) for name in managers)
        if functions:
            fix += MAKE_COROUTINES.format(listed(functions), "them" if len(functions) > 1 else "it")
        return fix + again + (AWAIT_WAIT if one.lock.cls == "threading.Condition" else "")

    def _is_manager(self, function: str) -> bool:
        info = self._symbols.functions.get(function)
        return info is not None and names.CONTEXT_MANAGER in info.decorators

    def _may_be_coroutine(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether the event loop runs some code, or FastAPI does, which awaits a coroutine function as well."""
        if site.caller in self._reach.by_threads or site.caller in self._facts.pinned:
            return False
        return self._reach.runs(site) or site.caller in self._facts.roots.async_roots

    def _where_made(self, one: _Taken) -> str:
        if not one.lock.made:
            return "where it is made"
        node, scope = one.lock.made[0]
        line = f"in line {self._span(scope.module, node).line}"
        return line if scope.module == one.site.module else f"{line} of `{scope.module}`"


@dataclass(eq=False)
class _Variable:
    """A variable or attribute with a value per thread, with what the event loop runs that uses it."""

    name: str
    users: dict[str, None] = field(default_factory=dict)
    attributes: dict[str, None] = field(default_factory=dict)


class _Locals:
    """Finds the values per thread that code of the event loop uses."""

    def __init__(self, analysis: Analysis) -> None:
        self._symbols, self._code = analysis.facts.symbols, analysis.facts.graph.code
        self._tests = analysis.facts.test_modules
        self._flow, self._reach = analysis.transactions.flow, analysis.reach

    def entries(self) -> Iterator[Entry]:
        """Yield an entry for each variable that has one, where it is made."""
        variables = {
            site.node: (site, _Variable(name))
            for site in self._code.calls
            if site.module not in self._tests and self._is_local(site) and (name := self._name_of(site))
        }
        if not variables:
            return
        names_ = {_last(variable.name) for _, variable in variables.values()}
        names_ |= {
            name
            for scope in self._symbols.module_scopes.values()
            for name, bindings in scope.bindings.items()
            if any(isinstance(binding, Imported) and binding.name in names_ for binding in bindings)
        }
        for site, holder, attribute in self._uses():
            if _last(code_of(holder)) in names_ and self._reach.runs(site):
                for made, _ in self._flow.behind((holder, site.scope)):
                    if made in variables:
                        variables[made][1].users[site.caller] = None
                        variables[made][1].attributes |= {} if attribute is None else {attribute: None}
        for site, variable in variables.values():
            if variable.users:
                path = self._symbols.index.modules[site.module].path
                yield entry("CV074", path, self._symbols.span_of(site.module, site.node).line, *self._told(variable))

    def _is_local(self, site: Site[libcst.Call]) -> bool:
        name = self._symbols.resolve(site.node.func, site.scope) or ""
        return self._symbols.is_subclass(name, LOCAL) and not site.is_quoted

    def _name_of(self, site: Site[libcst.Call]) -> str | None:
        """Return the variable of a module or class, or the attribute, that a call gives its value."""
        if site.scope.kind != "function":
            for name, bindings in site.scope.bindings.items():
                if any(isinstance(binding, Assigned) and binding.value is site.node for binding in bindings):
                    return name
        stored = [target for target, value in self._code.stored if value.node is site.node]
        stored += [one.node.target for one in self._code.declared if one.node.value is site.node]
        return next((code_of(target) for target in stored if isinstance(target, libcst.Attribute)), None)

    def _uses(self) -> Iterator[tuple[Site[libcst.BaseExpression], libcst.BaseExpression, str | None]]:
        """Yield the attributes that code reads or sets, and the methods that it calls, each with the object."""
        for site in self._code.reads:
            yield site, site.node.value, site.node.attr.value
        for site in self._code.calls:
            func = site.node.func
            if isinstance(func, libcst.Attribute):
                yield site, func.value, None
            elif site.node.args and self._symbols.resolve(func, site.scope) in READS:
                named = argument(site.node, 1)
                attribute = str(named.evaluated_value) if isinstance(named, libcst.SimpleString) else None
                yield site, site.node.args[0].value, attribute

    @staticmethod
    def _told(variable: _Variable) -> tuple[str, str]:
        """Return the message and the fix of an entry."""
        users = [f"`{name}`" for name in sorted(variable.users)]
        if len(users) > MANY:
            users = [*users[:MANY], f"{len(users) - MANY} more"]
        attributes = [name for name in variable.attributes if not name.startswith("__")]
        message = IN_THREAD.format(variable.name, listed(users), "use" if len(users) > 1 else "uses")
        value = "each value" if attributes[1:] else "the value"
        example = AS_IN.format(f"{_last(variable.name).strip('_').lower()}_{attributes[0]}") if attributes else ""
        return message, MAKE_VARIABLE.format(value, example)


def _last(code: str) -> str:
    return code.rpartition(".")[2]


def _begin(span: Span) -> tuple[int, int]:
    return span.line, span.column
