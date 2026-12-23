"""
The edits and findings that a pattern in the source shows, and that no table of the analysis has.

**Listeners.** SQLAlchemy has the events of an async session, engine or connection on the sync one inside it, and raises
for a listener on the async one. Such a listener is put on ``sync_session``, ``sync_engine`` or ``sync_connection``,
where it works as before. One for the end of a transaction is left and reported (``CV072``), because kwik has a function
for what follows a commit. A listener on the class ``Session`` or ``Engine`` fires for the sync objects inside the async
ones too, and one on a ``sessionmaker`` or on a class of the project for the sessions made from it, which stay sync:
they are right as they are. The async classes and session factories have no events, which is a ``CV030``. The analysis
says which targets are async (``Analysis.listener_targets``), and has a ``CV030`` of its own at a listener on what only
some of its callers give an async object, or give another one of its classes.

**Findings** besides these, where the object is async once the project is converted, or certainly sync for ``CV024``:

- ``CV024``: async code makes a sync session by hand, and blocks the event loop with it, or raises on an async engine
  (``sync_sessions``). Each ``with``, or call without one, has an entry; a factory on an async engine has the one for
  all sessions that it gives. Where both sides run the code, the analysis has a ``CV020``, also when the engine is an
  async one already. A call that may get this session or an async one has an entry of the analysis. Tests may block;
- ``CV025``: a call of a method that the async class lacks. ``query`` has a finding of its own;
- ``CV032``: an async context manager that is neither entered where it is made nor, as far as ``flow`` shows, started
  later: a transaction is not begun then, and its methods raise. One that is started, or may be, has an entry too when
  it is ended without ``await``; what ends it has none of its own. What the analysis awaits or reports has none for
  that. But a connection that ``await`` opens where it is made, and a transaction that it begins there, raise in a
  ``with`` that enters them later; and ``closing`` does not await what closes a session;
- ``CV033``: code that asks whether it has a coroutine function, and gets one that becomes one; or, but in tests,
  nothing tells which functions it gets. In a project where nothing is converted, no function becomes one. Also each
  sync class that code asks for, as in ``isinstance(x, Session)``, of an object that may be async, or not
  (``Analysis.class_questions``).

**What is not seen**: a listener on an object that nothing shows to be an async one; and ``with x.begun()`` around a
transaction that a function returns, when nothing shows what ``x`` is, or when another caller enters it with ``async
with``. It raises at the first call.
"""

from __future__ import annotations

from dataclasses import astuple
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.advice import LEAVE_IN_THREAD, of_thread
from kwik_migrate.convert.arguments import run_elsewhere
from kwik_migrate.convert.brackets import primary
from kwik_migrate.convert.callables import CallableReader
from kwik_migrate.convert.findings import _names, shortened
from kwik_migrate.convert.flow import END_OF_CONNECTIONS
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.resolve import CONVERTED_OWNERS, OWNERS, method_of
from kwik_migrate.convert.scopes import ADDING
from kwik_migrate.convert.sites import parts_of
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.transform import Hook
from kwik_migrate.convert.uses import CallSite, any_item

if TYPE_CHECKING:
    from collections.abc import Collection

    from kwik_migrate.convert.callables import Thing
    from kwik_migrate.convert.called import Called
    from kwik_migrate.convert.resolve import Resolved
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import ClassInfo
    from kwik_migrate.convert.transform import ModuleContext

MAX_CODE = 60
"""How long the code of an expression may be to be repeated in a message."""
QUERY = "query"
AFTER_END = "after_transaction_end"
BEGIN_NESTED = "begin_nested"
CONNECT = "connect"
STARTED_BY_AWAIT = names.BEGINS | {CONNECT}

