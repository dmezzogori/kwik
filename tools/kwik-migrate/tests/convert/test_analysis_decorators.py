"""Tests for the calls of functions under decorators, and for what the wrappers do around a coroutine."""

from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert.report_calls import report

from .snippets import KWIK, LOAD, READ, ROUTE, awaited, blocked, codes, names, source_analysis, text_at

BOTH = (
    "import inspect\ndef deco(fn):\n    if inspect.iscoroutinefunction(fn):\n        @functools.wraps(fn)\n"
    "        async def outer(*args):\n            made()\n            return await fn(*args)\n        return outer\n"
    "    @functools.wraps(fn)\n    def inner(*args):\n        result = fn(*args)\n        return result\n"
    "    return inner\n"
)
ASSIGNED = (
    "def deco(fn):\n    async def outer(*args):\n        return await fn(*args)\n"
    "    def inner(*args):\n        return fn(*args)\n"
    "    wrapper = outer if asyncio.iscoroutinefunction(fn) else inner\n    return functools.wraps(fn)(wrapper)\n"
)
WRAPS = "def deco(fn):\n    def inner(*args, **kwargs):\n        {}\n    return inner\n"
PASSED = WRAPS.format("return fn(*args)")
CALLED = f"@deco\n{LOAD}def f():\n    return load()\n"


# -- what a call gives -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("decorator", "use"),
    [
        (BOTH, "@deco"),
        (f"def make(name):\n{indent(BOTH, '    ')}    return deco\n", "@make(1)"),
        (ASSIGNED, "@deco"),
        (PASSED, "@deco"),
        ("def deco(fn):\n    print(fn)\n    fn.tag = 1\n    return fn\n", "@deco"),
        ("def make(name):\n    def deco(fn):\n        return fn\n    return deco\n", "@make('x')"),
        ("import tenacity\n", "@tenacity.retry(stop=1)"),
        ("from tenacity import retry\n", "@retry"),
        ("import backoff\n", "@backoff.on_exception(1, 2)"),
        ("from typing_extensions import deprecated\n", "@deprecated('x')"),
        ("from pydantic import validate_call\n", "@validate_call"),
        # A coroutine of its own that awaits, whatever runs it.
        (BOTH.replace("await fn(*args)", "await asyncio.wait_for(fn(*args), 1)"), "@deco"),
        (BOTH.replace("return await fn(*args)", "call = fn(*args)\n            return await call"), "@deco"),
        ("def deco(fn):\n    async def inner(*args):\n        return await fn(*args)\n    return inner\n", "@deco"),
        # What it returns is made by another function, or by a call of one.
        (f"{BOTH}def make(name):\n    return deco\n", "@make(1)"),
        (
            f"def _make(kind, name):\n{indent(BOTH, '    ')}    return deco\ndef make(*p):\n    return _make('x', p)\n",
            "@make(1)",
        ),
        (f"def make(name):\n{indent(BOTH, '    ')}    return deco\nok = make(1)\n", "@ok"),
        (
            f"def make(name):\n{indent(BOTH, '    ')}    return deco\ndef two():\n    ok = make(1)\n    return ok\n",
            "@two()",
        ),
        (f"{BOTH}def other(fn):\n    return deco(fn)\n", "@other"),
        (f"{BOTH}def other(fn):\n    result = deco(fn=fn)\n    return result\n", "@other"),
        (f"def make(name):\n{indent(BOTH, '    ')}    return deco\ndef other(fn):\n    return make(1)(fn)\n", "@other"),
        ("def deco(fn):\n    return partial(fn, 1)\n", "@deco"),
    ],
)
def test_a_decorator_that_gives_the_coroutine(tmp_path: Path, decorator: str, use: str) -> None:
    """A call of the function gives its coroutine, so the caller is converted as for any other function."""
    a = source_analysis(tmp_path, f"{decorator}{use}\n{LOAD}def f():\n    return load()\n")
    assert {"load", "f"} <= names(a)
    assert awaited(a) == [KWIK, "load()"]
    assert (blocked(a), a.entries) == ([], ())


@pytest.mark.parametrize(
    ("decorator", "use"),
    [
        # What runs is not known, or not the function.
        ("", "@wrap"),
        (WRAPS.format("return 1"), "@deco"),
        (WRAPS.format("return wrap(fn)(*args)"), "@deco"),
        (BOTH.replace("inspect.iscoroutinefunction(fn)", "made()"), "@deco"),
        ("def make(n):\n    return make(n)\n", "@make(1)"),
        ("def deco(fn):\n    return deco(fn)\n", "@deco"),
        ("def deco(fn):\n    return wrap(fn)\n", "@deco"),
    ],
)
def test_a_decorator_that_may_give_something_else(tmp_path: Path, decorator: str, use: str) -> None:
    """The caller has to be edited: it is one finding, with the function and its decorator."""
    source = f"{decorator}{use}\n{LOAD}def f():\n    load()\n    return load()\n"
    a = source_analysis(tmp_path, source)
    assert "load" in names(a)
    assert "f" not in names(a)
    assert [item for item in blocked(a) if item[0] == "load()"] == [("load()", "CV022")] * 2
    [entry] = [entry for entry in a.entries if "`app.m.f`" in entry.message]
    assert (entry.code, "`app.m.load`" in entry.message, use.partition("(")[0][1:] in entry.message) == (
        "CV022",
        True,
        True,
    )


