"""
What to do about a coroutine that nothing awaits: how it can be awaited where it is, and what shows the tool to do it.

An entry only says what can be done there. A property cannot await, and a ``def`` has to become ``async def`` first. An
annotation helps where the conversion then writes the ``await``, or replaces the thread: with a method, in a function
that can await, and in the source that is converted, since what is ``async def`` already gets no ``await``.
"""

from __future__ import annotations

import builtins
from dataclasses import astuple
from keyword import iskeyword
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert import contexts, findings, names
from kwik_migrate.convert.calls import ValueReference
from kwik_migrate.convert.fixpoint import own_stay
from kwik_migrate.convert.inference import KWIK
from kwik_migrate.convert.markers import DEPENDENCY
from kwik_migrate.convert.scopes import Assigned, Received
from kwik_migrate.convert.scripts import is_in_main, start_in_main
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.uses import CallSite, call_in_thread

if TYPE_CHECKING:
    from kwik_migrate.convert.analysis import Analysis, Blocked
    from kwik_migrate.convert.called import Called
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.receivers import ReceiverReader
    from kwik_migrate.convert.scopes import Binding
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.unresolved import Found

MAX_CODE = 60
"""How long the code of an expression may be to be repeated in a message."""

AWAIT = "await the call"
AWAIT_BEFORE_RUN_SYNC = "await it before or after `run_sync`"
ENTER_ASYNC = (
    "write `__aenter__` and `__aexit__` in their place, await there, and convert again, which enters the object with "
    "`async with`"
)
FIXES = {
    findings.PLACES["lambda"]: "make the lambda an `async def` function, and await what calls it",
    findings.PLACES["generator"]: "use a list comprehension, which can await in an `async def` function",
    findings.PLACES["annotation"]: "take the call out of the annotation",
    findings.PLACES["run_sync"]: AWAIT_BEFORE_RUN_SYNC,
    contexts.SPECIAL_METHOD: "await it before, and give the object what it needs",
    "__enter__": ENTER_ASYNC,
    "__exit__": ENTER_ASYNC,
    contexts.PROPERTY: "make it a method that is a coroutine, or load what it needs before it is read",
    contexts.VALIDATOR: "check it in the route or in a dependency, where it can be awaited",
    contexts.SQLALCHEMY: "await it before, or read it with SQL on what SQLAlchemy gives the function",
    contexts.EVENT_HANDLER: "use the session or connection it is given, or await it around the statement it listens to",
    contexts.CACHED: "keep the result and not the coroutine, which can only be awaited once",
    contexts.GENERATOR: "make it an async generator, which `async for` reads, or return a list",
    contexts.DELEGATING: "write it with `async for` in the place of `yield from`, and without a returned value",
    contexts.VARIANT: "keep a sync version of what it needs, or take the variant out when nothing uses it any more",
    contexts.WRAPPER: findings.AWAIT_IN_WRAPPER,
    contexts.CALLBACK: "await what it needs before, and give the callback the results",
    contexts.RUN_SYNC: f"use the sync session that `run_sync` gives it, or {AWAIT_BEFORE_RUN_SYNC}",
    contexts.STORE_FACTORY: findings.IN_STORE,
    contexts.ENGINE_CALLBACK: "await it in the lifespan of the application",
    contexts.BRIDGED: f"give it to `{names.BRIDGE_WAIT}`, which runs it and returns its result",
}
"""What to do about a coroutine, by the reason that it cannot be awaited, or the method that cannot await it."""
WRITE_ASYNC = "write `async with`"
"""What to do about a plain ``with`` that only ``async with`` can take the place of."""
MANAGER = "make it an `@asynccontextmanager`, which `async with` enters"
"""What to do about a generator that ``contextmanager`` makes a context manager."""
AWAIT_ELSEWHERE = "await it in an `async def` function, and give this code the result"
MAKE_ELSEWHERE = "make it in the code that uses it, and give it to this code"
"""What to do about a factory of sessions."""
IN_PLACE_OF_THREAD = (
    "make `{}` an `async def` with an async session, and await it in the place of the thread, or give it to "
    "`BackgroundTasks` of FastAPI when the request is not to wait for it"
)
LEAVE_IN_THREAD = "give it a sync engine of its own, and leave it there"
"""What to do about a function that runs in a thread: with a coroutine of the project or of kwik, it cannot stay."""
STAYS_SYNC = "keep a sync version of it for this code, which stays sync for `{}`"
CONVERT = "make `{}` an `async def` function, and await the call there"
CONVERT_WITH_CALLERS = "make `{0}` an `async def` function, await the call there, and await what calls `{0}`"
WITH_TYPE = ", and write the type of its session, as in `db: AsyncSession`"
"""What to do as well when the function awaits a method of a session."""
OF_THREAD_AROUND = "; `{}` has a thread call it, which only gives its coroutine back, so {}"
"""What else to do when a decorator runs the function in a thread."""
IN_LOOP = "call it in a loop of your own, and await each call"
OF_GIVEN = {contexts.CALLBACK: IN_LOOP, contexts.RUN_SYNC: AWAIT_BEFORE_RUN_SYNC}
"""What to do about a coroutine that is given to what does not await it, by the reason."""
IN_THREAD = "call it in the event loop and not in a thread, and await the call"
OF_RUNS = {
    "offload": IN_THREAD,
    "thread": IN_THREAD,
    "items": IN_LOOP,
    "later": "await what a call of the `partial` gives",
}
"""What to do about a function that is given to something, by the way it is called there."""
IN_COROUTINE = ", in an `async def` function"

