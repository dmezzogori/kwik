"""Tests for the functions that may be given an async session where nothing in sight says so."""

from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.report_state import report
from kwik_migrate.report import Entry

from .snippets import HEADER, KWIK, LOAD, ROUTE, codes, names, source_analysis

PUT = "def put(session: Session, x):\n    session.execute(x)\n"
RETRY = "def with_retry(fn, *args):\n    return fn(*args)\n"
OWN = "    session.scalar(1)\n"
GO = f"{ROUTE}session.scalar(1)\n    {{}}\n"
SERVICE = "class Notes:\n    def put(self, session: Session, x):\n        session.execute(x)\n"
SAVE = "def save({}, session: Session):\n    svc.put(session, 1)\n"
HOLDER = "class Notes:\n    def __init__(self, session: Session): self.session = session\n"
HOLDER += "    def put(self, x):\n        self.session.execute(x)\n"


def kept(analysis: Analysis) -> list[Entry]:
    """Return the entries for the functions that stay sync and use a session."""
    found = report(analysis, analysis.facts.config)
    return [entry for entry in found if entry.code == "CV021"]


def line_of(source: str, text: str) -> int:
    """Return the number of the last line of a module with some code in it."""
    return max(n for n, line in enumerate((HEADER + source).splitlines(), 1) if text in line)


# -- a function that code out of sight may call ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (f"{PUT}{RETRY}{GO.format('with_retry(put, session, 1)')}", "with_retry(put, session"),
        (f"{PUT}{GO.format('made(put, session, 1)')}", "made(put, session"),
        (f"{PUT}{GO.format('made().add(partial(put, session))')}", "partial(put, session)"),
        (f"{PUT}{GO.format('made(put, ctx)')}", "made(put, ctx)"),
        (f"{PUT}T = {{'a': put}}\n{GO.format('T[made()](session, 1)')}", "T[made()](session"),
        (f"{PUT}STEPS = (put,)\n{GO.format('for step in STEPS: step(session, 1)')}", "step(session"),
        # A thread, or other code, that gets it from there.
        (f"{PUT}T = {{'a': put}}\n{GO.format('asyncio.to_thread(T[made()], session, 1)')}", "to_thread(T[made()]"),
        (
            f"{PUT}T = {{'a': put}}\n{GO.format('asyncio.to_thread(partial(T[made()]), session, 1)')}",
            "partial(T[made()])",
        ),
        (f"{PUT}T = [put]\n{GO.format('for step in T: made(step, session)')}", "made(step, session)"),
        (f"{PUT}T = [put]\n{GO.format('made(T[0]); asyncio.to_thread(T[0], session, 1)')}", "made(T[0])"),
        (f"{PUT}T = [put]\n{ROUTE}made(T[0])\n    session.scalar(1)\n    made(T[0], session)\n", "made(T[0], session)"),
        (f"{PUT}T = [put]\n{GO.format('job = partial(T[0], session); made(job, 1)')}", "partial(T[0], session)"),
        (
            (
                f"{PUT}class Spec:\n    def __init__(self, work): self.work = work\nT = [Spec(put)]\n"
                f"{GO.format('asyncio.to_thread(partial(T[0].work, session), 1)')}"
            ),
            "partial(T[0].work, session)",
        ),
        (
            f"{PUT}{RETRY}def go(db: Session):\n    with_retry(put, db, 1)\n{GO.format('go(session)')}",
            "with_retry(put, db",
        ),
        (
            f"{SERVICE}{SAVE.format('svc')}{GO.format('save(Notes(), session)')}",
            "svc.put(",
        ),
        (
            (
                "from typing import Protocol\nclass Putter(Protocol):\n    def put(self, session: Session, x): ...\n"
                f"{SERVICE}{SAVE.format('svc: Putter')}{GO.format('save(Notes(), session)')}"
            ),
            "svc.put(",
        ),
        # A method that its object keeps, with the session that the object has.
        *(
            (
                (
                    f"class Notes:\n    def __init__(self, session: Session):\n        self.session = session\n"
                    f"        self.steps = {{}}\n        {keeps}\n    def put(self):\n        self.session.execute(1)\n"
                    f"    def go(self):\n        self.steps['a']()\n{GO.format('Notes(session).go()')}"
                ),
                "self.steps['a']()",
            )
            for keeps in ("self.steps['a'] = self.put", "self.steps.update(a=self.put)")
        ),
        (f"{PUT}{GO.format("{'a': made}.get('b', put)(session, 1)")}", "{'a': made}.get("),
        (
            (
                f"{PUT}class Spec:\n    def __init__(self, work): self.work = work\n"
                f"def loose(one, db: Session):\n    one.work(db, 1)\n"
                f"{GO.format('one = Spec(put); loose(one, session)')}"
            ),
            "one.work(db, 1)",
        ),
        (
            (
                f"{PUT}class Spec:\n    def __init__(self, work): self.work = work\n"
                f"def loose(one, db: Session):\n    asyncio.to_thread(partial(one.work, db), 1)\n"
                f"{GO.format('one = Spec(put); loose(one, session)')}"
            ),
            "partial(one.work, db)",
        ),
        # What gets both is used from a script too.
        (
            (
                f"{PUT}class Spec:\n    def __init__(self, work): self.work = work\n"
                "    def run(self, session: Session):\n        self.work(session, 1)\n"
                f"def main():\n    Spec(made).run(Session(eng))\n{GO.format('Spec(put).run(session)')}"
            ),
            "self.work(session, 1)",
        ),
        # A method that its object finds by a name.
        (
            (
                "class Notes:\n    def __init__(self, session: Session):\n        self.session = session\n"
                "    def on_put(self):\n        self.session.execute(1)\n    def go(self, kind):\n"
                f"        getattr(self, f'on_{{kind}}')()\n{GO.format('Notes(session).go(1)')}"
            ),
            "getattr(self",
        ),
        # The session is that of the function around it, whatever runs this one.
        (
            f"{PUT}{ROUTE}def work():\n        made(put, session, 1)\n    made(work)\n    session.scalar(1)\n",
            "made(put, session",
        ),
        (f"{SERVICE}T = {{'a': Notes}}\n{GO.format('T[made()]().put(session, 1)')}", "T[made()]()"),
        (f"{HOLDER}T = [Notes]\n{GO.format('all_ = [Notes(session)]; all_[0].put(1)')}", "all_[0].put(1)"),
        (
            (
                f"{PUT}def run(engine, fn):\n    with session_scope(engine=engine) as db:\n"
                "        db.scalar(1)\n        fn(db, 1)\n"
                f"{GO.format('run(create_engine(1), put)')}"
            ),
            "fn(db, 1)",
        ),
    ],
)
def test_a_function_that_may_be_given_an_async_session(tmp_path: Path, source: str, call: str) -> None:
    """Its entry says so, and names the place that gives one away."""
    a = source_analysis(tmp_path, source)
    assert "put" not in names(a)
    [entry] = kept(a)
    assert entry.message.endswith(f"in line {line_of(source, call)}"), entry.message
    assert entry.severity == "edit"
    assert "gives an async session to what may be this function, or may call it" in entry.message
    assert "`async_roots`" in (entry.fix or "")