# -- what a wrapper does around it -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "return fn(*args)",
        "x = fn(*args)\n        return x",
        "x: int = fn(*args)\n        return x",
        "'''Text.'''\n        return fn(*args)",
        "kwargs.setdefault('limit', 10)\n        return fn(*args, **kwargs)",
        "args = args[1:]\n        kwargs['n'] = len(args)\n        return fn(*args, **kwargs)",
        "if 'n' not in kwargs:\n            kwargs['n'] = dict(a=1)\n        return fn(*args, **kwargs)",
        "new = {**kwargs, 'a': 1}\n        new.update(b=2)\n        return fn(*args, **new)",
        # What runs before the call runs before the function, as it did.
        "made()\n        return fn(*args)",
        "print(1)\n        x = fn(*args)\n        return x",
        "inner.calls += 1\n        return fn(*args)",
        "LOCK['n'] = 1\n        return fn(made(), *args)",
        "if not args:\n            raise made()\n        return fn(*args)",
        "with LOCK:\n            made()\n        return fn(*args)",
        "for _ in args:\n            made()\n        return fn(*args)",
        "try:\n            made()\n        except KeyError:\n            raise made()\n        return fn(*args)",
        "if args:\n            made()\n            return fn(*args)\n        made()\n        return fn()",
        "match args:\n            case []:\n                return fn()\n        return fn(1)",
        "if args:\n            x = fn(*args)\n        else:\n            x = fn()\n        return x",
    ],
)
def test_a_wrapper_that_only_passes_the_coroutine_on(tmp_path: Path, body: str) -> None:
    """Around a coroutine that nothing awaits it does what it did."""
    a = source_analysis(tmp_path, f"LOCK = made()\n{WRAPS.format(body)}{CALLED}")
    assert (names(a), awaited(a), blocked(a)) == ({"load", "f"}, [KWIK, "load()"], [])


@pytest.mark.parametrize(
    ("body", "text"),
    [
        (
            "try:\n            return fn(*args)\n        except ValueError as e:\n            raise made() from e",
            "handles",
        ),
        ("try:\n            return fn(*args)\n        finally:\n            made()", "`finally`"),
        ("start = made()\n        result = fn(*args)\n        made(start)\n        return result", "after it"),
        ("with LOCK:\n            return fn(*args)", "`LOCK`"),
        ("import contextlib\n        with contextlib.suppress(KeyError):\n            return fn(*args)", "suppress"),
        (
            (
                "for _ in range(3):\n            try:\n                return fn(*args)\n"
                "            except ValueError:\n                continue\n        raise made()"
            ),
            "repeats",
        ),
        ("x = fn(*args)\n        if made():\n            pass\n        return x", "after it"),
        ("x = fn(*args)\n        with LOCK:\n            return x", "after it"),
        ("for x in args:\n            y = fn(x)\n        return y", "repeats"),
        ("while made():\n            return fn(*args)\n        return fn()", "repeats"),
        ("def call():\n            return fn(*args)\n        return call()", "in a function of its own"),
        ("x = fn(*args)\n        made(x)\n        return x", "what it gives"),
        ("return [fn(*args)]", "what it gives"),
        ("return fn(fn(*args))", "what it gives"),
        ("return fn(*args) or 1", "what it gives"),
        ("if args:\n            return 1\n        return fn(*args)", "something else"),
        ("if args:\n            return fn(*args)", "something else"),
        ("match args:\n            case []:\n                return fn()", "something else"),
        (
            "try:\n            made()\n        except KeyError:\n            return None\n        return fn(*args)",
            "something else",
        ),
        ("if fn(*args):\n            return fn()\n        return fn(*args)", "what it gives"),
        ("with fn(*args) as x:\n            return x", "what it gives"),
    ],
)
def test_a_wrapper_that_does_more(tmp_path: Path, body: str, text: str) -> None:
    """The callers await, which is right once the wrapper does, and the wrapper is one finding."""
    a = source_analysis(tmp_path, f"LOCK = made()\n{WRAPS.format(body)}{CALLED}")
    assert (names(a), awaited(a)) == ({"load", "f"}, [KWIK, "load()"])
    [entry] = a.entries
    assert (entry.code, "`app.m.deco.<locals>.inner`" in entry.message) == ("CV022", True)
    assert text in entry.message
    assert "`async def` wrapper" in (entry.fix or "")
    assert [item.cause is None for item in a.blocked].count(True) == 1


def test_what_a_wrapper_does_is_said_once(tmp_path: Path) -> None:
    """The code of a handler is what handles it."""
    body = (
        "try:\n            return fn(*args)\n        except KeyError:\n            made()\n            raise\n"
        "        finally:\n"
    )
    a = source_analysis(tmp_path, WRAPS.format(f"{body}            made()") + CALLED)
    assert ": it handles what it raises and runs `finally` after it, and gets" in a.entries[0].message
    a = source_analysis(tmp_path, WRAPS.format("x = made(fn(*args))\n        return x") + CALLED)
    assert ": it works on what it gives, and gets" in a.entries[0].message


