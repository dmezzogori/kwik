"""The entries of the analysis and of all reports together: a cause has one, from the one whose advice works."""

import re
from dataclasses import dataclass
from pathlib import Path

import pytest
from kwik_migrate.convert import advice, contexts, findings, report_state, tests_graph
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import ConvertResult, convert
from kwik_migrate.report import Entry

from .conftest import analyse_, check_invariants, write_files
from .snippets import HEADER, KWIK, LOAD, ROUTE

EXPECTED = re.compile(r"# (CV\d{3})$")
MODELS = (
    "from kwik.models import Base\nfrom sqlalchemy.orm import Mapped, relationship\n"
    "class Shelf(Base):\n    name: Mapped[str]\nclass Book(Base):\n    shelf: Mapped[Shelf] = relationship()\n"
)
IMPORTS = f"{HEADER}from kwik.crud import AutoCRUD, UserCtx\nfrom app.models import Book\n"
OF_APP = "@router.get('/')\ndef route(app):\n    "
WITH_X = (
    "from sqlalchemy.ext.asyncio import AsyncSession\nasync def f(session: AsyncSession, x):\n    session.flush()\n    "
)
GIVEN_X = "@router.get('/')\ndef given(session: Session, x):\n    session.flush()\n    "
"""A coroutine function, and one that becomes it, with an object without a type."""
OWN = "with Session(eng) as own:\n            own.scalar(1)\n"
REPO = f"class Repo:\n    def load(self, key):\n        return {KWIK}\n"
MANY = LOAD.replace("load", "many")
READ = "def read(session: Session):\n    return session.scalar(1)\n"
USED = f"{ROUTE}f(session, [session])\n    read(session)\n"
SHARED = (
    f"engine = create_engine('x')\n{ROUTE}with create_session(engine) as s:\n        s.execute(1)\n"
    "class Holder:\n    def __init__(self):\n        self.own = "
)
"""An engine that async code uses, and an object that uses it as well."""
SHARED_BY = (
    "from sqlalchemy.orm import sessionmaker\nshared = create_engine('x')\n"
    "async def uses():\n    with create_session(shared) as s:\n        s.scalar(1)\n"
)
"""An engine that becomes async."""
SPEC = "class Spec:\n    def __init__(self, fetch):\n        self.fetch = fetch\n"
FETCH = f"def fetch(ctx):\n    return {KWIK}\n"
IN_THREAD = "asyncio.to_thread(load)"
RETRY = "def retry(fn):\n    return fn()\n"
SYNC_USERS = "async def users(s: Session):\n    s.scalar(1)\n"
"""A coroutine function that awaits what it does with its session from now on."""
REGISTRY = (
    "HANDLERS = {}\ndef on(key):\n    def keep(fn):\n        HANDLERS[key] = fn  # CV022\n        return fn\n"
    "    return keep\n"
)
OF_SPECS = REGISTRY.replace("= fn  #", "= Spec(fn)  #")
KEPT = f"@on('a')\n{FETCH}"
"""Decorators that keep a function in a table, alone or in an object, for code that drops it; and one they keep."""
HOLDS = "def main():\n    Holder()\n"
"""Code of the sync side that makes such an object."""
TOTAL = "def total(session: Session):\n    return session.scalar(1)\n"
"""A function that stays sync, which tests give a session."""
FIXTURE = "@pytest.fixture\ndef "
FACTORY = f"{FIXTURE}make(admin_context):\n    def _make():\n        return {KWIK}\n    return _make\n"
"""A fixture that gives a function which becomes a coroutine function."""
MANAGER = (
    f"from contextlib import asynccontextmanager\n@asynccontextmanager\nasync def entered():\n    yield await {KWIK}\n"
)
"""A context manager that only ``async with`` enters."""
MAKER = (
    f"import threading\nfrom sqlalchemy.orm import scoped_session\n{LOAD}"
    "OWN = threading.Lock()\nSTATE = threading.local()\n"
    f"Local = create_session_factory(create_engine('x'))\n{ROUTE}Local().scalar(1)\n    load()\n"
)
"""A factory of sessions and a function that async code uses, with what threads have."""
UNITTEST = "import unittest\nclass TestOld(unittest.TestCase):\n    def test_a(self):\n        "
THREADED = "import threading\ndef job():\n    with create_session(create_engine('y')) as s:\n        s.scalar(1)\n"
STARTED = "def test_a(client):\n    threading.Thread(target="
BOUND = (
    "from celery import shared_task\n@shared_task(bind=True)\ndef task(self, x):  # CV040\n"
    "    engine = create_engine(1)\n"
    "    with session_scope(session=create_session(engine), commit=True) as db:\n        "
)
"""A task of Celery that cannot be split."""
CLIENT = (
    "from kwik.testing import IdentityAwareTestClient\ndef test_a(client, session, x):\n"
    "    who = IdentityAwareTestClient(client)\n    "
)
PLACE = "import MODULE as target\ndef test_a(monkeypatch, client, x):\n    monkeypatch.setattr(target, 'load', "
"""A test with a client that has a type, and one that puts something in the place of a coroutine function."""
NEW_BOOK = "book = Book(shelf_id=1)\n    session.add(book)\n    session.flush()\n    "
EXPORT = (
    "class Export:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def run(self):\n        more(self.session)\nEXPORTS = {'a': Export}\n"
)
"""A class in a table, which gives its session to a function without types."""
WORKER = (
    "import threading\nclass Worker(threading.Thread):\n    def __init__(self, given):\n        super().__init__()\n"
    "        "
)
"""A thread that keeps what it is given."""
STREAMED = "select(Book).execution_options(yield_per=9)"
LENT = (
    "from contextlib import AbstractContextManager, contextmanager\n@contextmanager\ndef lent(session):\n"
    "    yield session\n"
)
"""A plain context manager that gives the session that it gets."""
TWO_WRAPPERS = (
    "import inspect\ndef guard(fn):\n    if inspect.iscoroutinefunction(fn):  # CV033\n        async def outer(db):\n"
    "            await db.scalar(1)\n            return await fn(db)\n        return outer\n"
    "    def inner(db):\n        DO\n        return fn(db)\n    return inner\n"
    f"@guard\ndef rows(s: Session):\n    return s.scalar(1)\n{ROUTE}rows(session)\n"
)
"""A decorator with a wrapper for each kind of function, around one that becomes a coroutine function."""
KEEPER = (
    "import threading\nclass Reports:\n    def __init__(self, make):\n        self.make = make\n    def build(self):\n"
    "        with self.make() as s:  # CODE\n            s.query(Book)  # CV039\ndef safely(fn):\n    fn()\n"
    f"Local = create_session_factory(create_engine('x'))\n{ROUTE}Local().scalar(1)\n    "
)
"""A method that makes a session with the factory of its object, and a function that calls what it gets."""
OWN_CONTEXT = "of_context(Context(create_session(create_engine(1)), None))"
BY_NAME = "def test_a(request):\n    db = request.getfixturevalue('session')  # CV052\n    "
SECOND = (
    "from importlib import import_module\nfrom kwik.dependencies import Session as OfRequest\n"
    "from sqlalchemy.orm import sessionmaker\nSecond = sessionmaker(sqlalchemy.create_engine('y'))\n"
    "@router.get('/')\ndef both(session: OfRequest):  # CV021\n    "
)
"""A route that gets the session of the request, and works on another database."""
THREAD_BELOW = (
    "def in_thread(fn):\n    @functools.wraps(fn)\n    async def inner(*args):\n"
    "        return await asyncio.to_thread(fn, *args)\n    return inner\n"
    "def awaiting(fn):\n    @functools.wraps(fn)\n    async def outer(*args):\n        return await fn(*args)\n"
    "    return outer\n"
)
"""A decorator that has a thread call the function, and one that awaits what it gets."""


@dataclass(frozen=True)
class Meeting:
    """
    Code of which two rules have something to say.

    A comment ``# CV021`` at the end of a line says that the line has an entry with that code, and no other one: that
    of the rule that wins, and not the ``left`` one. ``kept`` is code of a module that stays sync, and has the names of
    the other one. ``test`` is code of a module of tests, which has the names of both. A second run, when nobody
    corrected anything, has the same codes, or those in ``again``: it has none where a function only had to be looked
    at, an engine is only named, or a coroutine that was one before goes out of sight, and ``CV010`` where nothing can
    await what is a coroutine already. Those are of the module of tests, when there is one.
    """

    left: str
    source: str
    kept: str = ""
    again: str | None = None
    test: str = ""