@pytest.mark.parametrize(
    "source",
    [
        PUT,  # nothing names it
        (
            f"{SERVICE.replace('put', 'run')}async def leaf(): ...\ndef go(session: Session):\n    session.flush()\n"
            f"    asyncio.run(leaf(session))\n{GO.format('go(session)')}"
        ),
        f"{PUT}{RETRY}def main():\n    with_retry(put, Session(eng), 1)\n",
        f"{PUT}T = {{'a': put}}\ndef main():\n    T['a'](Session(eng), 1)\n",
        f"{PUT}T = {{'a': put}}\n",
        f"{PUT}T = {{'a': put}}\n{GO.format('made(T, session)')}",
        f"{PUT}T = {{'a': put}}\n{GO.format('asyncio.to_thread(T[made()], 1)')}",
        f"{SERVICE}def main(svc):\n    svc.put(Session(eng), 1)\n",
        f"{SERVICE}{GO.format('made().get(session)')}",
        f"{SERVICE}def go(**options):\n    options = options or {{'a': 1}}\n    return options.put('a')\n",
        (
            f"import vendor\n{SERVICE}def go(client: vendor.Client, session: Session):\n    client.put(session, 1)\n"
            f"{GO.format('go(made(), session)')}"
        ),
    ],
)
def test_a_function_that_nothing_gives_an_async_session(tmp_path: Path, source: str) -> None:
    """Then it is a question as before."""
    [entry] = kept(source_analysis(tmp_path, source))
    assert (entry.severity, "nothing in sight runs it in the event loop" in entry.message) == ("review", True)


@pytest.mark.parametrize(
    ("source", "keeps"),
    [
        (f"{PUT}{ROUTE}event.listen(session, 'before_flush', put)\n    {{}}\n", "`sqlalchemy.event.listen`"),
        (
            f"{PUT}async def go(session: Session):\n    {KWIK}\n    await session.run_sync(put)\n    {{}}\n",
            "`run_sync`",
        ),
    ],
)
def test_a_function_that_sqlalchemy_runs_too(tmp_path: Path, source: str, keeps: str) -> None:
    """There it gets the sync session, and is right. A call that may give it an async one needs a version of its own."""
    assert kept(source_analysis(tmp_path / "a", source.format("session.scalar(1)"))) == []
    [entry] = kept(source_analysis(tmp_path / "b", source.format("made(put, session)")))
    line = line_of(source.format("made(put, session)"), "made(put")
    assert (entry.severity, entry.message.endswith(f"in line {line}")) == ("edit", True), entry.message
    assert (entry.fix or "").endswith(f"and keep this one for {keeps}")


def test_a_function_that_cannot_await(tmp_path: Path) -> None:
    """It cannot use an async session at all, and code that is not in sight may give it one."""
    source = f"@contextmanager\n{PUT}    yield\n{GO.format('made(put, session)')}"
    [entry] = kept(source_analysis(tmp_path, source))
    assert (entry.severity, "it cannot await" in entry.message) == ("edit", True)
    assert (entry.fix or "").startswith("give it a sync engine or session of its own")


@pytest.mark.parametrize(
    ("decorator", "line"),
    [
        ("@functools.singledispatch\ndef base(session: Session, x): ...\n@base.register\n", "@base.register"),
        ("ALL = []\ndef on(fn):\n    ALL.append(fn)\n    return fn\n@on\n", "ALL.append(fn)"),
        ("@wrap\n", "@wrap"),
    ],
)
def test_a_function_that_its_decorator_gives_away(tmp_path: Path, decorator: str, line: str) -> None:
    """What calls it may have an async session: that is a question, when nothing in sight says so."""
    source = f"{decorator}{PUT}{GO.format('')}"
    [entry] = kept(source_analysis(tmp_path, source))
    assert (entry.severity, f"in line {line_of(source, line)}," in entry.message) == ("review", True), entry.message
    assert "a decorator gives it to other code" in entry.message
    assert "which may call it with an async session" in entry.message
    assert "when async code runs it" in (entry.fix or "")


BY_KEY = (
    "ALL = {}\ndef on(key):\n    def deco(fn):\n        ALL[key] = fn\n        return fn\n    return deco\n@on(1)\n"
)
IN_LIST = "ALL = []\ndef on(fn):\n    ALL.append(fn)\n    return fn\n@on\n"
IN_OBJECT = (
    "class Bus:\n    def __init__(self): self.all = {}\n    def on(self, key):\n        def decorate(fn):\n"
    "            self.all.setdefault(key, []).append(fn)\n            return fn\n        return decorate\n"
    "    def emit(self, session: Session, key):\n        for one in self.all[key]:\n            one(session, 1)\n"
    "BUS = Bus()\n@BUS.on('a')\n"
)
SPECS = (
    "class Spec:\n    def __init__(self, run): self.run = run\n"
    "ALL = []\ndef on(fn):\n    ALL.append(Spec(fn))\n    return fn\n@on\n"
)
EACH = "for one in ALL: one({}, 1)"
WITH_SYNC = "def main():\n    with Session(eng) as s:\n        {}\n"