@pytest.mark.parametrize(
    ("source", "decorator"),
    [
        # A call of the wrapper may not run it, or not at once.
        (PASSED.replace("    def inner", "    @functools.lru_cache\n    def inner"), "@deco"),
        (PASSED.replace("    def inner", "    @made()\n    def inner"), "@deco"),
        (WRAPS.format("yield fn(*args)"), "@deco"),
        # What it calls is something else.
        (WRAPS.format("fn = made(fn)\n        return fn(*args)"), "@deco"),
        (PASSED.replace("    def inner", "    fn = made(fn)\n    def inner"), "@deco"),
        ("def deco(fn):\n    def inner(*args):\n        return made(*args)\n    return inner\n", "@deco"),
        # What makes the decorator gives a coroutine or a generator, and no decorator.
        (f"async def make():\n{indent(PASSED, '    ')}    return deco\n", "@make()"),
        (f"def make():\n{indent(PASSED, '    ')}    yield deco\n", "@make()"),
        (f"def make():\n{indent(PASSED, '    ')}    yield 1\n    return deco\n", "@make()"),
        ("async def deco(fn):\n    return fn\n", "@deco"),
        ("def deco(fn):\n    yield fn\n", "@deco"),
        ("def deco(other=None, *, fn=None):\n    return fn\n", "@deco"),
        (f"{PASSED}def other(fn):\n    return deco(fn, 1)\ndef deco(fn, *, name):\n    return name\n", "@other"),
    ],
)
def test_a_decorator_that_is_not_understood(tmp_path: Path, source: str, decorator: str) -> None:
    """The calls of the function are not proven to give its coroutine."""
    a = source_analysis(tmp_path, f"{source}{decorator}\n{LOAD}def f():\n    load()\n")
    assert "f" not in names(a)
    assert ("load()", "CV022") in blocked(a)


def test_a_function_that_is_passed_on_by_name(tmp_path: Path) -> None:
    """The decorator that gets it has it in another place."""
    source = "def wrap_it(name, fn):\n    def inner(*args):\n        return fn(*args)\n    return inner\n"
    for call in ("wrap_it(fn=fn, name='x')", "wrap_it('x', fn)"):
        a = source_analysis(tmp_path, f"{source}def deco(fn):\n    return {call}\n@deco\n{LOAD}def f():\n    load()\n")
        assert (awaited(a), a.blocked) == ([KWIK, "load()"], ())
    a = source_analysis(
        tmp_path, f"{source}def deco(fn):\n    return wrap_it(fn, made())\n@deco\n{LOAD}def f():\n    load()\n"
    )
    assert ("load()", "CV022") in blocked(a)


def test_a_wrapper_that_starts_a_task(tmp_path: Path) -> None:
    """The task awaits the coroutine."""
    body = "async def inner(*args):\n        return await made().{}(fn(*args))\n"
    for method, left in (("create_task", []), ("other", [("fn(*args)", "CV022")])):
        source = f"def deco(fn):\n    {body.format(method)}    return inner\n@deco\n{LOAD}def f():\n    load()\n"
        assert blocked(source_analysis(tmp_path, source)) == left


THREADED = (
    "import inspect\nfrom asgiref.sync import sync_to_async\n"
    "def deco(fn):\n    async def inner(*args):\n        {}\n    return inner\n"
)
SAVE = (
    "@deco\ndef save(s: Session):\n    s.commit()\n@router.get('/')\nasync def route(s: Session):\n    await save(s)\n"
)
IN_THREADS = [
    "asyncio.to_thread(fn, *args)",
    "anyio.to_thread.run_sync(partial(fn, *args))",
    "asyncio.get_running_loop().run_in_executor(None, fn, *args)",
    "sync_to_async(fn)(*args)",
    "sync_to_async(partial(fn, *args), thread_sensitive=False)()",
]


@pytest.mark.parametrize("call", IN_THREADS)
def test_an_async_wrapper_that_calls_the_function_in_a_thread(tmp_path: Path, call: str) -> None:
    """Nothing awaits the coroutine that the thread gives back, so nothing is saved: the wrapper has one entry."""
    a = source_analysis(tmp_path, THREADED.format(f"return await {call}") + SAVE)
    assert (names(a), awaited(a), blocked(a)) == ({"save"}, ["s.commit()"], [(call, "CV022")])
    [entry] = a.entries
    assert "`app.m.deco.<locals>.inner` uses `app.m.save` without awaiting: it runs it in a thread" in entry.message
    assert "`inspect.iscoroutinefunction`" in (entry.fix or "")


@pytest.mark.parametrize(
    "use",
    [
        "n = await save(s)",
        "await asyncio.gather(save(s), save(s))",
        "jobs = [save(s)]\n    await asyncio.gather(*jobs)",
    ],
)
def test_a_call_that_gave_the_coroutine_of_a_wrapper(tmp_path: Path, use: str) -> None:
    """It is awaited or run as before, whatever the function returns."""
    save = SAVE.replace("s.commit()\n", "s.commit()\n    return 1\n").replace("await save(s)", use)
    a = source_analysis(tmp_path, THREADED.format(f"return await {IN_THREADS[0]}") + save)
    assert (awaited(a), blocked(a)) == (["s.commit()"], [(IN_THREADS[0], "CV022")])


COMMAND = "def command(fn):\n    def inner(*args):\n        return asyncio.run(fn(*args))\n    return inner\n"
ASKS_FIRST = COMMAND.replace(
    "        return", "        if not asyncio.iscoroutinefunction(fn):\n            return fn(*args)\n        return"
)
SEED = "@command\nasync def seed(n=1):\n    return await made(n)\n"
STARTS_LOOP = [("asyncio.run(fn(*args))", "CV030")]
CALLS_SEED = f"{COMMAND}{SEED}{{}}\ndef call(s: Session):\n    s.flush()\n    return seed(1)\n"


