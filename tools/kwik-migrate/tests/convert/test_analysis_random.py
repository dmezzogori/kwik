"""
Random projects, converted and then run.

What is run stands for kwik and SQLAlchemy: a coroutine that nothing awaits, an ``await`` on what is no coroutine, a
sync session where an async one is expected and the reverse all raise. A place that the analysis reports gives a neutral
value instead, as if it had been corrected by hand; a wrapper that is reported gets the ``async def`` one its finding
asks for. So a project that runs has no mistake that was not reported. The original runs as well, with the same neutral
values and sync stand-ins: every call, enter, exit and commit is logged, and both have to log the same and give the same
result. The annotations and imports are checked too, and converting the result again changes nothing.
"""

import ast
import asyncio
import builtins
import dataclasses
import inspect
import random
import re
import sys
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import ModuleType, NoneType, SimpleNamespace, UnionType
from typing import Self, override
from unittest.mock import patch

import libcst
import pytest
from kwik_migrate.convert import findings
from kwik_migrate.convert.analysis import Analysis, Blocked, CallSite
from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.pipeline import HOOKS, ConvertResult
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.transform import Hook, ModuleContext, ModuleTransformer
from kwik_migrate.report import Entry

from .conftest import analyse_, analyse_backwards, check_invariants, project, write_files
from .snippets import check_nothing_is_forgotten, convert_analysed, edits, names_after