@pytest.mark.parametrize(
    ("decorator", "use", "call"),
    [
        (IN_LIST, EACH, "one({}, 1)"),
        (BY_KEY, "ALL[made()]({}, 1)", "ALL[made()]({}, 1)"),
        (BY_KEY, "fn = ALL.get(1); fn({}, 1)", "fn({}, 1)"),
        (BY_KEY, "[fn({}, 1) for fn in ALL.values()]", "fn({}, 1)"),
        (BY_KEY, "asyncio.to_thread(ALL[made()], {}, 1)", "asyncio.to_thread(ALL[made()], {}, 1)"),
        (IN_OBJECT, "BUS.emit({}, 'a')", "one(session, 1)"),
        (SPECS, "for spec in ALL: spec.run({}, 1)", "spec.run({}, 1)"),
        (
            "@functools.singledispatch\ndef base(session: Session, x): ...\n@base.register(int)\n",
            "base({}, 1)",
            "base({}, 1)",
        ),
    ],
)
def test_a_registry_that_code_in_sight_calls_from(tmp_path: Path, decorator: str, use: str, call: str) -> None:
    """With an async session, it is one to correct; with sync ones only, as in a script, there is none to correct."""
    source = f"{decorator}{PUT}{GO.format(use.format('session'))}"
    [entry] = kept(source_analysis(tmp_path / "async", source))
    place = f"in line {line_of(source, call.format('session'))}"
    assert (entry.severity, entry.message.endswith(place)) == ("edit", True), entry.message
    assert "gives an async session to what may be this function, or may call it" in entry.message
    for other in ("", GO.format("made(session)")):
        found = kept(
            source_analysis(
                tmp_path / f"sync{len(other)}", f"{decorator}{PUT}{WITH_SYNC.format(use.format('s'))}{other}"
            )
        )
        assert [entry.severity for entry in found] == ["review"] * len(found), found
        assert any("`app.m.put`" in entry.message for entry in found)


OF_SPEC = "class Spec:\n    def __init__(self, work): self.work = work\nALL = [Spec(put)]\n"


@pytest.mark.parametrize(
    "use",
    [
        "event.listen(session, 'before_flush', {})",
        "await session.run_sync({})",
        "await session.run_sync(partial({}, x=1))",
        "await call_sync(session, {}, 1)",
        "await call_sync(session, partial({}, x=1))",
    ],
)
@pytest.mark.parametrize(
    ("keeps", "item"),
    [(f"{PUT}ALL = {{'a': put}}\n", "ALL['a']"), (f"{PUT}{OF_SPEC}", "ALL[0].work"), (f"{BY_KEY}{PUT}", "ALL[1]")],
)
def test_a_function_of_a_table_that_gets_the_sync_session(tmp_path: Path, keeps: str, item: str, use: str) -> None:
    """It is right there, so that is no more than a question. A thread that gives it the async one is named."""
    start = f"from kwik.bridge import call_sync\n{keeps}async def go(session: Session):\n    {KWIK}\n"
    source = f"{start}    {use.format(item)}\n"
    [entry] = kept(source_analysis(tmp_path / "a", source))
    assert entry.severity == "review", entry.message
    thread = f"await asyncio.to_thread({item}, session, 1)"
    [entry] = kept(source_analysis(tmp_path / "b", f"{source}    {thread}\n"))
    line = line_of(f"{source}    {thread}\n", thread)
    assert (entry.severity, entry.message.endswith(f"in line {line}")) == ("edit", True), entry.message


EACH_ITEM, EACH_NAME = ("for key, one in ALL.items():", "one"), ("for key in ('a', 'b'):", "put")
LISTENING = "class Listening:\n    def __init__(self, session: Session): self.session = session\n"


@pytest.mark.parametrize(
    ("before", "use"),
    [
        ("", "{0} event.listen(session, key, {1})\n    session.flush()\n    {0} event.remove(session, key, {1})"),
        (
            "",
            (
                "{0} event.listen(session, key, {1})\n    try:\n        session.flush()\n"
                "    finally:\n        {0} event.remove(session, key, {1})"
            ),
        ),
        (
            "",
            "{0}\n        if not event.contains(session, key, {1}):\n            event.listen(session, key, {1})",
        ),
        (
            (
                f"{LISTENING}    def start(self):\n        {{0}} event.listen(self.session, key, {{1}})\n"
                "    def stop(self):\n        {0} event.remove(self.session, key, {1})\n"
            ),
            "one = Listening(session)\n    one.start()\n    session.flush()\n    one.stop()",
        ),
    ],
)
@pytest.mark.parametrize(("item", "found"), [(EACH_ITEM, ["review"]), (EACH_NAME, [])])
def test_a_listener_that_is_removed_again(
    tmp_path: Path, before: str, use: str, item: tuple[str, str], found: list[str]
) -> None:
    """What looks a listener up, or removes it, has the session for that, and does not call it."""
    source = f"{PUT}ALL = {{'a': put}}\n{before.format(*item)}async def go(session: Session):\n    {KWIK}\n"
    entries = kept(source_analysis(tmp_path, f"{source}    {use.format(*item)}\n"))
    assert [entry.severity for entry in entries] == found, entries


ATTACH = "def attach(session: Session, fn):\n    event.listen(session, 'before_flush', {})\n"
RUN = "async def attach(session: Session, fn):\n    await {}\n"


