"""The findings of the analysis: what each entry says, and where it points."""

from __future__ import annotations

from dataclasses import astuple, replace
from typing import TYPE_CHECKING

import libcst
from libcst import matchers
from libcst.metadata import PositionProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.roots import LAMBDA, SEED
from kwik_migrate.convert.scopes import Assigned
from kwik_migrate.convert.symbols import ClassInfo
from kwik_migrate.convert.uses import CallSite, code_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from libcst.metadata import MetadataWrapper

    from kwik_migrate.convert.analysis import Blocked
    from kwik_migrate.convert.fixpoint import Facts, Stay
    from kwik_migrate.convert.roots import Unfollowed
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.uses import Part
    from kwik_migrate.report import Entry

MADE_HERE = frozenset({"CV011", "CV020", "CV022", "CV031", "CV054"})
"""The codes whose entries are made with the analysis, for what is not awaited."""

EXCLUDED = "in a function that works on a sync connection"
TASK = "in a task of Celery"
PLACES = {
    "lambda": "in a lambda, which cannot await",
    "generator": "in a generator expression, which would become an async one",
    "annotation": "in an annotation or type alias, which cannot await",
    "run_sync": "in a function run by `run_sync`, which cannot await",
}
OUTSIDE = "outside any function, where nothing can await"
NOT_CONVERTED = "in a function that stays sync"
OF_TEST = "it becomes async, and the test stays sync"
KEPT_SYNC = "it stays sync for `{}`, and {} an async session"
IS_GIVEN = "is given"
MAY_GET = "may be given"
GIVEN_SYNC = "it is given a sync session, and becomes a coroutine that needs an async one"
AWAIT_WITH_ASYNC = "await it in an `async def` function that gives it an async session"
MODEL_GIVEN_SYNC = "it is given a sync session, and its attribute is annotated as an async one"
CALLED_BACK = "it becomes a coroutine, and what calls it there does not await it"
FAKED = "it becomes a coroutine, and the method in its place stays sync"
SHARED = "it is on the side of code that stays sync, and async code uses the same engine or session factory"
NEEDS_SYNC = "it needs a sync engine, connection or session, and gets an async one"
MIXED = "the object is a sync one from one of its sources, and an async one from another"
STARTED = (
    "an async connection that a coroutine gives is started already, so neither `with` nor `async with` can enter it"
)
NOT_IN_SIGHT = "it fails where an event loop runs already, and which argument is the coroutine is not certain"
MANAGES = "it is a context manager that makes a sync session, which async code would have to be able to await"
ENTRY_POINT = "`pyproject.toml` names it as a script or entry point, which calls it without awaiting it"
KEPT = "in a function that the `keep_sync` setting keeps sync"
PINNED = "in a function kept sync for `{}`"
FAMILY = "in a method that stays sync with `{}`, {}"
EXTERNAL = "in a method that a library calls without awaiting it, or in one that such a method overrides"
ITERATED = "it becomes an async generator, which only `async for` or FastAPI can read"
MANAGED = "it becomes an async generator, which `contextmanager` cannot use"
IN_THREAD = "it runs in a thread, where nothing awaits it"
UNPROVEN = "it is called in a way that does not prove that its coroutine comes back"
OF_PROTOCOL = "it is a method of the protocol `{}`, which any class may take the place of"
OF_SEVERAL = "the object may be of another class as well, with {}"
HIDDEN = "its decorator {} may not give its coroutine"
DECORATED = "its decorator calls it without awaiting it"
READ_BY_WRAPPER = "it becomes an async generator, which the wrapper reads as a sync one"
AROUND = "it {}, and gets the coroutine before it has run"
IN_WRAPPER = "in the wrapper `{}`, which has to await what it is around as well"
LIBRARY_AROUND = "`{}` takes the plain wrapper `{}` for a sync function, and is done before the coroutine has run"
IN_TABLE = "it is named here and not called, and nothing in sight calls it"
IN_TABLE_ALONE = "nothing in sight calls what is in it"
KEPT_IN_TABLE = {
    "called": "`{}` calls what is in it without awaiting, in line {}",
    "threaded": "`{}` runs what is in it in a thread, in line {}, where nothing awaits it",
    "given": "`{}` gives what is in it to other code in line {}: what calls it from there must await it",
    "unknown": "`{0}` uses the `{2}` of an object that is not known, in line {1}: that may be it, and must be awaited",
}
KEPT_IN_OBJECT = {
    "called": "it is kept: `{}` calls it from there without awaiting, in line {}",
    "threaded": "it is kept: `{}` runs it in a thread, in line {}, where nothing awaits it",
    "given": "it is kept: `{}` gives it to other code in line {}, and what calls it from there must await it",
    "unknown": "it is kept: " + KEPT_IN_TABLE["unknown"],
}
HANDLED = {
    "called": "`{}`, which gets it, calls it without awaiting it",
    "threaded": "`{}`, which gets it, runs it in a thread, where nothing awaits it",
    "unknown": "`{}` gets it: what it does with it must await it",
}
LOST = "it goes to `{}` in line {}: that may run it, or need its result"
GIVEN_LAMBDA = "`{}`, which gets the lambda, calls it without awaiting it"
PASSED_ON = "it is named here and not called: what calls it from there must await it"
ASKED_BY_NAME = "it gets a fixture by a name that is not literal, which may give a coroutine function"
UNDER_DECORATOR = "a decorator that is not known calls it, and nothing in sight does"
SESSION_FOR = "it makes a session that `{}` uses, in a function that stays sync"
GIVEN_ASYNC = "it is given an engine or a session that becomes async"
UNTOLD = "it is a coroutine if the object is a session, which its sources do not settle"
UNTOLD_ENGINE = "it is a coroutine if the object is an engine, which may be something else as well"
UNTYPED = "async code gives it the object, and nothing in the function shows that it is an async one"
PASSES_ASYNC = "it is given a session that becomes async, and stays sync"
SHARED_FACTORY = "what it makes is used from `{}`, which runs in the event loop, and from `{}`, which stays sync"