HEADER = """
import asyncio
import inspect
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from typing import Annotated, cast
from celery import Celery
from fastapi import APIRouter, Depends
from kwik.crud import crud_users
from sqlalchemy import Engine, event
from sqlalchemy import create_engine as plain_engine
from sqlalchemy.orm import Session
from tenacity import retry
from vendor import Hook, clock, fail, stop
"""
NAMED = ("create_engine", "create_session", "session_scope")
"""The factories of kwik that a project calls."""
STYLES = (
    ("from kwik.database import create_engine, create_session, session_scope\n", "{}"),
    ("from kwik.database import (\n    create_engine,\n    create_session,  # one\n    session_scope,\n)\n", "{}"),
    ("import kwik.database\n", "kwik.database.{}"),
    ("import kwik.database as db\n", "db.{}"),
    ("from kwik import database\n", "database.{}"),
    ("".join(f"from kwik.database import {name} as my_{name}\n" for name in NAMED), "my_{}"),
    ("from kwik.database import create_engine, create_session, session_scope\nAsyncSession = 1\n", "{}"),
)
"""How a module may import them, each with how it calls them; the last one gives a name of 2.0 to something else."""
SESSION = "from sqlalchemy.orm import Session\n"
SESSIONS = (
    *(SESSION, SESSION, SESSION),
    f"try:\n    {SESSION}except ImportError:\n    from sqlalchemy.orm.session import Session\n",
    f"if inspect:\n    {SESSION}else:\n    from sqlalchemy.orm.session import Session\n",
    f"if not inspect:\n    from sqlalchemy.ext.asyncio import AsyncSession\n{SESSION}",
    f"import typing\n{SESSION}if typing.TYPE_CHECKING:\n    from sqlalchemy.ext.asyncio import AsyncSession\n",
    f"from sqlalchemy.ext.asyncio import AsyncSession\n{SESSION}del AsyncSession\n",
    "import sqlalchemy.orm\n",
)
"""How a module may import the class of the sessions; with the last one, its name is a path."""
MAKE = "from kwik.database import create_session\n"
LATE = (f"{{0}}{MAKE}", f"{{0}}if stop:\n{{0}}    {MAKE}{{0}}else:\n{{0}}    {MAKE}")
"""How a function may import a factory for itself."""
SHARE = 0.5
"""How many of the functions that are not async have another statement at their end."""
SEEDS = 40
SEEDS_AGAIN = 15
LATER = "later"
"""The module that is written after a project has been converted."""
CLASSES = ("Base", "Left", "Right")
BUDGET = 60
ROUTES = (
    "session: Session",
    "session: Session = Depends(get_db)",
    "session: Session = Depends(get_db), old: Session = Depends(get_archive)",
    "session: Db",
    "session: Db, old: Old",
)
"""Those with ``old`` have a session of either kind."""
MODULES = ("engines", "wrap", "two", "one", "three", "api", "script", "kept", "others", "jobs", "checks", LATER)
"""In an order in which they can be run."""
# Statements of a body: each adds a number to ``t``. {f} is a function, {c} a class, {s} a session in sight.
STATEMENTS = (
    "t += crud_users.get(entity_id=1, context=None)",
    "t += {s}.execute(1)",
    "t += {s}.execute(1)",
    "t += {f}({s})",
    "t += {f}({s})",
    "t += {f}({s})",
    "t += sum([{f}({s}) for _ in range(2)])",
    "t += sum({f}({s}) for _ in range(2))",
    "t += sum(n for n in [{f}({s})])",
    "t += (lambda: {f}({s}))()",
    "t += {c}({s}).run()",
    "t += {c}({s}).run()",
    "t += {c}({s}).size",
    "with create_session(engine) as s2:\n        t += {f}(s2) + s2.execute(1)",
    "with session_scope(session={s}) as s3:\n        t += s3.execute(1)",
    "s4 = new_session()\n    t += s4.execute(1)\n    t += {f}(s4)",
    "with Session(archive) as s5:\n        t += {f}(s5) + s5.execute(1)",
    "t += {c}(Session(archive)).run()",
    "with {s}.begin():\n        t += 1",
    "def inner(x):\n        return {f}({s}) + x\n    t += inner(1)",
    "with work() as s6:\n        t += s6.execute(1)",
    "t += pick({s}).run()",
    "h = Holder()\n    t += h.session.execute(1)",
    "t += sum(map({f}, [{s}]))",
    "t += TABLE[0]({s})",
    "t += asyncio.run(alone())",
    "s7 = raw_session()\n    t += s7.execute(1)\n    t += {f}(s7)",
    "with raw_session() as s8:\n        t += s8.execute(1)",
    "t += loose({s})",
    "t += chain({s})",
    "t += Loose({s}).run()",
    "t += check(engine)",
    "s9 = opened(engine)\n    t += s9.execute(1)",
    "s10 = Session(archive) if clock() else new_session()\n    t += s10.execute(1)",
    "s21: Session = new_session()\n    t += s21.execute(1)",
    "s22: Session | None = {s}\n    t += s22.execute(1)",
    "with work() as s23, session_scope(session={s}) as s24, clocked():\n        t += s24.execute(1)",
    "t += copied(Session(archive), {s})",
    "t += copied({s}, {s})",
    "t += Dual({s}).run()",
    "t += Record({s}).session.execute(1)",
    "t += Record(Session(archive)).session.execute(1)",
    "for s11 in ({s}, {s}):\n        t += s11.execute(1)",
    "for s12 in [{s}, Session(archive)]:\n        t += s12.execute(1)",
    "t += several({s}, {s})",
    "t += several({s}, Session(archive))",
    "s13, n = pair()\n    t += s13.execute(n)",
    "with {s}.connection() as c1:\n        t += c1.execute(1)",
    "c2 = {s}.connection()\n    t += c2.execute(1)",
    "with engine.execution_options(x=1).connect() as c3:\n        t += c3.execute(1)",
    "with engine.connect().execution_options(x=1) as c4:\n        t += c4.execute(1)",
    "with {s}.begin_nested() as n1:\n        t += n1.rollback()",
    "n2 = {s}.begin_nested()\n    t += n2.rollback()",
    "t += sum(map(loose, [{s}]))",
    "g1 = partial(loose, {s})\n    t += g1()",
    "with Session(engine) as s14:\n        t += s14.execute(1)",
    "t += held({s})()",
    "t += named({f}) * 0",
    # What was a coroutine before is given to what runs it, or kept for something else.
    "t += schedule(atick(1))",
    "j1 = atick(1)\n    t += schedule(coro=j1)",
    "for j2 in [atick(1), atick(1)]:\n        t += schedule(j2)",
    "asyncio.Task(atick(1))",
    "t += schedule(handed({s}))",
    "b1 = Box()\n    b1.value = atick(1)\n    t += schedule(b1.value)",
    "b2 = Box()\n    b2.value = handed({s})\n    t += schedule(b2.value)",
    "t += schedule(*(1, atick(1))[1:])",
    "t += echo({f}({s}))",
    # What only gives a session or a factory on, and what is only called where an engine or a factory is given.
    "with nullcontext({s}) as s31:\n        t += s31.execute(1)",
    "s32 = cast(Session, {s})\n    t += s32.execute(1) + {f}(s32)",
    "m1 = lambda: create_session(engine)\n    with m1() as s33:\n        t += s33.execute(1)",
    "m2 = partial(create_session, engine)\n    t += m2().execute(1)",
    "cap = {{'s': {s}, 'n': 1}}\n    t += cap['s'].execute(cap['n'])",
    "t += made_by(new_session)",
    "s34 = made_of(archive)\n    t += s34.execute(1)",
    "s35 = made_of(engine)\n    t += s35.execute(1)",
    "with again(new_session) as s36:\n        t += s36.execute(1)",
    "t += again(lambda: {s}).execute(1)",
    "s37 = retried(raw_session)\n    t += s37.execute(1)",
    "s38 = create_session(engine_for(2))\n    t += s38.execute(1) + {f}(s38)",
    "t += Engines().session(2).execute(1)",
    "s39 = create_session(THINGS['engine'])\n    t += s39.execute(THINGS['n'])",
    # What needs a sync object, or asks for the class of one.
    "listened({s})",
    "listened(engine)",
    "event.listen({s}, 'x', on_change)",
    "Audit({s})",
    "def fire(one):\n        return {s}.execute(1)\n    event.listen(Session, 'x', fire)",
    "t += 1 if isinstance({s}, Session) else 2",
    "t += asked({s}, engine)",
    # What is entered or ended in another place than where it is made.
    "n6 = nested({s})\n    t += n6.rollback()",
    "n7 = [{s}.begin_nested()]\n    t += n7[0].rollback()",
    "t += nested({s}).rollback()",
    "c5 = engine.connect()\n    with c5:\n        t += c5.execute(1)",
    "with linked() as c6:\n        t += c6.execute(1)",
    "t += Unit({s}).run()",
)
# These come last in a function, so that the others are what they were without them.
CAUGHT = "\n    except LookupError:\n        t += "
LAST = (
    "t += add({s}, 2, more=3)",
    f"try:\n        with session_scope(session={{s}}) as s25:\n            t += s25.execute(1) + fail(t){CAUGHT}1",
    f"try:\n        with work() as s26, session_scope(session=s26) as s27:\n            s27.execute(fail(1)){CAUGHT}2",
    f"try:\n        with create_session(engine) as s28:\n            t += fail(2){CAUGHT}s28.execute(2)",
    "with Lent({s}) as s41:\n        t += s41.execute(1)",
    "t += lent(Lent({s}))",
    "t += Stored({s}).run() + Silent({s}).run()",
)
ABOVE = ("t += Seeded({s}).run()", "t += Seeded({s}).run() + Chosen(counting).run(1)")
"""What calls the method above its own, where an object may keep a function under the name of that."""
LAST_IN_ASYNC = (
    "t += await asyncio.to_thread(add, {s}, 2, 3)",
    "t += await asyncio.to_thread(add, {s}, more=2, count=3)",
    "t += await asyncio.to_thread(partial(add, {s}, 2), 3)",
    "t += await asyncio.to_thread(partial(add, more=2), {s}, 3)",
    "t += await asyncio.to_thread({s}.execute, 1)",
    "t += await asyncio.to_thread(partial(crud_users.get, entity_id=1), context=None)",
    "j1 = asyncio.to_thread({s}.execute, 1)\n    t += await j1",
    "j2 = [asyncio.to_thread({s}.execute, 1)]\n    t += await j2[0]",
)
CIRCLES = (
    "t += renamed(Box(), {s})",
    "b4 = Box()\n    b4.value = {s}.execute(1)\n    b4.value = echo(b4.value)\n    t += b4.value",
    "d1 = {{'k': {s}.execute(1)}}\n    d1['k'] = echo(d1['k'])\n    t += d1['k']",
    "v1 = {s}.execute(1)\n    v1 = there(v1, 3)\n    t += v1",
    "for v2 in [{s}.execute(1)]:\n        for v2 in [v2]:\n            t += v2",
)
"""These put a result back where it is from, so that what is done with it leads back to itself."""
UNDER_DECORATORS = (
    "t += await read_awaited({s})",
    "t += await read_settled({s})",
    "t += await tick_awaited(1) + await tick_settled(2) + await tick_offloaded(3)",
    "t += sum(await asyncio.gather(tick_awaited(1), read_settled({s}), tick_offloaded(2)))",
    "k1 = read_awaited({s})\n    t += await k1",
    "k2 = tick_settled(1)\n    if inspect.isawaitable(k2):\n        k2 = await k2\n    t += k2",
)
"""The calls of functions whose decorators await what they give, ask about it first, or have a thread call them."""
CALLS = (
    "t += {s}.execute(1)",
    "t += {f}({s})",
    "t += {f}({s})",
    "t += sum([{f}({s}) for _ in range(2)])",
    "t += sum({f}({s}) for _ in range(2))",
    "t += (lambda: {f}({s}))()",
    "t += {c}({s}).run()",
    "n1 = {f}({s})\n    t += n1",
    "n2 = aleaf({s})\n    t += asyncio.run(n2)",
    "t += asyncio.run(aleaf({s}))",
    "t += aleaf({s})",
    "t += echo({f}({s}))",
    "t += echo(aleaf({s}))",
    "n3 = [{f}({s}), aleaf({s})]\n    t += sum(n3)",
    "for n4 in [aleaf({s}), {f}({s})]:\n        t += n4",
    "t += 1 if aleaf({s}) > 0 else {f}({s})",
    "b3 = Box()\n    b3.value = aleaf({s})\n    t += b3.value",
    "t += schedule(aleaf({s}))",
    "n5 = aleaf({s})\n    t += schedule(n5)",
    "t += handed({s})",
)
"""Those of a function that is written after a conversion, which may call what is ``async def`` by then."""
DEFINITIONS = (("\ndef ", "("), ("\nasync def ", "("), ("\nclass ", ""), ("\n", " = ["), ("\n", " = _"))
DEFINITIONS += (("\n", " = Annotated["), ("\n", " = {"))
IN_ASYNC = (
    "t += await asyncio.to_thread({f}, {s})",
    "t += await asyncio.to_thread(partial({f}, {s}))",
    "t += await aleaf({s})",
    "t += await given({s})()",
    "t += await given(Session(archive))()",
    "with Session(engine) as s15:\n        t += s15.execute(1)",
    # What a function gave before is still to be awaited, or is what it awaits itself now.
    "j3 = begun({s})\n    t += await j3",
    "t += sum(await asyncio.gather(begun({s}), begun({s})))",
    "j4 = [begun({s}), handed({s})]\n    t += sum(await asyncio.gather(*j4))",
    "j5 = handed({s})\n    t += await j5",
)
OTHERS = """
def new_session() -> Session:
    return create_session(engine)

@contextmanager
def work():
    with create_session(engine) as s:
        yield s

def raw_session():
    return create_session(engine)

def loose(db):
    return db.execute(1)

def chain(x):
    return loose(x)

class Loose:
    def __init__(self, db):
        self.db = db
    def run(self):
        with self.db as s:
            return s.execute(1)

def check(e: Engine):
    with e.connect() as c:
        return c.execute(1)

def opened(e: Engine) -> Session:
    return create_session(e)

class Holder:
    def __init__(self):
        self.session = create_session(engine)

def pick(session: Session) -> Base:
    return Left(session)

def copied(src: Session, dst: Session):
    return dst.execute(src.execute(1))

class Dual:
    def __init__(self, session: Session):
        self.session = session
        self.old = Session(archive)
    def run(self):
        return self.session.execute(self.old.execute(1))

@dataclass
class Record:
    session: Session

def several(*sessions: Session):
    total = 0
    for s in sessions:
        total += s.execute(1)
    return total

def pair() -> tuple[Session, int]:
    return create_session(engine), 1

def named(function):
    return len(function.__name__)

def held(session: Session):
    def read():
        return session.execute(1)
    return read

def given(session: Session):
    async def read():
        return session.execute(1)
    return read

def on_change(session: Session):
    return session.execute(1)

if not event.contains(Session, "x", on_change):
    event.listen(Session, "x", on_change)

def nested(session: Session):
    return session.begin_nested()

def linked():
    return engine.connect()

class Unit:
    def __init__(self, session: Session):
        self.session = session
    def run(self):
        self.nested = self.session.begin_nested()
        return self.end()
    def end(self):
        return self.nested.rollback()

def add(session: Session, count, more=0):
    return session.execute(count) * 10 + more

async def aleaf(session: Session):
    return session.execute(1)

async def atick(n):
    return n + 1

async def alone():
    with create_session(engine) as s:
        return s.execute(1)

class Box:
    value = None

def echo(value):
    return value + 0

def renamed(box, session: Session):
    box.value = session.execute(1)
    box.value = echo(box.value)
    return box.value

def there(value, n):
    return back(value, n - 1) if n else value

def back(value, n):
    return there(value, n)

def schedule(coro):
    return asyncio.create_task(coro).result() if coro is not None else 0

def begun(session: Session):
    session.execute(1)
    return asyncio.create_task(atick(1))

def handed(session: Session):
    session.execute(1)
    return atick(1)

def made_by(make: Callable[[], Session]):
    with make() as s:
        return s.execute(1)

def made_of(e: Engine) -> Session:
    return create_session(e)

def again(make):
    return make()

def retried(make):
    found = make()
    return found

ENGINES = {{}}

def engine_for(kind):
    if (kind, 1) not in ENGINES:
        ENGINES[kind, 1] = create_engine(kind)
    return ENGINES[kind, 1]

THINGS = {{}}
THINGS["engine"] = create_engine(3)
THINGS["n"] = 1

class Engines:
    def __init__(self):
        self.made = {{}}
    def session(self, kind):
        self.made[kind] = create_engine(kind)
        return create_session(self.made[kind])

def listened(target):
    event.listen(target, "x", on_change)

class Audit:
    def __init__(self, db):
        self.db = db
        event.listen(db, "x", self.fire)
    def fire(self, one):
        return self.db.execute(1)

def asked(one, other):
    return 1 if isinstance(one, Session) and type(other) is Engine else 2

class Lent:
    def __init__(self, session: Session):
        self.session = session
    def __enter__(self):
        return self.session
    def __exit__(self, *_):
        return None

def lent(one: Lent):
    with one as s:
        return s.execute(1)

class Log:
    def execute(self, n):
        return n

class Hushed:
    def store(self):
        return Log()

class Stored:
    def __init__(self, session: Session):
        self.session = session
    def store(self):
        return self.session
    def run(self):
        return self.store().execute(1)

class Silent(Hushed, Stored):
    pass

class Seeded(Base):
    def run(self):
        return super().run() + super(Seeded, self).run()

class Chosen:
    def __init__(self, run):
        self.run = run

def counting(n):
    return n

def awaited(function):
    async def wrapper(*args):
        return 0 + await function(*args)
    return wrapper

def settled(function):
    async def wrapper(*args):
        found = function(*args)
        if inspect.isawaitable(found):
            found = await found
        return 0 + found
    return wrapper

def offloaded(function):
    async def wrapper(*args):
        return 0 + await asyncio.to_thread(function, *args)
    return wrapper

@awaited
async def read_awaited(session: Session):
    return session.execute(1)

@settled
def read_settled(session: Session):
    return session.execute(1)

@awaited
def tick_awaited(n):
    return atick(n)

@settled
def tick_settled(n):
    found = atick(n)
    return found

@offloaded
def tick_offloaded(n):
    return n + 1

TABLE = [{f}]
"""
KEPT_VALUES = """
HANDLERS = {}

def on(key):
    def keep(function):
        HANDLERS[key] = function
        return function
    return keep

@on("read")
def on_read(session: Session):
    return session.execute(1)

@on("get")
def on_get(n):
    return crud_users.get(entity_id=n, context=None)

EXPORTS = []

def export(function):
    EXPORTS.append(function)
    return function

@export
def exported(session: Session):
    return session.execute(1) + crud_users.get(entity_id=2, context=None)

class Spec:
    def __init__(self, work):
        self.work = work
    def run(self, session: Session):
        return self.work(session)

def plain(session: Session):
    return session.execute(1)

def once(function, *args):
    return function(*args)

def with_job(session: Session, job):
    return session.execute(1) + job(session)

def loose_run(thing, session: Session):
    return thing.work(session)

class ByName:
    def __init__(self, session: Session):
        self.session = session
    def on_one(self):
        return self.session.execute(1)
    def on_two(self):
        return crud_users.get(entity_id=1, context=None)
    def go(self, kind):
        return getattr(self, f"on_{kind}")()

class Kept:
    def __init__(self, session: Session):
        self.session = session
        self.steps = {}
        self.steps["a"] = self.one
    def one(self):
        return self.session.execute(1)
    def go(self):
        return self.steps["a"]()
"""
"""What keeps functions, or gets them: decorators, tables, objects, and functions that call what they are given."""
OF_VALUES = (
    "t += HANDLERS['read']({s})",
    "t += HANDLERS['get'](1)",
    "h1 = HANDLERS['get']\n    t += h1(1)",
    "t += EXPORTS[0]({s})",
    "t += sum(one({s}) for one in EXPORTS)",
    "t += once({f}, {s})",
    "t += once(plain, {s})",
    "t += once(lambda: {f}({s}))",
    "t += with_job({s}, {f})",
    "t += with_job({s}, plain)",
    "t += with_job({s}, lambda s: 1)",
    "t += Spec({f}).run({s})",
    "t += Spec(plain).work({s})",
    "p1 = Spec({f})\n    t += loose_run(p1, {s})",
    "t += [Spec({f})][0].work({s})",
    "r1 = {c}({s}).run\n    t += r1()",
    "t += getattr({c}({s}), 'run')()",
    "x1 = {s}.execute\n    t += x1(1)",
    "t += ByName({s}).go('one')",
    "t += ByName({s}).go('two')",
    "t += Kept({s}).go()",
    "t += on_read({s}) + exported({s})",
    "t += {{'a': {f}}}['a']({s})",
    "t += {{'a': plain}}.get('b', {f})({s})",
)
"""Statements with functions as values; the others follow each call by its name."""
WRAP = """
@contextmanager
def clocked():
    yield clock()

def handled(function):
    def wrapper(*args):
        clock()
        try:
            return function(*args)
        except KeyError:
            return None
    return wrapper

@handled
def get_db():
    s = create_session(engine)
    yield s
    s.close()

def get_archive():
    s = Session(archive)
    yield s
    s.close()

Db = Annotated[Session, Depends(get_db)]
Old = Annotated[Session, Depends(get_archive)]

def audit(function):
    def wrapper(*args):
        return function(*args)
    return wrapper

def counted(function):
    def wrapper(*args):
        for _ in range(2):
            clock()
        if clock() > 1:
            raise KeyError
        return function(*args)
    return wrapper

def measure(name):
    def decorate(function):
        def wrapper(*args):
            result = function(*args)
            return result
        return wrapper
    return decorate

def register(function):
    function.tag = 1
    return function

def both(function):
    async def async_wrapper(*args):
        return 0 + await function(*args)
    def sync_wrapper(*args):
        return 0 + function(*args)
    if inspect.iscoroutinefunction(function):
        wrapper = async_wrapper
    else:
        wrapper = sync_wrapper
    return wrapper

def hidden(function):
    def wrapper(*args):
        return 0 + function(*args)
    return wrapper

def timed(function):
    def wrapper(*args):
        clock()
        try:
            return function(*args)
        finally:
            clock()
    return wrapper

def repeat(function):
    def wrapper(*args):
        for _ in range(2):
            try:
                return function(*args)
            except KeyError:
                continue
        return 0
    return wrapper

def committing(function):
    def wrapper(session, *args):
        result = function(session, *args)
        session.execute(2)
        return result
    return wrapper

def saving(function):
    def wrapper(self, *args):
        result = function(self, *args)
        self.session.execute(2)
        return result
    return wrapper

def checking(function):
    def wrapper(session: Session, *args):
        if session.execute(2) == 2:
            return 0
        return function(session, *args)
    return wrapper

def _guard(kind, names):
    def decorate(function):
        if inspect.iscoroutinefunction(function):
            async def async_wrapper(session: Session, *args):
                return session.execute(3) + await function(session, *args)
            return async_wrapper
        def sync_wrapper(session: Session, *args):
            return session.execute(3) + function(session, *args)
        return sync_wrapper
    return decorate

def guard(*names):
    return _guard("all", names)

guarded = _guard("any", "x")

def delegated(function):
    return audit(function)
"""
TWICE = 0.15
"""How many functions have another one of their name before them."""
IN_FIRST = (
    "asyncio.to_thread({f}, session)",
    "t += sum(map(partial({f}, session), []))",
    "sorted([1], key=session.execute)",
    "found = partial(session.execute, 1)\n    found()",
    "found = {{'a': {f}}}\n    t += found['a'](session)",
    "from threading import Thread\n    Thread(target={f}, args=(session,)).start()",
)
"""What such a function ends with: nothing runs it, but the conversion reads it as any other."""
DECORATORS = ("audit", "counted", "measure('x')", "register", "both", "guard(1)", "guarded", "delegated", "retry")
CHANGED = ("hidden", "timed", "repeat", "committing", "checking")
"""Those whose wrapper has to await what it is around."""
NAMES = ("leaf", "Base", "Left", "Right", "new_session", "work", "Holder", "pick", "aleaf", "alone", "TABLE")
NAMES += (
    "check",
    "opened",
    "get_archive",
    "timed",
    "repeat",
    "committing",
    "checking",
    "guard",
    "guarded",
    "delegated",
)
NAMES += ("audit", "measure", "register", "both", "hidden", "raw_session", "get_db", "loose", "chain", "Loose")
NAMES += ("clocked", "Db", "Old", "add", "Lent", "lent", "Stored", "Silent", "Seeded", "Chosen", "counting")
NAMES += ("copied", "Dual", "Record", "several", "pair", "held", "given", "saving", "counted", "named")
NAMES += ("nested", "linked", "Unit")
NAMES += ("Box", "atick", "echo", "schedule", "begun", "handed")
NAMES += ("made_by", "made_of", "again", "retried", "engine_for", "Engines", "THINGS")
NAMES += ("listened", "Audit", "asked", "on_change", "renamed", "there")
NAMES += ("read_awaited", "read_settled", "tick_awaited", "tick_settled", "tick_offloaded")