@pytest.mark.parametrize("item", ["ALL['a']", "put"])
@pytest.mark.parametrize(
    ("helper", "use", "is_given"),
    [
        (ATTACH.format("fn"), "attach(session, {})", False),
        (ATTACH.format("fn"), "attach(session, fn={})", False),
        (f"{ATTACH.format('fn')}def more(db: Session, fn):\n    attach(db, fn)\n", "more(session, {})", False),
        (
            "class Hub:\n    def attach(self, session: Session, fn):\n        event.listen(session, 'a', fn)\n",
            "Hub().attach(session, {})",
            False,
        ),
        (RUN.format("session.run_sync(fn)"), "await attach(session, {})", False),
        (RUN.format("call_sync(session, fn, 1)"), "await attach(session, {})", False),
        # What gives it to something else as well, or runs it, may give it the async one.
        (
            f"{RUN.format('session.run_sync(fn)')}    await asyncio.to_thread(fn, session)\n",
            "attach(session, {})",
            True,
        ),
        (f"{RUN.format('session.run_sync(fn)')}    fn(session)\n", "attach(session, {})", True),
        (RUN.format("asyncio.to_thread(fn, session)"), "await attach(session, {})", True),
        (RUN.format("session.run_sync(partial(fn, session))"), "await attach(session, {})", True),
    ],
)
def test_a_function_that_one_of_the_project_attaches(
    tmp_path: Path, helper: str, use: str, item: str, *, is_given: bool
) -> None:
    """It has the sync session there too, when that is all that is done with it."""
    source = f"from kwik.bridge import call_sync\n{PUT}ALL = {{'a': put}}\n{helper}"
    source += f"async def go(session: Session):\n    {KWIK}\n    {use.format(item)}\n"
    severities = {entry.severity for entry in kept(source_analysis(tmp_path, source))}
    assert severities <= {"review"} if not is_given else severities == {"edit"}


@pytest.mark.parametrize("item", ["ALL['a']", "put"])
@pytest.mark.parametrize(
    "use",
    [
        "event.listen(session, 'before_flush', {})",
        "await session.run_sync({})",
        "await call_sync(session, {})",
    ],
)
def test_a_function_that_has_the_async_session_before_it_is_lent_one(tmp_path: Path, use: str, item: str) -> None:
    """What is inside such a call gives it the async session all the same."""
    source = (
        f"from kwik.bridge import call_sync\n{PUT}ALL = {{'a': put}}\nasync def go(session: Session):\n    {KWIK}\n"
    )
    source += f"    {use.format(f'made({item}, session)')}\n"
    [entry] = kept(source_analysis(tmp_path, source))
    assert (entry.severity, entry.message.endswith(f"in line {line_of(source, 'made(')}")) == ("edit", True)


LATER = "ALL = {}\n"
EMITS = [
    ("def emit(key, *args):\n    ALL[key](*args)\n", "emit(1, {}, 1)"),
    ("def emit(key, **data):\n    ALL[key](**data)\n", "emit(1, session={}, x=1)"),
    ("def emit(key, *args, **data):\n    ALL[key](*args, **data)\n", "emit(1, {}, x=1)"),
    ("def emit(key, session):\n    ALL[key](session, 1)\n", "emit(1, {})"),
    ("def emit(key, session=None):\n    ALL[key](session, 1)\n", "emit(1, session={})"),
    ("from typing import Any\ndef emit(key, session: Any):\n    ALL[key](session, 1)\n", "emit(1, {})"),
    ("def emit(key, *args):\n    run(key, *args)\ndef run(key, *args):\n    ALL[key](*args)\n", "emit(1, {}, 1)"),
    ("def emit(key, *args):\n    for one in [ALL[key]]: one(*args)\n", "emit(1, {}, 1)"),
    (
        "class Hub:\n    def emit(self, key, *args):\n        ALL[key](*args)\nHUB = Hub()\n",
        "HUB.emit(1, {}, 1)",
    ),
    # One that passes its parameter on to itself, and two that call each other.
    ("def emit(key, *args):\n    emit(key, *args)\n    ALL[key](*args)\n", "emit(1, {}, 1)"),
    (
        "def emit(k, db):\n    db = db\n    other(k, db)\ndef other(k, db):\n    emit(k, db)\n    ALL[k](db, 1)\n",
        "emit(1, {})",
    ),
]


@pytest.mark.parametrize(
    ("emit", "is_given"),
    [
        ("ALL[key](ctx.session, 1)", True),
        ("ALL[key](ctx.user, 1)", False),
        ("emit(key, ctx.next)\n    ALL[key](ctx.session, 1)", True),
    ],
)
def test_an_event_bus_that_gets_a_context_without_a_type(tmp_path: Path, emit: str, *, is_given: bool) -> None:
    """The session of the context goes on to the handlers, and what else it has does not."""
    source = f"{BY_KEY}{PUT}def emit(key, ctx):\n    {emit}\n{GO.format('emit(1, ctx)')}"
    [entry] = kept(source_analysis(tmp_path, source))
    assert entry.severity == ("edit" if is_given else "review")