DOES = {
    names.EVENT_LISTEN: "listens for",
    names.EVENT_DECORATOR: "listens for",
    "sqlalchemy.event.remove": "removes a listener for",
    "sqlalchemy.event.contains": "asks for a listener for",
}
EVERY_SESSION = f"the class `{names.SESSION}`, which hears every session, or the `sync_session` of each"
ON_SESSION = (
    f"listen on the class `{names.SESSION}`, whose events fire for the sync session inside every async one, or on the "
    "`sync_session` of each session"
)
ON_ENGINE = f"listen on the class `{names.ENGINE}`, whose events fire for the sync engine inside every async one"
WITHOUT_EVENTS = {
    names.ASYNC_SESSION: ON_SESSION,
    names.ASYNC_SESSIONMAKER: ON_SESSION,
    names.ASYNC_ENGINE: ON_ENGINE,
    names.ASYNC_CONNECTION: ON_ENGINE,
}
"""What to do instead of listening on each of the async classes."""
CALL_AFTER_COMMIT = (
    f"call `{names.AFTER_COMMIT}(session, function, ...)`, without `await`, in the async code that changes the data, "
    "before it commits and not from inside the listener that it replaces; it runs a coroutine function in the event "
    "loop and any other in a thread, so pass plain data and no objects of the session. It takes only a session that "
    "kwik made, as `kwik.database.create_async_session` does: for another one, listen on {}"
)
GOES = (
    f"drop it with the listener that `{names.AFTER_COMMIT}` takes the place of; for a listener that stays, use {{}} as "
    "the target"
)
KEEP = (
    "to keep it, use {} as the target: it works there as before, at the end of each transaction and savepoint. "
    f"`{names.AFTER_COMMIT}` is only for work that follows a commit: it runs nothing after a rollback or a savepoint"
)
"""For ``after_transaction_end``."""

HAS = "`{}` has `{}`, an async context manager"
AWAIT_BARE = "write `await {}`: without it, nothing is begun"
START = (
    "start it with `await`, as in `transaction = await {}`, and await its `commit()` and `rollback()`; or enter the "
    "call itself with `async with`, but not both"
)
ENTER = (
    "enter it with `async with`: it cannot be awaited. To end a transaction by hand, use "
    "`transaction = await {0}.begin()`, with `{0} = {1}`"
)
BEGIN_HERE = "write `await {0}` in the place of the thread, or enter `{0}` itself with `async with`"
ENTER_SCOPE = "enter `async_session_scope(...)`, or `rolled_back_session(...)`, itself with `async with`"
ENTER_RESULT = (
    "enter the result with `async with` where `{0}` is used, and leave `{0}` as it is: nothing is begun before that"
)
START_RESULT = (
    "start the result of `{0}` with `await` where code gets it, before it uses the session, and await its `{1}()`; or "
    "enter it with `async with`, which commits it. Leave `{0}` as it is"
)
ENTER_CONNECTION = (
    "write `async with engine.connect() as connection` in the place where it is made, which closes it: one that is "
    "open already cannot be entered. What `await` opened is closed by hand, with `await connection.close()`"
)
ENTER_BEGUN = (
    "`await` has begun it by then: leave the `with` out, and await its `commit()` or `rollback()`; or take the `await` "
    "from `{}`, and enter the transaction with `async with`"
)
GIVEN_AWAY = "`{}` opens `{}` and gives it to `{}`, where nothing shows that it is an async connection"
AWAIT_USES = (
    "await its methods where they are called, as in `await connection.scalar(...)`, and close it with "
    "`await connection.close()`; what needs a sync connection runs with `await connection.run_sync(...)`"
)
ENTER_CLOSING = "enter `{}` itself with `async with`, which closes it"
AWAIT_END = (
    "write `await {}`: without it, the call does nothing. The transaction has to be started before that, and before "
    "the session is used"
)

RUN_SYNC = "call it on the sync one: `await {}(lambda sync: sync.{}(...))`"
END_IT = "end it with `await {0}.commit()` or `await {0}.rollback()`"
"""For a method that a sync transaction has, and the async one has not."""
MANY_ROWS = "; to change many rows, `execute` takes a statement with a list of values"
OPEN_CONNECTION = "open a connection, and call what it has in the place of `{}`: its methods are coroutines"
MAKE_ASYNC = (
    "make an async session, with `kwik.database.create_async_session` on an async engine, and enter it with "
    f"`async with`; or keep the sync one in a function of its own, and await `{names.RUN_BLOCKING}` with that function"
)
MAKE_ON_ASYNC = (
    "make it with `kwik.database.create_async_session`, and convert again, which enters it with `async with` and "
    "awaits its methods"
)
"""For a sync session on an async engine, which works in no thread."""
MAKE_FACTORY = (
    "make it with `kwik.database.create_async_session_factory`, and convert again, which enters its sessions with "
    "`async with` and awaits their methods"
)
CHECK_BRANCH = "check that the code for coroutine functions awaits it, and does all that the code for the others does"
UNTOLD = (
    "nothing tells which functions arrive there: for one that becomes a coroutine function, other code runs than before"
)
FIND_ASKED = f"look at what is given there, and for each function that becomes a coroutine one {CHECK_BRANCH}"
ASKS_FOR_CLASS = "`{}` asks for the class `{}` of an object that may be an `{}`: other code runs then"
ASK_FOR_ASYNC = "ask for `{}` as well, or for it alone when the object is always async"