GIVEN_BOTH = "`{}` in `{}`, line {}, gives it a sync engine or session, and `{}` needs an async one of it"
DIVIDED = "its `{}` is an async session in `{}` and a sync one in `{}`, and Pydantic refuses one of the two"
EITHER_KIND = "annotate it as either, as in `session: Session | AsyncSession`, or make a model for each"
MAKES_OF_SYNC = "it is given a sync engine or session, and makes an async one of what it gets"

LISTENED_BOTH = "it gets an async object, which has no events, from some of the code in sight, and may get another one"
LISTENED_ASYNC = "it gets an async object, which has no events"
ON_EITHER = "listen on the sync object inside an async one: `{0}` can be `getattr({0}, '{1}', {0})`"
ON_SYNC = (
    "listen on the sync object inside it: its `sync_session`, `sync_engine` or `sync_connection`; in the place of the "
    "`bind` of a session, `session.get_bind()` gives the sync engine or connection"
)
ON_CLASS = (
    "listen on the class `sqlalchemy.orm.Session`, whose events fire for the sync session inside every async one, or "
    "on the `sync_session` of each session"
)
OF_HANDLER = "it runs in an event handler, which cannot await, and the session is the async one around it"
CALL_SYNC = "call a sync version of it, and give that what {} is given, `{}`"
USE_GIVEN = "use what {} is given, `{}`: it is, or has, the sync session or connection of the event"

KINDS = {
    "external": "which a library calls",
    "sync": "which stays sync for `{}`",
    "context": "which cannot await: {}",
    "task": "which is a task of Celery",
    "excluded": "which works on a sync connection",
}