LATE = "in the source before it is converted, and convert that; a dry run shows this entry before anything is written"
"""Where an annotation has to be: a conversion adds no ``await`` for what is ``async def`` already."""
SHOW = f"put the annotations that show what is called {LATE}"
IN_EVERY_CLASS = "make the method a coroutine in every class that"


def shown(symbols: SymbolIndex, module: str, node: libcst.BaseExpression) -> str:
    """Return the code of an expression, or its end when it is long."""
    text = symbols.index.modules[module].wrapper.module.code_for_node(node)
    if "\n" not in text and len(text) <= MAX_CODE:
        return text
    return f"(...).{node.attr.value}" if isinstance(node, libcst.Attribute) else "(...)"


def of_thread(function: str, facts: Facts, *, must_go: bool) -> str | None:
    """
    Return what to do about a function that runs in a thread, with an async engine or a coroutine.

    One that ``must_go`` works in no thread. It is None for one that can be no coroutine function either.
    """
    if facts.sync_only.get(function) == contexts.GENERATOR:
        return None if must_go else f"{FIXES[contexts.GENERATOR]}; or {LEAVE_IN_THREAD}"
    if facts.sync_only.get(function, contexts.CALLBACK) != contexts.CALLBACK:
        return None if must_go else LEAVE_IN_THREAD  # ``__init__`` or a property
    text = IN_PLACE_OF_THREAD.format(function.rpartition(".")[2])
    return text if must_go else f"{text}; or {LEAVE_IN_THREAD}"


NEEDS_A_TYPE = frozenset({findings.ANNOTATE, findings.ANNOTATE_FACTORY, findings.ANNOTATE_MANAGER})
"""What to do about an object without a type: no help where nothing can await."""