def _indented(text: str) -> str:
    return "".join(f"    {line}\n" for line in text.splitlines())


class _Writer:
    """Writes random functions that call each other."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.functions = [f"f{n}" for n in range(self.rng.randint(3, 7))]
        # Nothing follows a call through a table, so what it leads to may start no event loop.
        self.left_out = self.rng.choice(["TABLE", "asyncio.run"])

    def happens(self, share: float) -> bool:
        """Return True for that share of the times."""
        return self.rng.random() < share

    def function(
        self, name: str, signature: str = "session: Session", *, is_async: bool = False, of_test: bool = False
    ) -> str:
        """Return a function with a few random statements; without parameters, it makes its session."""
        lines = ["t = 0", "if stop():\n        return 0"]
        session = "self.session" if signature == "self" and not of_test else "session"
        if not signature or of_test:
            lines.append(self.rng.choice(["session = Session(archive)", "session = create_session(engine)"]))
        # A sync session that is passed on pins what gets it, so most functions have none.
        choices = [s for s in STATEMENTS if self.left_out not in s and ("archive" not in s or self.happens(0.15))]
        if name.startswith("test"):
            choices = [s for s in choices if "TABLE" not in s]
        if name == "size":  # no property adds a listener, and a read of one says nothing of the session of its object
            choices = [s for s in choices if "listen" not in s and "Audit" not in s]
        if is_async:
            choices = [*(s for s in choices if "asyncio.run" not in s), *IN_ASYNC, *IN_ASYNC]
        for _ in range(self.rng.randint(1, 3)):
            names = {"f": self.rng.choice([*self.functions, "leaf"]), "c": self.rng.choice(CLASSES), "s": session}
            lines.append(self.rng.choice(choices).format(**names))
        if "old: " in signature:
            lines.append("t += old.execute(1)")
        body = "\n    ".join([*lines, "return t"])
        return f"{'async ' if is_async else ''}def {name}({signature}):\n    {body}\n"

    def doubled(self, source: str) -> str:
        """Return a module with another function before some of one name: it takes the place of that when it runs."""

        def add(found: re.Match[str]) -> str:
            if not self.happens(TWICE):
                return found[0]
            decorators, name, signature = found.groups()
            body = self.function(name, signature).removesuffix("    return t\n")
            session = "session = Session(archive)" if not signature else "session.execute(1)"
            last = self.rng.choice(IN_FIRST).format(f=self.rng.choice([*self.functions, "leaf"]))
            return f"{decorators}{body}    {session}\n    {last}\n    return t\n{found[0]}"

        return re.sub(r"(?m)^((?:@.*\n)*)def ((?:f|route|script|test_)\w+)\(([^)]*)\):$", add, source)

    def task(self) -> str:
        """Return a task of Celery with functions in it."""
        inner = _indented(self.function("inner", "")) + _indented(self.function("started", "", is_async=True))
        body = "    return inner() + asyncio.run(started())\n"
        return f"@queue.task\ndef task0():\n{inner}{body}"

    def tests(self) -> str:
        """Return a test that stays sync, one with a session of its own, and one that may be converted."""
        fake = "class Fake(Left, Hook):\n    def run(self):\n        return 1\n" if self.happens(0.3) else ""
        case = (
            f"{fake}class TestCase0(unittest.TestCase):\n{_indented(self.function('test_case', 'self', of_test=True))}"
        )
        return f"import unittest\n{case}{self.function('test_own', '')}{self.function('test_given')}"

    def hierarchy(self) -> str:
        """Return a class with a method, which one or two subclasses override, and a property."""
        run, left, right = (
            _indented(("@saving\n" if self.happens(0.15) else "") + self.function("run", "self")) for _ in range(3)
        )
        size = _indented(self.function("size", "self"))
        right = right if self.happens(0.5) else "    ...\n"
        start = "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        return f"{start}{run}    @property\n{size}class Left(Base):\n{left}class Right(Base):\n{right}"


def _styled(source: str, rng: random.Random) -> str:
    """Return a module with its imports, which calls the factories of kwik in one of the ways there are."""
    header, call = rng.choice(STYLES)
    return f"{HEADER}{header}{_calling(source, call)}"


def _calling(source: str, call: str) -> str:
    """Return code that calls the factories of kwik as ``call`` says, also through ``partial``."""
    for name in NAMED:
        source = re.sub(rf"(?<![\w.]){name}(?=\(|, engine\))", call.format(name), source)
    return source


def _varied(source: str, rng: random.Random) -> str:
    """Return a module with its imports in branches and functions, and with scopes that commit."""
    session = rng.choice(SESSIONS)
    if session == SESSIONS[-1]:
        source = re.sub(r"(?<![\w.])(?<!import )Session\b", "sqlalchemy.orm.Session", source)
    source = source.replace(SESSION, session)
    if "import create_engine, create_session, session_scope\n" in source:
        source = re.sub(
            r"(?m)^( +)t = 0\n", lambda found: found[0] + rng.choice(("", "", *LATE)).format(found[1]), source
        )
    return re.sub(
        r"(session_scope\(session=[\w.]+)\)", lambda found: f"{found[1]}{rng.choice((')', ', commit=True)'))}", source
    )


def _extended(
    source: str, rng: random.Random, last: Sequence[str] = LAST, last_in_async: Sequence[str] = LAST_IN_ASYNC
) -> str:
    """Return a module in which some functions, and all that are async, end with a statement of these, if any."""
    call = next(call for header, call in STYLES if header in source)
    lines: list[str] = []
    for line in source.splitlines():
        if line.endswith("    return t"):
            indent = line.removesuffix("return t")
            start = max(n for n, one in enumerate(lines) if re.match(rf"{indent[4:]}(async )?def ", one))
            has_own = any("session = " in one for one in lines[start:])
            session = "self.session" if "(self)" in lines[start] and not has_own else "session"
            is_async = "async def" in lines[start]
            if is_async or (last and rng.random() < SHARE):
                code = _calling(rng.choice(last_in_async if is_async else last).format(s=session), call)
                lines += [f"{indent}{one.removeprefix('    ')}" for one in code.splitlines()]
        lines.append(line)
    return "\n".join([*lines, ""])


def random_project(seed: int, *, with_values: bool = False) -> dict[str, str]:
    """
    Return the modules of a project with routes, code that stays sync, scripts, helpers and a small hierarchy.

    ``with_values`` adds statements with functions as values to it, in half of its functions.
    """
    writer = _Writer(seed)
    rng = writer.rng
    sources = dict.fromkeys(("one", "two", "three"), "")
    for name in writer.functions:
        count = rng.choice((1, 1, 2, 3)) if writer.happens(0.4) else 0
        decorator = "".join(f"@{rng.choice(DECORATORS + CHANGED)}\n" for _ in range(count))
        signature = "session: Db" if writer.happens(0.1) else "session: Session"
        sources[rng.choice(sorted(sources))] += decorator + writer.function(name, signature)
    sources["three"] += "".join(writer.function(f"already{n}", is_async=True) for n in range(rng.randint(0, 2)))
    sources["one"] += "def leaf(session: Session):\n    return session.execute(1)\n"
    sources["two"] += writer.hierarchy()
    sources["others"] = OTHERS.format(f=rng.choice(writer.functions))
    sources["others"] += KEPT_VALUES if with_values else ""
    sources["wrap"] = WRAP
    sources["api"] = "router = APIRouter()\n" + "".join(
        f"@router.get('/{n}')\n{writer.function(f'route{n}', rng.choice(ROUTES))}" for n in range(rng.randint(1, 3))
    )
    sources["script"] = writer.function("script0", "") if writer.happens(0.5) else ""
    if writer.happens(0.2):
        methods = writer.function("check") + writer.function("_aid").replace("(session", "(self, session")
        aid = rng.choice(("self._aid(session)", "sum(map(self._aid, [session]))", "[self._aid][0](session)"))
        methods += f"def go(self, session: Session):\n    return {aid}\n"
        sources["script"] += f"class Own(Hook):\n{_indented(methods)}"
    sources["kept"] = writer.function("kept0", "") if writer.happens(0.3) else ""
    # A function in a task that is ``async def`` already could not start an event loop before.
    has_task = writer.left_out == "asyncio.run" and writer.happens(0.6)
    sources["jobs"] = "queue = Celery('x')\n" + writer.task() if has_task else ""
    sources["checks"] = writer.tests() if writer.happens(0.4) else ""
    twice = _Writer(seed)
    twice.rng = random.Random(f"names there twice in {seed}")
    sources = {name: twice.doubled(source) for name, source in sources.items()}
    files = {"src/app/engines.py": _styled("engine = create_engine(1)\narchive = plain_engine('x')\n", rng)}
    for name, source in sources.items():
        imports = "".join(
            f"from app.{other} import {target}\n"
            for target in (*writer.functions, *NAMES)
            for other, given in sources.items()
            if other != name and any(f"{start}{target}{end}" in f"\n{given}" for start, end in DEFINITIONS)
        )
        path = "tests/test_checks.py" if name == "checks" else f"src/app/{name}.py"
        files[path] = _styled(f"from app.engines import engine, archive\n{imports}{source}", rng)
    # What follows has choices of its own: the projects stay what they were without it.
    rng = random.Random(f"imports of {seed}")
    files = {name: _varied(source, rng) for name, source in files.items()}
    rng = random.Random(f"ends of {seed}")
    files = {name: _extended(source, rng) for name, source in files.items()}
    rng = random.Random(f"circles of {seed}")
    files = {name: _extended(source, rng, CIRCLES, CIRCLES) for name, source in files.items()}
    rng = random.Random(f"methods above in {seed}")
    files = {name: _extended(source, rng, ABOVE, ABOVE) for name, source in files.items()}
    rng = random.Random(f"decorators of {seed}")
    files = {name: _extended(source, rng, (), UNDER_DECORATORS) for name, source in files.items()}
    files["pyproject.toml"] = '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'
    if with_values:
        rng = random.Random(f"values of {seed}")
        # Left out of what is given away: a function under a decorator, whose wrapper may use the session, one that
        # gives it on without a type, and one that has such a statement itself, and gives another function away.
        text = "".join(sources.values())
        loose = r"(?ms)^def (\w+)\((?:(?!^def |^async def |^class ).)*?\b(?:loose|chain|Loose|Audit|listened)\b"
        left_out = {*re.findall(r"(?m)^(?:@.*\n)+def (\w+)", text), *re.findall(loose, text)}
        giving = {name for name in writer.functions if rng.random() < SHARE}
        functions = [name for name in writer.functions if name not in left_out | giving] + ["leaf"]
        for name in ("one", "two", "three", "api", "script"):
            path = f"src/app/{name}.py"
            files[path] = _with_values(files[path], name, sources, (functions, giving), rng)
    return files


def _with_values(
    source: str, module: str, sources: dict[str, str], functions: tuple[list[str], set[str]], rng: random.Random
) -> str:
    """
    Return a module with one more statement in half of its functions, and the imports that these need.

    ``functions`` has those that may be given away, and those that get a statement if they are in ``one`` and the like.
    """
    (given, giving), lines, added = functions, [], ""
    for line in source.splitlines():
        if line.endswith("    return t"):
            indent = line.removesuffix("return t")
            start = max(n for n, one in enumerate(lines) if re.match(rf"{indent[4:]}(async )?def ", one))
            name = lines[start].partition("def ")[2].partition("(")[0]
            if not (name in giving if re.fullmatch(r"f\d", name) else rng.random() < SHARE):
                lines.append(line)
                continue
            has_own = any("session = " in one for one in lines[start:])
            session = "self.session" if "(self)" in lines[start] and not has_own else "session"
            names = {"f": rng.choice(given), "c": rng.choice(CLASSES), "s": session}
            code = rng.choice(OF_VALUES).format(**names)
            added += f"{code}\n"
            lines += [f"{indent}{one.removeprefix('    ')}" for one in code.splitlines()]
        lines.append(line)
    text = "\n".join([*lines, ""])
    wanted = {
        name
        for name in re.findall(r"\w+", added)
        if not re.search(rf"(?m)^(from .* import .*|def |class ){name}\b", text)
    }
    imports = "".join(
        f"from app.{other} import {target}\n"
        for other, code in sources.items()
        for target in sorted(wanted)
        if other != module and re.search(rf"(?m)^(async def |def |class |){target}\b( =|\(|:)", code)
    )
    return text.replace(
        "from app.engines import engine, archive\n", f"from app.engines import engine, archive\n{imports}", 1
    )


# -- the conversion --------------------------------------------------------------------------------------------


def _outer(name: str) -> str:
    """Return the name of the function around another one."""
    return name.rpartition(".<locals>.")[0]


def is_of_session(call: libcst.Call) -> bool:
    """Tell whether a call uses the session of a wrapper."""
    return isinstance(call.func, libcst.Attribute) and call.func.attr.value == "execute"


class ToRun(Hook):
    """Makes a converted module one to run: a neutral value replaces what is reported, and annotations are checked."""

    is_before = False

    def is_replaced(self, _: libcst.FunctionDef) -> bool:
        """Tell nothing: the decorator chooses."""
        return False

    def __init__(self, context: ModuleContext) -> None:
        """Find what is reported."""
        super().__init__(context)
        analysis = self.a = context.analysis
        # What a factory that is reported makes is sync for its users, but nothing works in a reported function.
        factories = analysis.facts.uses.factories
        self.neutral = {item.site for item in analysis.blocked if item.cause not in factories}
        # What was a coroutine before is right as it is where the first run asks, but not in what is written later.
        if context.module.name != _path(LATER):
            is_held = findings.LOST.partition("{")[0]
            self.neutral -= {item.site for item in analysis.blocked if item.reason.startswith(is_held)}
        # A reported wrapper gets the other one that its finding asks for.
        around = {name for others in analysis.facts.graph.wrappers.values() for name in others}
        self.left = {item.site for item in analysis.blocked if item.holder in around and item.code == "CV022"}
        wrong = {item.holder for item in analysis.blocked if item.holder in around}
        # It keeps the plain one for functions that are none, which may still have an async session.
        self.neutral -= {item.site for item in analysis.blocked if item.site in self.left and item.cause is None}
        # What is around a function that has to be split is no matter before that is done.
        graph = analysis.facts.graph
        around_split = {name for one in analysis.split_needed for name in graph.wrappers.get(one, ())}
        # A decorator that chooses between two has another one in the original project.
        around_split = {name for name in around_split if _outer(name) not in map(_outer, wrong)}
        self.neutral |= {
            context.at(site.node)
            for site in graph.code.calls
            if site.module == context.module.name and site.caller in around_split and is_of_session(site.node)
        }
        # The finding of code that shares an engine is at the first place where it does.
        shares = analysis.facts.shares
        holders = {item.holder for item in analysis.blocked if item.holder in shares}
        self.neutral |= {place.site for holder in holders for place in shares[holder] if place.name.endswith(".engine")}
        self.tasks = {name for name in analysis.facts.in_task if analysis.is_in_left_task(name)}
        self.reported = {item.holder for item in analysis.blocked}
        # One that is not converted and keeps a coroutine, which it cannot await or gives back, may have been reported
        # by an earlier run, for all that is known of it.
        facts = analysis.facts
        keeping = {use.holder for use in facts.uses.uses if use.target in facts.asynchronous and not use.is_done}
        self.reported |= keeping & {*analysis.sync_only, "app.others.handed"}
        self.has_values = "app.others.on_get" in facts.symbols.functions
        # What may be given either session has an entry that says so, or is a matter of the function that is split.
        split = {one.function for one in facts.graph.references if one.holder in analysis.split_needed}
        split = split - analysis.to_async - facts.asynchronous
        split |= {"app.others.Kept.one", "app.others.ByName.on_one"} if analysis.split_needed else set()
        self.loose = {*analysis.out_of_sight} | ({*analysis.given_away, *split} if self.has_values else set())

    def is_left(self, info: FunctionInfo) -> bool:
        """
        Tell whether a function may keep its annotations: it is reported, or both sides reach it.

        So may a plain wrapper beside one that ``corrected`` chooses: the tool does not see who gets which, as it does
        where ``iscoroutinefunction`` chooses, and takes it for one that the run before has reported.
        """
        is_kept = not info.is_async and info.name not in self.a.to_async
        # What only keeps an object, or gives it on, works with a session of either kind, whatever its annotation says.
        is_passing = self.has_values and info.name not in self.a.in_event_loop
        decorator = self.a.facts.symbols.functions.get(info.name.rpartition(".<locals>.")[0])
        is_chosen = decorator is not None and "corrected(" in libcst.Module([]).code_for_node(decorator.node)
        return (is_kept and (is_passing or info.name in self.reported)) or is_chosen or info.name in self.a.pinned

    def at(self, node: libcst.CSTNode) -> CallSite:
        """Return the place of a node."""
        return self.context.at(node)

    def check_of(self, name: str, annotation: libcst.BaseExpression, info: FunctionInfo) -> str:
        """Return the code that checks an annotation. An alias stays when it is not proven what it stands for."""
        code = libcst.Module([]).code_for_node(annotation)
        return f"expect({name}, {code}, {self.is_left(info) or code in {'Db', 'Old'}})"

    def leave_FunctionDef(  # noqa: N802
        self, original: libcst.FunctionDef, updated: libcst.FunctionDef
    ) -> libcst.FunctionDef | libcst.FlattenSentinel[libcst.BaseStatement]:
        """Check what a function is given, and correct a wrapper."""
        info = self.context.symbols.owners[original]
        if info.name in self.loose:
            neutral = libcst.IndentedBlock([libcst.parse_statement("return Neutral()")])
            return updated.with_changes(body=neutral, asynchronous=None)
        given = [
            self.check_of(param.name.value, param.annotation.annotation, info)
            for param in updated.params.params
            if param.annotation is not None and not self.is_before
        ]
        updated = _starting_with(updated, given)
        twin = _Twin(self, original)
        corrected = original.visit(twin) if twin.function else None
        if not isinstance(corrected, libcst.FunctionDef):
            return updated
        name = updated.name.value
        choice = libcst.parse_statement(f"{name} = corrected({twin.function}, {name}, {corrected.name.value})")
        return libcst.FlattenSentinel([updated, corrected, choice])

    def leave_AnnAssign(  # noqa: N802
        self, original: libcst.AnnAssign, updated: libcst.AnnAssign
    ) -> libcst.AnnAssign | libcst.FlattenSentinel[libcst.BaseSmallStatement]:
        """Check what a variable holds."""
        if self.is_before or original.value is None:
            return updated
        assert isinstance(original.target, libcst.Name)
        check = self.check_of(original.target.value, updated.annotation.annotation, self.context.owner)
        return libcst.FlattenSentinel([updated, libcst.Expr(libcst.parse_expression(check))])

    def leave_Decorator(  # noqa: N802
        self, original: libcst.Decorator, updated: libcst.Decorator
    ) -> libcst.Decorator | libcst.RemovalSentinel:
        """Leave out a decorator of a library that is reported."""
        return libcst.RemoveFromParent() if self.at(original.decorator) in self.neutral else updated

    def _or_neutral[Node: libcst.CSTNode](self, value: libcst.BaseExpression, updated: Node, field: str) -> Node:
        is_left = self.at(value) in self.neutral
        return updated.with_changes(**{field: libcst.parse_expression("Neutral()")}) if is_left else updated

    def leave_Arg(self, original: libcst.Arg, updated: libcst.Arg) -> libcst.Arg:  # noqa: N802
        """Leave out a function or an object that is passed on in a way that is reported."""
        return self._or_neutral(original.value, updated, "value")

    def leave_Call(self, original: libcst.Call, updated: libcst.BaseExpression) -> libcst.BaseExpression:  # noqa: N802
        """Leave out what is reported, also a transaction that nothing starts."""
        is_left = self.at(original) in self.neutral or original in self.a.held_managers.reported
        return libcst.parse_expression("Neutral()") if is_left or self._is_open(original) else updated

    def leave_Comparison(  # noqa: N802
        self, original: libcst.Comparison, updated: libcst.Comparison
    ) -> libcst.BaseExpression:
        """Leave out what asks for the class of an object that is not known."""
        return libcst.parse_expression("Neutral()") if self._is_open(original) else updated

    def _is_open(self, node: libcst.BaseExpression) -> bool:
        """Tell whether code asks for a class, or adds a listener, and nothing tells which session the object is."""
        code = libcst.Module([]).code_for_node(node)
        if code.startswith("event.listen("):
            return self.context.scope.name not in self.a.in_event_loop | self.a.pinned.keys() | {"app.others"}
        if not code.startswith(("isinstance(", "type(")):
            return False
        # What a task that is left gives a function has the entry of the task.
        of_task = any(
            edge.callee == self.context.scope.name for edge in self.a.facts.edges if edge.caller in self.tasks
        )
        return of_task or any(self.at(node).has(site) for site in self.a.class_questions)

    def leave_WithItem(self, original: libcst.WithItem, updated: libcst.WithItem) -> libcst.WithItem:  # noqa: N802
        """Leave out an object that is entered in a way that is reported."""
        return self._or_neutral(original.item, updated, "item")

    def leave_Assign(self, original: libcst.Assign, updated: libcst.Assign) -> libcst.Assign:  # noqa: N802
        """Leave out an engine that is shared in a way that is reported."""
        return self._or_neutral(original.value, updated, "value")

    def leave_Element(self, original: libcst.Element, updated: libcst.Element) -> libcst.Element:  # noqa: N802
        """
        Leave out a function in a table that is not converted, or that is reported.

        Nothing follows a call through a table, so what the function does with an async session is not known.
        """
        name = self.context.symbols.resolve(original.value, self.context.scope)
        if name not in self.context.symbols.functions:
            return updated
        is_left = name not in self.a.to_async or self.at(original.value) in self.neutral
        return updated.with_changes(value=libcst.parse_expression("Neutral()")) if is_left else updated

    def leave_DictElement(  # noqa: N802
        self, original: libcst.DictElement, updated: libcst.DictElement
    ) -> libcst.DictElement:
        """Leave out a function in a dictionary that is reported."""
        return self._or_neutral(original.value, updated, "value")


class ToRunBefore(ToRun):
    """Makes a module of the original project one to run: the same neutral values, and no check of an annotation."""

    is_before = True

    def is_replaced(self, wrapper: libcst.FunctionDef) -> bool:
        """Tell whether another wrapper of the same decorator is there for coroutine functions."""
        symbols = self.context.symbols
        decorator = symbols.functions.get(symbols.owners[wrapper].name.rpartition(".<locals>.")[0])
        if decorator is None or wrapper.asynchronous is not None:
            return False
        code = [libcst.Module([]).code_for_node(node) for node in (decorator.node, wrapper)]
        return ["iscoroutinefunction" in text for text in code] == [True, False]


def _starting_with(node: libcst.FunctionDef, code: list[str]) -> libcst.FunctionDef:
    statements = [libcst.parse_statement(text) for text in code]
    return node.with_changes(body=node.body.with_changes(body=[*statements, *node.body.body]))


class _Twin(libcst.CSTTransformer):
    """
    Makes the ``async def`` counterpart of a reported wrapper, which awaits what is reported in it.

    In the original project that is the wrapper as it was, without any neutral value. One that a decorator has for plain
    functions alone gets one there too: the converted project runs the other.
    """

    def __init__(self, rewrite: ToRun, wrapper: libcst.FunctionDef) -> None:
        super().__init__()
        self.rewrite, self.wrapper = rewrite, wrapper
        self.function = ""
        """The name that the wrapper has for what it is around."""
        code = _Sites(rewrite)
        wrapper.body.visit(code)
        if code.found or rewrite.is_replaced(wrapper):
            self.function = "function"

    @override
    def leave_Call(self, original_node: libcst.Call, updated_node: libcst.Call) -> libcst.BaseExpression:
        if self.rewrite.is_before or self.rewrite.at(original_node) not in self.rewrite.left:
            return updated_node
        return libcst.Await(updated_node, lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])

    @override
    def leave_FunctionDef(
        self, original_node: libcst.FunctionDef, updated_node: libcst.FunctionDef
    ) -> libcst.FunctionDef:
        name = libcst.Name(f"{original_node.name.value}_twin")
        is_async = libcst.Asynchronous() if not self.rewrite.is_before else None
        return updated_node.with_changes(name=name, asynchronous=is_async)


class _Sites(libcst.CSTVisitor):
    def __init__(self, rewrite: ToRun) -> None:
        super().__init__()
        self.rewrite = rewrite
        self.found = False

    @override
    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        return False

    @override
    def visit_Call(self, node: libcst.Call) -> None:
        self.found = self.found or self.rewrite.at(node) in self.rewrite.left


# -- what it runs with -----------------------------------------------------------------------------------------

LOG: list[str] = []
"""What the stand-ins have been asked for since the modules were loaded."""


def _log(what: str) -> int:
    """Note a call, and return a number that depends on the calls before it."""
    LOG.append(what)
    return len(LOG)


class Neutral(int):
    """Zero, a session, an engine or an object: whatever is expected, awaited or not."""

    session = sync_session = sync_engine = property(lambda self: self)
    size = 0
    name = __name__ = "neutral"

    def execute(self, _: object) -> "Neutral":
        """Return zero."""
        return self

    close = run = begin = begin_nested = rollback = connect = connection = lambda self: self

    def execution_options(self, **_: object) -> "Neutral":
        """Return what stands for an engine or a connection."""
        return self

    def _same(self, _: object) -> "Neutral":
        return self

    __add__ = __radd__ = _same

    def __call__(self, *_: object) -> "Neutral":
        """Return zero."""
        return self

    def __await__(self) -> Iterator[None]:
        """Give zero."""
        yield from ()
        return self

    def __enter__(self) -> Self:
        """Give the session."""
        return self

    def __exit__(self, *_: object) -> None:
        """Do nothing."""

    async def __aenter__(self) -> Self:
        """Give the session."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Do nothing."""