MEETINGS = [
    Meeting("CV045", f"{ROUTE}book = session.get(Book, 1)\n    session.expire(book)\n    made(book.shelf)  # CV037\n"),
    # A function that is split, with a session of its own beside the one that it passes on.
    Meeting(
        "CV021",
        (
            f"{ROUTE}shared(session)\ndef shared(session: Session):  # CV020\n    if made():\n        {OWN}"
            "    deep(session)\ndef deep(session: Session):  # CV020\n    session.scalar(1)\n"
        ),
        kept="def main():\n    shared(Session(eng))\n",
    ),
    # One that is split because of the method that it overrides, whose entry names it.
    Meeting(
        "CV021",
        (
            f"{ROUTE}A().go(session)\n"
            "class A:\n    def go(self, session: Session):  # CV020\n        session.scalar(1)\n"
            f"class B(A):\n    def go(self, session: Session):\n        {OWN}"
        ),
        kept="def main():\n    A().go(Session(eng))\n",
    ),
    Meeting("CV021", "", kept=f"def main():\n    Session(eng).scalar(1)\n    {KWIK}  # CV022\n"),
    # A method that a library calls and that reaches a coroutine through another one, and one that kwik awaits.
    Meeting(
        "CV021",
        (
            f"{LOAD}class H(Hook):\n    def emit(self):  # CV031\n        {OWN}        self._one()\n"
            "    def _one(self):\n        load()\n"
        ),
    ),
    Meeting(
        "CV021",
        (
            "class Books(AutoCRUD[UserCtx, Book, BaseModel, BaseModel, int]):\n    list_allowed_fields = set()\n"
            "    session: Session\n    @property\n"
            "    def get(self):  # CV031\n        self.session.scalar(1)\n"
        ),
    ),
    Meeting(
        "CV021",
        (
            f"{ROUTE}made(Item(session).size)\n"
            "class Item:\n    def __init__(self, session: Session):\n        self.session = session\n"
            "    @property\n    def size(self):\n        return self.session.query(Book)  # CV039\n"
        ),
    ),
    Meeting(
        "CV021", f"import pytest\n@pytest.fixture\ndef db(flag):  # CV011\n    if flag:\n        {OWN}    yield flag\n"
    ),
    # The session factory of the application: called in a lambda, and with a query.
    Meeting("CV036", f"{OF_APP}return lambda: app.state.SessionLocal().scalar(1)  # CV030\n"),
    Meeting("CV036", f"{OF_APP}return app.state.SessionLocal().query(Book)  # CV039\n"),
    # Rows that the server keeps, where nothing can await: a sync engine reads them as before.
    Meeting(
        "CV025",
        (
            f"{ROUTE}return StreamingResponse(lines(session))\ndef lines(session: Session):\n"
            f"    for book in session.scalars({STREAMED}):  # CV030\n        yield book.title\n"
        ),
    ),
    Meeting(
        "CV025",
        (
            f"{ROUTE}made(Books(session))\nclass Books:\n    def __init__(self, session: Session):\n"
            f"        self.all = session.scalars({STREAMED}).all()  # CV030\n"
        ),
    ),
    # What the special rewrites say of a call: of its function, or of what makes the session, there is no more to say.
    Meeting("CV021", f"async def run():\n    load()\ndef load():\n    {OWN.replace('own:', 'own:  # CV024')}"),
    Meeting("CV021", f"{ROUTE}save(ctx)\ndef save(ctx: Context):\n    ctx.session.bulk_save_objects([])  # CV025\n"),
    Meeting(
        "CV021",
        (
            f"{ROUTE}with begun(ctx):\n        session.flush()\n"
            "def begun(ctx: Context):\n    return ctx.session.begin()  # CV032\n"
        ),
    ),
    Meeting("CV036", f"{OF_APP}t = app.state.SessionLocal.begin()  # CV032\n    t.commit()\n"),
    Meeting("CV036", f"{OF_APP}print(app.state.SessionLocal.begin())  # CV032\n"),
    Meeting(
        "CV036",
        f"{OF_APP}event.listen(app.state.SessionLocal, 'before_flush', made)  # CV030\n",
        kept="def main(app):\n    event.listen(app.state.SessionLocal, 'before_flush', made)  # CV036\n",
    ),
    Meeting("CV036", f"{OF_APP}event.remove(app.state.SessionLocal, 'after_commit', made)  # CV072\n"),
    # In a function that stays sync, whose entry says what to do.
    Meeting("CV036", "class H(Hook):\n    def emit(self, app):  # CV021\n        app.state.SessionLocal().scalar(1)\n"),
    # -- calls that are not resolved, and places that cannot await
    Meeting("CV011", f"{REPO}def f(x):\n    return Depends(lambda: x.load(1))  # CV010\n"),
    Meeting("CV010", f"{REPO}def f(x):\n    return Depends(x.load)  # CV011\n"),
    Meeting("CV011", f"{LOAD}def f():\n    return Depends(\n        lambda: load()  # CV030\n    )\n", again="CV010"),
    Meeting("CV010", f"{READ}def f(s: Session, x):\n    x.add(partial(read, s))  # CV011\n{USED}", again=""),
    # Nothing else calls the function, which stays sync.
    Meeting("CV010", f"{READ.replace(':\n', ':  # CV021\n', 1)}{ROUTE}made().add(partial(read, session))\n"),
    Meeting("CV010", f"{READ}def f(s: Session, x):\n    p = partial(read)\n    p(s)  # CV022\n{USED}"),
    Meeting("CV010", f"{MANY}ALL = [many]  # CV022\ndef f():\n    many = ALL[0]\n    many()\n"),
    Meeting("CV010", f"{READ}def f(s, x):\n    x[0].commit()  # CV022\n{USED}"),
    Meeting("CV010", f"{LOAD}def f():\n    return made(lambda: load())  # CV030\n", again="CV010"),
    Meeting(
        "CV010",
        "from sqlalchemy.orm import object_session\nasync def f(x):\n    object_session(x).commit()  # CV035\n",
    ),
    # A coroutine that was one before, and goes out of sight.
    Meeting(
        "CV010",
        f"async def notify():\n    await asyncio.sleep(0)\ndef f():\n    {KWIK}\n    x = made(notify())  # CV011\n",
        again="",
    ),
    # What a factory of kwik makes that is a value: only the async one in its place makes something to await.
    Meeting(
        "CV010",
        (
            f"{ROUTE}go(create_session_factory)  # CV011\n    session.scalar(1)\ndef go(new):\n    {KWIK}\n"
            "    with new(eng)() as one:\n        one.commit()\n"
        ),
    ),
    Meeting(
        "CV010",
        (
            f"{ROUTE}go()\n    session.scalar(1)\ndef go(new=create_session_factory):  # CV011\n    {KWIK}\n"
            "    make = new(eng)\n    one = make()\n    one.commit()\n"
        ),
    ),
    *(
        Meeting(
            "CV010",
            (
                f"{ROUTE}Db().go()\n    session.scalar(1)\nclass Db:\n    {given}  # CV011\n"
                f"    def go(self):\n        {KWIK}\n        with self.new(eng) as one:\n            one.commit()\n"
            ),
        )
        for given in (
            "new = staticmethod(create_session)",
            "def __init__(self, new=None):\n        self.new = new or create_session",
        )
    ),
    # The thread is replaced when the object is known.
    Meeting("CV010", f"{REPO}async def f(x: Repo):\n    await asyncio.to_thread(x.load, 1)\n"),
    Meeting("CV010", f"{REPO}async def f(x):\n    await asyncio.to_thread(x.load, 1)  # CV010\n"),
    # A session that is certainly a sync one, also in a container.
    Meeting("CV010", "old = Session(eng)\nasync def f():\n    for s in (old, old):\n        s.commit()\n"),
    Meeting("CV010", "old = Session(eng)\nasync def f():\n    d = {'a': old}\n    d['a'].commit()\n"),
    # Two entries for an engine and what is made of it.
    Meeting("CV030", f"{SHARED}create_session(engine)  # CV030\n", kept=HOLDS),
    Meeting("CV030", f"{SHARED}engine  # CV030\n", kept=HOLDS, again=""),
    # -- beside the state of sessions
    Meeting("CV010", "async def f(app):\n    s = app.state.SessionLocal()  # CV036\n    s.commit()\n    s.close()\n"),
    Meeting("CV010", "async def f(app):\n    s = app.state.SessionLocal()  # CV036\n    made(partial(s.commit))\n"),
    Meeting("CV030", f"def f(session: Session):\n    {KWIK}\n    return lambda: session.query(1).all()  # CV039\n"),
    Meeting("CV030", f"{ROUTE}return any(session.query(one).first() for one in 'ab')  # CV039\n"),
    Meeting(
        "CV021",
        (
            f"{LOAD}class C:\n    def __init__(self, session: Session):\n        session.scalar(1)\n"
            "        load()  # CV030\n"
        ),
        again="CV010",
    ),
    # -- beside a transaction that is held: its entry says that what ends it is awaited, wherever that is
    Meeting("CV010", f"{WITH_X}x.t = session.begin()  # CV032\n    x.t.commit()\n    x.t.rollback()\n"),
    Meeting("CV010", f"{WITH_X}x.t = await session.begin()  # CV032\n    x.t.commit()\n"),
    # What the analysis begins with ``await`` is one too, when it does not see what ends it.
    Meeting("CV010", f"{GIVEN_X}t = session.begin()  # CV032\n    x.t = t\n    x.t.commit()\n"),
    Meeting("CV010", f"{GIVEN_X}t = session.begin()\n    x.t = t\n    t.commit()\n"),
    Meeting(
        "CV032",
        (
            f"{ROUTE}with Unit(session):\n        pass\nclass Unit:\n    def __init__(self, session: Session):\n"
            "        self.session = session\n    def __enter__(self):\n"
            "        self.tx = self.session.begin()  # CV030\n"
            "    def __exit__(self, *_):\n        self.tx.commit()\n"
        ),
    ),
    Meeting("CV010", f"{WITH_X}x.t = session.begin()  # CV032\n    made(x.t.commit())\n"),
    # Those in two phases have ``prepare()``. None has ``execute()``, so the object may be another one too.
    Meeting(
        "CV010",
        (
            f"class Job:\n    def prepare(self):\n        return {KWIK}\n"
            f"{WITH_X}x.t = session.begin()  # CV032\n    x.t.prepare()\n"
        ),
    ),
    Meeting("CV021", f"{WITH_X}x.t = session.begin()  # CV032\n    x.t.execute(1)  # CV010\n"),
    # A connection is open where it is put, so only what is called on it has to be awaited, when that is in sight.
    Meeting("CV032", f"{SHARED_BY}{GIVEN_X}x.conn = shared.connect()\n    x.conn.execute(1)  # CV010\n"),
    # In a function that stays sync, that is what has to change first.
    Meeting(
        "CV032",
        (
            f"{SHARED_BY}def f():\n    with contextlib.closing(shared.connect()) as c:  # CV022\n        c.scalar(1)\n"
        ).replace("shared =", "import contextlib\nshared ="),
    ),
    # A transaction in a list is begun where it is made and ended elsewhere: two calls need an ``await``.
    # In a second run it may be begun there.
    Meeting("CV022", f"{GIVEN_X}x.append(session.begin())  # CV032\n    x[0].commit()  # CV010\n", again="CV010"),
    # One that the analysis has begun with ``await`` if it could.
    Meeting(
        "CV032",
        (
            f"{ROUTE}made(Unit(session))\nclass Unit:\n    def __init__(self, session: Session):\n"
            "        session.begin_nested()  # CV030\n"
        ),
    ),
    # -- beside threads, event loops and methods that are values
    # What the threads of one statement do with a session at the same time is one thing to mend; what a single thread
    # gives back is one more coroutine that nothing awaits.
    Meeting(
        "CV010",
        (
            f"{READ}{ROUTE}a = asyncio.to_thread(session.scalar, 1)  # CV030\n"
            "    b = [asyncio.to_thread(read, session), asyncio.to_thread(read, session)]  # CV030\n"
            "    made(asyncio.gather(a, *b))\n"
        ),
    ),
    Meeting("CV022", f"async {LOAD.replace('return', 'return await')}async def f():\n    await {IN_THREAD}  # CV010\n"),
    Meeting(
        "CV024",
        f"{ROUTE}with Session(eng) as own:  # CV024\n        made(asyncio.to_thread(own.scalar, 1))\n    {KWIK}\n",
    ),
    Meeting(
        "CV030",
        (
            f"{ROUTE}event.listen(session, 'after_commit', on)  # CV072\n    {KWIK}\n"
            "def on(s):\n    made(asyncio.to_thread(s.scalar, 1))\n    s.begin_nested()\n"
        ),
    ),
    # An event loop in the place of which the coroutine is awaited, whatever the object is; and one that has its entry.
    Meeting("CV010", f"{REPO}{GIVEN_X}asyncio.run(x.load(1))\n"),
    Meeting(
        "CV010",
        f"{SYNC_USERS}{GIVEN_X}with asyncio.Runner() as loop:\n        loop.run(users(session))  # CV022\n",
    ),
    Meeting(
        "CV030",
        (
            f"{SYNC_USERS}{ROUTE}{KWIK}\n"
            "    event.listen(session, 'after_commit', lambda s: asyncio.run(users(s)))  # CV072\n"
        ),
    ),
    # What is done with a sync session that async code makes: that is where to begin.
    Meeting(
        "CV022",
        f"{SYNC_USERS}{ROUTE}with Session(eng) as own:  # CV024\n        asyncio.run(users(own))\n    {KWIK}\n",
    ),
    Meeting(
        "CV032",
        (
            f"{ROUTE}with Session(eng) as own:  # CV024\n        t = own.begin()\n        own.scalar(1)\n"
            f"        t.commit()\n    {KWIK}\n"
        ),
    ),
    # The lambda of a listener that is replaced goes with it, also where no type says what the session is.
    Meeting(
        "CV022",
        (
            f"{ROUTE}{KWIK}\n    go(session)\n"
            "def go(s):\n    event.listen(s, 'after_commit', lambda q: made(s.scalar(1)))  # CV072\n"
        ),
    ),
    Meeting(
        "CV072",
        (
            f"{ROUTE}{KWIK}\n    go(session)\n"
            "def go(s):\n    event.listen(s, 'before_flush', lambda *q: made(s.scalar(1)))  # CV011\n"
        ),
    ),
    # In a test that is left, what threads, containers and transactions do with its session is as it was.
    Meeting(
        "CV030",
        "",
        kept="def old(s: Session):\n    s.scalar(1)\n",
        test=(
            "def test_left(session):  # CV054\n    old(session)\n    made(list(map(session.scalar, 'ab')))\n"
            "    threading.Thread(target=session.commit).start()\n    t = session.begin_nested()\n    t.commit()\n"
            "    c = session.connection()\n    c.scalar(1)\n    made([session.begin()])\n"
            "    asyncio.run(asyncio.to_thread(session.scalar, 1))\n    do = partial(session.scalar, 1)\n    do()\n"
        ),
    ),
    # A listener that is replaced, and the transaction that it ends, which is begun outside.
    Meeting(
        "CV010",
        (
            f"{GIVEN_X}x.t = session.begin_nested()  # CV032\n"
            "    event.listen(session, 'after_commit', lambda s: x.t.commit())  # CV072\n"
        ),
    ),
    # The analysis knows what is done with a method of kwik or of a session, as with a function of the project.
    Meeting("CV010", f"{ROUTE}made(list(map(session.scalar, 'ab')))  # CV030\n"),
    Meeting("CV010", f"{ROUTE}made(partial(session.scalar, 1))  # CV011\n"),
    Meeting("CV010", f"{ROUTE}load = partial(session.scalar, 1)  # CV022\n    return load()\n"),
    Meeting("CV010", f"{ROUTE}return asyncio.gather(*map(session.scalar, 'ab'))\n"),
    Meeting("CV010", "async def f(c):\n    g = partial(crud_users.get, context=c)\n    return await g(entity_id=1)\n"),
    Meeting("CV010", f"{RETRY}{ROUTE}return retry(session.commit)  # CV022\n"),
    Meeting("CV030", f"{RETRY.replace('fn()', 'fn()  # CV022')}{ROUTE}return retry(lambda: session.scalar(1))\n"),
    # A script that starts a coroutine with its session: what the session is made for, and the function around it.
    Meeting(
        "CV021",
        (
            f"{SYNC_USERS}def script():\n    with create_session(create_engine(1)) as s:\n"
            "        asyncio.run(users(s))  # CV022\n"
        ),
    ),
    # So it is when it takes the function out of a table, or a helper gets it: such a script has to change.
    *(
        Meeting(
            "CV021",
            (
                f"{SYNC_USERS}JOBS = [users]\nasync def go(step, s):\n    await step(s)\n"
                "def script():\n    with create_session(create_engine(1)) as s:\n"
                f"        asyncio.run({call})  # CV022\n"
            ),
            again=again,
        )
        # In a second run it is not known that the function was a coroutine always, and nothing calls it from the table.
        for call, again in (("JOBS[0](s)", None), ("go(users, s)", "CV011 CV022"))
    ),
    Meeting(
        "CV021",
        (
            f"{READ}JOBS = [read]  # CV022\n{ROUTE}read(session)\n"
            "def script():\n    with create_session(create_engine(1)) as s:\n        JOBS[0](s)\n"
        ),
    ),
    # That holds also for one that gives its session to what calls it: the function that it gives with it, or keeps.
    *(
        Meeting(
            "CV021",
            (
                f"{READ}{ROUTE}read(session)\n{holder}"
                f"def script():\n    with create_session(create_engine(1)) as s:\n        {call}\n"
            ),
            again="" if "CV011" in call else None,
        )
        for holder, call in (
            ("class Box:\n    jobs = [read]  # CV022\n    def go(self, s):\n        self.jobs[0](s)\n", "Box().go(s)"),
            ("JOBS = [read]  # CV022\ndef go(s):\n    JOBS[0](s)\ndef on(s):\n    go(s)\n", "on(s)"),
            ("JOBS = {}\ndef keep(fn):\n    JOBS['a'] = fn\nkeep(read)  # CV022\n", "JOBS['a'](s)"),
            ("def go(fn, s):\n    made(lambda: fn(s))\n", "go(read, s)  # CV011"),
            ("class Job:\n    def __init__(self, fn):\n        self.fn = fn\n", "Job(read).fn(s)  # CV022"),
        )
    ),
    # -- beside a sync session that async code makes
    Meeting("CV030", f"{SHARED_BY}async def f():\n    with Session(shared) as s:  # CV024\n        s.scalar(1)\n"),
    Meeting(
        "CV030",
        (
            f"{SHARED_BY}own = sessionmaker(shared)  # CV024\nasync def f():\n    with own() as s:\n"
            "        s.scalar(1)\n"
            "    with own.begin() as s:\n        s.scalar(1)\n"
        ),
    ),
    Meeting(
        "CV024",
        f"{SHARED_BY}def both():\n    with Session(shared) as s:  # CV020\n        s.scalar(1)\n{ROUTE}both()\n",
        kept="def main():\n    both()\n",
    ),
    # What gets it from the object that makes it raises too, and has nothing to correct.
    Meeting(
        "CV021",
        (
            f"{SHARED_BY}class Tool:\n    def __init__(self):\n        self.s = Session(shared)  # CV024\n"
            "@router.get('/')\ndef first():\n    return Tool().s.scalar(1)\n"
        ),
    ),
    # It blocks the event loop, whoever else runs the function; and all that use a factory have the entry of that.
    Meeting(
        "CV021",
        f"def both():\n    {OWN.replace('own:', 'own:  # CV024')}async def f():\n    both()\n",
        kept="def main():\n    both()\n",
    ),
    Meeting(
        "CV021",
        (
            f"{SHARED_BY}own = sessionmaker(shared)  # CV024\ndef one():\n    own().scalar(1)\n"
            "def two():\n    own().scalar(1)\nasync def f():\n    one()\n    two()\n"
        ),
    ),
    Meeting(
        "CV021",
        (
            "import requests\ndef load():\n    with Session(eng) as own:  # CV024\n"
            "        requests.get(own.scalar(1))  # CV070\nasync def f():\n    load()\n"
        ),
    ),
    # A coroutine function that needs an async one raises with it, wherever it is made.
    Meeting(
        "CV024",
        (
            "from sqlalchemy.ext.asyncio import AsyncSession\n"
            "async def flush_it(s: AsyncSession):\n    await s.flush()\n"
            "async def f():\n    await flush_it(Session(eng))  # CV022\n"
            "    with Session(eng) as own:\n        await flush_it(own)  # CV022\n"
        ),
    ),
    # -- beside a ``with`` in code that cannot await: what is done with its object goes where the ``with`` goes
    Meeting(
        "CV011",
        (
            f"{SHARED}1\n        with engine.connect() as c:  # CV030\n            self.n = c.scalar(1)\n"
            "            c.execute(1)\n"
        ),
    ),
    # -- beside a listener that a function of kwik takes the place of, which awaits a coroutine and has a thread
    Meeting("CV030", f"{ROUTE}event.listen(session, 'after_commit', lambda s: {KWIK})  # CV072\n"),
    Meeting(
        "CV030",
        (
            f"{LOAD}{ROUTE}event.listen(session, 'after_commit', on)  # CV072\n    load()\n"
            f"def on(s):\n    {KWIK}\n    made(lambda: load())\n"
        ),
    ),
    Meeting(
        "CV030",
        (
            f"{ROUTE}event.listen(session, 'after_commit', on)  # CV072\n"
            "    event.listen(session, 'before_flush', on)\n"
            f"def on(s, *_):\n    {KWIK}  # CV030\n"
        ),
    ),
    # What a direct call of it does is lost, whatever takes the place of the listener.
    Meeting(
        "CV010",
        (
            f"{ROUTE}event.listen(session, 'after_commit', on)  # CV072\n    on(session)\n    {KWIK}\n"
            f"def on(s):\n    {KWIK}  # CV030\n"
        ),
    ),
    # One for the end of every transaction stays, so there are two things to do.
    Meeting(
        "CV021",
        (
            f"{ROUTE}event.listen(session, 'after_transaction_end', on)  # CV072\n    {KWIK}\n"
            f"def on(s, t):\n    {KWIK}  # CV030\n"
        ),
    ),
    Meeting("CV010", f"{GIVEN_X}event.listen(session, 'after_commit', lambda s: x.commit())  # CV072\n"),
    Meeting(
        "CV036",
        (
            f"{ROUTE}event.listen(session, 'after_commit', lambda s: made.app.state.SessionLocal())  # CV072\n"
            "    event.listen(session, 'after_commit', on)  # CV072\n"
            "def on(s):\n    made.app.state.SessionLocal()\n"
        ),
    ),
    Meeting(
        "CV070",
        (
            f"import requests\n{ROUTE}event.listen(session, 'after_commit', on)  # CV072\n"
            "    event.listen(session, 'after_commit', lambda s: requests.get(1))  # CV072\n"
            "    event.listen(session, 'after_commit', requests.get)  # CV072\n"
            "def on(s):\n    requests.get(1)\n"
        ),
    ),
    # -- beside what the callers of a helper give it
    # The listener is on a session that is always async, or on one that may be a sync one too.
    Meeting(
        "CV030",
        (
            f"{ROUTE}on_commit(session)\n    {KWIK}\n"
            "def on_commit(s):\n    event.listen(s, 'after_commit', made)  # CV072\n"
        ),
    ),
    Meeting(
        "CV072",
        (
            f"{ROUTE}on_commit(session)\n    {KWIK}\n"
            "def on_commit(s):\n    event.listen(s, 'after_commit', on)  # CV030\ndef on(s):\n    s.scalar(1)\n"
        ),
        kept="def main():\n    on_commit(Session(eng))\n",
    ),
    # A function that is split has a listener in either version, each on a session of one kind.
    *(
        Meeting(
            "CV030",
            (
                "def get_db():\n    with create_session(create_engine(1)) as s:\n        yield s\n"
                f"{ROUTE}made(Depends(get_db))\n    both(session)\ndef both(s{given}):  # CV020\n"
                "    event.listen(s, 'before_flush', made)\n    s.scalar(1)\n"
            ),
            kept="def main():\n    both(Session(eng))\n",
        )
        for given in (": Session", ": Session = Depends(get_db)")
    ),
    # What a handler calls is in the listener that is replaced too, or uses the session of its object.
    Meeting(
        "CV030",
        (
            f"{ROUTE}Audit(session)\n    {KWIK}\nclass Audit:\n    def __init__(self, session: Session):\n"
            "        self.session = session\n        event.listen(session, 'after_commit', self.on)  # CV072\n"
            "    def on(self, s):\n        self.write()\n    def write(self):\n        self.session.execute(1)\n"
        ),
    ),
    Meeting(
        "CV070",
        (
            f"import requests\n{ROUTE}event.listen(session, 'after_commit', on)  # CV072\n"
            "def on(s):\n    tell()\ndef tell():\n    requests.get(1)\n"
        ),
    ),
    Meeting(
        "CV021",
        (
            f"{ROUTE}Audit(session)\n    {KWIK}\nclass Audit:\n    def __init__(self, session: Session):\n"
            "        self.session = session\n        event.listen(session, 'before_commit', self.on)\n"
            "    def on(self, s):\n        self.write()\n"
            "    def write(self):\n        self.session.execute(1)  # CV030\n"
        ),
    ),
    # The factory of the application, that a helper has a listener on.
    Meeting(
        "CV036",
        (
            f"{OF_APP}log(app.state.SessionLocal)\n    {KWIK}\n"
            "def log(f):\n    event.listen(f, 'before_flush', made)  # CV030\n"
        ),
        kept="def main(app):\n    made(app.state.SessionLocal)  # CV036\n",
    ),
    # What makes a sync session, or a factory of them, on an engine that a caller gives.
    Meeting(
        "CV030",
        (
            f"{SHARED_BY}def use(e):\n    with Session(e) as s:  # CV024\n        s.scalar(1)\n"
            "async def f():\n    use(shared)\n"
        ),
    ),
    Meeting(
        "CV030",
        (
            f"{SHARED_BY}def maker(e):\n    return sessionmaker(e)  # CV024\n"
            "async def f():\n    with maker(shared)() as s:\n        s.scalar(1)\n"
        ),
    ),
    # A factory that gets engines of both kinds: the sync side has the session that it had.
    Meeting(
        "CV021",
        (
            f"{SHARED_BY}def made_of(e):\n    return create_session(e)  # CV020\n"
            "async def f():\n    with made_of(shared) as s:\n        s.scalar(1)\n"
        ),
        kept="def main():\n    with made_of(eng) as s:\n        s.scalar(1)\n",
    ),
    # -- beside a function that is a value: its entry is about what calls it from where it is kept
    Meeting("CV010", f"{REGISTRY}{KEPT}{ROUTE}fetch = HANDLERS['a']\n    fetch(ctx)\n"),
    Meeting("CV010", f"{SPEC}{OF_SPECS}{KEPT}{ROUTE}HANDLERS['a'].fetch(ctx)\n"),
    Meeting("CV010", f"{SPEC}{OF_SPECS.replace('CV022', 'CV011')}{KEPT}def f(x):\n    x.fetch(1)\n", again="CV010"),
    Meeting("CV010", f"{SPEC}{FETCH}ALL = [Spec(fetch)]  # CV022\n{ROUTE}ALL[0].fetch(ctx)\n"),
    Meeting(
        "CV010",
        f"{SPEC}{FETCH}ALL = [Spec(fetch)]  # CV011\ndef f(x):\n    x.fetch(1)\n".replace("fetch", "pull"),
        again="CV010",
    ),
    Meeting("CV010", f"{SPEC}{FETCH}def f():\n    one = Spec(fetch)  # CV022\n    one.fetch(1)\n"),
    # The entry names one place; another one has its own.
    Meeting(
        "CV010",
        (
            f"{SPEC}{FETCH}ALL = [Spec(fetch)]  # CV011\ndef f(x):\n    x.fetch(1)\n"
            "def g(x):\n    x.fetch(1)  # CV010\n"
        ).replace("fetch", "push"),
        again="CV010 CV010",
    ),
    # What blocks in the function, and that its coroutine is dropped, are two things to do.
    Meeting(
        "CV011",
        (
            f"import requests\n{REGISTRY}{KEPT.replace(':\n', ':\n    requests.get(1)  # CV070\n')}"
            f"{ROUTE}HANDLERS['a'](ctx)\n"
        ),
    ),
    # A parameter that is called with a session, and what it is given: what is certain, or else where the call is.
    Meeting(
        "CV011",
        (
            f"{READ}def go(job, s: Session):\n    job(s)\n    s.scalar(1)\n"
            f"{ROUTE}read(session)\n    go(read, session)  # CV022\n    go(made, session)\n"
        ),
    ),
    Meeting(
        "CV011",
        (
            f"{READ}def go(job, s: Session):\n    def inner():\n        job(s)  # CV011\n    inner()\n    s.scalar(1)\n"
            f"{ROUTE}read(session)\n    go(read, session)\n    go(made, session)\n"
        ),
    ),
    # In a function that is split, what it does with another one goes with either version.
    *(
        Meeting(
            "CV022",
            (
                f"def fetch(s: Session):\n    {KWIK}\n{ROUTE}both(session)\n"
                f"def both(s: Session):  # CV020\n    s.scalar(1)\n    {use}\n"
            ),
            kept="def main():\n    both(Session(eng))\n",
        )
        for use in ("[fetch][0](s)", "made(fetch, s)")
    ),
    # A star import that may hide what gets a function, or is written on it: more is known once it has moved.
    Meeting(
        "CV022",
        (
            f"from kwik import Kwik\nfrom vendor import *  # CV011\nfrom kwik.crud import crud_users\n{FETCH}"
            "app = Kwik(seed_db=fetch)\n"
        ),
    ),
    Meeting(
        "CV022",
        (f"from vendor import *  # CV011\nfrom kwik.crud import crud_users\nown = APIRouter()\n@own.get('/')\n{FETCH}"),
    ),
    Meeting(
        "CV022",
        (
            f"{SPEC}from vendor import *  # CV011\nfrom kwik.crud import crud_users\n{FETCH}"
            "ALL = [Spec(fetch)]\ndef f():\n    ALL[0].fetch(1)  # CV010\n"
        ).replace("fetch", "take"),
    ),
    # A function that a listener calls, and that a decorator keeps for others, or that they give away.
    Meeting(
        "CV010",
        (
            f"{REPO}{REGISTRY.replace('  # CV022', '')}@on('a')\ndef save(x):\n    x.load(1)  # CV010\n"
            f"{ROUTE}event.listen(session, 'after_commit', tell)  # CV072\n    {KWIK}\ndef tell(s):\n    save(s)\n"
        ),
    ),
    Meeting(
        "CV030",
        (
            f"{ROUTE}event.listen(session, 'before_flush', tell)\n    {KWIK}\n    made(save, session)\n"
            "def tell(s, *_):\n    save(s)\ndef save(s: Session):  # CV021\n    s.scalar(1)\n"
        ),
    ),
    # What a handler gives the session around it, or that of its object, to: called, or given to other code with it.
    *(
        Meeting(
            "CV021",
            (
                f"{ROUTE}def on(s, *_):\n        {given}  # CV030\n    event.listen(session, 'before_flush', on)\n"
                f"    {KWIK}\n{READ}"
            ),
        )
        for given in ("read(session)", "made(read, session)")
    ),
    *(
        Meeting(
            "CV021",
            (
                f"{ROUTE}Audit(session)\n    {KWIK}\nclass Audit:\n    def __init__(self, session: Session):\n"
                "        self.session = session\n        event.listen(session, 'before_commit', self.on)\n"
                f"    def on(self, s):\n        {given}  # CV030\n{READ}"
            ),
        )
        for given in ("read(self.session)", "made(read, self.session)")
    ),
    Meeting(
        "CV021",
        (
            f"{ROUTE}Audit(session)\n    {KWIK}\nclass Audit:\n    def __init__(self, session: Session):\n"
            "        self.session = session\n        event.listen(session, 'before_commit', self.on)\n"
            "    def on(self, s):\n        made(self.write, self.session)  # CV030\n"
            "    def write(self):\n        self.session.execute(1)\n"
        ),
    ),
    # A lambda that is registered, and what it does with the session factory of the application.
    Meeting(
        "CV011",
        "from fastapi import FastAPI\napp = FastAPI(on_startup=[lambda: app.state.SessionLocal()])  # CV036\n",
    ),
    # A star import that may hide what is imported above it.
    Meeting("CV010", "from vendor import *  # CV011\nasync def f(s: Session):\n    s.commit()\n"),
    # The class that code asks for is one thing to look at, and the call of what is not known another one.
    Meeting(
        "CV010",
        (
            f"{ROUTE}ask(session)\n    {KWIK}\ndef ask(s):\n    if isinstance(s, Session):  # CV033\n"
            "        s.scalar(1)  # CV022\n"
        ),
    ),
    Meeting("CV033", f"{ROUTE}made(isinstance(session, Session))\n    {KWIK}\n"),
    # -- blocking calls
    Meeting(
        "CV010",
        (
            f"import requests\ndef load():\n    requests.get(1)  # CV070\n    return {KWIK}\n"
            "async def f():\n    await asyncio.to_thread(load)\n"
        ),
    ),
    Meeting("CV070", "import requests\n@event.listens_for(Session, 'x')\ndef on(s):  # CV071\n    requests.get(1)\n"),
    Meeting(
        "CV021",
        (
            "import requests\n@event.listens_for(Session, 'x')\ndef on(s: Session):  # CV071\n"
            "    s.scalar(1)\n    requests.get(1)\n"
        ),
    ),
    # -- a test that is left because of sync code: awaiting what else it does is a part of the edit that it needs
    *(
        Meeting(
            code,
            f"import requests\n{REPO}{LOAD}def on(s): ...\n",
            kept=TOTAL,
            test=f"{start}def test_a(session, x):  # CV054\n    total(session)\n    {line}\n",
        )
        for start in ("", "async ")
        for code, line in (
            ("CV010", "x.load(1)"),
            ("CV010", "x.commit()"),
            ("CV022", "asyncio.to_thread(session.commit)"),
            ("CV025", "session.bulk_save_objects([])"),
            ("CV030", "made(lambda: load())"),
            ("CV032", "x.t = session.begin()"),
            ("CV034", "any(load() for _ in 'ab')"),
            ("CV035", "sqlalchemy.inspect(x).session"),
            ("CV037", "book = session.get(Book, 1)\n    session.expire(book)\n    made(book.id)"),
            ("CV039", "session.query(Book)"),
            ("CV045", "made(session.get(Book, 1).shelf)"),
            ("CV072", "event.listen(session, 'after_commit', on)"),
        )
    ),
    # What it leaves to other code, or asks of it, is another cause.
    Meeting(
        "CV054",
        f"{LOAD}def other():\n    load()\n",
        kept=TOTAL,
        test=(
            "import inspect\ndef test_a(session, x):  # CV054\n    total(session)\n"
            "    x.app.state.SessionLocal()  # CV036\n    made(load)  # CV011\n"
            "    if inspect.iscoroutinefunction(load):  # CV033\n        made()\n"
        ),
        again="CV054 CV036",
    ),
    # One with a sync session of its own is right as it is, but for what it does besides.
    Meeting(
        "CV054",
        f"{REPO}",
        kept=TOTAL,
        test=(
            "def test_a(x):\n    own = create_session(create_engine(1))\n    own.flush()\n    total(own)\n"
            "    x.load(1)  # CV010\n"
        ),
    ),
    # Code of the application that only such a test uses keeps the session that the test then gives it.
    Meeting(
        "CV054",
        "def used(session: Session):  # CV021\n    session.scalar(1)\n",
        kept=TOTAL,
        test="def test_a(session):  # CV054\n    total(session)\n    used(session)\n",
    ),
    # -- code of the application that tests run: what blocks there blocks no one else, nor does a session of its own
    Meeting(
        "CV070",
        "import requests\ndef fetch():\n    requests.get(1)\n",
        test="def test_a(session):\n    session.flush()\n    fetch()\n    requests.get(2)\n",
    ),
    Meeting(
        "CV024",
        f"def used():  # CV021\n    {OWN}",
        test="def test_a(session):\n    session.flush()\n    used()\n",
    ),
    # A task that is left has its entry, whoever else uses what it leads to, and a test that is left has its own.
    Meeting(
        "CV021",
        (f"{BOUND}only(db)\ndef only(db: Session):\n    db.scalar(1)\n    {KWIK}\n"),
        kept=TOTAL,
        test="def test_a(session):  # CV054\n    total(session)\n    task(1)\n    only(session)\n",
    ),
    Meeting(
        "CV010",
        f"{BOUND}x.save(db)\n        {KWIK}\n",
        test=f"{FACTORY}def test_a(make):\n    task(make)  # CV011\n",
        again="",
    ),
    # -- what is said of a test or fixture as a whole has one place
    Meeting(
        "CV082",
        "",
        kept="def of_context(ctx):\n    ctx.session.scalar(1)\n",
        test=f"{FIXTURE}regular_user(session):  # CV027\n    {OWN_CONTEXT}\n    return 1\n",
    ),
    Meeting(
        "CV027",
        "",
        kept="def of_context(ctx):\n    ctx.session.scalar(1)\n",
        test=(
            f"{FIXTURE}admin_user(session):  # CV081\n    session.flush()\n    of_context(session)\n"
            f"    {OWN_CONTEXT}\n    return 1\n"
        ),
    ),
    Meeting(
        "CV083",
        "",
        kept="def of_context(ctx):\n    ctx.session.scalar(1)\n",
        test=f"def test_a(engine):  # CV027\n    made(engine, Book)\n    {OWN_CONTEXT}\n",
    ),
    Meeting(
        "CV083",
        "",
        test="def test_a(engine):  # CV083\n    create_session(engine).scalar(select(Book))\n",
    ),
    # What a fixture does beside giving another object than kwik's.
    Meeting(
        "CV081",
        "",
        test=(
            f"{FIXTURE}engine(settings):  # CV081\n    own = create_engine(settings)\n"
            "    sqlalchemy.inspect(own)  # CV030\n    return own\n"
        ),
        again="CV030",  # it gives an async engine by then
    ),
    # -- a function that a fixture or a test gives away
    Meeting("CV010", "", test=f"{FACTORY.replace('return _make', 'return partial(_make)')}def test_a(make): make()\n"),
    Meeting(
        "CV010",
        "",
        test=(
            f"{FIXTURE}ready(request):\n    request.addfinalizer(partial(crud_users.get, entity_id=1))  # CV030\n"
            "    return 1\n"
        ),
    ),
    # The lambda calls what the mock has: once it awaits that, nothing is left to do.
    Meeting(
        "CV011",
        f"class Books:\n    def one(self):\n        return {KWIK}\nbooks = Books()\n",
        test=(
            f"import MODULE as target\nfrom unittest.mock import Mock\n{FACTORY}def test_a(make, monkeypatch):\n"
            "    monkeypatch.setattr(target, 'books', Mock(one=make))\n    made(lambda: target.books.one())  # CV030\n"
        ),
        again="CV010",
    ),
    # A call that may lead to several functions, of which one becomes a coroutine function.
    Meeting(
        "CV010",
        "",
        test=(
            f"{FACTORY.replace('    return _make', '    return _make if made() else object()')}"
            "def test_a(make):\n    make()  # CV022\n"
        ),
        again="CV010",
    ),
    # The listener of a commit is replaced, and what replaces it awaits a coroutine.
    Meeting(
        "CV054",
        f"def on(s):\n    {KWIK}\n",
        test=(
            "def test_a(session):\n    event.listen(session, 'after_commit', on)  # CV072\n"
            "def test_b(session):\n    event.listen(session, 'before_flush', on)  # CV054\n"
        ),
    ),
    # -- functions, factories and classes as values, in tests
    # In a test that is left, its entry stands for the class it asks for, and for the factory that it gives away.
    *(
        Meeting(left, "", kept=TOTAL, test=f"{start}def test_a(session, x):  # CV054\n    total(session)\n    {line}\n")
        for start in ("", "async ")
        for left, line in (
            ("CV033", "made(isinstance(session, Session))"),
            ("CV033", "made(isinstance(x, Session))"),
            ("CV011", "made(create_session)"),
            ("CV072", "event.listen(session, 'after_commit', made)"),
        )
    ),
    # The graph knows what calls the function of a fixture: it is no parameter that other code fills.
    Meeting(
        "CV011",
        "",
        test=(
            f"{FIXTURE}make():\n    def _make(s):\n        return {KWIK}\n    return _make\n"
            "def test_a(make, session):\n    make(session)\n"
        ),
    ),
    # A table that the test fills: the call that does not await is named, and not only that there may be one.
    Meeting(
        "CV011",
        f"{LOAD}TABLE = {{}}\ndef call(name):\n    return TABLE[name]()\n",
        test="def test_a():\n    TABLE['a'] = load  # CV022\n    call('a')\n",
    ),
    # A lambda that a parameter gets has the finding of the function that calls it, also one that a test gives.
    Meeting(
        "CV011",
        (
            f"{LOAD}def once(fn, session: Session):\n    return fn(session)  # CV022\n"
            f"{ROUTE}once(lambda s: load(), session)\n"
        ),
        again="CV010",
    ),
    Meeting(
        "CV011",
        f"{LOAD}def once(fn, session: Session):\n    return fn(session)\n",
        test="def test_a(session):\n    once(lambda s: load(), session)  # CV030\n",
        again="CV010",
    ),
    # A mock in a variable that wraps the function which it takes the place of: its class is what is wrong.
    Meeting(
        "CV011",
        LOAD,
        test=(
            "import MODULE as target\nfrom unittest.mock import Mock\ndef test_a(monkeypatch):\n"
            "    spy = Mock(wraps=target.load)\n    monkeypatch.setattr(target, 'load', spy)  # CV051\n"
        ),
        again="",
    ),
    # A star import below the others hides what a test uses.
    Meeting(
        "CV010",
        "",
        test=(
            f"from vendor import *  # CV011\ndef test_a(session):\n    {KWIK}\n    crud_users.get(1, context=session)\n"
        ),
    ),
    # What a lambda gives in the place of a dependency, and the coroutine that it uses for that.
    *(
        Meeting(
            left,
            (
                f"class Desk:\n    def go(self):\n        return {KWIK}\ndef desk():\n    return Desk()\n"
                "@router.get('/desk')\ndef go(one: Desk = Depends(desk)):\n    return one.go()\n"
            ),
            test=(
                "class Fake:\n    def go(self):\n        return 1\n"
                f"def fake():\n    {KWIK}\n    return Fake()\n"
                f"def test_a(app):\n    app.dependency_overrides[desk] = lambda: {given}\n"
            ),
            again="" if left == "CV011" else "CV010",
        )
        for left, given in (("CV011", "Fake()  # CV050"), ("CV050", "fake()  # CV030"))
    ),
    # The mock in the place of a coroutine awaits what it wraps: only what the test itself lacks is left.
    Meeting(
        "CV011",
        LOAD,
        kept=TOTAL,
        test=(
            "import MODULE as target\nfrom unittest.mock import Mock\n"
            "def test_a(monkeypatch, session):  # CV054\n    total(session)\n"
            "    monkeypatch.setattr(target, 'load', Mock(wraps=load))  # CV051\n"
        ),
        again="CV054",
    ),
    # What code of the application does with a function of a fixture is not followed there, in a task or elsewhere.
    Meeting(
        "CV010",
        "def go(make):\n    make()\n",
        test=f"{FACTORY}def test_a(make):\n    go(make)  # CV011\n",
        again="",
    ),
    # -- the clients, mocks and patches of tests
    # A lambda in the place of a coroutine function: right when it gives a coroutine, or it has to be another one.
    Meeting("CV030", LOAD, test=f"{PLACE}lambda: {KWIK})\n"),
    Meeting("CV051", LOAD, test=f"{PLACE}lambda: [{KWIK}])  # CV030\n"),
    Meeting("CV010", LOAD, test=f"{PLACE}lambda: x.load())  # CV051\n"),
    # So is a request of the client, or a ``partial``.
    Meeting("CV050", LOAD, test=f"{PLACE}client.get)\n"),
    Meeting("CV010", LOAD, test=f"{PLACE}partial(crud_users.get, entity_id=1, context=None))\n"),
    # The requests of a client whose class shows what they are.
    Meeting("CV010", "", test=f"{CLIENT}partial(who.token_for, None)  # CV011\n"),
    Meeting("CV010", "", test=f"{CLIENT}threading.Thread(target=who.token_for).start()  # CV061\n"),
    Meeting("CV061", "", test=f"{CLIENT}asyncio.to_thread(who.token_for, None)  # CV022\n"),
    # What the listener of a commit does with the client comes after the listener.
    Meeting("CV061", "", test=f"{CLIENT}event.listen(session, 'after_commit', client.close)  # CV072\n"),
    Meeting("CV061", "", test=f"{CLIENT}event.listen(session, 'after_commit', lambda _: client.close())  # CV072\n"),
    Meeting(
        "CV061",
        "",
        test=(
            f"{CLIENT}def on(_):\n        client.close()\n        partial(client.get, 1)\n"
            "    event.listen(session, 'after_commit', on)  # CV072\n"
        ),
    ),
    # What a test that is left gives to code that stays sync, whose parameter has no type.
    *(
        Meeting(
            "CV022",
            "",
            kept="def total(own):\n    return own.scalar(1)\n",
            test=f"{start}def test_a(session):  # CV054\n    total(session)\n",
        )
        for start in ("", "async ")
    ),
    # What is not known in a lambda has its own, and what is known has one.
    Meeting(
        "CV010",
        f"{REPO}{LOAD}",
        test=(
            f"{CLIENT}made(\n        lambda: (\n            load(),  # CV030\n"
            "            x.load(1),  # CV010\n        )\n    )\n"
        ),
        again="CV010 CV010",
    ),
    # Two coroutines in one lambda, or in a test that stays sync, of which one was a coroutine before a second run.
    Meeting("CV010", LOAD, test=f"{CLIENT}made(lambda: client.get(load()))  # CV030\n"),
    Meeting(
        "CV010",
        LOAD,
        test=(
            "import unittest\nclass TestOld(unittest.TestCase):\n    def test_a(self):\n"
            "        crud_users.get(entity_id=load(), context=None)  # CV054\n"
        ),
    ),
    # -- a test that is left has one, whatever else it does that a report knows of; so has one of ``unittest``
    *(
        Meeting(
            left,
            f"{MANAGER}{MAKER}",
            kept=TOTAL,
            test=f"def test_a(session):  # CV054\n    total(session)\n    {code}\n",
        )
        for left, code in (
            ("CV022", "with entered() as s:\n        made(s)"),
            ("CV022", "with OWN:\n        load()"),
            ("CV010", "STATE.one = load()"),
            ("CV024", "scoped_session(Local)().scalar(1)"),
            ("CV039", "Local().query(1)"),
            ("CV072", "event.listen(Local(), 'after_commit', lambda _: load())"),
            ("CV022", "threading.Thread(target=load).start()"),
        )
    ),
    *(
        Meeting(left, f"{MANAGER}{MAKER}", test=f"{UNITTEST}{code}\n", again=again)
        for left, code, again in (
            ("CV022", "with entered() as s:  # CV054\n            made(s)", "CV054"),
            ("CV022", "with OWN:\n            load()  # CV054", "CV010"),
            ("CV039", "s = Local()  # CV054\n        s.query(1)", "CV039"),
        )
    ),
    # The same in what a test runs, or in code of the application that nothing runs in the event loop.
    *(
        Meeting(
            left, f"{MAKER}def idle():\n    s = Local()\n    {code}\n", test=f"def test_a(client):\n    {start}{code}\n"
        )
        for start in ("s = Local()\n    ",)
        for left, code in (
            ("CV022", "s.query(1)  # CV039"),
            ("CV030", "event.listen(s, 'after_commit', lambda _: load())  # CV072"),
        )
    ),
    # A session that a thread makes on an engine of its own works there, wherever the thread is started.
    Meeting("CV030", f"{THREADED}{ROUTE}threading.Thread(target=job).start()\n", test=f"{STARTED}job).start()\n"),
    # What an event handler finds by a name that is made when it runs: the call has it, and not what finds it as well.
    *(
        Meeting(
            "CV021",
            (
                "Local = create_session_factory(create_engine('x'))\nclass Desk:\n"
                "    def __init__(self, db: Session):\n        self.db = db\n"
                f"    def on_a(self, n):\n        return self.db.scalar(n)\n{ROUTE}Local().scalar(1)\n"
                f"@event.listens_for(Session, 'before_flush')\ndef hook(session, *_, kind='a'):\n    {found}\n"
            ),
            again="CV021",
        )
        for found in (
            "getattr(Desk(Local()), f'on_{kind}')(1)  # CV030",
            "one = getattr(Desk(Local()), f'on_{kind}')\n    one(1)  # CV030",
        )
    ),
    # A lock that a class takes where a plain ``with`` enters it, and the coroutine that it reaches there: two edits.
    Meeting(
        "CV022",
        (
            f"import threading\n{LOAD}class Held:\n    def __init__(self):\n        self.lock = threading.Lock()\n"
            "    def __enter__(self):\n        self.lock.acquire()  # CV073\n        load()  # CV030\n"
            f"    def __exit__(self, *_):\n        self.lock.release()\n{ROUTE}with Held():\n        load()\n"
        ),
        again="CV073 CV010",
    ),
    # A function that somebody made a coroutine, dropped by a call and by a thread; and one that a thread gets with a
    # star, or as the method of an object without types.
    Meeting(
        "CV022",
        (
            "import threading\nasync def sent():\n    await asyncio.sleep(0)\n"
            f"{ROUTE}sent()  # CV010\n    threading.Thread(target=sent).start()  # CV010\n"
        ),
    ),
    Meeting(
        "CV011",
        (
            f"import threading\n{LOAD}def start(*steps):\n    for step in steps:\n"
            f"        threading.Thread(target=step).start()\n{ROUTE}start(load)  # CV022\n"
        ),
    ),
    Meeting(
        "CV010",
        (
            "import threading\nclass Job:\n    def __init__(self, own):\n        self.own = own\n    def run(self):\n"
            f"        self.own.scalar(1)  # CV030\n{ROUTE}threading.Thread(target=Job(session).run).start()\n"
        ),
    ),
    # Without types, in a function that only a table leads to: a method of the session that is named, and what a plain
    # ``with`` calls. The one is where it is named, the other where the class enters.
    Meeting(
        "CV010",
        f"def store(db):\n    get = db.scalar  # CV022\n    get(1)\nT = {{'a': store}}\n{ROUTE}T['a'](session)\n",
    ),
    Meeting(
        "CV022",
        (
            "class Unit:\n    def __init__(self, db):\n        self.db = db\n    def __enter__(self):\n"
            "        self.db.scalar(1)  # CV030\n    def __exit__(self, *_):\n        self.db.commit()\n"
            f"def use(db):\n    with Unit(db):\n        made()\nT = {{'a': use}}\n{ROUTE}T['a'](session)\n"
        ),
    ),
    # What an attribute without a type makes may be a context manager: then the ``with`` around it stays as it is.
    *(
        Meeting(
            "CV010",
            (
                f"from contextlib import nullcontext\nclass Desk:\n    def __init__(self, make):\n"
                f"        self.make = make\n    def go(self):\n        with self.make() as s:{at_with}\n"
                f"            s.scalar(1){inside}\n{ROUTE}Desk(lambda: {held}).go()\n"
            ),
        )
        for held, at_with, inside in (("session", "  # CV022", ""), ("nullcontext(session)", "", "  # CV022"))
    ),
    # What a function reads of an object that is just made, beside what it does with a session without a type: each has
    # its own. When it has expired the object, that is what the entry is about.
    Meeting(
        "CV010",
        (
            "def fill(book, db):\n    get = db.scalar  # CV022\n    get(book.shelf)  # CV045\n"
            f"{ROUTE}{NEW_BOOK}fill(book, session)\n"
        ),
    ),
    Meeting(
        "CV022",
        (
            "class Unit:\n    def __init__(self, db):\n        self.db = db\n    def __enter__(self):\n"
            "        self.db.scalar(1)  # CV030\n        return self\n    def __exit__(self, *_):\n"
            "        self.db.commit()\n    def fill(self, book):\n        return book.shelf  # CV045\n"
            f"{ROUTE}{NEW_BOOK}with Unit(session) as unit:\n        unit.fill(book)\n"
        ),
    ),
    Meeting(
        "CV045",
        (
            "def fill(book, s: Session):\n    s.expire(book)\n    made(book.shelf)  # CV037\n"
            f"{ROUTE}{NEW_BOOK}fill(book, session)\n"
        ),
    ),
    # A class that only a table leads to: where it is made has the entry, for all that its methods do without types, and
    # none says that a method may be the one of another class.
    *(
        Meeting(
            left,
            f"class Unit:\n    def __init__(self, db):\n        self.db = db\n{methods}T = {{'a': Unit}}\n{use}\n",
        )
        for left, methods, use in (
            (
                "CV030",
                (
                    "    def __enter__(self):\n        self.db.begin_nested()\n        return self\n"
                    "    def __exit__(self, *_):\n        self.db.commit()\n"
                ),
                f"{ROUTE}with T['a'](session) as unit:  # CV022\n        made(unit)",
            ),
            (
                "CV010",
                "    def go(self):\n        get = self.db.scalar\n        get(1)\n",
                (
                    "class Typed:\n    def __init__(self, db: Session):\n        self.db = db\n    def go(self):\n"
                    f"        self.db.scalar(1)\n{ROUTE}Typed(session).go()\n"
                    f"{ROUTE}T['a'](session).go()  # CV022\n    one = T['a'](session)\n    one.go()"
                ),
            ),
        )
    ),
    # A function without types that a thread gets from a table.
    Meeting(
        "CV030",
        (
            f"def store(db):\n    db.scalar(1)  # CV022\nT = {{'a': store}}\n"
            f"{ROUTE}session.scalar(2)\n    asyncio.to_thread(T['a'], session)\n"
        ),
    ),
    # What a table gives when it has no such item is called where the items are.
    Meeting("CV022", f"{LOAD}{MANY}T = {{'a': many}}  # CV022\n{ROUTE}if T.get(1, load)():\n        return 1\n"),
    Meeting("CV011", f"{LOAD}{ROUTE}if {{'a': made}}.get(1, load)():  # CV022\n        return 1\n"),
    # What the portal of the client gets: the entry of the client says to await it.
    Meeting("CV022", LOAD, test="def test_a(client):\n    client.portal.call(load)  # CV061\n"),
    Meeting(
        "CV011",
        f"{LOAD}{ROUTE}load()\n",
        test="def test_a(client):\n    client.portal.start_task_soon(partial(load))  # CV061\n",
    ),
    Meeting(
        "CV030",
        LOAD,
        test="def test_a(client):\n    with made():\n        client.portal.call(lambda: load())  # CV061\n",
    ),
    # A hook that the client cannot await: the function is only named in it.
    Meeting(
        "CV011",
        f"{LOAD}{ROUTE}load()\n",
        test=(
            "from unittest.mock import MagicMock\ndef test_a(client):\n"
            "    client.event_hooks['request'].append(MagicMock(spec=load))  # CV061\n"
        ),
    ),
    # A class out of a table that says what it gets: what lacks an annotation, or is not there, is further on.
    Meeting("CV022", f"{EXPORT}{ROUTE}EXPORTS['a'](session).run()\ndef more(db):\n    db.query(Book)  # CV039\n"),
    Meeting(
        "CV022",
        (
            f"import threading\n{EXPORT}{ROUTE}EXPORTS['a'](session).run()\n"
            "def more(db):\n    threading.Thread(target=db.commit).start()  # CV030\n"
        ),
    ),
    # What a context manager gives: it stays in its ``with``, and a method that is gone has the entry for that.
    Meeting(
        "CV022",
        f"{LENT}def use(held):\n    with held as s:\n        s.query(Book)  # CV039\n{ROUTE}use(lent(session))\n",
    ),
    Meeting(
        "CV021",
        (
            f"{LENT}def use(held: AbstractContextManager[Session]):\n    with held as s:\n"
            f"        s.scalars({STREAMED})  # CV025\n{ROUTE}use(lent(session))\n"
        ),
    ),
    # A thread of the project has what it is given in ``run``, where a method that is gone has the entry for that.
    Meeting(
        "CV010",
        f"{WORKER}self.given = given\n    def run(self):\n        self.given.query(Book)  # CV039\n"
        f"{ROUTE}Worker(session).start()\n",
    ),
    Meeting(
        "CV010",
        (
            f"make = create_session_factory(create_engine('x'))\n{WORKER}self.given = given\n"
            "    def run(self):  # CV031\n        with self.given() as s:\n            s.query(Book)  # CV039\n"
            f"{ROUTE}make().scalar(1)\n    Worker(make).start()\n"
        ),
    ),
    # The name of a module that the code loads shows a function that is converted: what calls that has to await it.
    *(
        Meeting(
            "CV030",
            f"def rows(s: Session):\n    return s.scalar(1)\n{ROUTE}rows(session)\n",
            test=(
                "from importlib import import_module\nNAME = 'session'\ndef test_a(session, request):\n"
                f"    import_module('MODULE').rows({given})  # CV010\n"
            ),
        )
        for given in ("session", "request.getfixturevalue(NAME)")
    ),
    # The sync wrapper does not run any more: only the question has an entry, and nothing in that wrapper.
    *(
        Meeting(left, TWO_WRAPPERS.replace("DO", body), again="")
        for left, body in (("CV030", "db.commit()"), ("CV039", "db.query(Book)"))
    ),
    # A method that is given away has its object, whatever calls it: its ``with`` has the entry, and not the function.
    Meeting("CV021", f"{KEEPER.replace('CODE', 'CV022')}safely(Reports(Local).build)\n"),
    Meeting(
        "CV021",
        f"{KEEPER.replace('CODE', 'CV030')}threading.Thread(target=safely, args=(Reports(Local).build,)).start()\n",
    ),
    # What a loaded function gets has one entry. In a second run nothing tells its engine from one that is right.
    *(
        Meeting(
            "CV010",
            "from importlib import import_module\nengine = create_engine('x')\nLocal = create_session_factory(engine)\n"
            f"{ROUTE}Local().scalar(1)\n    import_module('elsewhere').set_up_with({given})  # CV030\n",
            again=again,
        )
        for given, again in (("session, engine", "CV030"), ("engine", ""))
    ),
    # A choice between a session and a context manager is entered in a thread: the ``with`` has the entry for that.
    Meeting(
        "CV021",
        (
            f"import threading\n{LENT}def use(held: Session | AbstractContextManager[Session]):\n"
            "    with held as s:  # CV030\n        s.query(Book)  # CV039\n"
            f"{ROUTE}threading.Thread(target=use, args=(made(session),)).start()\n"
        ),
    ),
    # What a rollback expires has to be loaded again, however the object was loaded.
    Meeting(
        "CV045",
        (
            f"{ROUTE}book = session.get(Book, 1)\n    try:\n        session.flush()\n    except ValueError:\n"
            "        session.rollback()\n    made(book.shelf)  # CV037\n"
        ),
    ),
    # A session that a test asks for by its name is known: its calls are awaited, and a rollback of it expires objects.
    Meeting("CV010", "", test=f"{BY_NAME}made(db.scalar(1))\n"),
    Meeting("CV045", "", test=f"{BY_NAME}book = db.get(Book, 1)\n    db.rollback()\n    made(book.shelf)  # CV037\n"),
    # A route on a second, sync database keeps its thread, and nothing in it has an entry.
    *(
        Meeting(left, f"{SECOND}{body}")
        for left, body in (
            ("CV024", "with Second() as own:\n        own.scalar(1)\n"),
            ("CV039", "with Second() as own:\n        own.query(Book)\n"),
            ("CV030", "import_module('elsewhere').fill_with(Second())\n"),
        )
    ),
    # The outer decorator awaits what the thread gives back, which is a coroutine that is lost: its call has the entry.
    Meeting(
        "CV022",
        (
            f"{THREAD_BELOW}async def quoted(code):\n    return await {KWIK}\n"
            "@router.get('/')\n@awaiting\n@in_thread\ndef price_of(code):\n    return quoted(code)  # CV010\n"
        ),
    ),
    # An object has a factory of each kind: what uses the async one has the entry, and what uses the sync one has none.
    Meeting(
        "CV021",
        (
            "import threading\nfrom sqlalchemy.orm import sessionmaker\n"
            "class Stores:\n    def __init__(self, main, second):\n        self.main = main\n"
            "        self.second = second\n    def of_main(self):\n        with self.main() as s:  # CV030\n"
            "            s.query(Book)  # CV039\n    def of_second(self):\n        with self.second() as s:\n"
            "            s.query(Book)\n    def given(self):\n        return self.main()\ndef calmly(fn):\n    fn()\n"
            "Main = create_session_factory(create_engine('x'))\n"
            "STORES = Stores(Main, sessionmaker(sqlalchemy.create_engine('y')))\n"
            f"{ROUTE}Main().scalar(1)\n    threading.Thread(target=calmly, args=(STORES.of_main,)).start()\n"
            "    threading.Thread(target=calmly, args=(STORES.of_second,)).start()\n"
            "    threading.Thread(target=calmly, args=(STORES.given,)).start()\n"
        ),
    ),
]
ALONE = (
    f"{REPO}{LOAD}{ROUTE}made(session.get(Book, 1).shelf)  # CV045\n"
    f"def named():\n    return {KWIK}\nALL = [named]  # CV022\n"
    "def use(app, session: Session):  # CV021\n    made(app.state.SessionLocal)  # CV036\n    session.scalar(1)\n"
    f"{OF_APP}made(app.state.SessionLocal.begin())  # CV036\n"
    "def override(app):\n    app.dependency_overrides[made] = lambda: app.state.SessionLocal()  # CV036\n"
    "def f(x):\n    x.load(1)  # CV010\n    made(lambda: load())  # CV030\n"
    "from fastapi import FastAPI\nmade(FastAPI(on_startup=[lambda: made()]))  # CV011\n"
    "import requests\nasync def g():\n    requests.get(1)  # CV070\n"
    f"{ROUTE}made.append(session.begin())  # CV032\n    Session(eng)  # CV024\n"
    f"{ROUTE}made(session.bulk_save_objects([]))  # CV025\n    any(load() for _ in 'ab')  # CV034\n"
    "    sqlalchemy.inspect(made()).session  # CV035\n    book = session.get(Book, 1)\n    session.expire(book)\n"
    "    made(book.id)  # CV037\n    session.query(Book)  # CV039\n"
    "    event.listen(session, 'after_commit', made)  # CV072\n    asyncio.to_thread(session.commit)  # CV030\n"
    "    made(isinstance(made(), Session))  # CV033\n"
)
"""Code with each entry that is left elsewhere."""
ALONE_IN_TESTS = (
    "def test_a(sync_session):\n    load(sync_session)  # CV054\n"
    f"{FIXTURE}role_factory():  # CV081\n    return made\n{FIXTURE}regular_user():  # CV082\n    return 1\n"
    "def test_b(sync_session):  # CV027\n    Context(sync_session, None)\n"
    "def test_c(engine):  # CV083\n    create_session(engine).scalar(select(Book))\n"
    "def test_d(client, monkeypatch):\n    client.close()  # CV061\n"
    "    monkeypatch.setattr(alone, 'load', made)  # CV050\n"
    "    monkeypatch.setattr(alone, 'load', lambda: 1)  # CV051\n"
)
"""The same in tests."""
OF_TESTS = "import threading\nimport pytest\nfrom sqlalchemy import select\n"
TESTS_ALONE = f"{IMPORTS}{OF_TESTS}from app import alone\nfrom app.alone import load\n{ALONE_IN_TESTS}"