@pytest.mark.parametrize(
    ("source", "left"),
    [
        (f"{COMMAND}{SEED}", []),
        (f"{COMMAND}{SEED}{SEED.replace('seed', 'more')}seed(2)\n", []),
        (f"{COMMAND.replace('fn(*args)', 'fn(*args), debug=True')}{SEED}", []),
        (CALLS_SEED.format(""), []),
        # it has another way for the functions that stay sync
        (f"{ASKS_FIRST}{SEED}@command\ndef load():\n    return 1\n", []),
        # once this one is a coroutine, an event loop runs already where the wrapper starts another one
        (CALLS_SEED.format("@router.get('/')"), STARTS_LOOP),
        (f"{COMMAND}{SEED}async def main():\n    return seed(1)\n", STARTS_LOOP),
        # nothing says who calls it from a table, or what a function of the project does with it
        (f"{COMMAND}{SEED}JOBS = {{'a': seed}}\n{ROUTE}session.flush()\n    JOBS['a'](1)\n", STARTS_LOOP),
        (f"{COMMAND}{SEED}def call(fn):\n    fn(1)\n{ROUTE}session.flush()\n    call(seed)\n", STARTS_LOOP),
    ],
)
def test_a_wrapper_that_runs_coroutine_functions(tmp_path: Path, source: str, left: list[tuple[str, str]]) -> None:
    """As that of a command: what is under it was a coroutine function before, and sync code calls the wrapper."""
    assert blocked(source_analysis(tmp_path, source)) == left


@pytest.mark.parametrize("deco", ["def deco(fn):\n    return sync_to_async(fn)\n", "deco = sync_to_async\n"])
def test_a_decorator_of_a_library_that_uses_a_thread(tmp_path: Path, deco: str) -> None:
    """It refuses a coroutine function where it is used, before anything of it runs."""
    assert codes(source_analysis(tmp_path, f"from asgiref.sync import sync_to_async\n{deco}{SAVE}")) == []


def test_an_async_wrapper_that_does_what_that_entry_says(tmp_path: Path) -> None:
    """The thread is for the functions that stay sync, and it is right for one that does."""
    body = (
        f"if inspect.iscoroutinefunction(fn):\n            return await fn(*args)\n        return await {IN_THREADS[0]}"
    )
    a = source_analysis(tmp_path / "both", THREADED.format(body) + SAVE)
    assert (names(a), a.blocked) == ({"save"}, ())
    idle = SAVE.replace("s.commit()", "return made(1)")
    a = source_analysis(tmp_path / "idle", THREADED.format(f"return await {IN_THREADS[0]}") + idle)
    assert (names(a), a.blocked) == (set(), ())


def test_a_decorator_written_in_the_class_that_uses_it(tmp_path: Path) -> None:
    """Without an object before its name it has no ``self``."""
    source = (
        f"class K:\n{indent(PASSED, '    ')}    @deco\n    def go(self):\n        return {KWIK}\n"
        "    def make(self, fn):\n        def inner(*args):\n            return fn(*args)\n        return inner\n"
        f"k = K()\n@k.make\n{LOAD}def f():\n    k.go()\n    load()\n"
    )
    a = source_analysis(tmp_path, source)
    assert (names(a), awaited(a), blocked(a)) == ({"K.go", "load", "f"}, [KWIK, KWIK, "k.go()", "load()"], [])


def test_a_wrapper_around_several_functions(tmp_path: Path) -> None:
    """It is one finding, whatever it is around."""
    source = (
        f"{WRAPS.format('return [fn(*args)]')}@deco\n{LOAD}@deco\n{LOAD.replace('load', 'more')}@deco\ndef no(): ...\n"
    )
    a = source_analysis(tmp_path, f"{source}def f():\n    load()\n    more()\n    no()\n")
    assert (names(a), codes(a)) == ({"load", "more", "f"}, ["CV022"])
    assert all(f"`app.m.{name}`" in a.entries[0].message for name in ("load", "more"))


AFTER = (
    "def deco(fn):\n    def inner({}):\n        r = fn(session, *args)\n"
    "        session.commit()\n        return r\n    return inner\n"
)
BEFORE = AFTER.replace("r = fn(session, *args)", "if not session.scalar(1):\n            raise made()").replace(
    "session.commit()\n        return r", "return fn(session, *args)"
)


@pytest.mark.parametrize("parameters", ["session, *args", "session: Session, *args"])
def test_a_wrapper_that_uses_the_session_before(tmp_path: Path, parameters: str) -> None:
    """The call is right where it is, and what it does before is a finding of its own."""
    source = BEFORE.format(parameters)
    for body in ("session.flush()", "return session.info"):
        a = source_analysis(tmp_path, f"{source}@deco\ndef load(session: Session):\n    {body}\n{ROUTE}load(session)\n")
        assert (names(a), "load(session)" in awaited(a)) == ({"load", "route"}, True)
        [item] = a.blocked
        assert (text_at(a, item.site), item.code) == ("session.scalar(1)", "CV030")
        assert "`async def` wrapper" in (item.fix or "")


@pytest.mark.parametrize("parameters", ["session, *args", "session: Session, *args"])
@pytest.mark.parametrize(("wrapper", "use"), [(AFTER, "session.commit()")])
def test_a_wrapper_that_uses_the_session(tmp_path: Path, wrapper: str, use: str, parameters: str) -> None:
    """What it does with the session is covered by the finding of the wrapper."""
    source = wrapper.format(parameters)
    for body in ("session.flush()", "return session.info"):
        # Also the function around which it does so is converted: an ``async def`` wrapper needs one.
        a = source_analysis(tmp_path, f"{source}@deco\ndef load(session: Session):\n    {body}\n{ROUTE}load(session)\n")
        assert names(a) == {"load", "route"}
        assert ("load(session)" in awaited(a), codes(a)) == (True, ["CV022"])
        [cause] = [item for item in a.blocked if item.cause is None]
        assert text_at(a, cause.site) == "fn(session, *args)"
        others = [item for item in a.blocked if item.cause is not None]
        assert [(text_at(a, item.site), item.code, item.cause) for item in others] == [(use, "CV022", cause.site)]