class SyncSession:
    """A session that ``with`` enters and whose methods return."""

    is_async = False

    def __init__(self, bind: object = None) -> None:
        """Take an engine of the same kind."""
        assert isinstance(bind, Neutral) or getattr(bind, "is_async", False) is self.is_async
        self.name = f"session {_log('new session')}"

    def execute(self, statement: object) -> int:
        """Return a number."""
        return _log(f"{self.name}: execute {statement}")

    def close(self) -> None:
        """Note it."""
        _log(f"{self.name}: close")

    def begin(self) -> "SyncSession":
        """Return what ``with`` enters."""
        _log(f"{self.name}: begin")
        return self

    def begin_nested(self) -> "SyncTransaction":
        """Return a transaction that has begun."""
        return SyncTransaction(self.name)

    def connection(self) -> "SyncSession":
        """Return a connection, which has what a session has here."""
        _log(f"{self.name}: connection")
        return self

    def execution_options(self, **_: object) -> Self:
        """Return the connection itself."""
        return self

    def __enter__(self) -> Self:
        """Give the session."""
        _log(f"{self.name}: enter")
        return self

    def __exit__(self, error: type[BaseException] | None, *_: object) -> None:
        """Note it, with the error that ends the block."""
        _log(f"{self.name}: exit {error and error.__name__}")