RUN = "start it with `runner.script({})`"
AWAIT_IT = "await it in the event loop, or add the function that calls it to `async_roots`"
ANNOTATE = "annotate the object with its async class, as in `db: AsyncSession`, and convert again"
ANNOTATE_ENGINE = "give the engine a variable of its own, as in `engine: AsyncEngine = ...`, and convert again"
AWAIT_PROTOCOL = "await the call, and make the method a coroutine in every class that takes the place of the protocol"
AWAIT_SEVERAL = "await the call, and make the method a coroutine in every class that may be there"
AWAIT_HIDDEN = "await the call, once what is between it and the function gives the coroutine"
ADD_ROOT = "add it to `async_roots` when what calls it awaits it"
AWAIT_GIVEN = "await it in `{}`, or give it a function that stays sync"
AWAIT_ATTRIBUTE = "await what is called from there, or put a function that stays sync in its place"
AWAIT_TABLE = "await what is called from the table, and add its functions to `async_roots`"
AWAIT_LOST = "leave it if it is awaited or run from there, and await the call if its result is needed"
MAY_BE_GIVEN = "`{}` gives an async session to what may be this function, or may call it, in line {}{}"
GIVEN_BY_DECORATOR = "a decorator gives it to other code in line {}{}, which may call it with an async session"
CALLS_WITH_ASYNC = "gives an async session to its parameter `{}`, and does not await it"
MAKE_IT_ASYNC = "make what is given there `async def`, and await the call"
REGISTERED = "a decorator keeps {1}, or gives {1} to other code, in `{0}`: what calls {1} from there must await {1}"
TAKEN_ELSEWHERE = {
    "given": "; `{}` gives it, or what it is kept in, to other code in line {}",
    "unknown": "; `{0}` uses the `{2}` of an object that may have it, in line {1}",
}
"""What is said after it when all calls in sight are right."""
AWAIT_REGISTERED = "await what is called from there, and add what the decorator is written on to `async_roots`"
BY_NAME = "`{0}` may find {1} by a name that is made when it runs: what calls {1} from there must await {1}"
AWAIT_BY_NAME = "await what is called from there, and add the methods to `async_roots`"
AWAIT_CLOSURE = "await what a call of the function that `{}` gives returns"
SPLIT = "split it by hand: an async version for the first and a sync one for the second"
SPLIT_CALL = "make both async, or do what works on the sync one in a function of its own"
OWN_SYNC = "give it a sync engine or session of its own"
FIX_TEST = "make the test async, with the fixtures of kwik, or test a function that stays sync with `sync_session`"
AWAIT_PASSED_ON = "call it in the test and await that, or await what it gives where it is called from there"
AWAIT_ASKED = "await what a call of the value returns, when the fixture gives a coroutine function"
AWAIT_OF_FIXTURE = "await the call, and make what each fixture of the name gives a coroutine function"
USE_SYNC = "use `{}` in the place of `{}`"
OWN_FIXTURE = "give this test a fixture of its own on `{}`"
INSTEAD = " in the place of {}"
AWAIT_COROUTINES = "make the test async and await the coroutines in it"
IF_NONE = "; if none arrives there, await by hand what the test needs"
NO_CONTEXT = (
    "; in the place of kwik's `Context`, which refuses a sync session, `types.SimpleNamespace(session=..., user=...)`"
)
THROUGH_ASYNC = (
    "make the test async with the session that the others use, as the fixture `session`, await the coroutines in it, "
    "and run what stays sync as `await session.run_sync(<function>, ...)`: the function gets a sync session on the "
    f"same connection as its first argument, and makes there any object that needs one{NO_CONTEXT}"
)
AWAIT_IN_TEST = "await it in the test, or give what calls it a function that stays sync"
FAKE_ASYNC = "make it a coroutine as well: a method that is awaited, without a base that calls it"
AFTER_YIELD = "move the clean-up after a `yield` in the fixture, where it can be awaited"
GIVE_SYNC = "call it through `run_sync`: `await connection.run_sync(...)`, or `await session.run_sync(...)`"
MAKE_ASYNC = (
    "make it with `async_sessionmaker` or `kwik.database.create_async_session_factory`, or give it a sync engine"
)
SEPARATE = "make both async, or keep the code of the sync one apart"
AWAIT_MAIN = "await the coroutine in the place of the call"
MANAGE_ASYNC = "make it an `@asynccontextmanager`, or use `kwik.database.async_session_scope`"
AWAIT_IN_WRAPPER = "add an `async def` wrapper that awaits it, chosen with `inspect.iscoroutinefunction`"
ITERATE_IN_WRAPPER = "make the wrapper an `async def` one that reads it with `async for`"
AWAIT_IT_THERE = "await it in the wrapper"
AWAIT_BELOW = "make `{}` an `async def` wrapper that awaits it, chosen with `inspect.iscoroutinefunction`"
UNFIT = "give it another name, or make it a coroutine"
SEED_IT = "make it an `async def` function without `yield`"
GIVE_SEED = "give it an `async def` function: 2.0 refuses any other"
IN_STORE = "await it in the methods of the store, or in the lifespan of the application, and only make the store here"
SPLIT_FACTORY = "make a sync one of its own for the code that stays sync"
BRIDGE = "run the coroutine through `kwik.bridge`, or keep a sync version of what it needs"
KEPT_IN_ATTRIBUTE = "`{}` makes a sync object for `{}`, and what code takes out of that is not followed"
GIVEN_AWAY = "`{}` is a value here, and not called: only its calls change, so it goes on making sync objects"
IN_ITS_PLACE = "{} `{}` in its place where async code uses what it makes, and await what is done with that"
HIDING = "`from {} import *` may give another value to {}: what they are below it is not known, and not converted"
NAME_THEM = "import by name what is used of `{}`, or put each star import that gives its names above the other imports"
FOLLOW = "check by hand what it runs, or add that function to `async_roots`"
RUN_AS_TASK = (
    "Celery does not await it: give it a function that returns `runner.run({}, ...)` in its place, with"
    ' `name="{}"` for the name that the task has now'
)
MANY = 3
"""How many targets a message names."""


