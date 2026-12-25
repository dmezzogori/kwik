"""The findings of the analysis: what each entry says, and where it points."""

from __future__ import annotations

import re
from dataclasses import astuple, replace
from typing import TYPE_CHECKING

import libcst
from libcst import matchers
from libcst.metadata import PositionProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.inference import AWAITING, WITHOUT_MEMBERS, argument, is_declaration, is_none
from kwik_migrate.convert.roots import CONFIGURED, LAMBDA, OUTSIDE_TESTS, SEED, is_of_unittest
from kwik_migrate.convert.scopes import LOCALS, Assigned
from kwik_migrate.convert.scripts import is_in_main, start_in_main
from kwik_migrate.convert.symbols import ClassInfo
from kwik_migrate.convert.uses import CallSite, code_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from libcst.metadata import MetadataWrapper

    from kwik_migrate.convert.analysis import Blocked
    from kwik_migrate.convert.fixpoint import Facts, Stay
    from kwik_migrate.convert.roots import Unfollowed
    from kwik_migrate.convert.scopes import Binding
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.uses import Part
    from kwik_migrate.report import Entry

MADE_HERE = frozenset({"CV011", "CV020", "CV022", "CV031", "CV054"})
"""The codes whose entries are made with the analysis, for what is not awaited."""