def modules_of(number: int, one: Meeting) -> dict[str, str]:
    """Return the modules of a meeting by their names; the tests write ``MODULE`` for the first."""
    found = {f"p{number}": IMPORTS + one.source, f"kept{number}": f"{IMPORTS}{one.kept}from app.p{number} import *\n"}
    if one.test:
        names = f"from app.p{number} import *\nfrom app.kept{number} import *\n"
        found[f"test_p{number}"] = f"{IMPORTS}{OF_TESTS}{names}{one.test.replace('MODULE', f'app.p{number}')}"
    return found


def converted(root: Path, meetings: list[Meeting]) -> ConvertResult:
    """Convert a project with the modules of each of ``meetings``, and with ``ALONE`` and ``ALONE_IN_TESTS``."""
    sources = {"models": MODELS, "alone": IMPORTS + ALONE, "test_alone": TESTS_ALONE}
    for number, one in enumerate(meetings):
        sources |= modules_of(number, one)
    keep_sync = ", ".join(f'"app.kept{number}"' for number in range(len(meetings)))
    settings = {"pyproject.toml": f"[tool.kwik-migrate]\nkeep_sync = [{keep_sync}]\n"}
    paths = {name: f"{'tests' if name.startswith('test_') else 'src/app'}/{name}.py" for name in sources}
    write_files(root, settings | {paths[name]: source for name, source in sources.items()})
    return convert(root, Config.load(root), Manifest.load())


