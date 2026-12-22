"""
The edits and findings that a pattern in the source shows, and that no table of the analysis has.

**Listeners.** SQLAlchemy has the events of an async session, engine or connection on the sync one inside it, and raises
for a listener on the async one. Such a listener is put on ``sync_session``, ``sync_engine`` or ``sync_connection``,
where it works as before. One for the end of a transaction is left and reported (``CV072``), because kwik has a function
for what follows a commit. A listener on the class ``Session`` or ``Engine`` fires for the sync objects inside the async
ones too, and one on a ``sessionmaker`` or on a class of the project for the sessions made from it, which stay sync:
they are right as they are. The async classes and session factories have no events, which is a ``CV030``.

**Findings** besides these, where the object is async once the project is converted, or certainly sync for ``CV024``:

- ``CV024``: async code makes a sync session by hand, and blocks the event loop with it, or raises on an async engine.
  Each ``with``, or call without one, has an entry, unless the analysis has one where the engine is given, or for a call
  that may get this session or an async one. Threads and tests may block;
- ``CV025``: a call of a method that the async class lacks. ``query`` has a finding of its own;
- ``CV032``: an async context manager that is neither entered where it is made nor, as far as ``flow`` shows, started
  later: a transaction is not begun then, and its methods raise. One that is started, or may be, has an entry too when
  it is ended without ``await``, or when a call of the function that returns it does not start it. What the analysis
  awaits or reports has none for that. But a connection that ``await`` opens where it is made, and a transaction that it
  begins there, raise in a ``with`` that enters them later; and ``closing`` does not await what closes a session;
- ``CV033``: code that asks whether it has a coroutine function, and gets one that becomes one; or, but in tests,
  nothing tells which functions it gets. In a project where nothing is converted, no function becomes one.

**What is not seen**: a listener on an object that nothing shows to be an async one, such as the parameter of a helper.
"""

from __future__ import annotations