IN_PLAIN_WITH = "a plain `with` for an async context manager gives it, and has an entry"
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
GIVEN_SYNC_ONE = "it is given a sync engine or session, and needs an async one"
MODEL_GIVEN_SYNC = "it is given a sync session, and its attribute is annotated as an async one"
CALLED_BACK = "it becomes a coroutine, and what calls it there does not await it"
FAKED = "it becomes a coroutine, and the method in its place stays sync"
SHARED = "it is on the side of code that stays sync, and async code uses the same engine or session factory"
ON_KEPT_SIDE = "it is on the side of code that stays sync, and gets an async engine, connection or session"
NEEDS_SYNC = "it needs a sync engine, connection or session, and gets an async one"
LOADED = "it is from a module that the code loads itself, and it gets an async {}"
MIXED = "the object is a sync one from one of its sources, and an async one from another"
MIXED_FROM = "the object is a sync one from {}, and an async one from another source"
STARTED = (
    "an async connection that a coroutine gives is started already, so neither `with` nor `async with` can enter it"
)
CLOSED_BY_RUNNER = "it fails where an event loop runs already, and so does closing the runner"
MORE_THAN_THE_CALL = "it fails where an event loop runs already, or blocks it, and more than the call has to change"
RUN_FROM_THERE = "`{}` calls this function, or one that leads to it, in line {}, where an event loop runs already"
NOT_IN_SIGHT = "it fails where an event loop runs already, and which argument is the coroutine is not certain"
MANAGES = "it is a context manager that makes a sync session, which async code would have to be able to await"
ENTRY_POINT = "`pyproject.toml` names it as a script or entry point, which calls it without awaiting it"
KEPT = "in a function that the `keep_sync` setting keeps sync"
PINNED = "in a function kept sync for `{}`"
FAMILY = "in a method that stays sync with `{}`, {}"
EXTERNAL = "in a method that a library calls without awaiting it, or in one that such a method overrides"
ITERATED = "it becomes an async generator, which only `async for` or FastAPI can read"
IS_ITERATED = "it is an async generator, which only `async for` or FastAPI can read"
MANAGED = "it becomes an async generator, which `contextmanager` cannot use"
IN_THREAD = "it runs in a thread, where nothing awaits it"
AT_THE_SAME_TIME = (
    "it runs in a thread that is not awaited where it starts, and an async session cannot run two statements at the "
    "same time"
)
ALL_AT_THE_SAME_TIME = AT_THE_SAME_TIME.replace("it runs in a thread that is", "they run in threads that are").replace(
    "it starts", "they start"
)
IN_OTHER_ORDER = "it runs in a thread, and without `partial` its arguments would be evaluated in another order"
UNPROVEN = "it is called in a way that does not prove that its coroutine comes back"
OF_PROTOCOL = "it is a method of the protocol `{}`, which any class may take the place of"
OF_SEVERAL = "the object may be of another class as well, with {}"
HIDDEN = "its decorator {} may not give its coroutine"
DECORATED = "its decorator calls it without awaiting it"
READ_BY_WRAPPER = "it becomes an async generator, which the wrapper reads as a sync one"
AROUND = "it {}, and gets the coroutine before it has run"
IN_WRAPPER = "in the wrapper `{}`, which has to await what it is around as well"
LIBRARY_AROUND = "`{}` takes the plain wrapper `{}` for a sync function, and is done before the coroutine has run"
IN_TABLE = "it is named here and not called, and nothing in sight calls it by its name"
IN_TABLE_ALONE = "nothing in sight calls what is in it by the name of the table"
KEPT_IN_TABLE = {
    "called": "`{}` calls what is in it without awaiting, in line {}",
    "threaded": "`{}` runs what is in it in a thread, in line {}, where nothing awaits it",
    "given": "`{}` gives what is in it to other code in line {}: what calls it from there must await it",
    "passed": "`{}` calls what is in it in line {}, and what gets its coroutine from there must await it",
    "unknown": "`{0}` uses the `{2}` of an object that is not known, in line {1}: that may be it, and must be awaited",
}
KEPT_IN_OBJECT = {
    "called": "it is kept: `{}` calls it from there without awaiting, in line {}",
    "threaded": "it is kept: `{}` runs it in a thread, in line {}, where nothing awaits it",
    "given": "it is kept: `{}` gives it to other code in line {}, and what calls it from there must await it",
    "passed": "it is kept: `{}` calls it from there in line {}, and what gets its coroutine there must await it",
    "unknown": "it is kept: " + KEPT_IN_TABLE["unknown"],
}
THE_SAME = "; the same goes for {}"
"""What is said after it of the other calls that are not right there: they have no entry of their own."""
HANDLED = {
    "called": "`{}`, which gets it, calls it without awaiting it",
    "threaded": "`{}`, which gets it, runs it in a thread, where nothing awaits it",
    "passed": "`{}`, which gets it, gives its coroutine back, and what gets that here must await it",
    "unknown": "`{}` gets it: what it does with it must await it",
}
READ_AS_SYNC = "is an async generator, which `{}` reads as a sync one in line {}"
AWAITED_PLAIN = "is no coroutine function, and `{}` awaits what it gives in line {}"
GIVEN_BACK = "it gives the coroutine back, and nothing in sight shows that what calls it awaits that"
LOST = "it goes to `{}` in line {}: that may run it, or need its result"
GIVEN_LAMBDA = "`{}`, which gets the lambda, calls it without awaiting it"
STILL_AWAITED = "it returns something to await, which the `await` of its coroutine gives, and not the result of that"
OF_CALLS = {
    "with": ("CV022", "`{holder}` has a plain `with`, and {reason}"),
    "again": ("CV011", "`{target}` becomes a coroutine, and `{holder}` awaits it already: {reason}"),
    "gives": ("CV022", "`{holder}` gives {targets} a sync engine or session, where an async one is needed"),
    "makes": ("CV022", "`{holder}` makes an object of {targets} with an async session, and {reason}"),
}
"""The code and the message of findings about a call of a coroutine that is right but for what it gives or gets."""
PASSED_ON = "it is named here and not called: what calls it from there must await it"
ASKED_BY_NAME = (
    "it gets a fixture by a name whose values are not in sight: `getfixturevalue` cannot set up an async one where an "
    "event loop runs, and the fixture may give a coroutine function"
)
GIVEN_BY_FIXTURE = (
    "a fixture that it gets by its name gives a coroutine function, and nothing in sight shows what calls that"
)
UNDER_DECORATOR = "a decorator that is not known calls it, and nothing in sight does"
SESSION_FOR = "it makes a session that `{}` uses, in a function that stays sync"
OF_ITS_OWN = "it makes a session of its own, in a function that stays sync"
GIVEN_ASYNC = "it is given an engine or a session that becomes async"
GIVEN_ASYNC_ONE = "it is given an async engine or session"
NEEDS_ASYNC = "it is given a sync session, engine or connection, and needs an async one"
UNTOLD = "it is a coroutine if the object is a session, which its sources do not settle"
UNTOLD_WITH = "what it enters is an async session itself or a context manager that gives one, and nothing settles which"
WRITE_IF = "write `async with` if it is the session itself; if it may be either, give each of them a `with` of its own"
UNTOLD_ENGINE = "it is a coroutine if the object is an engine, which may be something else as well"
UNTYPED = "async code gives it the object, and nothing in the function shows that it is an async one"
GIVEN_BY_NAME = "async code gives one to a method of this name, and nothing in the function shows that it is async"
MIXED_BY_NAME = "code in sight gives it a sync one, and async code gives one to a method of this name, maybe another"
WITH_SOURCES = {
    MIXED: MIXED_FROM,
    MIXED_BY_NAME: MIXED_BY_NAME.replace("a sync one", "a sync one from {}", 1),
}
"""The reasons that name what gives the sync one where the project shows it, since the correction begins there."""
MADE_OF = "nothing in {} shows that it is one"
MADE_OF_SYNC = "; `{}` makes one with a sync session"
FROM = ", from {}"
PASSES_ASYNC = "it is given a session that becomes async, and stays sync"
PASSES_ASYNC_ONE = "it is given an async session, engine or connection, and stays sync"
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