def places(result: ConvertResult) -> dict[str, list[tuple[int, str]]]:
    """Return the lines and codes of the entries of each module that has some."""
    found: dict[str, list[tuple[int, str]]] = {}
    for entry in result.entries:
        found.setdefault(entry.path.stem, []).append((entry.line, entry.code))
    return found


def announced(source: str) -> list[tuple[int, str]]:
    """Return the lines of a module that announce an entry, with its code."""
    lines = enumerate(source.splitlines(), start=1)
    return [(number, match[1]) for number, line in lines if (match := EXPECTED.search(line))]


def expected(meetings: list[Meeting]) -> dict[str, list[tuple[int, str]]]:
    """Return what the modules of a project announce."""
    found = {"alone": announced(IMPORTS + ALONE), "test_alone": announced(TESTS_ALONE)}
    for number, one in enumerate(meetings):
        found |= {name: announced(source) for name, source in modules_of(number, one).items()}
    return {name: lines for name, lines in found.items() if lines}


@pytest.mark.parametrize("one", MEETINGS)
def test_one_entry_for_one_cause(tmp_path: Path, one: Meeting) -> None:
    """The one speaks whose advice works: the analysis, or what is certain and not what has to be checked."""
    assert places(converted(tmp_path, [one])) == expected([one])
    assert one.left in {code for _, code in announced(ALONE + ALONE_IN_TESTS)}