METHODS = (
    "class Service:\n    def __init__(self, session: Session, name: str):\n        self.session = session\n"
    "    @deco\n    def idle(self):\n        return 1\n    @deco\n    def load(self, more=None):\n"
    "        return self.session.scalar(1)\n"
)


@pytest.mark.parametrize(
    ("parameters", "call", "use"),
    [
        ("self, *args", "fn(self, *args)", "self.session.commit()"),
        ("*args", "fn(*args)", "args[0].session.commit()"),
        ("service: 'Service'", "fn(service)", "service.session.commit()"),
    ],
)
@pytest.mark.parametrize("method", ["idle", "load"])
def test_a_wrapper_that_uses_the_session_of_an_object(
    tmp_path: Path, parameters: str, call: str, use: str, method: str
) -> None:
    """The object has one as a parameter may be one, also when the method itself awaits nothing."""
    wrapper = f"def deco(fn):\n    def inner({parameters}):\n        r = {call}\n        {use}\n        return r\n"
    a = source_analysis(
        tmp_path, f"{wrapper}    return inner\n{METHODS}{ROUTE}service = Service(session, '')\n    service.{method}()\n"
    )
    assert names(a) == {f"Service.{method}", "route"}
    assert f"service.{method}()" in awaited(a)
    assert set(blocked(a)) == {(call, "CV022"), (use, "CV022")}
    [entry] = a.entries
    assert "`AsyncSession.commit`" in entry.message


def test_a_wrapper_that_uses_the_session_of_the_context_of_an_object(tmp_path: Path) -> None:
    """The class says what the attributes in between are."""
    wrapper = "def deco(fn):\n    def inner(self, *args):\n        r = fn(self, *args)\n        {}.commit()\n"
    service = (
        "class Service:\n    def __init__(self, {0}):\n        self.{1} = {1}\n    @deco\n    def idle(self): ...\n"
    )
    for use, given in (("self.ctx.session", "ctx: Context"), ("self.repo.ctx.session", "repo: Repo")):
        source = (
            f"{wrapper.format(use)}        return r\n    return inner\n{service.format(given, given.partition(':')[0])}"
        )
        source += "class Repo:\n    def __init__(self, ctx: Context):\n        self.ctx = ctx\n"
        a = source_analysis(tmp_path, f"{source}{ROUTE}use(made())\ndef use(service: Service):\n    service.idle()\n")
        assert "Service.idle" in names(a)
        assert blocked(a) == [("fn(self, *args)", "CV022"), (f"{use}.commit()", "CV022")]
        [entry] = a.entries
        assert "`AsyncSession.commit`" in entry.message


def test_a_wrapper_that_uses_an_object_without_a_session(tmp_path: Path) -> None:
    """There is nothing to await on it, nor on one that is given a sync session."""
    wrapper = "def deco(fn):\n    def inner(self):\n        self.session.commit()\n        return fn(self)\n"
    plain = "class Service:\n    def __init__(self, session):\n        self.session = session\n"
    source = f"{wrapper}    return inner\n{plain}    @deco\n    def load(self):\n        return 1\n{ROUTE}"
    assert source_analysis(tmp_path, f"{source}Service(made()).load()\n").blocked == ()
    assert source_analysis(tmp_path, f"{source}Service(Session(eng)).load()\n").blocked == ()
    # What it is given shows the session, when nothing in the class does.
    a = source_analysis(tmp_path, f"{source}Service(session).load()\n")
    assert blocked(a) == [("self.session.commit()", "CV030")]


def test_a_pair_that_is_there_twice(tmp_path: Path) -> None:
    """Its sync variant runs where the outer one gets a plain wrapper, although the inner one does not run it."""
    guard = (
        "import inspect\ndef guard(fn):\n    async def outer(session: Session):\n        return await fn(session)\n"
        "    def inner(session: Session):\n        session.scalar(1)\n        return fn(session)\n"
        "    return outer if inspect.iscoroutinefunction(fn) else inner\n"
    )
    source = f"{guard}{PASSED}@guard\n@deco\n@guard\ndef load(session: Session):\n    session.flush()\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}load(session)\n")
    assert names(a) == {"load", "route"}
    assert blocked(a) == [("session.scalar(1)", "CV030")]


def test_a_wrapper_around_a_callback(tmp_path: Path) -> None:
    """The function cannot be converted, and no call shows the session: its own annotation does."""
    source = f"{AFTER.format('session, *args')}@deco\ndef load(session: Session):\n    return session.info\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}list(map(load, [session]))\n")
    assert (a.to_async, blocked(a)) == (frozenset(), [("session.commit()", "CV030")])


def test_a_wrapper_that_uses_a_session_of_an_untyped_function(tmp_path: Path) -> None:
    """The call of the function shows what the wrapper gets."""
    source = f"{AFTER.format('session, *args')}@deco\ndef load(db):\n    return 1\n"
    a = source_analysis(tmp_path, f"{source}{ROUTE}load(session)\n")
    assert ("session.commit()", "CV030") in blocked(a)


@pytest.mark.parametrize(
    ("code", "left"),
    [
        (KWIK, KWIK),
        ("more()", "more()"),
        ("asyncio.run(fetch())", "asyncio.run(fetch())"),
    ],
)
def test_a_wrapper_that_needs_a_coroutine(tmp_path: Path, code: str, left: str) -> None:
    """The function it is around is converted, for an ``async def`` wrapper to be chosen, and not the wrapper."""
    wrapper = WRAPS.format(f"{code}\n        return fn(*args)")
    source = f"async def fetch(): ...\n{LOAD.replace('load', 'more')}{wrapper}"
    a = source_analysis(tmp_path, f"{source}@deco\ndef load():\n    return 1\nasync def f():\n    load()\n")
    assert names(a) == {"load", "more"}
    assert awaited(a) == [KWIK, "load()"]
    assert (blocked(a), codes(a)) == ([(left, "CV030")], [])