VOWELS = frozenset("aeiou")

AWAIT_IT = "await it in the event loop, or add the function that calls it to `async_roots`"
ANNOTATE = "annotate the object with its async class, as in `db: AsyncSession`, and convert again"
ANNOTATE_MANAGER = (
    "annotate what `with` enters, as in `held: AbstractContextManager[AsyncSession]`, or give what it gives a variable "
    "of its own there, as in `session: AsyncSession = s`, and convert again"
)
ANNOTATE_FACTORY = (
    "annotate the factory with its async class, as in `factory: async_sessionmaker[AsyncSession]`, and convert again"
)
ANNOTATE_MADE = (
    "annotate the parameter of `__init__` that gets it, as in `db: AsyncSession` or `context: Context`, and convert "
    "again"
)
ANNOTATE_ENGINE = "give the engine a variable of its own, as in `ending: AsyncEngine = ...`, and convert again"
AWAIT_PROTOCOL = "await the call, and make the method a coroutine in every class that takes the place of the protocol"
AWAIT_SEVERAL = "await the call, and make the method a coroutine in every class that may be there"
AWAIT_HIDDEN = "await the call, once what is between it and the function gives the coroutine"
ADD_ROOT = (
    'add it to `async_roots` when what calls it awaits it, or all of its module: `async_roots = ["{}"]`; or await it '
    "there, and note this place first, since the setting can take the entry away"
)
AWAIT_VALUE = "check that what calls it from there awaits it, or give it a plain function that can do without"
AWAIT_GIVEN = (
    "await it in `{}`, and give that nothing but coroutine functions then, so no plain lambda and no class; or give "
    "it a function that stays sync"
)
AWAIT_ATTRIBUTE = "await what is called from there, or put a function that stays sync in its place"
AWAIT_TABLE = "await what is called from the table"
AWAIT_CALL = {"called": "await the call in {}", "threaded": "await the call in the place of the thread in {}"}
AROUND_CALL = ", make the function around it `async def`, and await what calls that"
IN_TESTS_TOO = ", and before what a test puts there"
EVERY_FUNCTION = (
    ". Every function of the table has to be a coroutine: add those that use a session to `async_roots`, and write "
    f"`async def` before the others{IN_TESTS_TOO}"
)
EVERY_OTHER = (
    f". Every function of the table has to be a coroutine: write `async def` before those that are none{IN_TESTS_TOO}"
)
"""One that awaits nothing is converted by no setting, and awaiting what it gives would raise."""
AWAIT_LOST = "leave it if it is awaited or run from there, and await the call if its result is needed"
MAY_BE_GIVEN = "`{}` gives an async session to what may be this function, or may call it, in line {}{}"
GIVEN_BY_DECORATOR = "a decorator gives it to other code in line {}{}, which may call it with an async session"
CALLS_WITH_ASYNC = "gives an async {} to its parameter `{}`, and does not await it"
MAKE_IT_ASYNC = "make what is given there `async def`, and await the call"
OR_SYNC_CONNECTION = "{}, or give it the sync connection, as with `{}`"
REGISTERED = "a decorator keeps {1}, or gives {1} to other code, in `{0}`: what calls {1} from there must await {1}"
TAKEN_ELSEWHERE = {
    "called": "; `{}` calls what is kept there without awaiting, in line {}",
    "threaded": "; `{}` runs what is kept there in a thread, in line {}, where nothing awaits it",
    "passed": "; `{}` calls what is kept there in line {}, and gives its coroutine to other code",
    "given": "; `{}` gives it, or what it is kept in, to other code in line {}",
    "unknown": "; `{0}` uses the `{2}` of an object that may have it, in line {1}",
}
"""What is said after it of the first place that is not right, or not in sight."""
AWAIT_THERE = "await what is called from there"
OTHERS_TOO = "; whatever else is put there has to be a coroutine function then, in tests as well"
AWAIT_REGISTERED = f"{AWAIT_THERE}, and add what the decorator is written on to `async_roots`{OTHERS_TOO}"
BY_NAME = "`{0}` may find {1} by a name that is made when it runs: what calls {1} from there must await {1}"
AWAIT_BY_NAME = (
    f"{AWAIT_THERE}, in an `async def` that its callers await; add those that use a session to "
    "`async_roots`, and write `async def` before whatever else may be found there"
)
AWAIT_AGAIN = "await what it gives too, as in `await (await load())`, or await it in `{}` before it is returned"
AWAIT_CLOSURE = "await what a call of the function that `{}` gives returns"
SPLIT = "split it by hand: an async version for the first and a sync one for the second"
MAKE_BOTH = "make both async, and write the type where one is given, as in `db: AsyncSession`"
"""The type shows the next run what the function awaits, whatever calls it, as a table or a registry does."""
SPLIT_CALL = f"{MAKE_BOTH}, or do what works on the sync one in a function of its own"
OWN_SYNC = "give it a sync engine or session of its own"
FIX_TEST = "make the test async, with the fixtures of kwik, or test a function that stays sync with `sync_session`"
FIX_UNITTEST = (
    "write it as a plain test function or class, with the fixtures of kwik, since `unittest` does not await a test, or "
    "test a function that stays sync with `sync_session`"
)
FIX_ISOLATED = (
    "make it an `async def`, which `IsolatedAsyncioTestCase` awaits, in an event loop of its own; as a plain test "
    "function or class it runs in the event loop of the fixtures of kwik"
)
IN_UNITTEST = "is a coroutine in a class of `unittest`, which does not await a test"
WRITE_PLAIN = "write it as a plain test function or class, with the fixtures of kwik"
CALLED_BY = "`{}` calls it without awaiting it"
WRITE_WITH = "write `with {}:` and `await` the call in it"
IN_ASYNC_TEST = ", in an `async def` test"
AWAIT_PASSED_ON = "call it in the test and await that, or await what it gives where it is called from there"
AWAIT_RESULT = (
    "`await` what a call of the value returns, in an `async def` test that has these fixtures set up already, by "
    "`@pytest.mark.usefixtures(...)`: `getfixturevalue` cannot set up there what needs a session"
)
AWAIT_ASKED = (
    "when the fixture is async, request it by a parameter or with `@pytest.mark.usefixtures(...)`; when it gives a "
    "coroutine function, await what a call of the value returns"
)
OF_ASKED = {False: (ASKED_BY_NAME, AWAIT_ASKED), True: (GIVEN_BY_FIXTURE, AWAIT_RESULT)}
"""What is said of a fixture that a test asks for by a name, and what to do; by whether the name is in sight."""
AWAIT_OF_FIXTURE = (
    "await the call, and make each function that it may get from a fixture or a `Depends(...)` a coroutine function"
)
AWAIT_OF_FACTORY = (
    "await the call, in an `async def` function, and make each function that it may get there from a `Depends(...)`, a "
    "table or another function a coroutine function"
)
TAKES_OTHERS = "that of kwik takes other arguments in 2.0: {}"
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
GIVE_ASYNC_ONE = "give it one that `kwik.database` or `sqlalchemy.ext.asyncio` makes"
GIVE_SYNC = "call it through `run_sync`: `await connection.run_sync(...)`, or `await session.run_sync(...)`"
MAKE_ASYNC = (
    "make it with `async_sessionmaker` or `kwik.database.create_async_session_factory`, or give it a sync engine"
)
ONE_BY_ONE = (
    "call it without a thread and await it there, as in `await session.scalar(...)`, one call after the other; or give "
    "each one a session of its own"
)
WITHOUT_THREAD = "await a call of the function in the place of the thread, with the arguments in the order they need"
GIVE_ASYNC = (
    "make an async session, with `kwik.database.create_async_session` on an async engine, in an `async def` that "
    "awaits the function, and run that one with `asyncio.run`, or with `runner.script`"
)
GIVE_ASYNC_ENGINE = (
    "make the engine with `kwik.database.create_async_engine`, and a session with `kwik.database.create_async_session` "
    "on such an engine"
)
AT_THE_SOURCE = (
    "with `create_async_engine` and `create_async_session_factory` of `kwik.database`, and convert again, which goes "
    "on from there with what gets it"
)
"""How the sync session of a function or factory of the project becomes an async one."""
SEPARATE = f"{MAKE_BOTH}, or keep the code of the sync one apart"
SEPARATE_IF_MEANT = f"if that may be this method, {SEPARATE}; if not, nothing is to do"
AWAIT_MAIN = "await the coroutine in the place of the call"
AWAIT_AS_ROOT = (
    "add `{}` to `async_roots`, which awaits the coroutine in the place of the call, and await what calls it from there"
)
AWAIT_AS_VALUE = (
    "add `{}` to `async_roots`, which makes it a coroutine function, and await it in the function that gets it and "
    "wherever that is called, also where no entry names the place; or give its object a sync engine or session factory "
    "of its own"
)
"""What to do about a method that code gets as a function, when its object has what becomes async."""
AWAIT_WITHOUT_RUNNER = f"{AWAIT_MAIN}, and leave the runner out"
AWAIT_BY_HAND = f"make `{{}}` an `async def` function, {AWAIT_MAIN}, and await what calls it from there"
MANAGE_ASYNC = "make it an `@asynccontextmanager`, or use `kwik.database.async_session_scope`"
AWAIT_IN_WRAPPER = "add an `async def` wrapper that awaits it, chosen with `inspect.iscoroutinefunction`"
ITERATE_IN_WRAPPER = "make the wrapper an `async def` one that reads it with `async for`"
AWAIT_IT_THERE = "await it in the wrapper"
AWAIT_OR_THREAD = (
    "await it there without a thread when `inspect.iscoroutinefunction` tells that it is a coroutine function, and "
    "keep the thread for the others"
)
AWAIT_BELOW = "make `{}` an `async def` wrapper that awaits it, chosen with `inspect.iscoroutinefunction`"
LATER_REQUIRED = "revoke_user"
ADD_METHOD = "add the coroutine method, which ends the sessions of a user: the migration guide has one for SQL"
FIELDS = "list_allowed_fields"
NO_FIELDS = "has no `list_allowed_fields`, and 2.0 lets clients filter and sort by no field then, not by most as 1.18"
NONE_AS_FIELDS = "sets `list_allowed_fields` to None, and 2.0 lets clients filter and sort by no field then"
NAME_FIELDS = (
    "where a client can filter or sort a list of the class, or code of the project passes filters or `sort` to "
    "`get_multi`, name the fields in `list_allowed_fields`, or set it to `ALL_FIELDS`, of `kwik.crud`, to allow those "
    "of 1.18; there is nothing to do otherwise"
)
UNFIT = "give it another name, or make it a coroutine"
SEED_IT = "make it an `async def` function without `yield`"
GIVE_SEED = "give it an `async def` function: 2.0 refuses any other"
IN_STORE = "await it in the methods of the store, or in the lifespan of the application, and only make the store here"
SPLIT_FACTORY = "make a sync one of its own for the code that stays sync"
BRIDGE = "give the coroutine to `kwik.bridge.wait`, which runs it there, or keep a sync version of what it needs"
BIND_SESSIONS = (
    "`async with bind_app_sessions(app, session):` of `kwik.testing.fixtures`, where `session` is the fixture of that "
    "name: a session that the test makes itself is refused. What `session` holds is not read again after a request, so "
    "`await session.refresh(x)` before the test reads `x`"
)
KEEP_VERSION = "keep a sync version of what it needs, or make it async, with an async session"
THROUGH_BRIDGE = (
    "call the library through `await kwik.bridge.call_sync(session, ...)`, and give the coroutine to "
    "`kwik.bridge.wait` there, or use `AsyncRunner.run` of `kwik.runner` where the library starts the work by itself, "
    "or keep a sync version of what it needs"
)
IN_OWN_THREAD = (
    "keep a sync version of what it needs, with a sync engine of its own, or give `AsyncRunner.run` of `kwik.runner` a "
    "coroutine function that does the work, with a session of `AsyncRunner.transaction`"
)
"""The same for ``run`` of a thread: ``call_sync`` cannot reach the event loop from there."""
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
ADD_FIXTURE = "put its module in the path of the tests (`tests_path`), or add it to `async_roots`"
ENTER_ASYNC = "give it to `asynccontextmanager`, and enter that with `async with`, in an `async def` function"
READ_IT = "read it with `async for`, or `await anext(...)`, in an `async def` function"
GIVE_ASYNC_TOO = "give an `async def` function in its place"
MAKE_ASYNC_TOO = "make it an `async def` function, and await its other calls"
AWAIT_BACK = "leave it if what calls it awaits or enters what it gives, and make it a coroutine that awaits it if not"
NOW = {"becomes": "is", "become": "are"}
BECOMES = re.compile(r"\b(becomes|become)\b(?=[^`]*(?:`[^`]*`[^`]*)*$)")
"""What a message says of the functions that this run converts, outside the names in it."""
MANY = 3
"""How many targets a message names."""