@pytest.mark.parametrize("kept_by", [f"{BY_KEY}{PUT}", f"{LATER}{PUT}ALL[1] = put\n"])
@pytest.mark.parametrize(("emit", "call"), EMITS)
def test_an_event_bus_whose_session_has_no_type(tmp_path: Path, kept_by: str, emit: str, call: str) -> None:
    """What the callers of the bus give it goes on to the handlers: a session of a route, or only that of a script."""
    source = f"{kept_by}{emit}"
    [entry] = kept(source_analysis(tmp_path / "async", f"{source}{GO.format(call.format('session'))}"))
    assert (entry.severity, "gives an async session to what may be this function" in entry.message) == ("edit", True)
    script = WITH_SYNC.format(call.format("s"))
    for other in ("", GO.format(call.format("1"))):
        entries = kept(source_analysis(tmp_path / f"sync{len(other)}", f"{source}{script}{other}"))
        assert [entry.severity for entry in entries] == ["review"] * len(entries), entries


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (f"{PUT}{RETRY}{GO.format('with_retry(put, session, 1)')}", "put(s, 1)"),
        (f"{PUT}T = {{'a': put}}\n{GO.format('T[made()](session, 1)')}", "put(s, 1)"),
        (f"{SERVICE}{SAVE.format('svc')}{GO.format('save(Notes(), session)')}", "Notes().put(s, 1)"),
        (f"{IN_LIST}{PUT}{GO.format(EACH.format('session'))}", "put(s, 1)"),
    ],
)
def test_a_function_that_a_script_calls_too(tmp_path: Path, source: str, call: str) -> None:
    """The sync session of the script says nothing of the other one: it is one to correct, for both."""
    a = source_analysis(tmp_path, f"{source}{WITH_SYNC.format(call)}")
    assert "put" not in names(a)
    [entry] = [entry for entry in kept(a) if "`app.m.main` stays" not in entry.message]
    assert (entry.severity, "gives an async session to what may be this function" in entry.message) == ("edit", True)
    assert "keep this one for `app.m.main`" in (entry.fix or "")


def test_a_function_that_a_script_calls_and_a_library_has(tmp_path: Path) -> None:
    """That the library may call it is no more than a question: it has the sync session of the script."""
    a = source_analysis(tmp_path, f"@wrap\n{PUT}{WITH_SYNC.format('put(s, 1)')}{GO.format('')}")
    assert [entry.severity for entry in kept(a)] == ["review"] * len(kept(a))


HAS_SESSION = (
    "class {}:\n    def __init__(self, session: Session): self.session = session\n"
    "    def put(self, x):\n        self.session.execute(x)\n"
)
TWO = "def one(svc): svc.put(1)\ndef two(svc): svc.put(1)\n"
ARCHIVE = SERVICE.replace("Notes", "Archive")


@pytest.mark.parametrize("name", ["Alpha", "Omega"])
def test_two_classes_of_which_one_has_an_async_session(tmp_path: Path, name: str) -> None:
    """The other one has a sync session, whatever the order of their names."""
    classes = HAS_SESSION.format(name) + HAS_SESSION.format("Beta")
    for other in ("two", "one"):  # also when one function gets both
        source = f"{classes}{TWO}{GO.format(f'one({name}(session))')}{WITH_SYNC.format(f'{other}(Beta(s))')}"
        entries = kept(source_analysis(tmp_path / other, source))
        found = {entry.message.split("`")[1]: entry.severity for entry in entries}
        assert found == {f"app.m.{name}.put": "edit", "app.m.Beta.put": "review", "app.m.main": "review"}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (f"{SERVICE}{ARCHIVE}{SAVE.format('svc')}{GO.format('save(Notes(), session)')}", "Notes"),
        (
            f"{SERVICE}{ARCHIVE}{SAVE.format('svc')}{GO.format('save(Notes(), session), save(Archive(), session)')}",
            "both",
        ),
        (f"{SERVICE}{ARCHIVE}{SAVE.format('svc')}{GO.format('save(made(Archive), session)')}", "both"),
        (f"{SERVICE}{ARCHIVE}{SAVE.format('svc')}{GO.format('')}", "none"),
        (f"import vendor\n{SERVICE}{GO.format('svc = vendor.make(); svc.put(session, 1)')}", "none"),
        (f"import vendor\n{SERVICE}{SAVE.format('svc')}{GO.format('save(vendor.make(), session)')}", "none"),
        (
            f"{SERVICE}class Late(Notes): ...\n{ARCHIVE}{SAVE.format('svc')}{GO.format('save(Late(), session)')}",
            "Notes",
        ),
        (
            (
                f"{SERVICE}{ARCHIVE.replace('Archive', 'Archive(Notes)')}{SAVE.format('svc')}"
                f"def go(one: Notes, session: Session):\n    save(one, session)\n{GO.format('go(made(), session)')}"
            ),
            "both",
        ),
        (f"import copy\n{SERVICE}{ARCHIVE}{GO.format('copy.copy(made).put(session, 1)')}", "both"),
        (f"{SERVICE}{ARCHIVE}{GO.format('d = {}; made(d); d.popitem().put(session, 1)')}", "both"),
    ],
)
def test_the_classes_that_a_method_is_called_on(tmp_path: Path, source: str, expected: str) -> None:
    """When it is known what the object may be, a class with a method of that name is none of them."""
    found = {
        entry.message.split("`")[1] for entry in kept(source_analysis(tmp_path, source)) if entry.severity == "edit"
    }
    names_ = {"both": ("Notes", "Archive"), "none": ()}.get(expected, (expected,))
    assert found == {f"app.m.{name}.put" for name in names_}


PROTOCOL = "from typing import Protocol\nclass Putter(Protocol):\n    def put(self, session: Session, x): ...\n"
CREATE = "def create(session: Session, svc{}):\n    session.scalar(1)\n    svc.put(session, 1)\n"
CALLED = "def check(session: Session):\n    create(session, Archive())\n"


@pytest.mark.parametrize("type_", ["=Depends(made)", ": Putter = Depends(made)"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("@router.post('/')\n", ""),
        ("@made.command()\n", f"{ROUTE}create(session, Archive())\n"),
        ("", f"{ROUTE}create(session, Archive())\nTABLE = [create]\n"),
        ("", f"{ROUTE}create(session, Archive())\nmade(create)\n"),
    ],
)
def test_a_function_that_other_code_calls_as_well(tmp_path: Path, before: str, after: str, type_: str) -> None:
    """What its callers in sight give it is not all that its parameter may be."""
    source = f"{PROTOCOL}{SERVICE}{ARCHIVE}{before}{CREATE.format(type_)}{CALLED}{after}"
    found = {entry.message.split("`")[1]: entry.severity for entry in kept(source_analysis(tmp_path, source))}
    assert found == {"app.m.Notes.put": "edit", "app.m.Archive.put": "edit"}