def test_a_wrapper_of_code_that_stays_sync(tmp_path: Path) -> None:
    """Nothing is said of it, and a function that shares it is converted all the same."""
    wrapper = AFTER.format("session: Session, *args")
    kept = (
        "from app.m import deco\n@deco\ndef old(session: Session):\n    session.flush()\n"
        "def run():\n    old(Session(eng))\n"
    )
    a = source_analysis(tmp_path, wrapper, kept=kept)
    assert (a.to_async, a.blocked) == (frozenset(), ())
    a = source_analysis(tmp_path, f"{wrapper}@deco\n{READ}{ROUTE}read(session)\n", kept=kept)
    assert (names(a), codes(a), a.split_needed) == ({"read", "route"}, ["CV022"], {})


GET_DB = (
    "@deco\ndef get_db():\n    db = create_session(create_engine(1))\n    yield db\n    db.close()\n"
    "@router.get('/')\ndef route(db: Session = Depends(get_db)):\n    db.flush()\n"
)


@pytest.mark.parametrize(
    ("body", "is_reported"),
    [
        ("return fn(*args)", False),
        ("try:\n            return fn(*args)\n        except ValueError as e:\n            raise made() from e", False),
        ("with made():\n            return fn(*args)", False),
        ("result = fn(*args)\n        made()\n        return result", False),
        ("yield from fn(*args)", True),
        ("for db in fn(*args):\n            yield db", True),
        ("result = fn(*args)\n        return next(result)", True),
        ("return list(fn(*args))", True),
    ],
)
def test_a_wrapper_around_a_generator(tmp_path: Path, body: str, *, is_reported: bool) -> None:
    """Its call runs nothing of it, so only a wrapper that reads what it gives has to change, and by ``async for``."""
    a = source_analysis(tmp_path, WRAPS.format(body) + GET_DB)
    assert names(a) == {"get_db", "route"}
    assert codes(a) == ["CV022"] * is_reported
    assert all("`async for`" in (entry.fix or "") for entry in a.entries)
    assert [text for text, _ in blocked(a)] == ["fn(*args)"] * is_reported


def test_a_library_that_gets_a_wrapper_around_a_generator(tmp_path: Path) -> None:
    """It had nothing to retry before."""
    source = f"from tenacity import retry\n{PASSED}{GET_DB.replace('@deco', '@retry(stop=1)' + chr(10) + '@deco')}"
    assert source_analysis(tmp_path, source).blocked == ()


# -- several decorators ----------------------------------------------------------------------------------------


TIMED = BOTH.replace(
    "        result = fn(*args)\n        return result\n",
    "        result = fn(*args)\n        made()\n        return result\n",
).replace("deco", "timed")


@pytest.mark.parametrize(
    ("decorators", "expected"),
    [
        ("@timed\n", None),
        ("@timed\n@timed\n", None),
        ("@audit\n@timed\n", None),
        ("@timed\n@again\n", None),
        ("@timed\n@part\n", None),
        # The pair gets a plain function that returns a coroutine, and takes it for a sync one.
        ("@timed\n@audit\n", "app.m.timed.<locals>.inner"),
        ("@again\n@audit\n", "app.m.load"),
        ("@again\n@timed\n@audit\n@timed\n", "both"),
        ("@old\n@audit\n", None),
    ],
)
def test_a_stack_of_decorators(tmp_path: Path, decorators: str, expected: str | None) -> None:
    """Only one that is given a coroutine function runs its async variant."""
    defined = (
        "from tenacity import retry as again\nfrom warnings import deprecated\nold = deprecated('x')\n"
        f"{TIMED}{PASSED.replace('deco', 'audit')}def part(fn):\n    return partial(fn)\n"
    )
    if "@old" in decorators:
        decorators = decorators.replace("@old", "@deprecated('x')")
    a = source_analysis(tmp_path, f"{defined}{decorators}{LOAD}def f():\n    return load()\n")
    assert {"load", "f"} <= names(a)
    assert "load()" in awaited(a)
    if expected == "both":
        assert codes(a) == ["CV022", "CV022"]
    elif expected is None:
        assert (blocked(a), a.entries) == ([], ())
    else:
        [entry] = a.entries
        assert (entry.code, f"`{expected}`" in entry.message) == ("CV022", True)
        assert "`app.m.audit.<locals>.inner`" in f"{entry.message} {entry.fix}"


def test_the_sync_variant_of_a_pair_does_not_run_around_a_coroutine(tmp_path: Path) -> None:
    """What it awaits converts the function it is around, whose coroutine then goes to the other variant."""
    pair = (
        "import inspect\ndef guard(fn):\n    if inspect.iscoroutinefunction(fn):\n"
        "        async def outer(session: Session):\n            session.scalar(2)\n"
        "            return await fn(session)\n        return outer\n"
        "    def inner(session: Session):\n        session.scalar(1)\n        return fn(session)\n    return inner\n"
    )
    a = source_analysis(tmp_path, f"{pair}@guard\ndef load(session: Session):\n    return 1\n{ROUTE}load(session)\n")
    assert (names(a), awaited(a)) == ({"load", "route"}, ["session.scalar(2)", "load(session)"])
    assert (blocked(a), a.entries) == ([], ())