def fix_test(function: str, symbols: SymbolIndex) -> str:
    """Return what to do about a test that stays sync, or a function in one: no ``async def`` helps in ``unittest``."""
    info = symbols.functions.get(function.partition(f".{LOCALS}.")[0])
    if info is None or info.class_name is None or not is_of_unittest(info.class_name, symbols):
        return FIX_TEST
    return FIX_ISOLATED if is_of_unittest(info.class_name, symbols, base=AWAITING) else FIX_UNITTEST


def in_its_place(verb: str, factory: str) -> str:
    """Return what to do about a factory of kwik that is not rewritten: ``call`` or ``give`` its async counterpart."""
    text = IN_ITS_PLACE.format(verb, names.ASYNC_FACTORIES[factory])
    makes_session = names.FACTORY_RESULTS.get(factory, names.ENGINE) != names.ENGINE
    return f"{text}; it needs an async engine" if makes_session else f"{text}, and listen on its `sync_engine`"


def made_at_once(factory: str) -> str | None:
    """Return what to do in a function that stays sync, and None for what only ``async with`` can take the place of."""
    result = names.FACTORY_RESULTS.get(factory)
    if result is None:
        return None
    text = f"call `{names.ASYNC_FACTORIES[factory]}` in its place, which needs no `await`, and convert again"
    return text if result == names.ENGINE else f"{text}; it needs an async engine"