def test_a_function_whose_callers_are_all_in_sight(tmp_path: Path) -> None:
    """Then they are: also when it is ``async def`` already, or its parameter has a class of the project."""
    for source, others in (
        (f"{CREATE.format('')}{ROUTE}create(session, Archive())\n", {"app.m.Notes.put": "review"}),
        (f"async {CREATE.format('')}{ROUTE}create(session, Archive())\n", {"app.m.Notes.put": "review"}),
    ):
        a = source_analysis(tmp_path / str(len(source)), f"{SERVICE}{ARCHIVE}{source}")
        found = {entry.message.split("`")[1]: entry.severity for entry in kept(a)}
        assert found == {"app.m.Archive.put": "edit"} | others


@pytest.mark.parametrize(
    ("table", "use", "expected"),
    [
        ("{'a': Notes()}", "T.get(1, Archive()).put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}", "T.get(1, Late()).put(session, 1)", {"Notes"}),
        ("{'a': Notes()}", "svc = T.get(1, NOTES)\n    svc.put(session, 1)", {"Notes"}),
        ("{'a': Notes()}", "T.setdefault(1, Late()).put(session, 1)", {"Notes"}),
        ("{'a': Notes()}", "T.setdefault(1, Archive()).put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}", "svc = T.get(1)\n    svc = T.get(2, svc)\n    svc.put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}", "getattr(made, 'a', Notes()).put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}", "T.get(1, made()).put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}", "T.get(1, None).put(session, 1)", {"Notes"}),
        ("{'a': Notes()}\nmade(T)", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}\nmade(x=[T])", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}\nT.update(made())", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}\nT |= made()", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}\ndef fill(t): t['b'] = made()\nfill(T)", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}\ndef fill(t): made(t)\nfill(T)", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}\ndef show(t): return [*t]\nshow(T)", "T[made()].put(session, 1)", {"Notes"}),
        ("{'a': Notes()}\nprint(T, len(T), sorted(T))", "T[made()].put(session, 1)", {"Notes"}),
        ("{'a': Notes()}\nprint(f\"one of {', '.join(T)}\")", "T[made()].put(session, 1)", {"Notes"}),
        ("{'a': Notes()}\nLOG = made()\nLOG.info('has %s', T)", "T[made()].put(session, 1)", {"Notes"}),
        ("{'a': Notes()}\nmade().error(T)", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        (
            "{'a': Notes()}\nimport pytest\n@pytest.mark.parametrize('a', T)\ndef check(a): ...",
            "T[made()].put(session, 1)",
            {"Notes"},
        ),
        ("{'a': Notes()}", "T[made()].put(session, 1)", {"Notes"}),
        ("{'a': Notes()}", "T.get(1).put(session, 1)", {"Notes"}),
        ("{'a': Notes()}", "svc = T[made()]\n    svc.put(session, 1)", {"Notes"}),
        ("[Notes(), Late()]", "for svc in T: svc.put(session, 1)", {"Notes"}),
        ("{'a': NOTES}", "for svc in T.values(): svc.put(session, 1)", {"Notes"}),
        ("{'a': Notes(), 'b': made()}", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}\nT['b'] = Archive()", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{**made(), 'a': Notes()}", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("made(Notes())", "T[made()].put(session, 1)", {"Notes", "Archive"}),
        ("{'a': Notes()}", "svc = T[made()]\n    svc = made()\n    svc.put(session, 1)", {"Notes", "Archive"}),
    ],
)
def test_the_classes_of_the_objects_in_a_table(tmp_path: Path, table: str, use: str, expected: set[str]) -> None:
    """A class with a method of that name counts when the table has an object of it, or one that is not known."""
    source = f"{PROTOCOL}{SERVICE}class Late(Notes): ...\n{ARCHIVE}NOTES = Notes()\nT = {table}\n{GO.format(use)}"
    for name in ("T", "T: dict[str, Putter]"):
        entries = kept(source_analysis(tmp_path / str(len(name)), source.replace("\nT = ", f"\n{name} = ")))
        found = {entry.message.split("`")[1] for entry in entries if entry.severity == "edit"}
        assert found == {f"app.m.{cls}.put" for cls in expected}


def test_a_table_with_a_converted_function_and_one_that_stays(tmp_path: Path) -> None:
    """The entry of the table names the first one, and the second has its own."""
    one = "def one(ctx: Context):\n    return crud_users.get(entity_id=1, context=ctx)\n"
    source = f"{one}def two(ctx: Context):\n    ctx.session.flush()\nSTEPS = (one, two)\n"
    source += f"def go(ctx: Context):\n    for step in STEPS:\n        step(ctx)\n{ROUTE}go(ctx)\n"
    a = source_analysis(tmp_path, source)
    assert (names(a), codes(a)) == ({"one"}, ["CV022"])
    [entry] = kept(a)
    assert "`app.m.two`" in entry.message
    assert (
        "`app.m.go` gives an async session to what may be this function, or may call it, "
        f"in line {line_of(source, 'step(ctx)')}" in entry.message
    )


def test_a_function_that_follows_the_advice(tmp_path: Path) -> None:
    """As an async root it is converted, and its entry goes."""
    source = f"{HEADER}{PUT}{RETRY}{GO.format('with_retry(put, session, 1)')}"
    from .conftest import analyse_, project  # noqa: PLC0415

    settings = '[tool.kwik-migrate]\nasync_roots = ["app.m.put"]\n'
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": source, "pyproject.toml": settings}))
    assert "put" in names(a)
    assert kept(a) == []


POLLER = (
    "import threading\nclass Poller(threading.Thread):\n    def __init__(self, session: Session):\n"
    "        super().__init__()\n        self.session = session\n    def run(self):\n"
    "        self.session.execute(1)\nclass Fast(Poller): ...\n"
)
STARTS = [
    ("Poller(session).start()", "Poller(session).start()"),
    ("one = Poller(session)\n    one.start()", "one = Poller(session)"),
    ("Fast(session).start()", "Fast(session).start()"),
]