from dataclasses import astuple
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import CallableReader
from kwik_migrate.convert.findings import _names
from kwik_migrate.convert.flow import END_OF_CONNECTIONS, PLAIN_ENTER, STARTS
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.resolve import CONVERTED_OWNERS, OWNERS, Resolved, method_of, resolve_call
from kwik_migrate.convert.sites import parts_of
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.sync_sessions import BEGIN
from kwik_migrate.convert.transform import CLOSE, OPEN, PRIMARIES, Hook
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from kwik_migrate.convert.callables import Thing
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
MAKE_ON_ASYNC = "make an async session, with `kwik.database.create_async_session`, and enter it with `async with`"
"""For a sync session on an async engine, which works in no thread."""
CHECK_BRANCH = "check that the code for coroutine functions awaits it, and does all that the code for the others does"
UNTOLD = (
    "nothing tells which functions arrive there: for one that becomes a coroutine function, other code runs than before"
)
FIND_ASKED = f"look at what is given there, and for each function that becomes a coroutine one {CHECK_BRANCH}"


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
        self._held: dict[libcst.Call, tuple[FunctionInfo | ClassInfo | None, str]] = {}
        """The async context managers that no ``with`` enters where they are made, each with the code and what to do."""
        self._of_sessions: set[libcst.Call] = set()
        """Those of them that are a transaction of a session."""
        self._used: set[str] = set()
        """The functions with an entry for a call of them: each has one."""
        self._started: dict[libcst.Call, tuple[FunctionInfo | ClassInfo | None, str]] = {}
        """What ``await`` starts, each with the code and what to do when a ``with`` enters it later."""
        self._reported: set[libcst.CSTNode] = set()
        """The places of sync sessions that have their entry."""
        self._questions: dict[libcst.CSTNode, list[tuple[str, libcst.Call, set[str]]]] = {}
        """By what depends on them, the questions for coroutine functions: who asks, and those that it gets."""

    # -- where the code is -------------------------------------------------------------------------------------

    @property
    def _caller(self) -> str:
        return self.context.scope.name

    @property
    def _stays(self) -> bool:
        """Tell whether the code keeps the sync objects it has."""
        return self._analysis.stays(self.context.owner, self.context.module.name)

    def _async_owner(self, call: libcst.Call) -> Resolved | None:
        """Return the method that is called when it is one of an async session, engine or connection."""
        module, owner, manifest = self.context.module.name, self.context.owner, self.context.manifest
        if self._stays or not isinstance(call.func, libcst.Attribute) or self._code.is_bound(call.func):
            return None
        found = resolve_call(call, module=module, function=owner, symbols=self._symbols, manifest=manifest)
        if not isinstance(found, Resolved) or found.owner is None:
            return None
        needs = {CallSite(item.module, *astuple(item.span)) for item in found.conditions}
        return found if self._analysis.is_async(call.func.value, needs, self.context.scope) else None

    def _async_class(self, node: libcst.BaseExpression) -> str | None:
        """Return which of these three classes an object is of, by the rules for a call of a method they all have."""
        found = self._async_owner(libcst.Call(libcst.Attribute(node, libcst.Name(BEGIN))))
        return None if found is None else found.owner

    def _is_async_factory(self, node: libcst.BaseExpression) -> bool:
        """Tell whether an object is a session factory that is async once the project is converted."""
        scope = self.context.scope
        is_factory = self._symbols.origins.value(node, scope).kind == names.SESSIONMAKER
        return is_factory and not self._stays and self._analysis.is_async_value(node, scope)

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
        if not isinstance(updated, libcst.Call):
            return updated  # what is awaited now is right
        name = self._symbols.resolve(without_subscript(original.func), self.context.scope) or ""
        if name in names.LISTENER_FUNCTIONS:
            return self._listened(original, updated, name)
        if name in names.ASKS_FOR_COROUTINE:
            self._note_question(original)
        self._note_method(original, updated)
        self._note_scope(original, updated, name)
        self._note_sync_session(original)
        return updated

    # -- listeners ---------------------------------------------------------------------------------------------

    def _listened(self, original: libcst.Call, updated: libcst.Call, function: str) -> libcst.Call:
        """Return the call of a function for listeners with the sync object as its target."""
        target, named = argument(original, 0, "target"), argument(original, 1, "identifier")
        if target is None:
            return updated
        behind = [] if named is None else self._flow.behind((named, self.context.scope))
        events = {str(node.evaluated_value) for node, _ in behind if isinstance(node, libcst.SimpleString)}
        cls, is_factory = self._listened_class(target), self._is_async_factory(target)
        args = [*updated.args]
        if cls is not None:
            place = next(place for place, arg in enumerate(original.args) if arg.value is target)
            member = _member(args[place].value, names.SYNC_MEMBERS[cls])
            args[place] = args[place].with_changes(value=member)
        ends = events & names.AFTER_COMMIT_EVENTS
        if ends and (is_factory or cls == "AsyncSession"):
            is_added = DOES[function] == DOES[names.EVENT_LISTEN]
            fix = KEEP if AFTER_END in ends else CALL_AFTER_COMMIT if is_added else GOES
            fix = fix.format("the `sync_session` of each session" if is_factory else f"`{self._shown(member)}`")
            self._report_target("CV072", original, target, f"{DOES[function]} {_names(sorted(ends))}", fix)
            return updated
        if cls is None and (fix := self._without_events(target)) is not None:
            listed = _names(sorted(events)) or "an event"
            self._report_target("CV030", original, target, f"{DOES[function]} {listed}", fix)
        return updated.with_changes(args=args)

    def _listened_class(self, target: libcst.BaseExpression) -> str | None:
        """Return which async class the target of a listener is of: only here it is decided what gets a sync member."""
        return self._async_class(target)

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

    def _note_method(self, call: libcst.Call, updated: libcst.Call) -> None:
        """Note a method that the async class lacks, or one that gives a transaction."""
        func = call.func
        if not isinstance(func, libcst.Attribute) or not isinstance(updated.func, libcst.Attribute):
            return
        receiver = updated.func.value
        if func.attr.value == BEGIN and self._is_async_factory(func.value):
            self._hold(call, ENTER.format("session", self._shown(libcst.Call(_primary(receiver)))))
            return
        found = self._async_owner(call)
        if found is None:
            return
        known = method_of(found.owner or "", found.target, self.context.manifest)
        is_engine = found.owner == "AsyncEngine"
        if known is not None and known.context_manager and not known.awaitable:
            is_bare = isinstance(self.context.parents[-1], libcst.Expr)
            fix = (AWAIT_BARE if is_bare else START).format(self._shown(updated))
            opened = f"await {self._shown(libcst.Call(_member(receiver, CONNECT)))}"
            self._hold(call, ENTER.format("connection", opened) if is_engine else fix)
            if found.owner == "AsyncSession":
                self._of_sessions.add(call)
        elif found.kind == "session_unknown" and found.target not in {QUERY, *STARTS}:
            message = f"`{self._caller}` calls `{self._shown(func)}`, and `{found.owner}` has no such method"
            fix = RUN_SYNC.format(self._shown(_member(receiver, names.RUN_SYNC)), found.target)
            fix += MANY_ROWS if found.target.startswith("bulk_") else ""
            if found.owner in names.TRANSACTION_METHODS:
                fix = END_IT.format(self._shown(_primary(receiver)))
            self.context.report("CV025", call, message, OPEN_CONNECTION.format(found.target) if is_engine else fix)

    def _note_started(self, call: libcst.Call) -> None:
        """Note a transaction that ``await`` begins, or a connection that it opens: no ``with`` can enter it then."""
        match call.func:
            case libcst.Attribute(attr=libcst.Name(value=name)) if name in STARTED_BY_AWAIT:
                found = self._async_owner(call)
                if found is not None:
                    fix = ENTER_CONNECTION if name == CONNECT else ENTER_BEGUN.format(self._shown(call))
                    self._started[call] = self.context.owner, fix

    def _note_scope(self, call: libcst.Call, updated: libcst.Call, name: str) -> None:
        """Note a context manager of kwik that gives an async session, and one that closes an async object."""
        given = argument(call, 0, "session", "engine") if name in names.SESSION_CONTEXTS else None
        if given is not None and self._async_class(given) is not None:
            self._hold(call, ENTER_SCOPE)
        if name == names.CLOSING and call.args and (cls := self._async_class(call.args[0].value)) is not None:
            message = f"`{self._caller}` has `{self._shown(call)}`, which does not await what closes an async object"
            fix = ENTER_CLOSING.format(self._shown(updated.args[0].value))
            self.context.report("CV032", call, message, ENTER_CONNECTION if cls == "AsyncConnection" else fix)

    def _hold(self, call: libcst.Call, fix: str) -> None:
        """Note an async context manager that no ``with`` enters where it is made: other code may do it."""
        is_reported = self.context.at(call) in self._analysis.reported
        if not isinstance(self.context.parents[-1], libcst.WithItem) and not is_reported:
            self._held[call] = self.context.owner, fix

    def _report_held(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None, fix: str) -> None:
        """Report an async context manager that is not started, or may not be, or that is ended without ``await``."""
        found, caller = self._transactions, self.context.module.name if owner is None else owner.name
        used = found.called.get(call)
        ended = found.ended.get(call) or (None if used is None else found.ended.get(used.node))
        if found.is_left(call):
            why = "does not enter it with `async with`"
            if call in self._entered_with(call)[1:]:
                return
        elif found.ends_in_vain(call):
            holder = "" if ended.owner is owner else f"`{ended.caller}` "
            why = f"{holder}calls `{self._shown(ended.node)}` without `await`"
            if self._analysis.settles(ended):
                holder = "" if ended.owner is owner else f"`{ended.caller}` calls "
                why = f"nothing in sight starts it before {holder}`{self._shown(ended.node)}`"
        elif used is not None and caller not in self._used:
            self._used.add(caller)
            why = f"`{used.caller}` calls `{self._shown(used.node)}` and does not enter the result with `async with`"
        else:
            return
        method = PLAIN_ENTER if ended is None else ended.node.func.attr.value
        if (ended is None or ended.owner is not owner) and self._is_returned(call, owner):
            fix = (ENTER_RESULT if method == PLAIN_ENTER else START_RESULT).format(caller.rpartition(".")[2], method)
        elif method == END_OF_CONNECTIONS and call in found.started and call in self._of_sessions:
            fix = self._in_coroutine(ended.owner, END_IT.format(self._shown(_primary(ended.node.func.value))))
        elif method != PLAIN_ENTER and call in found.started:
            fix = self._in_coroutine(ended.owner, AWAIT_END.format(self._shown(ended.node)))
        else:
            fix = self._in_coroutine(owner, fix)
        self.context.report("CV032", call, f"{HAS.format(caller, self._shown(call))}, and {why}", fix)

    def _entered_with(self, call: libcst.Call) -> list[libcst.BaseExpression]:
        """Return the transactions of which a ``with`` enters one, such as ``call``: one ``async with`` mends them."""
        found = self._transactions
        item, _ = found.entered.get(call, (call, None))
        held = [part for part in parts_of(item) if part in self._held and self._held[part][1] != ENTER_SCOPE]
        return [part for part in held if found.is_left(part)]

    def _report_started(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None, fix: str) -> None:
        """Report what ``await`` starts where it is made, when a ``with`` enters it."""
        node, scope = self._transactions.entered.get(call, (call, None))
        is_another = call.func.attr.value == BEGIN_NESTED and node in self._code.awaited
        if scope is None or is_another:
            return
        caller = self.context.module.name if owner is None else owner.name
        holder = "" if scope.name == caller else f"`{scope.name}` "
        message = f"{HAS.format(caller, self._shown(call))}, and {holder}enters it after `await` has started it"
        self.context.report("CV032", call, message, fix)

    def _is_returned(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None) -> bool:
        """Tell whether a function returns what a call in it gives; ``__enter__`` is not one that code calls by name."""
        if not isinstance(owner, FunctionInfo) or owner.node.name.value.startswith("__"):
            return False
        returned = self._symbols.raw_functions[owner.scope].returned
        return any(node is call for node, _ in self._flow.behind(*((value, owner.scope) for value in returned)))

    def _in_coroutine(self, owner: FunctionInfo | ClassInfo | None, fix: str) -> str:
        """Return what to do in code, which has to be in an ``async def`` for it."""
        is_function = isinstance(owner, FunctionInfo)
        is_coroutine = is_function and (owner.is_async or owner.name in self._analysis.to_async)
        return fix if is_coroutine else f"in an `async def`, {fix}"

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
        on_async, parents = self._analysis.sync_sessions.get(call), self.context.parents
        block = parents[-2] if isinstance(parents[-1], libcst.WithItem) else call
        if on_async is None or block in self._reported:
            return
        self._reported.add(block)
        does = " on an async engine, and raises" if on_async else ", and blocks the event loop"
        message = f"`{self._caller}` makes a sync session with `{self._shown(call)}`{does} when it uses it"
        self.context.report("CV024", block, message, MAKE_ON_ASYNC if on_async else MAKE_ASYNC)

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

    def _becomes_coroutine(self, thing: Thing) -> bool:
        """Tell whether a function is converted, or is one of kwik or of a session that is a coroutine in 2.0."""
        if thing.kind != "outside":
            return thing.name in self._analysis.to_async
        manifest, (cls, _, method) = self.context.manifest, thing.name.rpartition(".")
        known = method_of(CONVERTED_OWNERS.get(cls) or OWNERS.get(cls, ""), method, manifest)
        return manifest.is_coroutine(thing.name) or (known is not None and known.awaitable and not self._stays)


def _primary(node: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return an object with parentheses around it where a member or a call of it needs them."""
    return node if isinstance(node, PRIMARIES) else node.with_changes(lpar=[OPEN], rpar=[CLOSE])


def _member(node: libcst.BaseExpression, name: str) -> libcst.Attribute:
    return libcst.Attribute(_primary(node), libcst.Name(name))
