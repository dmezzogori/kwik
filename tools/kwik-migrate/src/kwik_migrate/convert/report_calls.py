"""
The calls that may need an ``await`` and get none: those that are not resolved, and those in places that cannot await.

**CV010** is for a call that neither the resolver nor the analysis explains, one entry for each. It is there when a
coroutine that the conversion makes, or an earlier one has made, may be dropped. There is none when the object is known
to be another one that has the method, or when everything that gets the coroutine awaits it. It has four rules:

- the call has the name of a function that becomes a coroutine in the project or in kwik, and its arguments fit the
  parameters. The object of a method is not counted among them, and a text does not fit a parameter that is a number,
  bytes, a UUID, or a date or time. Methods and the functions of modules count, but a function in another one only when
  it is given away or has a decorator, and for a call on an object only when code puts something in one under that
  name, or makes one with the function under its name where that has no entry, as ``Mock(load=load)`` in a second run;
  functions of tests count only for calls in tests. The methods of a store of auth sessions take one argument, as those
  of a dictionary do, so without a keyword the object has to be named like a store;
- in a function that is a coroutine, now or after the conversion, or a ``def`` that the event loop runs, or in one
  inside it, the call is one of a method of a sync session that becomes a coroutine of ``AsyncSession``, on a name or an
  attribute or item of one, with arguments that SQLAlchemy takes: ``x.get(key, 0)`` is no call of a session, and
  ``x.get(Book, 0)`` is one. What a method of a session gives is not taken for another session. Files, clients and
  many other objects have ``close`` and ``flush``: these only count on an object whose name ends in ``session``,
  ``sess`` or ``db``, or on which the same function makes another call of a session, as ``x.add(book)``. Those of a
  class of the project count in the same way, by the name of the class and its other methods, or with arguments;
- it is a call of ``x.dependency`` in the application, nothing says what ``x`` is, and the arguments fit a function
  that a ``Depends`` has and that becomes a coroutine: ``x`` may be this ``Depends``. The analysis awaits or reports the
  calls of one that is in sight (``markers``);
- the function is ``async def`` already because of an earlier conversion, or because somebody corrected it by hand as an
  entry says, and its coroutine is lost: no conversion adds the ``await`` any more. Such a function names or awaits what
  only 2.0 has, or it awaits a call that may be one of these coroutines, also through a variable or ``partial``, or
  reads or enters what such a generator gives. ``coroutines`` tells what is lost. When the function is known, the
  entry is an ``edit``, unless code out of sight may await the coroutine: what calls the lambda around it, or the
  function that is annotated to give an ``Awaitable`` or a ``Coroutine``, or gets it in a call that is awaited. All
  others are a ``review``.

A function that is given to a thread, an executor, ``partial``, ``map`` or ``sorted`` is called too, and so is
``getattr(x, "load")(1)``. The analysis follows neither, except for the functions of the project that are known, and for
the methods of kwik or of a known session that are named. That a thread gets a coroutine function has an entry here all
the same, unless several of them use one session. The result of a function whose wrapper runs its coroutine in an event
loop, as that of a command does, is none.

The first two do not report an object that is known: a module, an object of a library, or one of a class of Python or
of the project that has the method, also through variables, attributes, items, loops, ``with``, the values that the
callers in sight pass (those in tests only to code of the tests) when there can be no others, dependencies and fixtures.
An object whose class lacks the method is another one than it seems, unless a base of a library may have it, and so is
the attribute that SQLAlchemy, SQLModel, Pydantic, ``dataclasses`` or ``attrs`` describes in the body of a class, as
``relationship`` and ``field`` do. Nothing proves which one an object is that may be of two classes. It is reported when
one of them has the coroutine, and also when the method stays sync in both, and a third class has a converted one of the
name. ``receivers`` finds these. A function that a parameter or a variable holds is not reported where it is called when
the analysis reports the place where it is given or named, and so is one that a table, an object or a decorator keeps:
only a call that the entry of that place does not name has its own.

**CV030** and **CV034** are the places that ``Analysis.blocked`` has for them: this module only says what to do. All
that one lambda or generator expression uses is one entry. So is what the threads of one statement do with a session at
the same time, and what a class does where a plain ``with`` enters and leaves it.

None of these three codes is for what an entry of the special rewrites covers: a call that ends a transaction which
nothing starts, or which was started and is ended without ``await`` (``CV032``); one that makes a sync session in async
code (``CV024``); and all in a listener that ``kwik.database.after_commit`` takes the place of (``CV072``). Nor are they
for a task of Celery that is left as it is, whose entry comes first, or for a sync session of its own that an object
makes for tasks and scripts alone: that may block their event loop, which has nothing else to do. A function that runs
in a thread has one ``CV030`` for all that it does with coroutines, and none for a sync session on an engine of its own.
Nor is there a ``CV010`` for a call on what a star import of a library may hide, by its own name or by that of its
class, or on what a factory of kwik makes that is a value, as in ``go(create_session)``: the import, or the place of
that factory, has the entry (``CV011``). A test that is left because it gives its session to code that stays sync has
its entry as well (``CV054``), and to await what else it does is a part of what that asks for. A ``partial`` has none
where a fixture gives it, since the graph of the fixtures finds its calls, nor in a place with an entry, as
``request.addfinalizer``. What a test puts in the place of a coroutine function is left to ``patches``, and a request of
kwik's client that is named or in a thread to ``client_uses``. In a second run, what is in a lambda or in a test that
stays sync has no ``CV010`` beside the entry for another coroutine there, which asks for the same.

**CV011** is here for a lambda that is registered as a handler or background task, as in ``FastAPI(on_startup=[lambda:
go()])``, when nothing in it has an entry, unless it calls at most ``print`` and the like.

**CV022** is here for a plain ``with`` that stays plain and raises. What it enters comes from a function of the project
under ``@asynccontextmanager``, or is an object with ``__aenter__`` alone, but in a way that does not prove it: a helper
gives it, also one that is annotated as an ``AbstractAsyncContextManager``; a parameter, an attribute, a table or
``partial`` has the function; or it is one of two values. ``Flow.behind`` finds these. It is a ``review`` when the same
``with`` may get what it can enter as well: a ``@contextmanager`` of the project, or an object with ``__enter__``.

**CV035** is for ``object_session(x)``, and for ``.session`` of ``inspect(x)``, which give the sync session inside an
async one. Such code stands in properties of models, which any code may read, so it is reported wherever it is not
certain that the code stays sync. A state that a variable holds has one entry, however often its session is read.

**What is not seen**, and so not reported:

- a call of a coroutine under another name: ``run(load)`` with ``def run(fn): return fn()``, ``go = x.load`` and
  ``go(1)``, ``x.load.__call__(1)``, ``methodcaller("load", 1)(x)`` and ``attrgetter("load")(x)(1)``. For a function of
  the project that is known, the analysis reports the place where it is given away, unless it is a route, a dependency
  or another root. For a method of an object that is not known nothing does, unless it is given to one of the functions
  in ``called``, which has not all that call one (``filter``, ``max``, ``Timer``): nearly all attributes that are read
  are data;
- a function that is ``async def`` already and is given to ``partial``, when that is not called in its place: what
  calls it may await the result, and the analysis reports it where nothing in sight does;
- a coroutine that a variable holds and that is awaited in only one branch, or before the variable gets another one;
- a function that was a coroutine before any conversion: code that works awaits it wherever that is needed;
- a function that is ``async def`` because of a conversion and does not show it: a dependency that became one without
  any ``await``, and one that was corrected by hand and only awaits a task, what ``map`` calls, or the transaction of an
  object that is not known;
- a caller that drops what a function gives back, when another one awaits it and this one is ``getattr(a, "f")(x)``,
  reads a property of an object that is not known, or calls an object whose ``__call__`` is converted;
- an attribute that a class below the one that is known gives another object, or code outside the class, as with
  ``self.repo = Memory()`` in the class and ``service.repo = Repo()`` elsewhere;
- an unresolved ``x.execute(...)`` in a function that stays ``def`` and that nothing in sight runs in the event loop;
- a session that a call or another expression gives, as in ``get_db().execute(...)`` and ``(a or b).execute(...)``, when
  nothing says that it is one;
- ``s.close()`` and ``s.flush()`` on a session whose name does not say so, when the function does nothing else with it
  that only a session does: it is opened elsewhere and only closed there, or one method has ``self.s.add(book)`` and
  another one ``self.s.flush()``. The connection is not given back, or the rows are written later than the code expects.
  The same goes for an object of the project, as in ``uow.close()`` with a class ``UnitOfWork``;
- the methods of ``AsyncSession`` that a sync session does not have, such as ``stream``;
- an object that is called itself, as in ``check(x)``, when only its class would show that ``__call__`` is converted;
- a store of auth sessions under a name that does not say so;
- an object that a library keeps for the application, as in ``request.scope["repo"]`` and ``app.extra["repo"]``, in an
  attribute of its own, as after ``app.repo = Repo()``, or in a registry or container, and a session of a library of its
  own. The attributes ``state``, ``context`` and ``obj``, containers, the functions of Python that give back what they
  get, and an object that is given to a function of a library whose result has the method are the exceptions;
- a method that a class of the project puts in the place of one of ``dict`` or another class of Python, on an object
  that is annotated with that class;
- a method that is called on its class with the object as an argument, and one whose decorator changes its parameters;
- ``object_session`` that is given to another function, as in ``map(object_session, books)``, and the state of an
  object in ``obj._sa_instance_state``;
- what a ``with`` enters, as in ``with x.begun()`` around the transaction that a method of the project returns; an
  object with ``__aenter__`` alone whose class has a base outside the project, or is given away and called elsewhere;
  and what ``asynccontextmanager(f)`` gives where it is no decorator, or ``ExitStack.enter_context`` enters.
"""