def test_the_async_variant_of_a_pair_around_a_plain_wrapper(tmp_path: Path) -> None:
    """It does not run yet, but will once the plain wrapper is corrected, so what it does is awaited."""
    pair = (
        "import inspect\ndef guard(fn):\n    if inspect.iscoroutinefunction(fn):\n"
        "        async def outer(session: Session):\n            session.scalar(2)\n"
        "            return await fn(session)\n        return outer\n"
        "    def inner(session: Session):\n        return [fn(session)]\n    return inner\n"
    )
    source = f"{pair}{PASSED}@guard\n@deco\ndef load(session: Session):\n    session.flush()\n{ROUTE}load(session)\n"
    a = source_analysis(tmp_path, source)
    assert awaited(a) == ["session.scalar(2)", "session.flush()", "load(session)"]
    assert codes(a) == ["CV022"]
    # As it does not run, it is no reason to convert the function.
    a = source_analysis(tmp_path, source.replace("    session.flush()", "    return 1"))
    assert (a.to_async, codes(a)) == (frozenset(), [])


def test_a_pair_around_a_generator(tmp_path: Path) -> None:
    """An async generator is no coroutine function either, so the sync variant runs."""
    source = PAIR.replace("pair", "deco")
    assert source_analysis(tmp_path, f"{source}{GET_DB}").blocked == ()
    a = source_analysis(tmp_path, f"{source.replace('return fn(*args)', 'return list(fn(*args))')}{GET_DB}")
    assert (blocked(a), codes(a)) == ([("fn(*args)", "CV022")], ["CV022"])


def test_an_async_variant_that_would_use_the_session(tmp_path: Path) -> None:
    """It does not run around a function that awaits nothing, so it is no reason to convert that one."""
    source = PAIR.replace("*args", "session").replace("return await", "session.scalar(1)\n        return await")
    a = source_analysis(tmp_path, f"{source}@pair\ndef load(session: Session):\n    return 1\n{ROUTE}load(session)\n")
    assert a.to_async == frozenset()


def test_the_sync_variant_of_a_pair_around_a_function_of_both_sides(tmp_path: Path) -> None:
    """The function has to be split, and so the variant, which runs around it as it is."""
    pair = (
        "import inspect\ndef guard(fn):\n    if inspect.iscoroutinefunction(fn):\n"
        "        async def outer(session: Session):\n            return await fn(session)\n        return outer\n"
        "    def inner(session: Session):\n        session.scalar(1)\n        return fn(session)\n    return inner\n"
        "@guard\ndef load(session: Session):\n    return 1\n"
    )
    kept = "from app.m import load\ndef report():\n    load(Session(eng))\n"
    a = source_analysis(tmp_path, f"{pair}{ROUTE}load(session)\n", kept=kept)
    assert (a.to_async, list(a.split_needed)) == (frozenset(), ["app.m.load"])
    assert (blocked(a), codes(a)) == ([("session.scalar(1)", "CV020")], ["CV020"])


PAIR = (
    "import inspect\ndef pair(fn):\n    async def outer(*args):\n        return await fn(*args)\n"
    "    def inner(*args):\n        return fn(*args)\n"
    "    return outer if inspect.iscoroutinefunction(fn) else inner\n"
)


def test_an_unknown_decorator_next_to_one_that_is_understood(tmp_path: Path) -> None:
    """Only what is not known of the stack is a finding, wherever it is in it."""
    for decorators in ("@made()\n@deco\n", "@deco\n@made()\n"):
        a = source_analysis(tmp_path, f"{PASSED}{decorators}{LOAD}def f():\n    load()\n")
        assert (names(a), blocked(a)) == ({"load"}, [("load()", "CV022")])
        assert "its decorator `vendor.made` may not give its coroutine" in a.entries[0].message


def test_a_library_above_a_pair_above_a_plain_wrapper(tmp_path: Path) -> None:
    """The pair gives the library a coroutine function once the plain wrapper is one, so that is what has to change."""
    source = f"from tenacity import retry\n{PASSED}{PAIR}@retry\n@pair\n@deco\n{LOAD}def f():\n    load()\n"
    a = source_analysis(tmp_path, source)
    assert awaited(a) == [KWIK, "load()"]
    [entry] = a.entries
    assert "`app.m.deco.<locals>.inner`" in entry.message
    assert "`app.m.deco.<locals>.inner`" in (entry.fix or "")


def test_the_closure_of_a_factory_under_a_decorator_that_is_understood(tmp_path: Path) -> None:
    """That the function is returned hides it, and not its decorator."""
    source = f"{PASSED}def make():\n    @deco\n{indent(READ, '    ')}    return read\n{ROUTE}make()(session)\n"
    a = source_analysis(tmp_path, source)
    [entry] = [entry for entry in a.entries if entry.code == "CV022"]
    assert "in a way that does not prove" in entry.message
    assert "decorator" not in entry.message


def test_a_decorator_of_the_project_calls_what_is_converted(tmp_path: Path) -> None:
    """Its wrapper has to await also when nothing says what the decorator gives."""
    deco = "def deco(fn):\n    def inner(*args):\n        return [fn(*args)]\n    return made() or inner\n"
    a = source_analysis(tmp_path, f"{deco}@deco\n{LOAD}def f():\n    load()\n")
    assert (names(a), blocked(a)) == ({"load"}, [("fn(*args)", "CV022"), ("load()", "CV022")])