class AsyncSession:
    """A session that ``async with`` enters and whose methods are awaited."""

    is_async = True
    sync_session = "the sync session inside it"
    __init__ = SyncSession.__init__
    begin = SyncSession.begin

    async def execute(self, statement: object) -> int:
        """Return a number."""
        return SyncSession.execute(self, statement)

    async def close(self) -> None:
        """Note it."""
        SyncSession.close(self)

    def begin_nested(self) -> "AsyncTransaction":
        """Return what is awaited, or entered with ``async with``."""
        return AsyncTransaction(self.name)

    async def connection(self) -> "StartedConnection":
        """Return a connection that nothing enters."""
        _log(f"{self.name}: connection")
        return StartedConnection(self.name)

    async def execution_options(self, **_: object) -> "StartedConnection":
        """Return a connection that nothing enters: it had to be started for the options."""
        return StartedConnection(self.name)

    async def __aenter__(self) -> Self:
        """Give the session."""
        return SyncSession.__enter__(self)

    async def __aexit__(self, *error: object) -> None:
        """Note it."""
        SyncSession.__exit__(self, *error)


class EitherSession(SyncSession, AsyncSession):
    """A session that works as a sync one, where nothing tells which one a function has."""


class StartedConnection:
    """An async connection that is started already."""

    def __init__(self, name: str) -> None:
        """Take the name of its session."""
        self.name = name

    async def execute(self, statement: object) -> int:
        """Return a number."""
        return SyncSession.execute(self, statement)