from __future__ import annotations

from dataclasses import astuple, replace
from functools import cached_property
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert import contexts, findings, names
from kwik_migrate.convert.advice import Advice, shown
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.findings import MANY
from kwik_migrate.convert.inference import TYPING
from kwik_migrate.convert.receivers import (
    INSPECT,
    OBJECT_SESSION,
    SESSIONS_OF_STATE,
)
from kwik_migrate.convert.resolve import run_sync_callback
from kwik_migrate.convert.roots import EXTERNAL_OVERRIDE, LAMBDA
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.unresolved import SESSION
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from kwik_migrate.convert.analysis import Analysis, Blocked
    from kwik_migrate.convert.callables import Thing
    from kwik_migrate.convert.called import Called
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.unresolved import Found
    from kwik_migrate.report import Entry

GIVEN_TO = {
    contexts.CALLBACK: "what calls it without awaiting it",
    contexts.RUN_SYNC: "`run_sync`, which does not await it",
    contexts.FINALIZER: f"`{names.FINALIZER}`, and pytest does not await it",
}
"""What a coroutine is given to, by the reason that this does not await it."""

IN_THREAD = "`{}` uses {}, and runs in a thread, where nothing can await"
READ_BY_BOTH = (
    "`{}` uses {}, and is a plain generator, which cannot await: it is called in the event loop, by {}, and a thread "
    "reads it {}"
)
WITH_ENGINE = "with a sync engine of its own"
FOR_BOTH = (
    "make it an async generator, which `async for` and `StreamingResponse` read, when the thread goes as well; or "
    "write another one for {}, and give the thread a sync engine of its own"
)
FOR_LOOP = (
    "write another one for {}, an async generator, which `async for` and `StreamingResponse` read, and keep this one "
    "for the thread"
)