@pytest.mark.parametrize(("use", "made"), STARTS)
def test_a_thread_whose_object_has_an_async_session(tmp_path: Path, use: str, made: str) -> None:
    """Its ``start`` calls ``run``, which cannot use that session: the entry names the code that makes the object."""
    source = f"{POLLER}{GO.format(use)}"
    [entry] = kept(source_analysis(tmp_path, source))
    assert entry.severity == "edit"
    assert entry.message.startswith("`app.m.Poller.run` stays sync and uses a session, as in `self.session.execute`")
    assert entry.message.endswith(f"in line {line_of(source, made)}")
    assert "`app.m.route` gives an async session to what may be this function, or may call it," in entry.message
    assert entry.fix == "give it a sync engine or session of its own: it cannot use one of the async code"


def test_a_thread_whose_object_has_a_session_of_its_own(tmp_path: Path) -> None:
    """The advice, carried out: it may be right, and is a question."""
    own = "own = Session(eng)\ndef started():\n    Poller(own).start()\n"
    [entry] = kept(source_analysis(tmp_path, f"{POLLER}{own}{GO.format('started()')}"))
    assert (entry.severity, "gives" in entry.message) == ("review", False)


# -- a parameter that is called with one -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "call"),
    [
        (f"def run(session: Session, job):\n{OWN}    job(session)\n{ROUTE}run(session, made())\n", "job(session)"),
        (
            (
                "from collections.abc import Callable\ndef run(engine, job: Callable[[Session], None]):\n"
                f"    with session_scope(engine=engine) as session:\n    {OWN}        job(session)\n"
                f"{ROUTE}run(made(), made())\n"
            ),
            "job(session)",
        ),
        (
            (
                "from collections.abc import Callable\nclass Book(BaseModel): ...\n"
                f"def run(session: Session, job: Callable[[Session], Book]):\n{OWN}    return job(session)\n"
                f"{ROUTE}run(session, made())\n"
            ),
            "job(session)",
        ),
        (
            f"def run(session: Session, job):\n    return job(session, 1)\n{ROUTE}run(session, made())\n",
            "job(session, 1)",
        ),
        (f"def run(ctx: Context, job):\n    return job(ctx)\n{ROUTE}run(ctx, made())\n", "job(ctx)"),
        (
            f"def make(job):\n    async def life(session: Session):\n    {OWN}        job(session)\n    return life\n",
            "job(session)",
        ),
        (
            f"def run(session: Session, job):\n{OWN}    x = job(session)\n    made(x)\n{ROUTE}run(session, made())\n",
            "job(session)",
        ),
        (
            f"{LOAD}def run(session: Session, job):\n{OWN}    job(session)\n{ROUTE}run(session, lambda s: 1)\n",
            "job(session)",
        ),
    ],
)
def test_a_parameter_that_is_called_with_an_async_session(tmp_path: Path, source: str, call: str) -> None:
    """It has to be a coroutine function, and the call an ``await``: there is one finding for the call."""
    a = source_analysis(tmp_path, source)
    [entry] = a.entries
    assert (entry.code, entry.severity, entry.line) == ("CV011", "review", line_of(source, call))
    assert "gives an async session to its parameter `job`, and does not await it" in entry.message
    assert "`async def`" in (entry.fix or "")
    assert kept(a) == []


@pytest.mark.parametrize(
    "source",
    [
        f"async def run(session: Session, job):\n{OWN}    await job(session)\n",
        f"async def run(session: Session, job):\n{OWN}    x = job(session)\n    await x\n",
        f"async def run(session: Session, job):\n{OWN}    asyncio.create_task(job(session))\n",
        (
            "import inspect\nasync def run(session: Session, job):\n"
            f"{OWN}    if inspect.iscoroutinefunction(job):\n        await job(session)\n"
            "    else:\n        job(session)\n"
        ),
        (
            "import inspect\nasync def run(session: Session, job):\n"
            f"{OWN}    x = job(session)\n    if inspect.isawaitable(x):\n        await x\n"
        ),
        f"async def run(session: Session, job):\n{OWN}    async with job(session): ...\n",
        f"def run(session: Session, job):\n{OWN}    job(1)\n{ROUTE}run(session, made())\n",
        "def run(job):\n    job(Session(eng))\ndef main():\n    run(made())\n",
        f"def run(session: Session, repo_cls):\n{OWN}    return repo_cls(session)\n{ROUTE}run(session, made())\n",
        (
            "class Repo:\n    def __init__(self, session): ...\n"
            f"def run(session: Session, make):\n{OWN}    return make(session)\n"
            f"{ROUTE}run(session, Repo)\n"
        ),
        f"def run(session: Session, make: type[Hook]):\n{OWN}    return make(session)\n{ROUTE}run(session, Hook)\n",
        (
            "from collections.abc import Callable\nclass Repo:\n    def __init__(self, session): ...\n"
            f"def run(session: Session, make: Callable[[Session], Repo]):\n{OWN}    return make(session)\n"
            f"{ROUTE}run(session, made())\n"
        ),
        (
            f"@wrap\ndef other(): ...\ndef deco(fn):\n    def inner(session: Session):\n        return fn(session)\n"
            f"    return inner\n@deco\ndef leaf(session: Session):\n{OWN}{ROUTE}leaf(session)\n"
        ),
    ],
)
def test_a_parameter_whose_call_is_right(tmp_path: Path, source: str) -> None:
    """It is awaited or run, has no async session, makes an object, or is a function that is known."""
    a = source_analysis(tmp_path, source)
    assert codes(a) == []


def test_a_parameter_that_known_functions_are_given(tmp_path: Path) -> None:
    """Each of them has its finding: the one that becomes a coroutine where it is given, the other its own."""
    source = f"{LOAD.replace('()', '(session, x)', 1)}{PUT}{RETRY.replace('*args', 'session')}"
    source = source.replace("fn(session)", "fn(session, 1)")
    a = source_analysis(tmp_path, f"{source}{GO.format('with_retry(load, session), with_retry(put, session)')}")
    assert KWIK in source
    assert (names(a), codes(a)) == ({"load", "route"}, ["CV022"])
    assert ["`app.m.put`" in entry.message for entry in kept(a)] == [True]