class AsyncConnection(AsyncSession):
    """A connection of an engine, which is opened when it is awaited or entered: only once."""

    def __await__(self) -> Iterator[None]:
        """Open it."""
        yield from ()
        return StartedConnection(self.name)


class SyncTransaction:
    """A transaction that has begun."""

    def __init__(self, name: str) -> None:
        """Take the name of its session."""
        self.name = name
        _log(f"{name}: begin nested")

    def rollback(self) -> int:
        """Return a number."""
        return _log(f"{self.name}: roll back nested")

    def __enter__(self) -> Self:
        """Give the transaction."""
        return self

    def __exit__(self, *_: object) -> None:
        """Note it."""
        _log(f"{self.name}: end nested")


class AsyncTransaction:
    """A transaction that begins when it is awaited or entered."""

    is_begun = False
    __init__ = SyncTransaction.__init__

    async def __aenter__(self) -> Self:
        """Begin."""
        self.is_begun = True
        return self

    async def __aexit__(self, *_: object) -> None:
        """Note it."""
        SyncTransaction.__exit__(self)

    def __await__(self) -> Iterator[None]:
        """Begin."""
        return self.__aenter__().__await__()

    async def rollback(self) -> int:
        """Return a number."""
        assert self.is_begun
        return SyncTransaction.rollback(self)


class Event:
    """Calls a handler at once, with a sync session."""

    @staticmethod
    def contains(*_: object) -> bool:
        """Return that there is no handler yet."""
        return False

    @staticmethod
    def listen(target: object, _: str, handler: Callable[[object], object]) -> None:
        """Call the handler of a target that has events: an async session or engine has none."""
        assert not getattr(target, "is_async", False)
        assert isinstance(handler(SyncSession(SyncEngine())), int)


def record(cls: type, *, is_checked: bool) -> Callable[[object], object]:
    """Return a class that takes a session of the kind in its annotation, or of any kind."""
    kind = cls.__annotations__["session"]

    def make(session: object) -> object:
        if is_checked:
            expect(session, kind, is_left=False)
        return SimpleNamespace(session=session)

    return make


class Engine:
    """An engine of either kind."""

    def __init__(self, *, is_async: bool) -> None:
        """Tell which kind it is."""
        self.is_async = is_async

    @property
    def sync_engine(self) -> str:
        """Return what has the events of an async engine."""
        assert self.is_async
        return "the sync engine inside it"

    def execution_options(self, **_: object) -> Self:
        """Return the engine itself."""
        return self

    def connect(self) -> object:
        """Return a connection, which has what a session has here."""
        _log("connect")
        return (AsyncConnection if self.is_async else SyncSession)(self)


class SyncEngine(Engine):
    """An engine for sync sessions."""

    def __init__(self) -> None:
        """Make one."""
        super().__init__(is_async=False)


class AsyncEngine(Engine):
    """An engine for async sessions."""

    def __init__(self) -> None:
        """Make one."""
        super().__init__(is_async=True)


class Router:
    """Gives back what it registers."""

    def get(self, _: str) -> Callable[[object], object]:
        """Return a decorator that changes nothing."""
        return lambda function: function


class Users:
    """The object of kwik that has coroutines."""

    async def get(self, **_: object) -> int:
        """Return a number."""
        return _log("get")


class UsersBefore:
    """The same object in kwik 1.x."""

    def get(self, **_: object) -> int:
        """Return a number."""
        return _log("get")


class _Scope:
    """
    What ``with session_scope(...)`` enters, or ``async with`` its counterpart.

    It gives the session, and commits or rolls back.
    """

    def __init__(self, session: object, *, commit: bool) -> None:
        self.session, self.commit = session, commit

    def __enter__(self) -> object:
        _log(f"{self.session.name}: enter scope")
        return self.session

    def __exit__(self, error: type[BaseException] | None, *_: object) -> None:
        _log(f"{self.session.name}: {'roll back' if error else 'commit' if self.commit else 'exit scope'}")


class _AsyncScope(_Scope):
    __enter__ = __exit__ = None

    async def __aenter__(self) -> object:
        return _Scope.__enter__(self)

    async def __aexit__(self, *error: object) -> None:
        _Scope.__exit__(self, *error)


def _scope(kind: type, manager: type[_Scope]) -> Callable[..., object]:
    def scope(*, session: object, commit: bool = False) -> object:
        assert isinstance(session, kind | Neutral)
        return manager(session, commit=commit)

    return scope


class Task:
    """A task that is done at once: nothing here has to wait."""

    def __init__(self, coroutine: object) -> None:
        """Run a coroutine to its end."""
        assert inspect.iscoroutine(coroutine) or isinstance(coroutine, Neutral), coroutine
        self.value = coroutine
        if inspect.iscoroutine(coroutine):
            try:
                coroutine.send(None)
            except StopIteration as end:
                self.value = end.value

    def result(self) -> object:
        """Return what the coroutine gave."""
        return self.value

    def __await__(self) -> Iterator[None]:
        """Give the same."""
        yield from ()
        return self.value


async def _gather(*items: Awaitable[object]) -> list[object]:
    return [await item for item in items]


TASKS = {"Task": Task, "create_task": Task, "gather": _gather}
"""What a project starts coroutines with, before its conversion and after."""


class _AsyncioBefore:
    """Runs a coroutine at once, also where an event loop runs: some originals would fail there."""

    @staticmethod
    async def to_thread(function: Callable[..., object], *args: object, **kwargs: object) -> object:
        return function(*args, **kwargs)

    @staticmethod
    def run(coroutine: object) -> object:
        if isinstance(coroutine, Neutral):
            return coroutine
        try:
            coroutine.send(None)
        except StopIteration as end:
            return end.value
        raise AssertionError(coroutine)