SYNC_INSIDE = "gives the sync session inside the async one, which can only be used in `run_sync`"
ASYNC_FOUND = "gives an async session, whose methods have to be awaited"
USE_ASYNC = (
    "use `sqlalchemy.ext.asyncio.async_object_session` and await its methods, or take the session as a parameter"
)
LOAD_BEFORE = "load what it needs before, or make it a coroutine that takes the session as a parameter"

PLAIN_WITH = "`{}` has a plain `with` for what `{}` gives, which only `async with` can enter"
EITHER_WITH = (
    "`{}` has a plain `with` that may get what `{}` gives, which only `async with` can enter, or what `{}` gives"
)
IF_FIRST = "if it gets the first, {}"
AWAITABLES = frozenset(
    f"{module}.{name}" for module in (*TYPING, "collections.abc") for name in ("Awaitable", "Coroutine")
)
"""The annotations of a function that gives a coroutine to whoever calls it."""


def report(analysis: Analysis, config: Config) -> list[Entry]:
    """Return the entries for calls that are not resolved and places that cannot await, in the order of the source."""
    found = _Report(analysis, config)
    entries = [*found.unresolved(), *found.contexts(), *found.sessions_of_objects(), *found.managers()]
    return sorted([*entries, *found.lambdas()])


def _either(targets: Sequence[str]) -> str:
    """Return names as the alternatives in a sentence, and how many more there are."""
    parts = [f"`{name}`" for name in targets[:MANY]]
    if len(targets) > MANY:
        parts.append(f"{len(targets) - MANY} more")
    *others, last = parts
    return f"{', '.join(others)} or {last}" if others else last