def test_all_entries_of_a_project(tmp_path: Path) -> None:
    """What is said of a module does not depend on the others, and all of it comes in the order of the source."""
    result = converted(tmp_path, MEETINGS)
    assert places(result) == expected(MEETINGS)
    assert result.entries == sorted(result.entries)


def test_a_listener_that_a_test_calls(tmp_path: Path) -> None:
    """That a test or another listener calls it says nothing: in the application, only the event runs it."""
    listens = "event.listen(session, 'after_commit', on)\n    event.listen(session, 'after_commit', again)\n"
    source = f"{IMPORTS}{ROUTE}{listens}    {KWIK}\ndef on(s):\n    {KWIK}\ndef again(s):\n    on(s)\n"
    test = "from app.m import on\ndef test_on(session):\n    on(session)\n"
    write_files(tmp_path, {"src/app/m.py": source, "src/app/models.py": MODELS, "tests/test_m.py": test})
    result = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    assert [entry.code for entry in result.entries if entry.path.stem == "m"] == ["CV072", "CV072"]


FILL = "def fill(s):\n    {}\n"
FILLS = f"{ROUTE}fill(session)\n"


@pytest.mark.parametrize(
    "source",
    [
        f"{FILL.format('return s.query(Book).all()  # CV039')}{FILLS}",
        f"{FILL.format('s.bulk_save_objects([])  # CV025')}{FILLS}",
        f"{FILL.format('s.scalar(1)  # CV022')}    q = s.query(Book)  # CV039\n    return q.all()\n{FILLS}",
        f"def fill(*args):\n    return deep(args[0])\ndef deep(s):\n    return s.query(Book).all()  # CV039\n{FILLS}",
        f"{FILL.format('return s.query(Book).all()  # CV039')}ALL = {{1: fill}}\n{ROUTE}ALL[ctx.key](session)\n",
        f"async def fill(s):\n    return s.query(Book).all()  # CV039\n{WITH_X}await fill(session)\n",
        (
            "class Shelves:\n    def __init__(self, db):\n        self.db = db\n"
            f"    def all(self):\n        return self.db.query(Book).all()  # CV039\n{ROUTE}Shelves(session).all()\n"
        ),
        # On an engine too, and what the sync side calls as well.
        (
            f"engine = create_engine('x')\n{ROUTE}create_session(engine).scalar(1)\n    run(engine)\n"
            "def run(e):\n    e.has_table(1)  # CV025\n"
        ),
        f"{FILL.format('return s.query(Book).all()  # CV039')}{FILLS}def main():\n    fill(Session(eng))\n",
        # There it works: on the sync side alone, for ``run_sync``, and where a class of the project has the method.
        f"{FILL.format('return s.query(Book).all()')}def main():\n    fill(Session(eng))\n",
        f"{FILL.format('return s.query(Book).all()')}{WITH_X}await session.run_sync(fill)\n",
        f"class Own(Session):\n    def query(self, x):\n        return x\n{FILL.format('return s.query(1)')}{FILLS}",
        f"{FILL.format('s.expunge_all(), s.in_transaction(), s.sync_session.query(1)')}{FILLS}",
        f"{FILL.format('return hasattr(s, "query") and s.query(1)')}{FILLS}",
        # The object may be a session as well.
        (
            f"engine = create_engine('x')\n{ROUTE}create_session(engine).scalar(1)\n    bind(engine)\n"
            "def bind(e):\n    return e.sync_engine if made(e) else e.get_bind()\n"
        ),
    ],
)
def test_what_an_async_object_does_not_have_in_code_without_types(tmp_path: Path, source: str) -> None:
    """It is reported as with a type, also in a second run: nothing else would say that the call fails."""
    one = Meeting("", source)
    first = converted(tmp_path, [one])
    assert places(first) == expected([one])
    for path, text in first.sources.items():
        path.write_text(text, encoding="utf-8")
    again = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    codes = [[code for _, code in places(result).get("p0", [])] for result in (first, again)]
    assert codes[0] == codes[1]