def in_its_place(verb: str, factory: str) -> str:
    """Return what to do about a factory of kwik that is not rewritten: ``call`` or ``give`` its async counterpart."""
    text = IN_ITS_PLACE.format(verb, names.ASYNC_FACTORIES[factory])
    makes_session = names.FACTORY_RESULTS.get(factory, names.ENGINE) != names.ENGINE
    return f"{text}; it needs an async engine" if makes_session else text


def listed(parts: Sequence[str]) -> str:
    """Return the ends of a sentence as one."""
    *others, last = parts
    return f"{', '.join(others)} and {last}" if others else last


def shortened(node: libcst.CSTNode) -> str:
    """Return the source of some code, of a call without its arguments."""
    if isinstance(node, libcst.Call):
        return f"{code_of(node.func)}(...)"
    return code_of(node)


MAX_CODE = 60
"""How long the code of an expression may be to be repeated in a message."""


def shown(node: libcst.CSTNode) -> str:
    """Return the source of some code, of a call without its arguments when it is long."""
    text = code_of(node)
    return text if len(text) <= MAX_CODE else shortened(node)


def quoted(names: Iterable[str]) -> str:
    """Return names as a part of a sentence."""
    return listed([f"`{name}`" for name in names])


def describe(stay: Stay) -> str:
    """Return why a function stays sync, as the end of a sentence."""
    return KINDS[stay.kind].format(stay.detail)


def _kinds(parts: Sequence[Part]) -> str:
    """Return which of the objects that a call passes are sync and which are async, and where they come from."""
    ends = []
    for kind, end in (("sync", "sync"), ("async", "async"), ("either", "one or the other")):
        own = [part for part in parts if part.kind == kind]
        texts = [f"`{part.text}`" + (f" (`{part.made}` in `{part.place}`)" if part.made else "") for part in own[:MANY]]
        if texts:
            ends.append(f"{listed(texts)} {'is' if len(texts) == 1 else 'are'} {end}")
    return ", and ".join(ends)


def _names(given: Sequence[str]) -> str:
    unique = list(dict.fromkeys(given))
    rest = len(unique) - MANY
    return ", ".join(f"`{name}`" for name in unique[:MANY]) + (f" and {rest} more" if rest > 0 else "")


def _become(items: Sequence[Blocked]) -> tuple[str, str]:
    """Return that the functions of some items become coroutines, naming each, and the pronoun for them."""
    functions = list(dict.fromkeys(f"`{item.target}`" for item in items))
    is_one = len(functions) == 1
    return f"{listed(functions)} {'becomes a coroutine' if is_one else 'become coroutines'}", "it" if is_one else "them"