def listed(parts: Sequence[str]) -> str:
    """Return the ends of a sentence as one."""
    *others, last = parts
    return f"{', '.join(others)} and {last}" if others else last


def the_same_for(places: Sequence[tuple[str, int]]) -> str:
    """Return the end of a sentence for more calls: the first of them, each by the code around it and its line."""
    shown = [f"`{holder}` in line {line}" for holder, line in places[:MANY]]
    left = [f"{len(places) - MANY} more"] if len(places) > MANY else []
    return THE_SAME.format(listed([*shown, *left])) if places else ""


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


def with_sources(reason: str, items: Sequence[Blocked]) -> str:
    """Return a reason with what gives the sync objects of the items that have it, when that is known."""
    found = list(dict.fromkeys(name for item in items if item.reason == reason for name in item.sources))
    if reason not in WITH_SOURCES or not found:
        return reason
    return WITH_SOURCES[reason].format(quoted(found) if len(found) <= MANY else _names(found))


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

    def _at_class(self, code: str, name: str, message: str, fix: str) -> Entry:
        info = self._facts.symbols.classes[name]
        return self._entry(code, info.module, info.span.line, message, fix)

    def _at_function(self, code: str, function: str, message: str, fix: str) -> Entry:
        info = self._facts.symbols.functions[function]
        return self._entry(code, info.module, info.span.line, message, fix)

    def entry_for(
        self,
        key: tuple[str, object],
        items: Sequence[Blocked],
        split: Mapping[str, tuple[str, str]],
        path: Sequence[str],
    ) -> Entry:
        """Return the entry of ``_entry_for``, which says of what was a coroutine before that it is one."""
        made = self._entry_for(key, items, split, path)
        if not items or not all(item.target in self._facts.asynchronous for item in items):
            return made
        return replace(made, message=BECOMES.sub(lambda verb: NOW[verb[0]], made.message))

    def _entry_for(  # noqa: C901, PLR0911, PLR0912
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
        first = replace(first, reason=with_sources(first.reason, items))
        targets = _names([item.target for item in items])
        place = (first.site.module, first.site.line)
        if kind in OF_CALLS:
            code, message = OF_CALLS[kind]
            message = message.format(holder=first.holder, target=first.target, targets=targets, reason=first.reason)
            made = self._entry(code, *place, message, first.fix or "")
            return replace(made, severity="review") if kind == "with" else made
        match kind:
            case "factory":
                return self._entry("CV020", *place, f"`{first.target}` stays sync: {first.reason}", SPLIT_FACTORY)
            case "own":
                reason = ON_KEPT_SIDE if all(item.reason == ON_KEPT_SIDE for item in items) else SHARED
                return self._entry("CV020", *place, f"`{first.holder}` uses {targets}: {reason}", OWN_SYNC)
            case "test":
                message = f"`{first.holder}` uses {targets}: {first.reason}"
                fix = first.fix or fix_test(first.holder, self._facts.symbols)
                return self._entry("CV054", *place, message, fix)
            case "unittest":
                return self._entry("CV054", *place, f"`{first.holder}` {first.reason}", first.fix or "")
            case "model":
                return self._entry(
                    "CV020", *place, f"`{first.holder}` is made for both: {first.reason}", first.fix or ""
                )
            case "started":
                message = f"`{first.holder}` enters `{first.target}`: {first.reason}"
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
            case "place":
                message = f"`{first.holder}` takes the place of `{first.target}`: {first.reason}"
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
                return self._entry("CV011", *place, message, AWAIT_THERE if self._are_set(items) else AWAIT_BY_NAME)
            case "lost":
                message = f"`{first.holder}` calls the coroutine `{first.target}` without awaiting it: {first.reason}"
                return self._entry("CV011", *place, message, first.fix or "")
            case "asked":
                return self._entry("CV011", *place, f"in `{first.holder}` {first.reason}", first.fix or "")
            case "read":
                return self._entry("CV022", *place, f"`{first.target}` {first.reason}", first.fix or "")
            case "value":
                becomes = "becomes a coroutine" if len({item.target for item in items}) == 1 else "become coroutines"
                message = f"{targets} {becomes}, and in `{first.holder}` {first.reason}"
                return self._entry(first.code or "", *place, message, first.fix or self._add_root(first.target))
        return self._caller(first, items)

    def _split(self, functions: Sequence[str], split: Mapping[str, tuple[str, str]]) -> Entry:
        names = [name for name in functions if name in split]
        first, *others = names
        async_root, sync_root = split[first]
        is_root = sync_root in self._facts.sync_roots
        fix = SPLIT
        why = "which stays sync" if is_root else "which gives it, or what calls it, a sync session"
        message = f"`{first}` is reached from `{async_root}`, which is async, and from `{sync_root}`, {why}"
        if first in self._facts.with_sync_session:
            reason = self._facts.sync_only[first]
            message = f"`{first}` is reached from `{async_root}`, which is async, and gets a sync session as "
            message += f"{'an' if reason[0] in VOWELS else 'a'} {reason}"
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
        fix = IN_OWN_THREAD if self._facts.is_run_of_thread(method) else THROUGH_BRIDGE
        return self._at_function("CV031", method, message, fix)

    def _registered(self, items: Sequence[Blocked]) -> Entry:
        """Return the entry of a decorator that keeps functions which become coroutines."""
        become, them = _become(items)
        elsewhere = items[0].reason.removeprefix(REGISTERED.format(items[0].holder, "it"))
        message = f"{become}, and {REGISTERED.format(items[0].holder, them)}{elsewhere}"
        code = max(item.code or "" for item in items)  # it is an edit when a call in sight drops one of them
        fix = f"{AWAIT_THERE}{OTHERS_TOO}" if self._are_set(items) else AWAIT_REGISTERED
        return self._entry(code, items[0].site.module, items[0].site.line, message, fix)

    def _table(self, table: CallSite, items: Sequence[Blocked]) -> Entry:
        """Return the entry of a table with functions that become coroutines, which it names one by one."""
        become, them = _become(items)
        message = f"{become}, and in `{items[0].holder}` a table has {them}: {items[0].reason}"
        is_alone = items[0].reason == IN_TABLE_ALONE
        fix = self._add_root(items[0].target) if is_alone else items[0].fix or AWAIT_TABLE
        fix += EVERY_OTHER if self._are_set(items) else EVERY_FUNCTION
        return self._entry(items[0].code or "", table.module, table.line, message, fix)

    def _are_set(self, items: Sequence[Blocked]) -> bool:
        """Tell whether the settings have the functions of some items as async roots already."""
        reasons = self._facts.roots.async_reasons
        return all(CONFIGURED in reasons.get(item.target, ()) for item in items)

    def _add_root(self, function: str) -> str:
        """Return what to do about a function that is called where nothing shows it, by something that awaits it."""
        info = self._facts.symbols.functions.get(function)
        return AWAIT_VALUE if info is None else ADD_ROOT.format(info.module)

    def _caller(self, first: Blocked, items: Sequence[Blocked]) -> Entry:
        targets = _names([item.target for item in items])
        message = f"`{first.holder}` uses {targets} without awaiting: {first.reason}"
        others = sorted({item.holder for item in items} - {first.holder})
        if others:
            message += f"; also {_names(others)}"
        fix = first.fix or AWAIT_IT
        if first.fix is None and is_in_main(first.site, self._facts.symbols):
            fix = start_in_main(self._facts, first.site, [item.target for item in items])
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

    def incomplete_stores(self) -> Iterator[Entry]:
        """
        Yield an entry for each store of auth sessions without the method that 1.18 could do without.

        It lacks the method also when it only inherits that of the protocol. What the tests give to a function of kwik
        needs only what that one calls, and a class of the configuration that lacks other methods too is another kind
        of store.
        """
        symbols = self._facts.symbols
        methods = symbols.manifest.protocols.get(names.STORE_PROTOCOL, ())
        for store in sorted(self._facts.stores):
            behind = {base for base in symbols.order_behind(store) if base not in WITHOUT_MEMBERS}
            known = [symbols.classes[base] for base in behind if base in symbols.classes]
            lacking = [method for method in methods if not any(method in info.scope.bindings for info in known)]
            is_open = len(known) < len(behind - {names.STORE_PROTOCOL})  # another class may have it
            if (
                lacking == [LATER_REQUIRED]
                and not is_open
                and symbols.classes[store].module not in self._facts.test_modules
            ):
                message = f"`{store}` is an auth session store without `{LATER_REQUIRED}`, and 2.0 refuses it"
                yield self._at_class("CV028", store, message, ADD_METHOD)

    def unlisted_fields(self) -> Iterator[Entry]:
        """
        Yield an entry for each CRUD class that does not say which fields clients may filter and sort by.

        One that only inherits this from another class of the project has none: the other class has it.
        """
        symbols = self._facts.symbols
        unlisted = [name for name in sorted(symbols.classes.keys()) if self._lists_no_field(name)]
        for name in unlisted:
            sets_none = bool(self._values_in(name, FIELDS))
            is_first = sets_none or set(symbols.order_behind(name)[1:]).isdisjoint(unlisted)
            if is_first:
                message = f"`{name}` {NONE_AS_FIELDS if sets_none else NO_FIELDS}"
                yield self._at_class("CV029", name, message, NAME_FIELDS)

    def _lists_no_field(self, name: str) -> bool:
        """
        Tell whether the fields of a CRUD class are None, the value that `AutoCRUD` has.

        The first class of its order with a value counts, as in Python. Those of kwik that derive from `AutoCRUD` name
        fields.
        """
        symbols = self._facts.symbols
        behind = symbols.order_behind(name)
        if names.AUTO_CRUD not in behind or FIELDS in symbols.written_attributes(name):
            return False
        for base in behind[: behind.index(names.AUTO_CRUD)]:
            if base not in symbols.classes:
                if symbols.is_subclass(base, names.AUTO_CRUD):
                    return False
            elif values := self._values_in(base, FIELDS):
                return all(isinstance(value, Assigned) and is_none(value.value) for value in values)
        return True

    def _values_in(self, cls: str, name: str) -> Sequence[Binding]:
        """Return what gives an attribute a value in the body of a class of the project."""
        bindings = self._facts.symbols.classes[cls].scope.bindings.get(name, [])
        return [binding for binding in bindings if not is_declaration(binding)]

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
        fix = ADD_FIXTURE if item.problem == OUTSIDE_TESTS else fix
        return self._entry("CV011", item.module, item.span.line, f"{item.kind}{where}: {item.problem}", fix)


def _line_of_star(wrapper: MetadataWrapper, library: str) -> int:
    """Return the line of ``from library import *``."""
    places = wrapper.resolve(PositionProvider)
    [*found] = (
        node
        for node in matchers.findall(wrapper.module, matchers.ImportFrom(names=matchers.ImportStar()))
        if isinstance(node, libcst.ImportFrom) and node.module is not None and code_of(node.module) == library
    )
    return places[found[0]].start.line if found else 1