def entries_of(root: Path, source: str) -> list[Entry]:
    """Return the entries of a module whose ``Holder`` code of the sync side makes."""
    return [entry for entry in converted(root, [Meeting("", source, HOLDS)]).entries if entry.path.stem == "p0"]


@pytest.mark.parametrize(
    ("uses", "count"),
    [
        ("engine", 1),
        ("create_session(engine)", 1),
        ("Session(engine)", 1),
        ("sqlalchemy.inspect(engine)", 1),
        ("engine.connect()", 1),
        ("lambda: engine.dispose()", 1),
        ("create_session(engine).scalar(1)", 1),
        # The first entry is about the engine, also for what only names it; what cannot stay as it is has its own.
        ("create_session(engine)\n        self.raw = engine", 1),
        ("create_session(engine)\n        engine.dispose()", 2),
        ("engine\n        self.of = create_session(engine)\n        sqlalchemy.inspect(engine)", 3),
        ("engine\n        made(lambda: engine.dispose())", 2),
        ("engine.connect()\n        self.own.execute(1)", 2),
        ("engine\n        self.of = create_session(self.own)", 2),
    ],
)
def test_what_to_do_about_a_shared_engine(tmp_path: Path, uses: str, count: int) -> None:
    """Nothing can be awaited there, and with an engine of its own the code is right as it is."""
    entries = entries_of(tmp_path / "a", f"{SHARED}{uses}\n")
    assert [(entry.code, entry.fix) for entry in entries] == [("CV030", findings.OWN_SYNC)] * count
    assert len({entry.line for entry in entries}) == count
    check_invariants(analyse_(tmp_path / "a"))
    own = re.sub(r"\bengine\b", "own", uses)
    # What is left says that a function which stays sync with a sync session is right.
    left = entries_of(tmp_path / "b", f"own = create_engine('y')\n{SHARED}{own}\n")
    assert {(entry.code, entry.fix) for entry in left} <= {("CV021", report_state.NOTHING_TO_DO)}