class Advice:
    """Says what to do about the coroutines of an analysis."""

    def __init__(self, analysis: Analysis, reader: ReceiverReader) -> None:
        """Answer for the project of an analysis, whose names of libraries ``reader`` tells from those of its own."""
        self._analysis = analysis
        self._reader = reader
        self._facts = analysis.facts
        self._symbols = analysis.facts.symbols
        self._code = analysis.facts.graph.code
        self._lambdas = {
            arg.value: site
            for site in self._code.calls
            for arg in site.node.args
            if isinstance(arg.value, libcst.Lambda)
        }
        """The lambdas that are given to a call, each with it."""
        self._lambda_at = {
            CallSite(site.module, *astuple(self._symbols.span_of(site.module, node))): node
            for node, site in self._lambdas.items()
            if not site.is_quoted
        }

    # -- places that cannot await ------------------------------------------------------------------------------

    def of_blocked(self, item: Blocked) -> str:
        """Return what to do about a use that the analysis has left where nothing can await."""
        own = self._facts.sync_only.get(item.holder)
        if item.reason == findings.SHARED or item.fix == findings.OWN_SYNC:
            return findings.OWN_SYNC
        if item.reason in OF_GIVEN and item.reason != own:
            can_await = self._analysis.can_await(self._symbols.functions.get(item.holder))
            return OF_GIVEN[item.reason] + ("" if can_await else IN_COROUTINE)
        is_lambda = item.reason == findings.PLACES["lambda"] and item.fix != findings.AFTER_YIELD
        if is_lambda and item.within in self._lambda_at:
            return self._of_lambda(self._lambda_at[item.within])
        # An annotation is no help in a function that cannot await what it would show.
        if item.fix is not None and (own is None or item.fix not in NEEDS_A_TYPE):
            return item.fix
        # A session that ``with`` opens and closes has its place there, also when ``async with`` does it.
        is_entered = FIXES.get(item.holder.rpartition(".")[2]) == ENTER_ASYNC
        if item.site in self._facts.uses.factories and not self._is_apart(item) and not is_entered:
            return MAKE_ELSEWHERE
        is_place = item.reason != own and item.reason in FIXES
        return FIXES[item.reason] if is_place else self._of_context(item.holder)

    def _of_context(self, function: str, *, is_coroutine: bool = False) -> str:
        """
        Return what to do in a function that cannot await because of what it is, or of the thread it runs in.

        ``is_coroutine`` is for the call of a coroutine function, which is more than what a sync session does as well.
        """
        if function in self._analysis.reach.in_threads:
            fix = of_thread(function, self._facts, must_go=is_coroutine or self._cannot_stay(function))
            if fix is not None:
                return fix
        info = self._symbols.functions.get(function)
        if info is not None and names.CONTEXT_MANAGER in info.decorators:
            return MANAGER
        name = function.rpartition(".")[2]
        return FIXES.get(name) or FIXES.get(self._facts.sync_only.get(function, ""), AWAIT_ELSEWHERE)

    def of_manager(self, site: Site[libcst.CSTNode]) -> str:
        """Return how code enters what only ``async with`` can enter."""
        if self._can_await(site):
            return WRITE_ASYNC
        if site.caller in self._facts.sync_only or site.caller in self._analysis.reach.in_threads:
            return self._of_context(site.caller, is_coroutine=True)
        is_called = getattr(site.owner, "pytest_role", None) is None  # what runs tests and fixtures awaits them
        return f"{WRITE_ASYNC}{IN_COROUTINE}{', and await what calls that' * is_called}"

    def _is_apart(self, item: Blocked) -> bool:
        """Tell whether what a function makes is for itself, or for the thread that it runs in."""
        return item.reason == findings.OF_ITS_OWN or item.holder in self._analysis.reach.in_threads

    def _cannot_stay(self, function: str) -> bool:
        """
        Tell whether another engine is no help to a function in a thread.

        It calls a coroutine of the project or of kwik, and not only methods of a session; or it has an engine of its
        own already, and other code uses what it makes.
        """
        used = {item.target for item in self._analysis.blocked if item.holder == function}
        is_coroutine = self._symbols.manifest.is_coroutine
        return any(
            target in self._symbols.functions
            or is_coroutine(target)
            or names.FACTORY_RESULTS.get(target) == names.ENGINE
            for target in used
        )

    def _of_lambda(self, node: libcst.Lambda) -> str:
        """Return what to do in a lambda: one that a library calls can only be a coroutine if that awaits it."""
        site = self._lambdas.get(node)
        is_callback = site is not None and self._is_given_to_library(node, site)
        return FIXES[contexts.CALLBACK if is_callback else findings.PLACES["lambda"]]

    def _is_given_to_library(self, node: libcst.Lambda, site: Site[libcst.Call]) -> bool:
        name = self._symbols.resolve(site.node.func, site.scope)
        span = self._symbols.span_of(site.module, node)
        given = ValueReference("", site.caller, site.module, span, "argument", node, site.node, site.node)
        if contexts.consumer_of(given, self._symbols) is not None:
            return True
        if name is None or name in names.DEPENDENCY_MARKERS or name.startswith(KWIK):
            return False
        return self._reader.is_outside(name)

    # -- calls that nothing explains ---------------------------------------------------------------------------

    def of_call(self, found: Found) -> str:
        """Return what to do about a call that may give a coroutine."""
        called = found.called
        fixtures, tests = self._facts.fixtures, self._facts.test_modules
        fix = fixtures.fix_of_unproven(called.outer.node, called.site.module, tests) if called.runs is None else None
        if fix is not None:
            return fix
        if called.site.module in self._facts.test_modules and self._facts.passes_sync(called.outer.node):
            # Awaiting it is not enough: it needs another session as well.
            return findings.fix_test(called.site.caller, self._symbols)
        how = self._how(called)
        is_converted = how == self._convert(called.site)
        is_awaited = (is_converted or how == AWAIT) and called.is_written
        # Code that stays sync is left as it is, also when it is ``async def``.
        shows = (is_awaited or self._is_replaced(called)) and called.site.caller not in self._facts.outside
        shows = shows and called.method != DEPENDENCY  # no annotation says what a ``Depends`` has
        if is_converted:
            is_untyped = is_awaited and any(name.startswith("AsyncSession.") for name in found.targets)
            how += (WITH_TYPE if is_untyped else "") + self._of_thread_around(called.site)
        if found.is_known:
            # No annotation says more of ``self``, or of a function that is called by its own name.
            is_late = found.is_already and isinstance(called.func, libcst.Attribute) and not self._is_own(called)
            return f"{how}; or {SHOW}" if is_late and shows else how
        text = f"if it is, {how}"
        if self.protocol_of(called) is not None:
            return f"{text}; {IN_EVERY_CLASS} takes the place of the protocol"
        if self._is_one_of_several(found):
            return f"{text}; {IN_EVERY_CLASS} may be there"
        annotation = self._annotation(found) if shows else None
        return text if annotation is None else f"{text}; or {annotation}, {LATE}"

    def _is_replaced(self, called: Called) -> bool:
        """Tell whether the conversion awaits a function in the place of the thread that calls it, once it is known."""
        started = call_in_thread(called.outer.node, called.outer.scope, self._symbols)
        is_direct = started is not None and started.func is called.func
        return is_direct and called.outer.node in self._code.awaited

    def _how(self, called: Called) -> str:
        """Return how the coroutine of a call can be awaited."""
        site = called.site
        if called.runs is not None:
            can_await = self._can_await(site) or called.runs == "later"
            return OF_RUNS[called.runs] + ("" if can_await else IN_COROUTINE)
        within = [node for node in site.within if isinstance(node, libcst.Lambda | libcst.GeneratorExp)]
        if called.outer.node in self._facts.uses.in_run_sync:
            return FIXES[findings.PLACES["run_sync"]]
        if within and isinstance(within[-1], libcst.Lambda):
            return self._of_lambda(within[-1])
        if within:
            return FIXES[findings.PLACES["generator"]]
        if site.node in self._code.in_annotations:
            return FIXES[findings.PLACES["annotation"]]
        return AWAIT if self._can_await(site) else self._convert(site) or self._in_function(site)

    def _can_await(self, site: Site[libcst.CSTNode]) -> bool:
        """Tell whether the function around some code is a coroutine, now or after the conversion."""
        return self._analysis.can_await(site.owner)

    def _convert(self, site: Site[libcst.CSTNode]) -> str | None:
        """Return how a function becomes one that can await, None when something keeps it, or its family, sync."""
        facts, function = self._facts, site.caller
        family = facts.families.of(function)
        if not isinstance(site.owner, FunctionInfo) or any(own_stay(facts, one, facts.pinned) for one in family):
            return None
        text = CONVERT if function in facts.roots.async_roots else CONVERT_WITH_CALLERS
        return text.format(site.owner.node.name.value)

    def _of_thread_around(self, site: Site[libcst.CSTNode]) -> str:
        """Return what else to do when a decorator of the function that becomes a coroutine calls it in a thread."""
        owner = site.owner
        wrapper = self._facts.uses.decorators.of(owner).in_thread_by if isinstance(owner, FunctionInfo) else None
        if wrapper is None:
            return ""
        is_async = wrapper.node.asynchronous is not None
        return OF_THREAD_AROUND.format(
            wrapper.name, findings.AWAIT_OR_THREAD if is_async else findings.AWAIT_IN_WRAPPER
        )

    def _in_function(self, site: Site[libcst.CSTNode]) -> str:
        """Return what to do in code that stays sync."""
        facts, function = self._facts, site.caller
        place = CallSite(site.module, *astuple(self._symbols.span_of(site.module, site.node)))
        if isinstance(site.node, libcst.Call) and site.owner is None and is_in_main(place, self._symbols):
            return start_in_main(facts, place, [self._symbols.resolve(site.node.func, site.scope) or ""])
        stays = [own_stay(facts, one, facts.pinned) for one in (function, *facts.families.of(function))]
        stay = next(filter(None, stays), None)
        if stay is None or stay.kind == "task":
            return AWAIT_ELSEWHERE
        if stay.kind == "context":
            return self._of_context(stay.function, is_coroutine=True)
        if facts.is_test_code(function):
            return findings.fix_test(function, self._symbols)
        if stay.kind == "external":
            return findings.IN_OWN_THREAD if facts.is_run_of_thread(stay.function) else findings.THROUGH_BRIDGE
        return STAYS_SYNC.format(stay.detail)

    # -- what is not known -------------------------------------------------------------------------------------

    def protocol_of(self, called: Called) -> str | None:
        """Return the protocol that the object of a call is annotated with."""
        cls = self._holder_type(called)
        return cls if cls is not None and self._symbols.is_protocol(cls) else None

    def unknown_in(self, called: Called) -> libcst.BaseExpression:
        """Return what is not known in a call: the object, or the function when its class is known and lacks it."""
        func = called.func
        if not isinstance(func, libcst.Attribute) or self._is_class_known(called):
            return func
        return func.value

    def _holder_type(self, called: Called) -> str | None:
        func = called.func
        return self._symbols.type_of(func.value, called.site.scope) if isinstance(func, libcst.Attribute) else None

    def _is_class_known(self, called: Called) -> bool:
        """Tell whether the object of a method is a class of the project or an object of one, which lacks the method."""
        func = called.func
        if isinstance(func, libcst.Attribute) and self._symbols.reads_class(func.value, called.site.scope):
            return True
        return self._holder_type(called) in self._symbols.classes or self._is_own(called)

    def _is_own(self, called: Called) -> bool:
        """Tell whether a method is one of the object or class that the function around the call is a method of."""
        func, scope = called.func, called.site.scope
        if not isinstance(func, libcst.Attribute):
            return False
        is_super = self._symbols.super_class(func.value, scope) is not None
        return is_super or (isinstance(func.value, libcst.Name) and func.value.value == scope.self_name)

    def _is_one_of_several(self, found: Found) -> bool:
        """Tell whether the object of a call may be one of a known class too, with a method that ``found`` lacks."""
        called, symbols = found.called, self._symbols
        if not isinstance(called.func, libcst.Attribute):
            return False
        things = self._reader.read(called.func.value, called.site.scope)
        methods = {symbols.find_method(thing.name, called.method) for thing in things if thing.name in symbols.classes}
        return not methods <= {None, *found.targets}

    def _annotation(self, found: Found) -> str | None:
        """Return which annotation would show what the object of a call is, None when there is no place for one."""
        called, scope = found.called, found.called.site.scope
        holder = self.unknown_in(called)
        classes = [self._class_of(name) for name in found.targets]
        if holder is called.func or self._code.is_bound(holder) or not any(classes):
            return None
        cls = classes[0] if len(classes) == 1 else None
        text = shown(self._symbols, scope.module, holder)
        if isinstance(holder, libcst.Name):
            _, bindings = self._symbols.possible_bindings(holder.value, scope)
            if not bindings:
                return None
            # A name that is bound twice, once without an annotation, has no type.
            if len(bindings) == 1 and self._takes_annotation(holder.value, bindings[0]):
                return f"annotate `{text}` with its class" + (f", as in `{text}: {cls}`" if cls else "")
        # Not in the body of a class: SQLAlchemy and Pydantic read the annotations there.
        name = holder.attr.value if isinstance(holder, libcst.Attribute) else (cls or "").lower()
        while iskeyword(name) or hasattr(builtins, name) or self._symbols.possible_bindings(name, scope)[1]:
            name = f"a_{name}"
        example = f", as in `{name}: {cls} = {text}`" if cls else ""
        return f"give `{text}` to a variable that is annotated with its class{example}, and use that in the call"

    def _takes_annotation(self, name: str, binding: Binding) -> bool:
        """
        Tell whether a name is a parameter or bound by ``x = ...``; ``x := ...`` and ``x = y = ...`` take none.

        Nor does a name in a function that declares it ``global`` or ``nonlocal``.
        """
        if not isinstance(binding, Assigned) or binding.value is None:
            return isinstance(binding, Assigned | Received)
        if name in binding.scope.redirects:
            return False
        around = self._symbols.index.modules[binding.scope.module].wrapper.resolve(ParentNodeProvider)[binding.value]
        return isinstance(around, libcst.AnnAssign) or (isinstance(around, libcst.Assign) and len(around.targets) == 1)

    def _class_of(self, function: str) -> str | None:
        """Return the name of the class that has a method, None for a function of a module."""
        owner, _, _ = function.rpartition(".")
        if owner == "AsyncSession":
            return "Session"
        info = self._symbols.functions.get(function)
        is_method = info.class_name is not None if info is not None else owner.rpartition(".")[2][:1].isupper()
        return owner.rpartition(".")[2] if is_method else None