# -- functions that only pass their session on -----------------------------------------------------------------

STEP = "def step(session: Session):\n    {}\n"
HELD = f"{HOLDER}    def go(self):\n        self.put(1)\n"
IN_TABLE = HELD.replace("self.session = session\n", "self.session = session; self.steps = {'a': self.put}\n")
IN_TABLE = IN_TABLE.replace("        self.put(1)\n", "        self.steps['a'](1)\n")
BY_NAME = HELD.replace("        self.put(1)\n", "        getattr(self, f'pu{self.x}')(1)\n")


@pytest.mark.parametrize(
    ("source", "use"),
    [
        (f"{PUT}{STEP.format('put(session, 1)')}", "put"),
        (f"{PUT}def deep(db: Session):\n    put(db, 1)\n{STEP.format('deep(session)')}", "deep"),
        (f"{HELD}{STEP.format('Notes(session).go()')}", "Notes(session).go"),
        (f"{HELD}{STEP.format('notes = Notes(session)\n    notes.go()')}", "notes.go"),
        (f"{IN_TABLE}{STEP.format('Notes(session).go()')}", "Notes(session).go"),
        (f"{BY_NAME}{STEP.format('Notes(session).go()')}", "Notes(session).go"),
    ],
)
def test_a_function_that_passes_its_session_on(tmp_path: Path, source: str, use: str) -> None:
    """The one that is given away has the entry, and not those that it calls: they are converted with it."""
    given = f"{RETRY}{GO.format('with_retry(step, session)')}"
    a = source_analysis(tmp_path / "a", f"{source}{given}")
    [entry] = kept(a)
    assert entry.message.startswith(f"`app.m.step` stays sync and uses a session, as in `{use}`: `app.m.route` gives")
    assert entry.severity == "edit"
    # What a sync session is given to in this way is right as it is.
    main = f"{RETRY}def main():\n    with_retry(step, Session(eng))\n"
    assert "edit" not in {entry.severity for entry in kept(source_analysis(tmp_path / "b", f"{source}{main}"))}


def test_a_long_chain_of_callers(tmp_path: Path) -> None:
    """What the object of a method is that the last of many functions calls is followed as far as that is safe."""
    count = 200
    first = "class Shelf:\n    def fetch(self, s: Session):\n        s.scalar(1)\ndef f0(x, s):\n    x.fetch(s)\n"
    steps = "".join(f"def f{number}(x, s):\n    f{number - 1}(x, s)\n" for number in range(1, count))
    a = source_analysis(tmp_path, f"{first}{steps}{ROUTE}session.flush()\n    f{count - 1}(made(), session)\n")
    assert "app.m.Shelf.fetch" in a.out_of_sight


RETURNING = "def held(session: Session):\n    def read():\n        return session.execute(1)\n    return read\n"
WITH_JOB = "def with_job(session: Session, job):\n    return session.execute(1) + job(session)\n"
CALLS_HELD = "def total(session: Session):\n    return 1 + held(session)()\n"


@pytest.mark.parametrize(
    ("source", "function", "use", "call"),
    [
        (
            f"{RETURNING}{CALLS_HELD}{WITH_JOB}{GO.format('with_job(session, total)')}",
            "total",
            "held",
            "(session, total)",
        ),
        (
            (
                f"{RETURNING}def total(session: Session):\n    read = held(session)\n    return read()\n"
                f"{WITH_JOB}{GO.format('with_job(session, total)')}"
            ),
            "total",
            "held",
            "(session, total)",
        ),
        (
            (
                f"{PUT}def held(session: Session):\n    return partial(put, session)\n{CALLS_HELD}"
                f"{WITH_JOB}{GO.format('with_job(session, total)')}"
            ),
            "total",
            "held",
            "(session, total)",
        ),
        # The first of two functions of that name.
        (
            (
                f"{PUT}if made():\n    def held(session: Session):\n        return partial(put, session)\n"
                f"else:\n    def held(session: Session):\n        return made\n{CALLS_HELD}"
                f"{WITH_JOB}{GO.format('with_job(session, total)')}"
            ),
            "total",
            "held",
            "(session, total)",
        ),
        (f"{RETURNING}{CALLS_HELD}T = {{'a': total}}\n{GO.format('T[made()](session)')}", "total", "held", "T[made()]"),
        (
            (
                f"def held(session: Session):\n    return lambda: session.execute(1)\n{CALLS_HELD}"
                f"{WITH_JOB}{GO.format('with_job(session, total)')}"
            ),
            "total",
            "held",
            "(session, total)",
        ),
        # The one that returns the function is given a session itself.
        (f"{RETURNING}{WITH_JOB}{GO.format('with_job(session, held)')}", "held", "session.execute", "(session, held)"),
    ],
)
def test_a_session_that_a_returned_function_uses(
    tmp_path: Path, source: str, function: str, use: str, call: str
) -> None:
    """What calls the function that another one returns has the entry, with the call that gives it an async session."""
    [entry] = kept(source_analysis(tmp_path, source))
    assert (entry.severity, entry.line) == ("edit", line_of(source, f"def {function}("))
    assert f"`app.m.{function}` stays sync and uses a session, as in `{use}`: " in entry.message
    assert entry.message.endswith(f"in line {line_of(source, call)}")
    assert "nothing in sight" not in entry.message


def test_a_returned_function_that_nothing_gives_an_async_session(tmp_path: Path) -> None:
    """It is still a question when no call with an async session leads there."""
    [entry] = kept(source_analysis(tmp_path, f"{RETURNING}{CALLS_HELD}"))
    assert (entry.severity, "nothing in sight runs it" in entry.message) == ("review", True)