class _Asyncio:
    @staticmethod
    async def to_thread(function: Callable[..., object], *args: object, **kwargs: object) -> object:
        result = await asyncio.to_thread(function, *args, **kwargs)  # where it may start a loop of its own
        assert not inspect.iscoroutine(result)
        return result

    @staticmethod
    def run(coroutine: object) -> object:
        return coroutine if isinstance(coroutine, Neutral) else asyncio.run(coroutine)


def expect(value: object, cls: type, is_left: bool) -> None:  # noqa: FBT001
    """Fail when an annotation names the class of the other kind; nothing proves that an engine is async."""
    cls = getattr(cls, "__origin__", cls)  # of ``Annotated``
    if isinstance(cls, UnionType):
        cls = next(one for one in cls.__args__ if one is not NoneType)
    if cls in {SyncEngine, SyncSession} and (is_left or cls is SyncEngine):
        return
    assert isinstance(value, cls | Neutral), (value, cls)


def _gives_coroutine(function: object, converted: Collection[str]) -> bool:
    """Tell whether a function is a coroutine function, or will be one by its name, or a plain wrapper around one."""
    while not inspect.iscoroutinefunction(function) and function.__name__ not in converted:
        names = getattr(getattr(function, "__code__", None), "co_freevars", ())
        if "function" not in names:
            return False
        function = function.__closure__[names.index("function")].cell_contents
    return True


def corrected(converted: Collection[str], function: object, wrapper: object, twin: object) -> object:
    """Return the ``async def`` wrapper that a finding asks for, around what gives a coroutine."""
    return twin if _gives_coroutine(function, converted) else wrapper


def retry(function: Callable[..., object]) -> Callable[..., object]:
    """Return a wrapper of the kind of the function, as the libraries do: the sync one cannot use a coroutine."""

    async def async_wrapper(*args: object) -> object:
        return await function(*args)

    def wrapper(*args: object) -> object:
        result = function(*args)
        assert not inspect.iscoroutine(result)
        return result

    return async_wrapper if inspect.iscoroutinefunction(function) else wrapper


def _maker(kind: type) -> Callable[[object], object]:
    # A session of an engine that is reported is as good as corrected too.
    return lambda engine: engine if isinstance(engine, Neutral) else kind(engine)


def _fail(value: object) -> None:
    _log("fail")
    raise LookupError(value)


def _clock() -> Callable[[], float]:
    numbers = random.Random(0)

    def clock() -> float:
        _log("clock")
        return numbers.random()

    return clock


def modules(*, is_before: bool = False, are_records_checked: bool = False) -> dict[str, ModuleType]:
    """Return what the modules of a project import, by the name of the module it is in, from kwik 1.x or 2.0."""
    calls = iter(range(BUDGET))
    contents = {
        "asyncio": vars(asyncio) | TASKS | vars(_AsyncioBefore if is_before else _Asyncio),
        "dataclasses": vars(dataclasses) | {"dataclass": partial(record, is_checked=are_records_checked)},
        "celery": {"Celery": lambda _: SimpleNamespace(task=lambda function: function)},
        "fastapi": {"APIRouter": Router, "Depends": lambda function: function},
        "kwik": {},
        "kwik.crud": {"crud_users": UsersBefore() if is_before else Users()},
        "kwik.database": {
            "create_engine": lambda _: SyncEngine(),
            "create_async_engine": lambda _: AsyncEngine(),
            "create_session": _maker(SyncSession),
            "create_async_session": _maker(AsyncSession),
            "session_scope": _scope(SyncSession, _Scope),
            "async_session_scope": _scope(AsyncSession, _AsyncScope),
        },
        "sqlalchemy": {"Engine": SyncEngine, "create_engine": lambda _: SyncEngine(), "event": Event},
        "sqlalchemy.ext": {},
        "sqlalchemy.ext.asyncio": {"AsyncEngine": AsyncEngine, "AsyncSession": AsyncSession},
        "sqlalchemy.orm": {"Session": SyncSession},
        "sqlalchemy.orm.session": {"Session": SyncSession},
        "tenacity": {"retry": retry},
        "unittest": {"TestCase": object},
        "vendor": {"Hook": object, "clock": _clock(), "fail": _fail, "stop": lambda: next(calls, None) is None},
    }
    found = {name: ModuleType(name) for name in contents}
    for name, content in contents.items():
        vars(found[name]).update(content)
        parent, _, last = name.rpartition(".")
        if parent:
            setattr(found[parent], last, found[name])
    return found


def namespace(converted: Collection[str]) -> dict[str, object]:
    """Return the names that only the run uses."""
    return {"Neutral": Neutral, "expect": expect, "corrected": partial(corrected, converted), "__name__": "app"}


def _path(name: str) -> str:
    return "tests.test_checks" if name == "checks" else f"app.{name}"


def to_run(analysis: Analysis, *hooks: Callable[[ModuleContext], Hook]) -> dict[str, str]:
    """Return the sources of a project, rewritten by ``hooks``, by module."""
    facts, modules = analysis.facts, analysis.facts.symbols.index.modules
    return {
        name: ModuleTransformer(analysis, facts.manifest, facts.config, modules[_path(name)], hooks).rewrite()
        for name in MODULES
        if _path(name) in modules
    }


async def _last(items: AsyncIterator[object]) -> int:
    return len([item async for item in items])


def _has_records_of_both_kinds(analysis: Analysis) -> bool:
    """Tell whether some code makes a record with a sync session, so that no annotation is right for all."""
    calls = [site for site in analysis.facts.graph.code.calls if getattr(site.node.func, "value", "") == "Record"]
    origins = analysis.facts.symbols.origins
    return any(
        site.caller not in analysis.in_event_loop or origins.holds_sync(site.node.args[0].value, site.scope)
        for site in calls
    )


def _starting(analysis: Analysis) -> set[str]:
    """
    Return the functions that start a coroutine with their session although nothing is known to call them.

    They run in an event loop, so that the coroutine is not wrong to have an async session, but nothing says so. A test
    that leads to them has a session of its own.
    """
    graph = analysis.facts.graph
    found = {"app.others.handed"} & analysis.to_async
    edges = [(edge.caller, edge.callee) for edge in graph.edges]
    edges += [(reference.holder, reference.function) for reference in graph.references]
    edges += [(name, other) for name, others in graph.overrides.items() for other in others]
    while more := {caller for caller, callee in edges if callee in found} - found:
        found |= more
    known = analysis.in_event_loop | analysis.pinned.keys()
    return {name for name in found if name not in known or name.startswith("tests.")}


@contextmanager
def loaded(
    sources: dict[str, str],
    *,
    is_checked: bool = False,
    are_records_checked: bool = False,
    converted: Collection[str] | None = None,
) -> Iterator[dict[str, dict[str, object]]]:
    """
    Give what the modules of a project have once they have run, which import from each other in a circle.

    The original one runs with kwik 1.x, and needs the names of the functions that are ``converted``.
    """
    spaces = {name: namespace(converted or ()) for name in sources}
    if not is_checked:
        for space in spaces.values():
            space["expect"] = lambda *_: None
    taken = {
        name: re.findall(r"^from app\.(\w+) import (.*)$", source, re.MULTILINE) for name, source in sources.items()
    }

    def fill(name: str) -> None:
        for module, imported in taken[name]:
            spaces[name].update({one: spaces[module][one] for one in imported.split(", ") if one in spaces[module]})

    LOG.clear()
    given = modules(is_before=converted is not None, are_records_checked=are_records_checked)
    with patch.dict(sys.modules, given):
        for name, source in sources.items():
            fill(name)
            own = "\n".join(line for line in source.splitlines() if not line.startswith("from app."))
            exec(compile(own, name, "exec"), spaces[name])  # noqa: S102
        for name in sources:
            fill(name)
        yield spaces


def run(analysis: Analysis, module: str | None = None) -> None:
    """
    Run every function of a module that is not only there for others, in the original and the converted project.

    With ``module``, only those of that one in the converted project. Its original does not run: it is written for sync
    functions, and some are ``async def`` already.
    """
    symbols, starting = analysis.facts.symbols, _starting(analysis)
    before = to_run(analysis, ToRunBefore) if module is None else {}
    after = to_run(analysis, *HOOKS, ToRun)
    converted = {name.rpartition(".")[2] for name in analysis.to_async}
    has_both = _has_records_of_both_kinds(analysis)
    for name, info in symbols.functions.items():
        is_case = info.node.name.value == "test_case"
        is_helper = info.module in {"app.others", "app.wrap"} and not name.endswith(".get_db")
        # A test of code that stays sync is reported as a whole.
        is_reported = any(item.site.line == info.span.line and item.holder == name for item in analysis.blocked)
        # What runs in the event loop does so from a route, a test, a task or a coroutine that is run here too.
        starts = analysis.facts.roots.async_roots.keys() | analysis.facts.split_tasks
        is_reached = name in analysis.in_event_loop and name not in starts
        if (
            is_helper
            or is_reported
            or is_reached
            or name in starting
            or module not in {None, info.module}
            or (info.class_name is not None and not is_case)
            or "<locals>" in name
        ):
            continue
        is_checked = name in analysis.in_event_loop and not info.module.startswith("tests")
        # Otherwise its session may be one that no annotation is chosen for.
        is_checked = is_checked and "TABLE[0](" not in "".join(after.values())
        # What nothing is known to call in the event loop keeps the sync session it had, but its dependency may give an
        # async one, or what calls it, which is reported because it makes one.
        kinds = (SyncSession if name in analysis.pinned else EitherSession, SyncEngine)
        if name in analysis.in_event_loop:
            kinds = AsyncSession, AsyncEngine
        with loaded(after, is_checked=is_checked, are_records_checked=not has_both) as spaces:
            found = _outcome(info, spaces, *kinds, asyncio.run)
        if before:
            with loaded(before, converted=converted) as spaces:
                assert found == _outcome(info, spaces, SyncSession, SyncEngine, _AsyncioBefore.run), name