def _all_of(items: Sequence[Blocked]) -> str:
    """Return what the code of one expression uses, each name once."""
    return findings.listed([f"`{name}`" for name in dict.fromkeys(item.target for item in items)])


class _Report:
    """Makes the entries of an analysis."""

    def __init__(self, analysis: Analysis, config: Config) -> None:
        self._analysis = analysis
        self._config = config
        self._facts = analysis.facts
        self._symbols = analysis.facts.symbols
        self._graph = analysis.facts.graph
        self._code = analysis.facts.graph.code
        self._unresolved, self._reader = analysis.unresolved, analysis.unresolved.reader
        self._advice = Advice(analysis, self._reader)
        self._places: list[CallSite] = []
        """The places of the entries that are made."""

    def _entry(self, code: str, site: CallSite, message: str, fix: str) -> Entry:
        self._places.append(site)
        return entry(code, self._symbols.index.modules[site.module].path, site.line, message, fix)

    def _shown(self, module: str, node: libcst.BaseExpression) -> str:
        return shown(self._symbols, module, node)

    # -- calls that are not resolved ---------------------------------------------------------------------------

    def unresolved(self) -> Iterator[Entry]:
        """Yield an entry for each call that may give a coroutine, and that nothing explains."""
        for found in self._unresolved.found:
            yield self._of_call(found)

    def _of_call(self, found: Found) -> Entry:
        called, site = found.called, found.called.site
        is_call = called.runs is None and isinstance(site.node, libcst.Call)
        text = f"`{self._shown(site.module, site.node.func if is_call else site.node)}`"
        if called.runs is None:
            text += f" in `{site.caller}`"
        else:
            text += f", which `{self._shown(site.module, called.outer.node.func)}` gets in `{site.caller}`,"
        kind = "coroutines" if len(found.targets) > 1 else "a coroutine"
        when = "already" if found.is_already else "after the conversion"
        text += f" {'is' if found.is_known else 'may be'} {_either(found.targets)}, {kind} {when}"
        fix = self._advice.of_call(found)
        if found.is_known and all(map(self._unresolved.is_lost_in_thread, found.targets)):
            text, fix = (
                f"{text}, and its decorator has a thread call it, where nothing awaits it",
                findings.AWAIT_HIDDEN,
            )
        elif found.is_known:
            text += ", and nothing in sight awaits it"
        elif (protocol := self._advice.protocol_of(called)) is not None:
            text += f": it is not known which class takes the place of the protocol `{protocol}`"
        else:
            text += f": it is not known what `{self._shown(site.module, self._advice.unknown_in(called))}` is"
        made = self._entry("CV010", self._unresolved.place_of(site), text, fix)
        is_lost = found.is_known and found.is_already and not self._may_be_awaited(called)
        return replace(made, severity="edit") if is_lost else made

    def _may_be_awaited(self, called: Called) -> bool:
        """Tell whether code out of sight may await a coroutine: that of a lambda, or what the source says it gets."""
        site = called.outer
        if called.runs == "items" and self._symbols.resolve(site.node.func, site.scope) not in names.GIVE_IT_ON:
            return False  # ``sorted(items, key=load)`` keeps what ``load`` gives
        if any(isinstance(node, libcst.Lambda) for node in site.within) or site.node in self._given_to_awaited:
            return True
        owner, symbols = site.owner, self._symbols
        if not isinstance(owner, FunctionInfo) or owner.node.returns is None or site.node in self._code.statements:
            return False
        annotated = symbols.classes_in(owner.node.returns.annotation, symbols.raw_functions[owner.scope].outer)
        return not AWAITABLES.isdisjoint(annotated)

    @cached_property
    def _given_to_awaited(self) -> set[libcst.BaseExpression]:
        """The arguments of the calls that the source awaits."""
        return {arg.value for call in self._code.awaited if isinstance(call, libcst.Call) for arg in call.args}

    # -- places that cannot await ------------------------------------------------------------------------------

    def contexts(self) -> Iterator[Entry]:
        """Yield the entries for what the analysis has left where nothing can await."""
        readers = {use.within: use.consumer for use in self._facts.uses.uses if use.consumer is not None}
        found: dict[tuple[str, object], list[Blocked]] = {}
        told = self._told()
        for item in self._analysis.blocked:
            is_told = item.site in told or self._is_right_apart(item) or self._analysis.is_in_left_test(item.holder)
            is_told = is_told or (self._is_read_in_thread(item) and self._readers(item.holder) == ([], True))
            if item.code in {"CV030", "CV034"} and item.cause is None and not is_told:
                # A lambda or generator expression has to become another one, whatever it uses. So has a function that
                # runs in a thread.
                key: object = item.within or (item.holder if self._is_in_thread(item) else (item.site, item.target))
                if item.reason == findings.AT_THE_SAME_TIME:
                    key = self._statement_at(item.site) or key
                elif item.reason == contexts.SPECIAL_METHOD and item.holder.endswith(names.PLAIN_WITH):
                    key = item.holder.rpartition(".")[0]  # the class has to be another context manager
                found.setdefault((item.code, key), []).append(item)
        for (code, _), items in found.items():
            yield self._context(items) if code == "CV030" else self._generator(items, readers)

    @cached_property
    def _calls_by_place(self) -> dict[CallSite, libcst.Call]:
        return {self._unresolved.place_of(site): site.node for site in self._code.calls}

    def _statement_at(self, place: CallSite) -> libcst.CSTNode | None:
        """Return the statement with a call: the threads that it starts together have one entry."""
        node: libcst.CSTNode | None = self._calls_by_place.get(place)
        parents = self._symbols.index.modules[place.module].wrapper.resolve(ParentNodeProvider)
        while node is not None and not isinstance(node, libcst.BaseSmallStatement | libcst.BaseStatement):
            node = parents.get(node)
        return node

    def _is_in_thread(self, item: Blocked) -> bool:
        return item.holder in self._analysis.reach.in_threads and item.reason != findings.NEEDS_SYNC

    def _is_right_apart(self, item: Blocked) -> bool:
        """
        Tell whether something makes a sync session of its own that works as before.

        It does when only tasks of Celery and scripts use it, or only a thread with a function that made its engine as
        well: what that function does with a coroutine has an entry, whatever session it gives it.
        """
        factory, reach = self._facts.uses.factories.get(item.site), self._analysis.reach
        users = {other.holder for other in self._analysis.blocked if other.cause == item.site}
        if factory is None or not users or item.reason == findings.GIVEN_ASYNC:
            return False
        call = factory.code.node
        # ``create_session(engine)``, or ``Local()`` of a factory that has the engine.
        given = [call.func, *(arg.value for arg in call.args)] if isinstance(call, libcst.Call) else []
        is_own = not any(self._analysis.is_async_value(node, factory.code.scope) for node in given)
        return users <= reach.apart or (is_own and {item.holder, *users} <= reach.in_threads)

    def _is_read_in_thread(self, item: Blocked) -> bool:
        """Tell whether something is what a plain generator that a thread reads does with a session."""
        is_generator = self._facts.sync_only.get(item.holder) == item.reason == contexts.GENERATOR
        return is_generator and self._is_in_thread(item) and item.target.startswith(f"{SESSION}.")

    def _readers(self, generator: str) -> tuple[list[str], bool]:
        """Return what calls a generator in the event loop, and whether its thread has a sync engine of its own."""
        analysis, threads, pending = self._analysis, {generator}, [generator]
        callers: dict[str, set[str]] = {}
        for edge in self._graph.edges:
            callers.setdefault(edge.callee, set()).add(edge.caller)
        while pending:
            found = (callers.get(pending.pop(), set()) & analysis.reach.in_threads) - threads
            threads |= found
            pending += found
        factories = self._facts.uses.factories
        made = [one for one in analysis.blocked if one.holder in threads and one.site in factories and not one.cause]
        others = sorted(callers.get(generator, set()) - analysis.reach.in_threads)
        in_loop = [name for name in others if self._facts.is_test_code(name) <= self._facts.is_test_code(generator)]
        return in_loop, bool(made) and all(map(self._is_right_apart, made))

    def _told(self) -> set[CallSite]:
        """
        Return the calls of which something else says what to do, or that are right in a test.

        The special rewrites do of those that end a transaction, make a sync session or the factory of a scoped one, or
        are in the listener of a commit. Of the others, a test puts a lambda with them in the place of something.
        """
        held, made = (
            self._analysis.held_managers,
            {*self._analysis.sync_sessions, *self._analysis.scoped_sessions.factories},
        )
        replaced, settled = self._analysis.listeners.replaced, self._analysis.patches.settled
        return {
            self._unresolved.place_of(site)
            for site in self._code.calls
            if site.node in made or site.node in settled or replaced.has(site) or held.is_end_of_reported(site)
        }

    def _context(self, items: Sequence[Blocked]) -> Entry:
        """Return the entry for a use that cannot be awaited where it is, or for all in one expression."""
        item = items[0]
        holder, target, reason = item.holder, item.target, item.reason
        own = self._facts.sync_only.get(holder)
        in_loop, has_engine = self._readers(holder) if self._is_read_in_thread(item) else ([], False)
        if in_loop:
            loop = findings.listed([f"`{name}`" for name in in_loop])
            message = READ_BY_BOTH.format(holder, _all_of(items), loop, WITH_ENGINE if has_engine else "too")
            return self._entry("CV030", item.site, message, (FOR_LOOP if has_engine else FOR_BOTH).format(loop))
        if self._is_in_thread(item) and item.within is None:
            message = IN_THREAD.format(holder, _all_of(items))
        elif reason in findings.PLACES.values():
            message = f"`{holder}` uses {_all_of(items)} {reason}"
        elif reason == findings.AT_THE_SAME_TIME:
            is_one = len({one.target for one in items}) == 1
            message = f"`{holder}` uses {_all_of(items)}: {reason if is_one else findings.ALL_AT_THE_SAME_TIME}"
        elif reason == own == contexts.SPECIAL_METHOD and holder.endswith(names.PLAIN_WITH):
            owner = holder.rpartition(".")[0]
            message = f"`{owner}` uses {_all_of(items)} where a plain `with` enters or leaves it, which cannot await"
        elif reason == own:
            article = "an" if reason[0] in "aeiou" else "a"
            message = f"`{holder}` uses `{target}` and cannot await it: it is {article} {reason}"
        elif reason in GIVEN_TO:
            message = f"`{holder}` gives `{target}`, which is a coroutine, to {GIVEN_TO[reason]}"
        elif holder == target:
            message = f"`{holder}` stays sync: {reason}"
        else:
            message = f"`{holder}` uses `{target}`: {findings.with_sources(reason, items)}"
        return self._entry("CV030", item.site, message, self._advice.of_blocked(item))

    def _generator(self, items: Sequence[Blocked], readers: Mapping[CallSite | None, str]) -> Entry:
        """Return the entry for a generator expression that something reads to its end."""
        place = items[0].within or items[0].site
        reader = readers[place]
        message = f"`{items[0].holder}` uses {_all_of(items)} in a generator expression that `{reader}` reads"
        fix = f"give `{reader}` a list comprehension, which can await in an `async def` function"
        return self._entry("CV034", place, f"{message}, which cannot read an async one", fix)

    def managers(self) -> Iterator[Entry]:
        """Yield an entry for each plain ``with`` that gets an async context manager in a way that proves nothing."""
        analysis, flow = self._analysis, self._analysis.transactions.flow
        for site in self._code.entered:
            place = self._unresolved.place_of(site)
            is_told = place in analysis.enter_sites or place in analysis.reported or site.node in self._code.awaited
            if is_told or analysis.is_in_left_task(site.caller):
                continue
            behind = flow.managers(site.node, site.scope)
            only_async, plain = ([name for kind, name in behind if kind == one] for one in ("async", "sync"))
            fix = self._advice.of_manager(site)
            if only_async and plain:
                message = EITHER_WITH.format(site.caller, only_async[0], plain[0])
                yield replace(self._entry("CV022", place, message, IF_FIRST.format(fix)), severity="review")
            elif only_async:
                yield self._entry("CV022", place, PLAIN_WITH.format(site.caller, only_async[0]), fix)

    def lambdas(self) -> Iterator[Entry]:
        """
        Yield an entry for each lambda that is registered, unless something in it has one, which says more.

        So has the session factory of the application, whose session has to be awaited.
        """
        reads = [*((site.module, site.node, site.scope) for site in self._code.reads)]
        reads += ((site.module, site.node.func, site.scope) for site in self._code.calls)
        told = self._places + [
            CallSite(module, *astuple(self._symbols.span_of(module, node)))
            for module, node, scope in reads
            if self._symbols.is_app_session_factory(node, scope)
        ]
        for item in self._facts.roots.unfollowed:
            place = CallSite(item.module, *astuple(item.span))
            if item.problem == LAMBDA and not any(place.has(one) for one in told):
                yield findings.Findings(self._facts).of_unfollowed(item)

    # -- the session of an object ------------------------------------------------------------------------------

    def sessions_of_objects(self) -> Iterator[Entry]:
        """Yield an entry for each place that takes the session from an object."""
        callbacks = {node for site in self._code.calls if (node := self._given_sync_session(site)) is not None}
        calls = [(site, SYNC_INSIDE) for site in self._code.calls if self._is_object_session(site)]
        reads = [
            (site, ASYNC_FOUND if site.node.attr.value == "async_session" else SYNC_INSIDE)
            for site in self._code.reads
            if site.node.attr.value in SESSIONS_OF_STATE
            if any(thing.name in INSPECT for thing in self._reader.read(site.node.value, site.scope))
        ]
        found: dict[object, tuple[CallSite, Entry]] = {}
        for site, what in (*calls, *reads):
            if site.is_quoted or not callbacks.isdisjoint(site.within) or self._stays_sync(site):
                continue
            message = f"`{self._shown(site.module, site.node)}` in `{site.caller}` {what}"
            fix = LOAD_BEFORE if site.caller in self._facts.sync_only else USE_ASYNC
            place = self._unresolved.place_of(site)
            key = self._state_of(site) or place
            if key not in found or place < found[key][0]:
                found[key] = place, self._entry("CV035", place, message, fix)
        yield from (entry for _, entry in found.values())

    def _state_of(self, site: Site[libcst.BaseExpression]) -> tuple[object, ...] | None:
        """Return what stands for the state that a session is read of, when a variable or an attribute holds it."""
        match site.node:
            case libcst.Attribute(value=libcst.Name(value=name), attr=attr):
                scope, _ = self._symbols.possible_bindings(name, site.scope)
                return scope, name, attr.value
            case libcst.Attribute(value=libcst.Attribute(value=holder, attr=name), attr=attr):
                return self._symbols.type_of(holder, site.scope), name.value, attr.value
        return None

    def _given_sync_session(self, site: Site[libcst.Call]) -> libcst.Lambda | None:
        found = run_sync_callback(site.node, module=site.module, function=site.owner, symbols=self._symbols)
        return found.callback if found is not None and isinstance(found.callback, libcst.Lambda) else None

    def _is_object_session(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call is one of ``object_session``, or of the method of that name of a session."""
        func = site.node.func
        name = self._symbols.resolve(func, site.scope)
        if name in OBJECT_SESSION:
            return True
        if not isinstance(func, libcst.Attribute) or func.attr.value != "object_session":
            return False
        holders = self._reader.read(func.value, site.scope)
        return any(self._has_object_session(thing) for thing in holders)

    def _has_object_session(self, thing: Thing) -> bool:
        is_session = any(self._symbols.is_subclass(thing.name, cls) for cls in (names.SESSION, names.ASYNC_SESSION))
        return is_session or thing.kind == "unknown"

    def _stays_sync(self, site: Site[libcst.CSTNode]) -> bool:
        """Tell whether it is certain that code runs with a sync session, whatever is converted."""
        analysis, facts, name = self._analysis, self._facts, site.caller
        if not isinstance(site.owner, FunctionInfo):
            return site.module in facts.test_modules or self._config.matches_keep_sync(name)
        if name in analysis.in_event_loop:
            return False
        if facts.is_test_code(name) or name in analysis.excluded or name in facts.in_task:
            return True
        root = facts.pinned.get(name)
        # A library may call its method in the event loop.
        return root is not None and facts.kept.get(root) != EXTERNAL_OVERRIDE