def test_functions_that_get_a_shared_engine(tmp_path: Path) -> None:
    """A coroutine stays one with another engine, and is a second thing to correct; a function that is sync is not."""
    call = f"{SHARED}crud_users.get(entity_id=1, context=made(engine))\n"
    fixes = {entry.fix for entry in entries_of(tmp_path / "a", call)}
    assert fixes == {findings.OWN_SYNC, advice.FIXES[contexts.SPECIAL_METHOD]}
    sync = f"def sync(e):\n    return {KWIK}\n{SHARED}sync(engine)\n        sync(engine)\n"
    [of_sync, *entries] = entries_of(tmp_path / "b", sync)
    assert (of_sync.code, [entry.fix for entry in entries]) == ("CV022", [findings.OWN_SYNC] * 2)
    corrected = f"own = create_engine('y')\n{sync.replace('sync(engine)', 'sync(own)')}"
    assert [entry.code for entry in entries_of(tmp_path / "c", corrected)] == ["CV022"]


@pytest.mark.parametrize(
    ("body", "fixes"),
    [
        ("s.execute(made(engine))", {findings.OWN_SYNC, "await"}),
        ("engine\n        s.execute(made(engine.url))", {findings.OWN_SYNC, "await"}),
        ("engine\n        s.execute(1)", {findings.OWN_SYNC, "await"}),
    ],
)
def test_session_of_a_caller_beside_a_shared_engine(tmp_path: Path, body: str, fixes: set[str]) -> None:
    """It is no use of the engine, also where the engine is in its arguments: another engine changes nothing."""
    before = SHARED.replace("(self)", "(self, s: Session)").replace("s.execute(1)", "Holder(s)")
    entries = entries_of(tmp_path, f"{before}{body}\n")
    own = advice.FIXES[contexts.SPECIAL_METHOD]
    assert sorted(entry.fix or "" for entry in entries) == sorted(own if fix == "await" else fix for fix in fixes)