def _outcome(
    info: FunctionInfo,
    spaces: dict[str, dict[str, object]],
    session: type,
    engine: type,
    start: Callable[[object], object],
) -> tuple[object, list[str]]:
    """Return the result of a function that gets a session of a kind, and what it asked for."""
    given = spaces["checks" if info.module.startswith("tests") else info.module.partition(".")[2]]
    values = {"session": session(engine()), "old": SyncSession(SyncEngine())}
    args = [values[parameter.name] for parameter in info.parameters if parameter.name in values]
    is_case = info.node.name.value == "test_case"
    result = (given["TestCase0"]().test_case if is_case else given[info.node.name.value])(*args)
    if info.is_generator:
        result = _last(result) if inspect.isasyncgen(result) else len(list(result))
    # A wrapper that is reported gives a number, and no coroutine.
    result = start(result) if inspect.iscoroutine(result) else result
    assert isinstance(result, int), info.name
    return result, [*LOG]


def check_wrappers(analysis: Analysis, files: dict[str, str]) -> None:
    """Assert that each wrapper which does more than passing a coroutine on has one finding, and no other wrapper."""
    source = "".join(files.values())
    decorators = {
        name: [line.removeprefix("@").partition("(")[0] for line in lines.split()]
        for lines, name in re.findall(r"((?:@\S+\n)+)def (f\d)\(", source)
    }
    converted = {name.rpartition(".")[2] for name in analysis.to_async}
    expected = {name for function in converted & decorators.keys() for name in decorators[function] if name in CHANGED}
    entries = [entry.message for entry in analysis.entries if entry.code == "CV022"]
    for name in (*CHANGED, "audit", "counted", "handled", "measure"):
        found = [message for message in entries if message.startswith(f"`app.wrap.{name}.<locals>.")]
        assert len(found) == (name in expected), (name, found)


def check_names(files: dict[str, str], before: dict[str, str]) -> None:
    """
    Assert that each module binds the names it uses, and imports only what is there, once, and in some use.

    One that imported a name twice ``before``, in branches or functions, may do so afterwards, and one that has a new
    name already may import it where it was not certain to have it.
    """
    known = {name: set(vars(module)) for name, module in modules().items()}
    before = {_module_of(name): ast.parse(text) for name, text in before.items() if name.endswith(".py")}
    trees = {_module_of(name): ast.parse(text) for name, text in files.items() if name.endswith(".py")}
    known |= {name: {one for node in ast.walk(tree) for one in _bound_by(node)} for name, tree in trees.items()}
    for name, tree in trees.items():
        nodes = [*ast.walk(tree)]
        used = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        assert used <= known[name] | set(vars(builtins)), name
        imported = [one for node in nodes if isinstance(node, IMPORTS) for one in _bound_by(node)]
        old = [one for node in ast.walk(before[name]) for one in _bound_by(node) if isinstance(node, IMPORTS)]
        twice = {one for one in imported if imported.count(one) > 1}
        assert twice <= set(old) or len(old) > len(set(old)), name
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and node.module in known:
                assert {alias.name for alias in node.names} <= known[node.module], (name, node.module)
        new = {one for one in imported if "async" in one.lower()} - set(old)
        assert new <= used, name
        assert used.isdisjoint({"create_session", "Session"}) or not used.isdisjoint(imported), name


IMPORTS = (ast.Import, ast.ImportFrom)


def _module_of(path: str) -> str:
    return path.removeprefix("src/").removesuffix(".py").replace("/", ".")


def _bound_by(node: ast.AST) -> list[str]:
    match node:
        case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
            return [alias.asname or alias.name.partition(".")[0] for alias in aliases]
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            return [name]
        case ast.Name(id=name, ctx=ast.Store()) | ast.arg(arg=name):
            return [name]
    return []


def converted(path: Path) -> tuple[ConvertResult, Analysis]:
    """Convert the project at ``path``, all of whose files can be converted, and return its analysis as well."""
    result, analysis = convert_analysed(path)
    assert {"PARSE", "REPORT"}.isdisjoint(entry.code for entry in result.entries)
    return result, analysis


def check_entries(first: Analysis, result: ConvertResult, second: Analysis, last: ConvertResult) -> None:
    """
    Assert that the second run asks for no edit that the first did not ask for.

    What was left may have another code then, or be reported at a function that leads to it, since the code around it is
    async: it is the same use of the same coroutine, or a call of a function that has one. The body of a task that was
    split has another name. A hook leaves to the analysis what that reports, and may be the one that reports it in the
    second run. Of a function that nothing in sight runs, it only knows then that the session is an async one. A
    function that stays sync, and that had an entry for something in it, may be reported as a whole. So may a test that
    gives a sync session to a function which an entry of the first run names, or to one that leads there: only the
    second run knows that it needs an async one, since the first has converted it. Of a function that makes a session
    which stays sync, for whatever reason, it is said what it gives that session to. An object that is entered has the
    name of its async class by then.
    """
    now = names_after(first)
    known = {(entry.code, now(entry.message.split("`")[1])) for entry in result.entries}
    left = {(now(item.holder), name) for item in first.blocked for name in (item.target, f"Async{item.target}")}
    holders = {holder for holder, _ in left}
    makers = {now(item.holder) for item in first.blocked if item.site in first.facts.uses.factories}
    for entry in last.entries:
        holder = entry.message.split("`")[1]
        if entry.severity == "edit" and (entry.code, holder) not in known:
            if entry.code == "CV021" and holder in holders:
                continue
            places = {(item.holder, item.target) for item in second.blocked if _covers(entry, item, second)}
            reached = nearest(dict.fromkeys((target for _, target in places), ""), second.facts.called)
            if entry.code == "CV054" and not (holders | {target for _, target in left}).isdisjoint(reached):
                continue
            if not places and entry not in second.entries:
                assert holder in holders or holder not in map(now, first.in_event_loop), entry
                continue
            assert places, entry
            assert all(place in left or place[0] in makers or place[1] in holders for place in places), entry


def _covers(entry: Entry, item: Blocked, analysis: Analysis) -> bool:
    """Tell whether an entry is the one of what the analysis has left; the reports make those of some codes."""
    path = analysis.facts.symbols.index.modules[item.site.module].path
    is_there = (entry.code, entry.path, entry.line) == (item.code, path, item.site.line)
    return item.entry == entry or (item.entry is None and item.cause is None and is_there)


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_project(tmp_path: Path, seed: int) -> None:
    """Whatever is not reported works once converted, and there is nothing left to convert."""
    check_project(tmp_path, random_project(seed))


@pytest.mark.parametrize("seed", range(SEEDS_AGAIN))
def test_a_random_project_with_functions_as_values(tmp_path: Path, seed: int) -> None:
    """The same goes for what keeps functions in tables and objects, and for what is given one."""
    check_project(tmp_path, random_project(seed, with_values=True))


def check_project(tmp_path: Path, files: dict[str, str]) -> None:
    """Convert a project, run it before and after, and convert it again."""
    first, second = tmp_path / "first", tmp_path / "second"
    write_files(first, files)
    result, analysis = converted(first)
    check_invariants(analysis)
    check_wrappers(analysis, files)
    assert analysis == analyse_backwards(first)
    with warnings.catch_warnings(record=True) as unawaited:
        warnings.simplefilter("always")
        run(analysis)
    assert [str(warning.message) for warning in unawaited] == []

    before = files
    files = files | {path.relative_to(first.resolve()).as_posix(): source for path, source in result.sources.items()}
    check_names(files, before)
    write_files(second, files)
    last, again = converted(second)
    assert last.sources == {}
    assert edits(again) == {}
    check_entries(analysis, result, again, last)
    check_nothing_is_forgotten(analysis, again, last, without={"app.others.handed"})


@pytest.mark.parametrize("seed", range(SEEDS_AGAIN))
def test_a_random_project_that_goes_on_after_its_conversion(tmp_path: Path, seed: int) -> None:
    """A function that is written then, as those before it were, awaits what has become a coroutine."""
    first = analyse_(tmp_path / "one", project(tmp_path / "one", random_project(seed)))
    # What a function expected of its session then is no matter now.
    expected = re.compile(r"^ *expect\(.*\n|; expect\(.*$", re.MULTILINE)
    sources = {name: expected.sub("", source) for name, source in to_run(first, *HOOKS, ToRun).items()}
    functions = first.facts.symbols.functions
    # Of a function under a decorator that has been corrected, it may not be proven what a call gives.
    plain = [name for name in functions if re.fullmatch(r"app\.(one|two|three)\.(f\d|leaf)", name)]
    called = {name.rpartition(".")[2]: name for name in plain if not functions[name].decorators}
    found = {cls: first.facts.symbols.find_method(f"app.two.{cls}", "run") or "" for cls in CLASSES}
    classes = [cls for cls, method in found.items() if not functions[method].decorators]
    calls = [call for call in CALLS if classes or "{c}" not in call]
    if "app.others.handed" not in first.to_async:  # it still gives a coroutine, and no number
        calls = [call for call in calls if "handed" not in call]
    rng = random.Random(seed)
    lines = [
        rng.choice(calls).format(f=rng.choice(sorted(called)), c=rng.choice(classes or [""]), s="session")
        for _ in CALLS
    ]
    body = "\n    ".join(["t = 0", "t += session.execute(1)", *lines, "return t"])
    imports = "from app.others import Box, aleaf, echo, handed, schedule\nfrom app.two import Base, Left, Right\n"
    imports += "".join(f"from {name.rpartition('.')[0]} import {short}\n" for short, name in called.items())
    route = f"router = APIRouter()\n@router.get('/')\ndef later(session: Session):\n    {body}\n"
    files = {"pyproject.toml": "", f"src/{_path(LATER).replace('.', '/')}.py": f"{HEADER}{imports}{route}"}
    for name, source in sources.items():
        files[f"{'' if name == 'checks' else 'src/'}{_path(name).replace('.', '/')}.py"] = source
    again = analyse_(tmp_path / "two", project(tmp_path / "two", files))
    check_invariants(again)
    assert f"app.{LATER}.later" in again.to_async
    assert again.retyped_functions[f"app.{LATER}.later"] == ("session",)
    with warnings.catch_warnings(record=True) as unawaited:
        warnings.simplefilter("always")
        run(again, f"app.{LATER}")
    assert [str(warning.message) for warning in unawaited] == []