class Findings:
    """Makes the entries of an analysis."""

    def __init__(self, facts: Facts) -> None:
        """Make the entries for the project of ``facts``."""
        self._facts = facts

    def _entry(self, code: str, module: str, line: int, message: str, fix: str) -> Entry:
        return entry(code, self._facts.symbols.index.modules[module].path, line, message, fix)

    def _at_function(self, code: str, function: str, message: str, fix: str) -> Entry:
        info = self._facts.symbols.functions[function]
        return self._entry(code, info.module, info.span.line, message, fix)

    def entry_for(  # noqa: C901, PLR0911, PLR0912
        self,
        key: tuple[str, object],
        items: Sequence[Blocked],
        split: Mapping[str, tuple[str, str]],
        path: Sequence[str],
    ) -> Entry:
        """
        Return the entry that covers ``items``, which all have ``key``.

        ``split`` has the functions to split. ``path`` has the functions through which a method that a library calls
        reaches the coroutine of ``items``.
        """
        kind, subject = key
        if kind == "CV020":
            return self._split(subject if isinstance(subject, tuple) else (), split)
        if kind == "external":
            return self._external(subject[0], items, path)  # type: ignore[index]
        first = next((item for item in items if item.cause is None), items[0])
        targets = _names([item.target for item in items])
        place = (first.site.module, first.site.line)
        match kind:
            case "factory":
                return self._entry("CV020", *place, f"`{first.target}` stays sync: {first.reason}", SPLIT_FACTORY)
            case "own":
                return self._entry("CV020", *place, f"`{first.holder}` uses {targets}: {SHARED}", OWN_SYNC)
            case "test":
                message = f"`{first.holder}` uses {targets}: {first.reason}"
                return self._entry("CV054", *place, message, first.fix or FIX_TEST)
            case "model":
                return self._entry(
                    "CV020", *place, f"`{first.holder}` is made for both: {first.reason}", first.fix or ""
                )
            case "started":
                message = f"`{first.holder}` enters what `{first.target}` gives: {first.reason}"
                return self._entry("CV022", *place, message, first.fix or "")
            case "loop":
                message = f"`{first.holder}` calls `{first.target}`: {first.reason}"
                return self._entry("CV022", *place, message, first.fix or "")
            case "script" | "stack":
                message = f"`{first.target}` becomes a coroutine, and {first.reason}"
                return self._entry("CV022", *place, message, first.fix or "")
            case "kept":
                message = KEPT_IN_ATTRIBUTE.format(first.target, first.reason)
                return self._entry("CV011", *place, message, first.fix or "")
            case "table":
                return self._table(subject[0], items)  # type: ignore[index]
            case "lambda":
                site, receiver = subject  # type: ignore[misc]
                message = f"`{receiver}` calls a lambda that it is given without awaiting it, which gives {targets}"
                return self._entry("CV022", site.module, site.line, message, AWAIT_GIVEN.format(receiver))
            case "parameter":
                return self._entry("CV011", *place, f"`{first.holder}` {first.reason}", first.fix or "")
            case "registry":
                return self._registered(items)
            case "by name":
                become, them = _become(items)
                message = f"{become}, and {BY_NAME.format(first.holder, them)}"
                return self._entry("CV011", *place, message, AWAIT_BY_NAME)
            case "lost":
                message = f"`{first.holder}` calls the coroutine `{first.target}` without awaiting it: {first.reason}"
                return self._entry("CV011", *place, message, AWAIT_LOST)
            case "asked":
                return self._entry("CV011", *place, f"in `{first.holder}` {first.reason}", first.fix or "")
            case "value":
                becomes = "becomes a coroutine" if len({item.target for item in items}) == 1 else "become coroutines"
                message = f"{targets} {becomes}, and in `{first.holder}` {first.reason}"
                return self._entry(first.code or "", *place, message, first.fix or ADD_ROOT)
        return self._caller(first, items)

    def _split(self, functions: Sequence[str], split: Mapping[str, tuple[str, str]]) -> Entry:
        names = [name for name in functions if name in split]
        first, *others = names
        async_root, sync_root = split[first]
        is_root = sync_root in self._facts.sync_roots
        fix = SPLIT
        why = "which stays sync" if is_root else "which gives it, or what calls it, a sync session"
        message = f"`{first}` is reached from `{async_root}`, which is async, and from `{sync_root}`, {why}"
        given = next((given for name in names if (given := self._facts.given_both.get(name)) is not None), None)
        if given is not None and not is_root:
            caller, parts = given
            message = f"`{first}` gets a sync session and an async one from one call in `{caller}`: {_kinds(parts)}"
            fix = SPLIT_CALL
        if others:
            message += f"; the same goes for {_names(others)}, which it overrides or is overridden by"
        return self._at_function("CV020", first, message, fix)

    def _external(self, method: str, items: Sequence[Blocked], path: Sequence[str]) -> Entry:
        message = f"`{method}` is called by a library, which does not await it, and reaches a coroutine"
        if items:
            message += f": {_names([item.target for item in items])}"
        if path:
            message += f", through {_names(path)}"
        return self._at_function("CV031", method, message, BRIDGE)

    def _registered(self, items: Sequence[Blocked]) -> Entry:
        """Return the entry of a decorator that keeps functions which become coroutines."""
        become, them = _become(items)
        elsewhere = items[0].reason.removeprefix(REGISTERED.format(items[0].holder, "it"))
        message = f"{become}, and {REGISTERED.format(items[0].holder, them)}{elsewhere}"
        return self._entry("CV011", items[0].site.module, items[0].site.line, message, AWAIT_REGISTERED)

    def _table(self, table: CallSite, items: Sequence[Blocked]) -> Entry:
        """Return the entry of a table with functions that become coroutines, which it names one by one."""
        become, them = _become(items)
        message = f"{become}, and in `{items[0].holder}` a table has {them}: "
        return self._entry(items[0].code or "", table.module, table.line, message + items[0].reason, AWAIT_TABLE)

    def _caller(self, first: Blocked, items: Sequence[Blocked]) -> Entry:
        targets = _names([item.target for item in items])
        message = f"`{first.holder}` uses {targets} without awaiting: {first.reason}"
        others = sorted({item.holder for item in items} - {first.holder})
        if others:
            message += f"; also {_names(others)}"
        fix = first.fix or AWAIT_IT
        if first.fix is None and is_in_main(first.site, self._facts.symbols):
            started = next((item.target for item in items if item.target in self._facts.symbols.functions), "main")
            fix = RUN.format(started.rpartition(".")[2])
        return self._entry("CV022", first.site.module, first.site.line, message, fix)

    def missing_parameters(self) -> Iterator[Entry]:
        """Yield an entry for each method in the place of one of kwik that lacks a parameter added in 2.0."""
        for item in self._facts.missing:
            lacking = _names(item.parameters)
            message = f"`{item.function}` overrides `{item.overridden}` without {lacking}, which 2.0 passes to it"
            yield self._at_function("CV026", item.function, message, f"add {lacking} to its parameters")

    def unfit(self) -> Iterator[Entry]:
        """Yield an entry for each method that kwik awaits and that cannot be a coroutine."""
        for item in self._facts.unfit:
            message = f"`{item.function}` takes the place of `{item.overridden}`, which kwik awaits in 2.0, and "
            message += "it" if item.member == item.function else f"`{item.member}`, of its family,"
            fix = SEED_IT if item.overridden == names.SEED_OPTION else UNFIT
            yield self._at_function("CV031", item.function, f"{message} is a generator or a property", fix)

    def hidden(self) -> Iterator[Entry]:
        """Yield an entry for each star import that may hide names which the conversion looks for."""
        for star in self._facts.symbols.hiding_stars():
            texts = [f"{_names(hidden)} in `{module}`" for module, hidden in star.hidden[:MANY]]
            rest = len(star.hidden) - MANY
            where = listed([*texts, *([f"names of {rest} more modules"] if rest > 0 else [])])
            line = _line_of_star(self._facts.symbols.index.modules[star.module].wrapper, star.library)
            yield self._entry(
                "CV011", star.module, line, HIDING.format(star.library, where), NAME_THEM.format(star.library)
            )

    def factories_as_values(self, stays: Callable[[Site[libcst.BaseExpression]], bool]) -> dict[CallSite, Entry]:
        """
        Return the places where a factory of kwik is a value, each with its entry, but for code that ``stays`` sync.

        A variable of a module or function that has no other value is followed: its calls are rewritten.
        """
        symbols, code = self._facts.symbols, self._facts.graph.code
        # A default counts for the function, or the class with the field, that has it.
        owners: dict[libcst.BaseExpression | None, FunctionInfo | ClassInfo | None] = {
            param.default: symbols.function_of[raw.scope]
            for raw in symbols.raw_functions.values()
            for _, param in raw.parameters
        }
        owners |= {one.node.value: one.owner for one in code.declared if isinstance(one.owner, ClassInfo)}
        found = {}
        for site, _, call in code.named:
            name = symbols.resolve(site.node, site.scope) or ""
            if name not in names.ASYNC_FACTORIES:
                continue
            if site.scope.kind != "class" and self._is_of_followed_variable(site, name):
                continue
            callee = "" if call is None else symbols.resolve(call.func, site.scope) or ""
            is_followed = callee == names.PARTIAL and call is not None and argument(call, 0) is site.node
            if is_followed or callee in names.ONLY_LOOKED_AT:
                continue
            if not stays(replace(site, owner=owners.get(site.node, site.owner))):
                place = CallSite(site.module, *astuple(symbols.span_of(site.module, site.node)))
                fix = in_its_place("give", name)
                found[place] = self._entry("CV011", site.module, place.line, GIVEN_AWAY.format(name), fix)
        return found

    def _is_of_followed_variable(self, site: Site[libcst.BaseExpression], name: str) -> bool:
        """Tell whether an expression is the whole value of a variable that stands for ``name`` wherever it is read."""
        found = [
            variable
            for scope in (site.scope, *site.scope.redirects.values())
            for variable, bindings in scope.bindings.items()
            if any(isinstance(binding, Assigned) and binding.value is site.node for binding in bindings)
        ]
        resolved = [self._facts.symbols.resolve(libcst.Name(variable), site.scope) for variable in found]
        return bool(resolved) and all(one == name for one in resolved)

    def unfollowed(self) -> Iterator[Entry]:
        """
        Yield an entry for each registration that did not lead to a function.

        Those of a lambda are left out: ``report_calls`` has them, unless it has one for a call in the lambda.
        """
        yield from map(self.of_unfollowed, (one for one in self._facts.roots.unfollowed if one.problem != LAMBDA))

    def of_unfollowed(self, item: Unfollowed) -> Entry:
        """Return the entry for a registration that did not lead to a function."""
        where = f" in `{item.function}`" if item.function is not None else ""
        fix = GIVE_SEED if (item.kind, item.problem) == (SEED, LAMBDA) else FOLLOW
        return self._entry("CV011", item.module, item.span.line, f"{item.kind}{where}: {item.problem}", fix)