def test_a_decorator_in_another_module(tmp_path: Path) -> None:
    """A variable that holds one is followed through its import."""
    guard = f"def make(name):\n{indent(BOTH, '    ')}    return deco\nok = make(1)\n"
    a = source_analysis(
        tmp_path,
        f"from app.guard import ok\nfrom app import guard\n@ok\n{CALLED.partition(chr(10))[2]}"
        f"@guard.ok\n{LOAD.replace('load', 'more')}def g():\n    more()\n",
        guard=guard,
    )
    assert {"load", "more", "f", "g"} <= names(a)
    assert a.entries == ()


def test_the_sync_variant_of_a_function_that_is_async_already(tmp_path: Path) -> None:
    """It does not run for that function, so nothing async leads to what a library makes run in it."""
    source = (
        "import inspect\nfrom sqlalchemy.ext.asyncio import AsyncSession\ndef guard(function):\n"
        "    if inspect.iscoroutinefunction(function):\n        async def async_wrapper(session: AsyncSession):\n"
        "            return await session.scalar(3) + await function(session)\n        return async_wrapper\n"
        "    def sync_wrapper(session: Session):\n        return session.scalar(3) + function(session)\n"
        "    return sync_wrapper\n"
        "@guard\ndef old(session: Session):\n    pass\n@guard\nasync def new(session: AsyncSession):\n    pass\n"
        "def script():\n    def inner():\n        return old(s)\n    copied(Session(eng), s)\n    return inner()\n"
        "class Own(Hook):\n    def check(self, session: Session):\n        return old(session)\n"
        "def copied(src: Session, dst: Session):\n    return dst.scalar(src.scalar(1))\n"
        "async def both(session: AsyncSession):\n    copied(session, session)\n"
    )
    a = source_analysis(tmp_path, source)
    assert [entry.message.split("`")[1] for entry in a.entries] == ["app.m.copied"]


ENDING = (
    "import inspect\nfrom sqlalchemy.ext.asyncio import AsyncSession\ndef guard(fn):\n"
    "    if inspect.iscoroutinefunction(fn):\n        async def outer(db, *args):\n"
    "            await db.commit()\n            return await fn(db, *args)\n        return outer\n"
    "    def inner(db, *args):\n        db.commit()\n        return fn(db, *args)\n    return inner\n"
)


@pytest.mark.parametrize("pair", [ENDING, ENDING.replace("outer", "wrapper").replace("inner", "wrapper")])
@pytest.mark.parametrize(
    ("function", "left"),
    [
        ("async def load(db: AsyncSession):\n    await db.flush()\n", []),
        ("async def load(db):\n    await db.flush()\n", []),
        ("def load(session: Session):\n    session.flush()\n", []),
        ("async def load(db: AsyncSession):\n    yield await db.scalar(1)\n", [("db.commit()", "CV030")]),
        ("def load(db: AsyncSession):\n    db.add(1)\n", [("db.commit()", "CV030")]),
    ],
)
def test_the_sync_variant_that_says_nothing_of_its_session(
    tmp_path: Path, pair: str, function: str, left: list[tuple[str, str]]
) -> None:
    """
    What calls the function gives it nothing, unless it runs: around a function that is no coroutine function.

    That code of the event loop writes the decorator on a function says nothing of its session either.
    """
    use = f"{ROUTE}load(session)\n    guard(made)\n"
    if function.startswith("async") and "yield" not in function:
        use = use.replace("def ", "async def ").replace("load(", "await load(")
    a = source_analysis(tmp_path, f"{pair}@guard\n{function}{use}")
    assert blocked(a) == left
    assert [entry.code for entry in report(a, a.facts.config)] == [code for _, code in left]


def test_the_sync_variant_around_a_function_that_stays_sync(tmp_path: Path) -> None:
    """It runs for a function that awaits nothing, and is given the async session of its callers then."""
    source = (
        "import inspect\nfrom sqlalchemy.ext.asyncio import AsyncSession\ndef guard(function):\n"
        "    if inspect.iscoroutinefunction(function):\n        async def async_wrapper(session: AsyncSession, n):\n"
        "            return await function(session, n)\n        return async_wrapper\n"
        "    def sync_wrapper(session: Session, n):\n        return function(session, n)\n    return sync_wrapper\n"
        "@guard\ndef plain(session: Session, n):\n    session.add(n)\n"
        "@guard\ndef load(session: Session, n):\n    return session.scalar(n)\n"
    )
    a = source_analysis(tmp_path / "a", f"{source}{ROUTE}load(session, 1)\n    plain(session, 2)\n")
    wrapper = "app.m.guard.<locals>.sync_wrapper"
    assert names(a) == {"load", "route"}
    assert a.retyped_functions[wrapper] == ("session",)
    # Nothing runs it when each function that it could be around becomes a coroutine.
    a = source_analysis(tmp_path / "b", f"{source}{ROUTE}load(session, 1)\n")
    assert wrapper not in a.retyped_functions


def test_a_closure_that_a_method_calls_which_a_wrapper_converts(tmp_path: Path) -> None:
    """The method is converted with one that has a session only in its wrapper, and its call leads there from async."""
    source = (
        "def saving(function):\n    def wrapper(self):\n        result = function(self)\n"
        "        self.session.flush()\n        return result\n    return wrapper\n"
        "def held(session: Session):\n    def read():\n        return session.scalar(1)\n    return read\n"
        "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def go(self):\n        return held(self.session)()\n"
        "class Left(Base):\n    @saving\n    def go(self):\n        return 1\n"
        f"{ROUTE}Left(session).go()\n"
    )
    a = source_analysis(tmp_path, source, kept="from app.m import held\ndef main():\n    made(held(Session(eng)))\n")
    assert names(a) >= {"Base.go", "Left.go", "route"}
    assert a.split_needed == {"app.m.held": ("app.m.Base.go", "app.kept.main")}