def test_object_of_both_sides_with_a_shared_engine(tmp_path: Path) -> None:
    """The factory whose session both use has an entry that says so, and what else is done with the engine has one."""
    made = f"{SHARED}create_session(engine)\n        engine.dispose()\n"
    source = made.replace("s.execute(1)", "Holder().own.execute(1)")
    fixes = [(entry.code, entry.fix) for entry in entries_of(tmp_path, source)]
    assert fixes == [("CV020", findings.SPLIT_FACTORY), ("CV030", findings.OWN_SYNC)]
    check_invariants(analyse_(tmp_path))


def test_entries_of_a_second_run(tmp_path: Path) -> None:
    """A project that nobody has corrected has the same entries when it is converted again, but for those named."""
    first = converted(tmp_path, MEETINGS)
    for path, source in first.sources.items():
        path.write_text(source, encoding="utf-8")
    second = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    assert second.sources == {}
    codes = {name: [code for _, code in lines] for name, lines in expected(MEETINGS).items()}
    # Of what nothing calls in sight, the caller may know by now; what calls the others has them, wherever they stand.
    for name, before, after in (("alone", "CV022", "CV011"), ("alone", "CV030", "CV010"), ("alone", "CV034", "CV010")):
        codes[name][codes[name].index(before)] = after
    codes["alone"].remove("CV032")  # what gets the transaction may begin it by now
    codes["test_alone"][codes["test_alone"].index("CV054")] = "CV010"
    codes["test_alone"].remove("CV050")
    codes |= {
        f"{'test_' * bool(one.test)}p{number}": one.again.split()
        for number, one in enumerate(MEETINGS)
        if one.again is not None
    }
    assert {name: [code for _, code in lines] for name, lines in places(second).items()} == {
        name: found for name, found in codes.items() if found
    }
    lines = [(entry.path, entry.line) for entry in second.entries]
    assert len(lines) == len(set(lines))


def test_a_lambda_in_a_second_run(tmp_path: Path) -> None:
    """It still names the coroutine that nothing awaits, and the parameter that gets the lambda has no entry besides."""
    source = f"{LOAD}def once(fn, session: Session):\n    return fn(session)\n"
    call = "    once(lambda s: load(), session)"
    first = converted(
        tmp_path, [Meeting("", f"{source}{ROUTE}{call.strip()}\n", test=f"def test_a(session):\n{call}\n")]
    )
    for path, text in first.sources.items():
        path.write_text(text, encoding="utf-8")
    found = places(convert(tmp_path, Config.load(tmp_path), Manifest.load()))
    for name, path in (("p0", "src/app/p0.py"), ("test_p0", "tests/test_p0.py")):
        lines = (tmp_path / path).read_text(encoding="utf-8").splitlines()
        assert found[name] == [(lines.index(call) + 1, "CV010")]


def test_all_of_a_fixture_in_one_entry(tmp_path: Path) -> None:
    """What several reports say of a test or fixture as a whole stands in one entry, under the code of an edit."""
    kept = "def of_context(ctx):\n    ctx.session.scalar(1)\n"
    test = (
        f"{FIXTURE}regular_user(session):\n    {OWN_CONTEXT}\n    return 1\n"
        f"def test_a(engine):\n    made(engine, Book)\n    {OWN_CONTEXT}\n"
    )
    result = converted(tmp_path, [Meeting("", "", kept, test=test)])
    of_user, of_test = (one for one in result.entries if one.path.stem == "test_p0")
    refused = "stays sync and makes a `Context`, which refuses a sync session in 2.0: its session is a sync one"
    user = "`tests.test_p0.regular_user`"
    assert of_user.message == f"{user} {refused}; it takes the place of kwik's fixture `regular_user`"
    assert of_test.message == f"`tests.test_p0.test_a` {refused}; it {tests_graph.WITHOUT_TABLES.partition('` ')[2]}"
    assert [(one.code, one.severity) for one in (of_user, of_test)] == [("CV027", "edit")] * 2
    assert of_user.fix == f"{report_state.OTHER_OBJECT}; {tests_graph.CHECK_OTHER}"
    assert (of_test.fix or "").endswith(f"{report_state.OTHER_OBJECT}; {tests_graph.REQUEST_SCHEMA}")


@pytest.mark.parametrize(
    ("test", "codes", "fix"),
    [
        # To await the call is not enough: the coroutine needs an async session.
        ("def test_a(sync_session):\n    used(sync_session)\n", ["CV054", "CV054"], findings.FIX_TEST),
        (
            (
                f"{FACTORY.replace('    return _make', '    return _make if made() else object()')}"
                "def test_a(make):\n    make()\n"
            ),
            ["CV022", "CV010"],
            findings.AWAIT_OF_FIXTURE,
        ),
    ],
)
def test_the_same_advice_in_a_second_run(tmp_path: Path, test: str, codes: list[str], fix: str) -> None:
    """A function is a coroutine function by then, and the call may have another code; what to do is the same."""
    used = f"def used(session: Session):\n    session.scalar(1)\n{ROUTE}used(session)\n"
    first = converted(tmp_path, [Meeting("", used, test=test)])
    for path, source in first.sources.items():
        path.write_text(source, encoding="utf-8")
    second = convert(tmp_path, Config.load(tmp_path), Manifest.load())
    entries = [one for result in (first, second) for one in result.entries if one.path.stem == "test_p0"]
    assert [(one.code, one.fix) for one in entries] == [(code, fix) for code in codes]


def test_a_sync_session_for_a_coroutine_of_the_application(tmp_path: Path) -> None:
    """Outside the tests the entry says nothing of the fixtures of kwik."""
    source = "async def used(session: Session):\n    await session.flush()\ndef go():\n    used(Session(eng))\n"
    entries = converted(tmp_path, [Meeting("", source)]).entries
    [entry] = (one for one in entries if (one.code, one.path.stem) == ("CV010", "p0"))
    assert (entry.fix or "").startswith("make `go` an `async def` function")


def test_a_test_that_is_left_is_not_edited(tmp_path: Path) -> None:
    """Whatever becomes of it, its session has to be another one first, also when it is ``async def``."""
    test = (
        "async def test_a(session: Session):  # CV054\n    total(session)\n"
        "    event.listen(session, 'before_flush', made)\n    made(isinstance(session, Session))\n"
        "    own: Session = session\n    made(own, cast(Session, own))\n"
        "    with session.begin():\n        session.add(Book())\n    await asyncio.to_thread(session.flush)\n"
    )
    test = f"from typing import cast\n{test}"
    result = converted(tmp_path, [Meeting("", "", TOTAL, test=test)])
    assert places(result)["test_p0"] == announced(modules_of(0, Meeting("", "", test=test))["test_p0"])
    assert tmp_path / "tests/test_p0.py" not in result.sources