def is_in_main(site: CallSite, symbols: SymbolIndex) -> bool:
    """Tell whether a place is in the ``if __name__ == "__main__":`` block of its module."""
    info = symbols.index.modules[site.module]
    for statement in info.wrapper.module.body:
        if isinstance(statement, libcst.If) and _is_main_test(statement.test):
            span = info.wrapper.resolve(PositionProvider)[statement]
            if span.start.line <= site.line <= span.end.line:
                return True
    return False


def _line_of_star(wrapper: MetadataWrapper, library: str) -> int:
    """Return the line of ``from library import *``."""
    places = wrapper.resolve(PositionProvider)
    [*found] = (
        node
        for node in matchers.findall(wrapper.module, matchers.ImportFrom(names=matchers.ImportStar()))
        if isinstance(node, libcst.ImportFrom) and node.module is not None and code_of(node.module) == library
    )
    return places[found[0]].start.line if found else 1


def _is_main_test(test: libcst.BaseExpression) -> bool:
    match test:
        case libcst.Comparison(
            left=left, comparisons=[libcst.ComparisonTarget(operator=libcst.Equal(), comparator=right)]
        ):
            sides = (left, right)
            is_name = any(isinstance(side, libcst.Name) and side.value == "__name__" for side in sides)
            return is_name and any(
                isinstance(side, libcst.SimpleString) and side.evaluated_value == "__main__" for side in sides
            )
    return False