class SpecialRewrites(Hook):
    """Listeners on async objects, and the findings of this module."""

    def __init__(self, context: ModuleContext) -> None:
        """Start without any finding."""
        super().__init__(context)
        analysis = context.analysis
        self._symbols, self._analysis, self._facts = context.symbols, analysis, analysis.facts
        self._code = analysis.facts.graph.code
        self._transactions = analysis.transactions
        self._flow = self._transactions.flow
        self._makers = analysis.held_managers.makers
        self._held: dict[libcst.Call, tuple[FunctionInfo | ClassInfo | None, str]] = {}
        """The async context managers that no ``with`` enters where they are made, each with the code and what to do."""
        self._started: dict[libcst.Call, tuple[FunctionInfo | ClassInfo | None, str]] = {}
        """What ``await`` starts, each with the code and what to do when a ``with`` enters it later."""
        self._reported: set[libcst.CSTNode] = set()
        """The places of sync sessions that have their entry."""
        self._questions: dict[libcst.CSTNode, list[tuple[str, libcst.Call, set[str]]]] = {}
        """By what depends on them, the questions for coroutine functions: who asks, and those that it gets."""
        questions = analysis.class_questions.items()
        self._classes = {site: cls for site, cls in questions if site.module == context.module.name}
        """The sync classes that this module asks for, of objects that may be async."""

    # -- where the code is -------------------------------------------------------------------------------------

    @property
    def _caller(self) -> str:
        return self.context.scope.name

    @property
    def _stays(self) -> bool:
        """Tell whether the code keeps the sync objects it has."""
        return self._analysis.stays(self.context.owner, self.context.module.name)

    def _at(self, module: str, node: libcst.CSTNode) -> CallSite:
        return CallSite(module, *astuple(self._symbols.span_of(module, node)))

    def _async_owner(self, call: libcst.Call) -> Resolved | None:
        return self._analysis.async_method(call, self.context.owner, self.context.scope)

    def _async_class(self, node: libcst.BaseExpression) -> str | None:
        return self._analysis.async_class(node, self.context.owner, self.context.scope)

    def _is_async_factory(self, node: libcst.BaseExpression) -> bool:
        return self._analysis.is_async_factory(node, self.context.owner, self.context.scope)

    def _shown(self, node: libcst.BaseExpression) -> str:
        """Return the code of an expression, or its end when it is long."""
        text = self.context.module.wrapper.module.code_for_node(node.with_changes(lpar=[], rpar=[]))
        if "\n" not in text and len(text) <= MAX_CODE:
            return text
        match node:
            case libcst.Call(func=func):
                return f"{self._shown(func)}(...)"
            case libcst.Attribute(attr=attr):
                return f"(...).{attr.value}"
        return "(...)"

    # -- calls -------------------------------------------------------------------------------------------------

    def leave_Call(self, original: libcst.Call, updated: libcst.BaseExpression) -> libcst.BaseExpression:
        """Put a listener on the sync object, and look for what is reported."""
        if isinstance(updated, libcst.Await) or isinstance(self.context.parents[-1], libcst.Await):
            self._note_started(original)
        if original in self._makers:
            self._hold(original, updated.expression if isinstance(updated, libcst.Await) else updated)
        if not isinstance(updated, libcst.Call):
            return updated  # what is awaited now is right, but for what ends it
        name = self._symbols.resolve(without_subscript(original.func), self.context.scope) or ""
        if name in names.LISTENER_FUNCTIONS:
            return self._listened(original, updated, name)
        if name in names.ASKS_FOR_COROUTINE:
            self._note_question(original)
        if original not in self._makers:
            self._note_missing(original, updated)
        self._note_in_thread(original)
        self._note_closing(original, updated, name)
        self._note_sync_session(original)
        return updated

    # -- listeners ---------------------------------------------------------------------------------------------

    def _listened(self, original: libcst.Call, updated: libcst.Call, function: str) -> libcst.Call:
        """Return the call of a function for listeners with the sync object as its target."""
        target, listeners = argument(original, 0, "target"), self._analysis.listeners
        if target is None:
            return updated
        owner, scope = self.context.owner, self.context.scope
        cls = listeners.class_of(target, scope)
        args = [*updated.args]
        if cls is not None:
            place = next(place for place, arg in enumerate(original.args) if arg.value is target)
            member = _member(args[place].value, names.SYNC_MEMBERS[cls])
            args[place] = args[place].with_changes(value=member)
        if ends := listeners.ends(original, owner, scope):
            is_added = DOES[function] == DOES[names.EVENT_LISTEN]
            fix = KEEP if AFTER_END in ends else CALL_AFTER_COMMIT if is_added else GOES
            fix = fix.format(EVERY_SESSION if cls is None else f"`{self._shown(member)}`")
            self._report_target("CV072", original, target, f"{DOES[function]} {_names(sorted(ends))}", fix)
            return updated
        # What gets an async object from some of its callers has a finding of the analysis at this place.
        is_reported = self.context.at(original) in self._analysis.reported
        if cls is None and not is_reported and (fix := self._without_events(target)) is not None:
            listed = _names(sorted(listeners.events_of(original, scope))) or "an event"
            self._report_target("CV030", original, target, f"{DOES[function]} {listed}", fix)
        return updated.with_changes(args=args)

    def _report_target(self, code: str, call: libcst.Call, target: libcst.BaseExpression, does: str, fix: str) -> None:
        shown = self._shown(target)
        text = f"`{self._caller}` {does} on `{shown}`, which is async and has no events: SQLAlchemy raises"
        self.context.report(code, call, text, fix)

    def _without_events(self, target: libcst.BaseExpression) -> str | None:
        """Return where to listen in the place of a target that has no events and no sync object with them."""
        if self._is_async_factory(target):
            return ON_SESSION
        match target:
            case libcst.Attribute(value=session, attr=libcst.Name(value="bind")):
                if self._async_class(session) == "AsyncSession":
                    return f"listen on `{self._shown(session)}.get_bind()`, which gives the sync engine or connection"
        cls = self._symbols.resolve(target, self.context.scope) or ""
        return next((fix for base, fix in WITHOUT_EVENTS.items() if self._symbols.is_subclass(cls, base)), None)

    # -- methods and context managers --------------------------------------------------------------------------

    def _note_missing(self, call: libcst.Call, updated: libcst.Call) -> None:
        """Report a method that the async class lacks."""
        func, found = call.func, self._async_owner(call) or self._analysis.missing.get(call)
        if found is None or found.kind != "session_unknown" or found.target in {QUERY, *names.STARTS}:
            return
        self._report_unknown(call, func, libcst.ensure_type(updated.func, libcst.Attribute).value, found)

    def _report_unknown(
        self, call: libcst.Call, func: libcst.BaseExpression, receiver: libcst.BaseExpression, found: Resolved
    ) -> None:
        """Report a method that the async class lacks, with its object as ``receiver`` once it is converted."""
        message = f"`{self._caller}` calls `{self._shown(func)}`, and `{found.owner}` has no such method"
        fix = RUN_SYNC.format(self._shown(_member(receiver, names.RUN_SYNC)), found.target)
        fix += MANY_ROWS if found.target.startswith("bulk_") else ""
        if found.owner in names.TRANSACTION_METHODS:
            fix = END_IT.format(self._shown(primary(receiver)))
        is_engine = found.owner == "AsyncEngine"
        self.context.report("CV025", call, message, OPEN_CONNECTION.format(found.target) if is_engine else fix)

    def _note_in_thread(self, call: libcst.Call) -> None:
        """Report a method that a thread calls, which the async class lacks or which begins nothing there."""
        run = run_elsewhere(call, lambda node: self._symbols.resolve(node, self.context.scope))
        found = None if run is None else self._async_owner(run)
        if run is None or found is None or not isinstance(run.func, libcst.Attribute):
            return
        known = method_of(found.owner or "", found.target, self.context.manifest)
        if found.kind == "session_unknown" and found.target not in names.STARTS:
            self._report_unknown(call, run.func, run.func.value, found)
        elif known is not None and known.context_manager and not known.awaitable:
            message = f"{HAS.format(self._caller, self._shown(run))}, and a thread that calls it begins nothing"
            is_engine = found.owner == "AsyncEngine"
            opened = f"await {self._shown(libcst.Call(_member(run.func.value, CONNECT)))}"
            fix = ENTER.format("connection", opened) if is_engine else BEGIN_HERE.format(self._shown(run))
            self.context.report("CV032", call, message, self._in_coroutine(self.context.owner, fix))

    def _note_started(self, call: libcst.Call) -> None:
        """Note a transaction that ``await`` begins, or a connection that it opens: no ``with`` can enter it then."""
        match call.func:
            case libcst.Attribute(attr=libcst.Name(value=name)) if name in STARTED_BY_AWAIT:
                found = self._async_owner(call)
                if found is not None:
                    fix = ENTER_CONNECTION if name == CONNECT else ENTER_BEGUN.format(self._shown(call))
                    self._started[call] = self.context.owner, fix

    def _note_closing(self, call: libcst.Call, updated: libcst.Call, name: str) -> None:
        """Report a context manager that closes an async object without awaiting it."""
        is_told = bool(call.args) and self.context.at(call.args[0].value) in self._analysis.reported
        if is_told:
            return  # what makes the object cannot stand there: the function has to change first
        if name == names.CLOSING and call.args and (cls := self._async_class(call.args[0].value)) is not None:
            message = f"`{self._caller}` has `{self._shown(call)}`, which does not await what closes an async object"
            fix = ENTER_CLOSING.format(self._shown(updated.args[0].value))
            self.context.report("CV032", call, message, ENTER_CONNECTION if cls == "AsyncConnection" else fix)

    def _hold(self, call: libcst.Call, updated: libcst.Call) -> None:
        """Note an async context manager that no ``with`` enters where it is made, with what to do in its place."""
        is_bare = isinstance(self.context.parents[-1], libcst.Expr)
        match self._makers[call], updated.func:
            case "factory", libcst.Attribute(value=receiver):
                fix = ENTER.format("session", self._shown(libcst.Call(primary(receiver))))
            case "engine", libcst.Attribute(value=receiver):
                fix = ENTER.format("connection", f"await {self._shown(libcst.Call(_member(receiver, CONNECT)))}")
            case "scope", _:
                fix = ENTER_SCOPE
            case "open", _:
                fix = ENTER_CONNECTION
            case _:
                fix = (AWAIT_BARE if is_bare else START).format(self._shown(updated))
        self._held[call] = self.context.owner, fix

    def _report_held(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None, fix: str) -> None:
        """Report an async context manager that is not started, or may not be, or that is ended without ``await``."""
        found, caller = self._transactions, self.context.module.name if owner is None else owner.name
        ended = found.ended.get(call)
        if self._analysis.held_managers.is_left(call):
            if self._facts.uses.managers.get(call) == "started":
                return
            why = "does not enter it with `async with`"
            if call in self._entered_with(call)[1:]:
                return
        elif found.ends_in_vain(call):
            holder = "" if ended.owner is owner else f"`{ended.caller}` "
            why = f"{holder}calls `{self._shown(ended.node)}` without `await`"
            if self._analysis.settles(ended):
                holder = "" if ended.owner is owner else f"`{ended.caller}` calls "
                why = f"nothing in sight starts it before {holder}`{self._shown(ended.node)}`"
        else:
            self._report_given_on(call, owner, fix)
            return
        method = names.PLAIN_ENTER if ended is None else ended.node.func.attr.value
        if (ended is None or ended.owner is not owner) and self._is_returned(call, owner):
            fix = (ENTER_RESULT if method == names.PLAIN_ENTER else START_RESULT).format(
                caller.rpartition(".")[2], method
            )
        elif method == END_OF_CONNECTIONS and call in found.started and self._makers[call] == "session":
            fix = self._in_coroutine(ended.owner, END_IT.format(self._shown(primary(ended.node.func.value))))
        elif method != names.PLAIN_ENTER and call in found.started:
            fix = self._in_coroutine(ended.owner, AWAIT_END.format(self._shown(ended.node)))
        else:
            fix = self._in_coroutine(owner, fix)
        self.context.report("CV032", call, f"{HAS.format(caller, self._shown(call))}, and {why}", fix)

    def _report_given_on(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None, fix: str) -> None:
        """
        Report a transaction that only calls put out of sight, in code that is sync in the source.

        What gets it there got one that has begun. An ``async def`` may leave that to the function on purpose.
        """
        places = [node for node, _ in self._lost_at(call)]
        is_old = isinstance(owner, FunctionInfo) and not owner.is_async
        if is_old and places and all(isinstance(place, libcst.Call) for place in places):
            has = HAS.format(owner.name, self._shown(call))
            message = f"{has}, and gives it to `{shortened(places[0])}`, where nothing shows that it is begun"
            self.context.report("CV032", call, message, self._in_coroutine(owner, fix))

    def _entered_with(self, call: libcst.Call) -> list[libcst.BaseExpression]:
        """Return the transactions of which a ``with`` enters one, such as ``call``: one ``async with`` mends them."""
        found = self._transactions
        item, _ = found.entered.get(call, (call, None))
        held = [part for part in parts_of(item) if self._makers.get(part, "scope") != "scope"]
        return [part for part in held if self._analysis.held_managers.is_left(part)]

    def _report_started(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None, fix: str) -> None:
        """Report what ``await`` starts where it is made, when a ``with`` enters it, or when it goes out of sight."""
        node, scope = self._transactions.entered.get(call, (call, None))
        caller = self.context.module.name if owner is None else owner.name
        if scope is None:
            if (place := self._out_of_sight(call)) is not None:
                message = GIVEN_AWAY.format(caller, self._shown(call), shortened(place))
                self.context.report("CV032", call, message, AWAIT_USES)
            return
        is_another = call.func.attr.value == BEGIN_NESTED and node in self._code.awaited
        if is_another or self._at(scope.module, node) in self._analysis.reported:
            return
        holder = "" if scope.name == caller else f"`{scope.name}` "
        message = f"{HAS.format(caller, self._shown(call))}, and {holder}enters it after `await` has started it"
        self.context.report("CV032", call, message, fix)

    def _lost_at(self, call: libcst.Call) -> list[tuple[libcst.CSTNode, Scope]]:
        """Return the places, in their order, where it is no longer known what is done with what a call gives."""
        if self._facts.uses.managers.get(call) != "lost":
            return []
        site = next(site for site in self._code.calls if site.node is call)
        fates = [fate for fate in self._facts.uses.held.fates(site, is_manager=True) if fate.kind == "lost"]
        fates.sort(key=lambda fate: self._at(fate.scope.module, fate.node))
        return [(fate.node, fate.scope) for fate in fates]

    @cached_property
    def _called_on(self) -> list[Called]:
        """The calls of methods of objects that are not known, each of which has an entry."""
        found = [one.called for one in self._analysis.unresolved.found]
        return [called for called in found if isinstance(called.func, libcst.Attribute)]

    def _out_of_sight(self, call: libcst.Call) -> libcst.CSTNode | None:
        """Return what gets a connection that ``await`` opens, when nothing shows there what is called on it."""
        for node, scope in self._lost_at(call):
            is_place, place = isinstance(node, libcst.Attribute | libcst.Subscript | libcst.Call), node
            func = getattr(node, "func", None)
            if isinstance(func, libcst.Attribute) and func.attr.value in ADDING:
                place = any_item(func.value)
            is_told = any(called.func.value.deep_equals(place) for called in self._called_on)
            if is_place and not is_told and self._symbols.origins.value(place, scope).kind is None:
                is_closing = isinstance(node, libcst.Call) and self._symbols.resolve(node.func, scope) == names.CLOSING
                return None if is_closing else node  # that has an entry of its own
        return None

    def _is_returned(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None) -> bool:
        """Tell whether a function returns what a call in it gives; ``__enter__`` is not one that code calls by name."""
        if not isinstance(owner, FunctionInfo) or owner.node.name.value.startswith("__"):
            return False
        returned = self._symbols.raw_functions[owner.scope].returned
        return any(node is call for node, _ in self._flow.behind(*((value, owner.scope) for value in returned)))

    def _in_coroutine(self, owner: FunctionInfo | ClassInfo | None, fix: str) -> str:
        """Return what to do in code, which has to be in an ``async def`` for it."""
        return fix if self._analysis.can_await(owner) else f"in an `async def`, {fix}"

    def leave_Module(self, original: libcst.Module, updated: libcst.Module) -> libcst.Module:  # noqa: ARG002
        """Report what only the whole module shows."""
        for call, (owner, fix) in self._started.items():
            self._report_started(call, owner, fix)
        for call, (owner, fix) in self._held.items():
            self._report_held(call, owner, fix)
        for questions in self._questions.values():
            caller, call, _ = next((one for one in questions if one[2]), questions[0])
            functions = sorted(set().union(*(one[2] for one in questions)))
            verb = "become coroutine functions" if len(functions) > 1 else "becomes a coroutine function"
            text = f"{_names(functions)} {verb}: other code runs than before" if functions else UNTOLD
            message = f"`{caller}` asks `{self._shown(call)}`, and {text}"
            self.context.report("CV033", call, message, CHECK_BRANCH if functions else FIND_ASKED)
        return updated

    # -- sync sessions -----------------------------------------------------------------------------------------

    def _note_sync_session(self, call: libcst.Call) -> None:
        """Report a sync session that code in the event loop makes, once for each block."""
        made, parents = self._analysis.sync_sessions.get(call), self.context.parents
        block = parents[-2] if isinstance(parents[-1], libcst.WithItem) else call
        if made is None or block in self._reported:
            return
        self._reported.add(block)
        caller, shown = self._caller, self._shown(call)
        if made.is_factory:
            message = (
                f"`{caller}` makes a factory of sync sessions with `{shown}` on an async engine, and what it gives "
            )
            fix = self._in_threads(made.users) or MAKE_FACTORY
            self.context.report("CV024", block, f"{message}{_names(made.users)} raises when it is used", fix)
        else:
            does = " on an async engine, and raises" if made.has_async_engine else ", and blocks the event loop"
            message = f"`{caller}` makes a sync session with `{shown}`{does} when it uses it"
            fix = (self._in_threads([caller]) or MAKE_ON_ASYNC) if made.has_async_engine else MAKE_ASYNC
            self.context.report("CV024", block, message, fix)

    def _in_threads(self, users: Collection[str]) -> str | None:
        """Return what to do about a session on an async engine that only threads use: no conversion enters it there."""
        if not self._analysis.reach.in_threads.issuperset(users):
            return None
        first, *others = sorted(set(users))
        return LEAVE_IN_THREAD if others else of_thread(first, self._facts, must_go=False)

    # -- questions for coroutine functions ---------------------------------------------------------------------

    def _note_question(self, call: libcst.Call) -> None:
        """Note the functions that become coroutines among those a question is about, or that they are not known."""
        if not self._analysis.to_async:
            return
        asked = argument(call, 0, "obj", "func")
        reader = CallableReader(self._symbols, self._code, self._facts.graph.callers)
        things = [] if asked is None else reader.read(asked, self.context.scope)
        functions = {thing.name for thing in things if self._becomes_coroutine(thing)}
        is_open = any(
            thing.kind in {"unknown", "made"} or (thing.kind == "instance" and self._symbols.is_protocol(thing.name))
            for thing in things
        )
        if functions or (is_open and self.context.module.name not in self._facts.test_modules):
            branches = (libcst.BaseStatement, libcst.IfExp)
            branch = next(node for node in reversed(self.context.parents) if isinstance(node, branches))
            self._questions.setdefault(branch, []).append((self._caller, call, functions))

    def visit_Name(self, node: libcst.Name) -> None:
        """Report a sync class that code asks for."""
        self._note_class(node)

    def visit_Attribute(self, node: libcst.Attribute) -> None:
        """Report the same, by a longer name."""
        self._note_class(node)

    def _note_class(self, node: libcst.BaseExpression) -> None:
        cls = self._classes.get(self.context.at(node)) if self._classes else None
        if cls is not None:
            sync, async_ = (name.rpartition(".")[2] for name in (cls, names.ASYNC_CLASSES[cls]))
            message = ASKS_FOR_CLASS.format(self._caller, sync, async_)
            self.context.report("CV033", node, message, ASK_FOR_ASYNC.format(async_))

    def _becomes_coroutine(self, thing: Thing) -> bool:
        """Tell whether a function is converted, or is one of kwik or of a session that is a coroutine in 2.0."""
        if thing.kind != "outside":
            return thing.name in self._analysis.to_async
        manifest, (cls, _, method) = self.context.manifest, thing.name.rpartition(".")
        known = method_of(CONVERTED_OWNERS.get(cls) or OWNERS.get(cls, ""), method, manifest)
        return manifest.is_coroutine(thing.name) or (known is not None and known.awaitable and not self._stays)


def _member(node: libcst.BaseExpression, name: str) -> libcst.Attribute:
    return libcst.Attribute(primary(node), libcst.Name(name))
