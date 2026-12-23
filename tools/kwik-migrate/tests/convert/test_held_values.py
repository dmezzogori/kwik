"""Tests for the connections, transactions and coroutines that code keeps, and awaits, enters or starts later."""

from pathlib import Path

import libcst
import pytest
from kwik_migrate.convert.held import Fate, Held
from kwik_migrate.convert.sites import Site

from .snippets import Project, convert_files

HEADER = (
    "import asyncio\nimport inspect\nimport itertools\nfrom collections import defaultdict\n"
    "from contextlib import AsyncExitStack, ExitStack, asynccontextmanager\n"
    "from dataclasses import dataclass\n"
    "from fastapi import APIRouter\nfrom kwik.crud import crud_users\nfrom kwik.dependencies import Session as Db\n"
    "from sqlalchemy import create_engine as plain\n"
    "from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine\n"
    "from sqlalchemy.orm import Session\nfrom vendor import made\nrouter = APIRouter()\n"
)
OF_1 = f"{HEADER}from kwik.database import create_engine\nengine = create_engine(1)\n"
ROUTE = "@router.get('/')\ndef f(session: Session):\n    session.flush()\n    "
AWAITS = "@router.get('/')\nasync def f(session: AsyncSession):\n    await session.flush()\n    "


def convert_route(tmp_path: Path, body: str, before: str = "") -> tuple[str, Project]:
    """Convert a route with a session, and return what comes after its first statement, with the project."""
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{OF_1}{before}{ROUTE}{body}\n"})
    return project.files["src/app/m.py"].partition(AWAITS)[2].removesuffix("\n"), project


# -- right code of 2.0 -----------------------------------------------------------------------------------------

OPENED = "def opened(e: AsyncEngine):\n    return e.connect()\n"
BEGUN = "def begun(s: {}):\n    return s.begin()\n"
GO = "async def go(t):\n    async with t:\n        pass\n"
KEEPER = "class Keeper:\n    def __init__(self, s: {}):\n        self.s = s\n        self.jobs = []\n"
JOBS = "jobs = {'a': session.scalar(1), 'b': session.scalar(2)}\n    "
LISTED = "jobs, names, out = [session.scalar(q) for q in qs], [str(q) for q in qs], {}\n    "
ALL = "await asyncio.gather(*{})"
LIMITED = "async def limited(j):\n    async with made:\n        return await j\n"
RUN_ALL = (
    f"async def run_all(**jobs):\n    print([k.upper() for k in jobs])\n    return {ALL.format('jobs.values()')}\n"
)
PAIR = "def pair(s: {}, q):\n    return q.name, s.scalar(q)\n"
TABLE = "def table(s: {}, qs):\n    jobs = dict()\n    jobs[qs.name] = s.scalar(1)\n    return jobs\n"
HAS_FIELD = "@dataclass\nclass Has:\n    t: object\n"
RIGHT = [
    # coroutines that a variable, a container or an attribute has until something awaits or gathers them
    ("", "jobs = [session.scalar(q) for q in qs]\n    await asyncio.gather(*jobs)"),
    ("", "jobs = []\n    for q in qs:\n        jobs.append(session.scalar(q))\n    await asyncio.wait(jobs)"),
    ("", "jobs = {session.scalar(q) for q in qs}\n    for x in asyncio.as_completed(jobs):\n        await x"),
    # one of several containers that one statement makes
    (
        "",
        (
            "jobs, names = [], []\n    for q in qs:\n        jobs.append(session.scalar(q))\n"
            "        names.append(q.name)\n"
            "    return dict(zip(names, await asyncio.gather(*jobs)))"
        ),
    ),
    ("", "n, jobs = 0, {}\n    jobs['a'] = session.scalar(1)\n    return n, await jobs['a']"),
    (
        (
            f"{KEEPER.replace('self.s = s', 'self.s, self.todo = s, []')}    def put(self):\n"
            "        self.todo.append(self.s.commit())\n    async def go(self):\n"
            "        await asyncio.gather(*self.todo)\n"
        ),
        "k = Keeper(session)\n    k.put()\n    await k.go()",
    ),
    ("", "await asyncio.gather(*(session.scalar(q) for q in qs))"),
    ("", "await asyncio.gather(*((c := session.commit()),))"),
    ("", "await asyncio.wait_for((c := session.commit()), 3)"),
    ("", "await asyncio.shield(None or session.commit())"),
    ("", "job = session.connection()\n    c = await job\n    await c.scalar(1)"),
    ("", "jobs = [session.connection()]\n    return await (await jobs[0]).scalar(1)"),
    ("", "c, x = await asyncio.gather(session.connection(), made())\n    await c.scalar(x)"),
    ("", "made.job = session.commit()\n    await made.job"),
    (
        "def same(x):\n    return x\n",
        (
            "made.job = session.commit()\n    made.job = same(made.job)\n"
            "    for made.job in [made.job]:\n        await made.job"
        ),
    ),
    (
        f"{KEEPER}    async def go(self):\n        self.job = self.s.commit()\n        await self.job\n",
        "await Keeper(session).go()",
    ),
    (
        (
            f"{KEEPER}    def add(self, q):\n        self.jobs.append(self.s.scalar(q))\n"
            "    async def go(self):\n        await asyncio.gather(*self.jobs)\n"
        ),
        "k = Keeper(session)\n    k.add(qs)\n    await k.go()",
    ),
    ("", "job = session.scalar(1)\n    if inspect.isawaitable(job):\n        job = await job\n    return job"),
    # the keys of a dictionary, the numbers of ``enumerate`` and the other parts of a tuple are no coroutines
    (JOBS, "done = await asyncio.gather(*jobs.values())\n    return dict(zip(jobs, done))"),
    (JOBS, "done = await asyncio.gather(*jobs.values())\n    return list(jobs), sorted(jobs)[0], done"),
    (JOBS, "for k in sorted(jobs):\n        print(k, await jobs[k])"),
    (JOBS, "for k in jobs:\n        print(k.upper(), await jobs[k])"),
    (JOBS, "return [(k.upper(), await jobs[k]) for k in jobs]"),
    (JOBS, "names = [*jobs]\n    return names[0].upper(), await asyncio.gather(*jobs.values())"),
    (JOBS, "for k, j in jobs.items():\n        print(k.upper(), await j)"),
    (JOBS, "return {k.upper(): await j for k, j in jobs.items()}"),
    (JOBS, "for pair in jobs.items():\n        print(pair[0].upper(), await pair[1])"),
    (LISTED, "for i, j in enumerate(jobs):\n        out.append((i + 1, await j))"),
    (LISTED, "return [(i + 1, await j) for i, j in enumerate(jobs, start=1)]"),
    (LISTED, "for name, j in zip(names, jobs):\n        out[name.upper()] = await j"),
    (LISTED, "for i, (name, j) in enumerate(zip(names, jobs)):\n        out[name.upper(), i + 1] = await j"),
    (LISTED, "for j, name in sorted(zip(jobs, names), key=made):\n        out[name.upper()] = await j"),
    (
        "",
        "jobs = [(q.name, session.scalar(q)) for q in qs]\n    for name, j in jobs:\n        print(name + '', await j)",
    ),
    ("", "name, j = 'a', session.scalar(1)\n    print(name.upper(), await j)"),
    (
        "",
        "d = dict(a=session.scalar(1))\n    d.update(b=session.scalar(2))\n    await asyncio.gather(*d.values())",
    ),
    # what comes before a star has its place
    ("", f"name, *jobs = 'a', session.scalar(1), session.scalar(2)\n    return name.upper(), {ALL.format('jobs')}"),
    ("", "a, b, *_ = session.scalar(1), 'b', 'c'\n    return await a, b.upper()"),
    # what is run as a whole is run, whatever else gets it
    ("", f"jobs = [session.scalar(q) for q in qs]\n    made.append(jobs)\n    return {ALL.format('jobs')}"),
    ("", f"jobs = [session.scalar(q) for q in qs]\n    made(jobs[0])\n    return {ALL.format('jobs')}"),
    (JOBS, "for k, j in list(jobs.items()):\n        jobs[k] = await j\n    return jobs"),
    # a key that is written out, or that a loop over the container gives, names the item
    (JOBS, "jobs['a'] = await jobs['a']\n    jobs['b'] = await jobs['b']\n    return jobs"),
    (JOBS, "for k in jobs:\n        jobs[k] = await jobs[k]\n    return jobs"),
    (JOBS, "for k in sorted(jobs):\n        print(await jobs.pop(k))\n    made(jobs)"),
    (LISTED, "for i in range(len(jobs)):\n        jobs[i] = await jobs[i]\n    return jobs"),
    (JOBS, "made(jobs)\n    return {k: await jobs[k] for k in jobs}"),
    (JOBS, "made(jobs)\n    while jobs:\n        k, j = jobs.popitem()\n        print(k.upper(), await j)"),
    (LISTED, "made(jobs)\n    while jobs:\n        print(await jobs.pop())"),
    # nothing but the one value is awaited, when there is one
    ("", "job = None\n    if qs:\n        job = session.scalar(1)\n    if job:\n        await job"),
    ("", "d = dict(a=session.scalar(1))\n    if d['a']:\n        d['a'] = await d.get('a')\n    return d"),
    ("", "d = {}\n    d['a'] = session.scalar(1)\n    d['a'] = await d['a']\n    return d"),
    (JOBS, "jobs['a'] = asyncio.create_task(jobs['a'])\n    await jobs['a']\n    await jobs['b']\n    return jobs"),
    ("", f"jobs = [session.scalar(1), session.scalar(2)]\n    made(jobs)\n    a, b = jobs\n    {ALL.format('(a, b)')}"),
    ("", "pair = 'a', session.scalar(1)\n    made(pair)\n    return pair[0].upper(), await pair[1]"),
    (LISTED, "d = dict(zip(names, jobs))\n    return list(d), await asyncio.gather(*d.values())"),
    # what is in a container of a container, or taken out of one with its key
    ("", f"jobs = defaultdict(list)\n    jobs[qs].append(session.scalar(1))\n    {ALL.format('jobs[qs]')}"),
    (
        "",
        "d = {}\n    d.setdefault(1, []).append(session.scalar(1))\n    for v in d.values():\n        await v[0]",
    ),
    (JOBS, "while jobs:\n        k, j = jobs.popitem()\n        print(k.upper(), await j)"),
    (
        "",
        (
            "pairs = [(q.name, session.scalar(q)) for q in qs]\n    names, jobs = zip(*pairs)\n"
            f"    return names[0].upper(), {ALL.format('jobs')}"
        ),
    ),
    (LISTED, "for name, j in itertools.zip_longest(names, jobs):\n        out[name.upper()] = await j"),
    (LISTED, f"return {ALL.format('itertools.chain.from_iterable([jobs])')}"),
    (LISTED, f"for some in itertools.batched(jobs, 2):\n        {ALL.format('some')}"),
    # what a function of the project gets, or gives back in a container
    (LIMITED, f"jobs = [session.scalar(q) for q in qs]\n    return {ALL.format('map(limited, jobs)')}"),
    ("def same(j):\n    return j\n", f"return {ALL.format('map(same, [session.scalar(q) for q in qs])')}"),
    (RUN_ALL, "return await run_all(a=session.scalar(1), b=session.scalar(2))"),
    (PAIR, "name, j = pair(session, qs)\n    print(name.upper(), await j)"),
    (f"async {PAIR}", "name, j = await pair(session, qs)\n    print(name.upper(), await j)"),
    (TABLE, "jobs = table(session, qs)\n    for k, j in jobs.items():\n        print(k.upper(), await j)"),
    # transactions
    ("", "t = session.begin()\n    u = t\n    async with u:\n        pass"),
    ("", "ts = [session.begin()]\n    async with ts[0]:\n        pass"),
    ("", "ts = {1: session.begin()}\n    async with ts.get(1):\n        pass"),
    ("", "t = session.begin()\n    await t.start()\n    await t.commit()"),
    (GO, "t = session.begin()\n    await go(t)"),
    (GO, "await asyncio.create_task(go(session.begin()))"),
    (BEGUN, "async with begun(session):\n        pass"),
    (BEGUN, "t = begun(session)\n    await t\n    await t.commit()"),
    (BEGUN, "t = await begun(session)\n    await t.commit()"),
    (f"async {BEGUN}", "async with await begun(session):\n        pass"),
    (f"{BEGUN}def more(s: {{0}}):\n    return begun(s)\n", "async with more(session):\n        pass"),
    (
        (
            f"{KEEPER}    async def __aenter__(self):\n        self.t = self.s.begin()\n        await self.t.start()\n"
            "    async def __aexit__(self, *_):\n        await self.t.commit()\n"
        ),
        "async with Keeper(session):\n        pass",
    ),
    (
        "",
        "stack = AsyncExitStack()\n    t = session.begin()\n    await stack.enter_async_context(t)",
    ),
    # connections
    ("", "c = engine.connect()\n    async with c:\n        await c.scalar(1)"),
    ("", "async with (c := engine.connect()):\n        await c.scalar(1)"),
    ("", "async with (engine.connect() if qs else engine.connect()) as c:\n        await c.scalar(1)"),
    (OPENED, "async with opened(engine) as c:\n        await c.scalar(1)"),
    ("", "c = await engine.connect()\n    await c.scalar(1)\n    await c.close()"),
    # their methods, which something else calls
    ("", "t = await session.begin()\n    undo = t.rollback\n    await undo()"),
    ("", "c = await engine.connect()\n    made.add_task(c.close)"),
    ("", "c = await engine.connect()\n    stack = AsyncExitStack()\n    stack.push_async_callback(c.close)"),
    ("", "await made.start(session.commit)"),
    ("", "stack = AsyncExitStack()\n    stack.push_async_exit(session.close)"),
    ("", "await asyncio.gather((session.rollback if qs else session.commit)())"),
    ("", "made.conn = engine.connect()\n    async with made.conn:\n        await made.conn.scalar(1)"),
    ("", "made.t = session.begin()\n    await made.t.start()\n    await made.t.commit()"),
    ("", "t = session.begin()\n    await made(t)"),
    (HAS_FIELD, "w = Has(session.scalar(1))\n    return await w.t"),
    (HAS_FIELD, "ws = [Has(session.scalar(q)) for q in qs]\n    return await asyncio.gather(*[w.t for w in ws])"),
    (HAS_FIELD, "w = Has(t=session.begin())\n    async with w.t:\n        pass"),
    # what awaits the result of a coroutine that gives something to await
    ("async def start():\n    return asyncio.create_task(made())\n", "await (await start())"),
]


@pytest.mark.parametrize("cls", ["AsyncSession", "Db"])
@pytest.mark.parametrize(("before", "body"), RIGHT)
def test_right_code_of_2_0(tmp_path: Path, cls: str, before: str, body: str) -> None:
    """What the code awaits, gathers, starts or enters later comes back as it is, and has no entry."""
    if before in {JOBS, LISTED}:
        before, body = "", before + body
    before = before.replace("{0}", "{}").replace("{}", cls)
    source = f"{HEADER}engine = create_async_engine('x')\n{before}async def f(session: {cls}, qs):\n    {body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    assert project.files["src/app/m.py"] == source
    assert project.entries == []


# -- code of 1.x -----------------------------------------------------------------------------------------------

BEGUN_1, OPENED_1 = BEGUN.format("Session"), "def opened():\n    return engine.connect()\n"
CONVERTED = [
    # a transaction that code uses as begun is awaited where it is made, wherever it is kept
    ("", "t = session.begin()\n    t.commit()", "t = await session.begin()\n    await t.commit()"),
    ("", "ts = [session.begin()]\n    ts[0].commit()", "ts = [await session.begin()]\n    await ts[0].commit()"),
    (BEGUN_1, "t = begun(session)\n    t.commit()", "t = await begun(session)\n    await t.commit()"),
    # what a function gives back in a container is used as a result by its caller
    (
        PAIR.format("Session"),
        "name, n = pair(session, 1)\n    return n + 1",
        "name, n = await pair(session, 1)\n    return n + 1",
    ),
    # the option of a function that goes over something
    (
        "",
        "return dict(enumerate(made, start=session.scalar(1)))",
        "return dict(enumerate(made, start=await session.scalar(1)))",
    ),
    # whichever of them is called is a coroutine
    (
        "",
        "t = session.begin()\n    (t.rollback if made else t.commit)()",
        "t = await session.begin()\n    await (t.rollback if made else t.commit)()",
    ),
    (
        "",
        "return (crud_users.get if made else crud_users.get_if_exist)(1)",
        "return await (crud_users.get if made else crud_users.get_if_exist)(1)",
    ),
    # a ``with`` opens the connection that it enters
    (
        "",
        "c = engine.connect()\n    with c:\n        c.scalar(1)",
        "c = engine.connect()\n    async with c:\n        await c.scalar(1)",
    ),
    (
        OPENED_1,
        "with opened() as c:\n        c.scalar(1)",
        "async with opened() as c:\n        await c.scalar(1)",
    ),
    (
        OPENED_1,
        "c = opened()\n    c.scalar(1)\n    c.close()",
        "c = await opened()\n    await c.scalar(1)\n    await c.close()",
    ),
    (
        "",
        "with engine.connect().execution_options(a=1).execution_options(b=2) as c:\n        c.scalar(1)",
        "async with engine.execution_options(a=1).execution_options(b=2).connect() as c:\n        await c.scalar(1)",
    ),
    # a method that has another name, and what a table of the module has
    (
        "",
        "t = session.begin_nested()\n    undo = t.rollback\n    undo()",
        "t = await session.begin_nested()\n    undo = t.rollback\n    await undo()",
    ),
    (
        "CONNS = {}\n",
        "CONNS['a'] = engine.connect()\n    return CONNS['a'].scalar(1)",
        "CONNS['a'] = await engine.connect()\n    return await CONNS['a'].scalar(1)",
    ),
    (
        "CONNS = []\n",
        "CONNS.append(engine.connect())\n    return CONNS[-1].scalar(1)",
        "CONNS.append(await engine.connect())\n    return await CONNS[-1].scalar(1)",
    ),
]


@pytest.mark.parametrize(("before", "body", "expected"), CONVERTED)
def test_code_of_1_x(tmp_path: Path, before: str, body: str, expected: str) -> None:
    """What is used as started is awaited where it is made, and nothing else is."""
    found, project = convert_route(tmp_path, body, before)
    assert (found, project.entries) == (expected, [])


@pytest.mark.parametrize("starts", ["def", "async def"])
@pytest.mark.parametrize("session", ["Db", "Session"])
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("c = session.connection()\n    c.scalar(1)", "c = await session.connection()\n    await c.scalar(1)"),
        ("session.connection().scalar(1)", "await (await session.connection()).scalar(1)"),
        (
            "c = session.connection().execution_options(a=1)\n    with c.begin_nested():\n        c.scalar(1)",
            (
                "c = await (await session.connection()).execution_options(a=1)\n"
                "    async with c.begin_nested():\n        await c.scalar(1)"
            ),
        ),
    ],
)
def test_the_connection_of_a_session(tmp_path: Path, body: str, expected: str, session: str, starts: str) -> None:
    """What is called on it is awaited, whatever says that the session is one, and in a coroutine function too."""
    route = f"@router.get('/')\n{starts} f(session: {session}):\n    session.flush()\n    {body}\n"
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{OF_1}{route}"})
    assert project.files["src/app/m.py"].endswith(f"    await session.flush()\n    {expected}\n")
    assert project.entries == []


HOLDS = {
    "dictionary": "x = {{'n': {}, 'w': fetch()}}",
    "list": "x = [{}, fetch()]",
    "tuple": "x = ({}, fetch())",
    "pairs": "x = [[{}, fetch()]]",
    "defaultdict": "x = defaultdict(list)\n    x['n'].append({})\n    x['w'].append(fetch())",
    "variable": "x = asyncio.create_task(fetch())\n    await x\n    x = {}",
    "same key": "x = {{'n': fetch()}}\n    print(await x['n'])\n    x['n'] = {}",
}
"""How a result comes to be beside a coroutine."""
ONE_OF = {
    "dictionary": [
        "x['w'] = await x['w']",
        "x['w'], y = await asyncio.gather(x['w'], fetch())",
        "print(await x.get('w'))",
        "x['w'] = await x.pop('w')",
        "x['w'] = await asyncio.wait_for(x['w'], 3)",
        "job = x['w']\n    x['w'] = await job",
        "x['w'] = asyncio.create_task(x['w'])\n    await x['w']",
        "if inspect.isawaitable(x['w']):\n        x['w'] = await x['w']",
        # a loop that leaves some out
        "for k in x:\n        if k != 'n':\n            x[k] = await x[k]",
        "for k, v in x.items():\n        if k == 'n':\n            continue\n        x[k] = await v",
        "print([await v if k == 'w' else v for k, v in x.items()])",
    ],
    "list": [
        "x[1] = await x[1]",
        "x[-1] = await x[-1]",
        "print(await x.pop())",
        "x[1:] = await asyncio.gather(*x[1:])",
        "for j in x[1:]:\n        print(await j)",
        "x[1], y = await asyncio.gather(x[1], fetch())",
        "n, w = x\n    print(await w)",
    ],
    "tuple": [
        "print(await x[1])",
        "print(await x[-1])",
        "print(await asyncio.gather(*x[1:]))",
        "for j in x[1:]:\n        print(await j)",
        "print(await asyncio.gather(x[1], fetch()))",
        "n, w = x\n    print(await w)",
        "n, *w = x\n    print(await asyncio.gather(*w))",
    ],
    "pairs": [
        "for n, w in x:\n        print(await w)",
        "x[0][1] = await x[0][1]",
        "[[n, w]] = x\n    print(await w)",
    ],
    "defaultdict": [
        "x['w'] = await asyncio.gather(*x['w'])",
        "x['w'][0] = await x['w'][0]",
        "for j in x['w']:\n        print(await j)",
        "x['w'] = [await j for j in x['w']]",
        "print(await asyncio.gather(*x.pop('w')))",
    ],
    "variable": ["print(1)", "y = x"],
    "same key": ["print(1)"],
}
"""How code awaits the coroutine, and nothing else of what is beside it."""
ITEMS = dict.fromkeys(HOLDS, "x[0]") | {
    "dictionary": "x['n']",
    "same key": "x['n']",
    "pairs": "x[0][0]",
    "variable": "x",
}
ITEMS["defaultdict"] = "x['n'][0]"
USES = [
    *("return x", "made(x)", "return {}", "made({})", "return show({})", "return 1 if {} > 9 else 2", "return int({})"),
    *("if {}:\n        return 1", "return f'{{{}}}'", "return {} in made"),
]
"""What code does with the result, which is ``{}``, or with all that is beside it."""
RESULTS = ["session.get(made, 1)", "crud_users.get(1)", "load(session)"]
WITH_RESULT = "@router.get('/{0}')\nasync def f{0}(session: {{1}}):\n    {1}\n    {2}\n    {3}\n"


@pytest.mark.parametrize(("holds", "one"), [(holds, one) for holds, ways in ONE_OF.items() for one in ways])
def test_a_result_beside_a_coroutine(tmp_path: Path, holds: str, one: str) -> None:
    """
    What code awaits is the other one, so the result is awaited where it is made.

    That is right code of 2.0, which a second run does not change, and has no entry.
    """
    code = "async def fetch():\n    return 1\ndef show(n):\n    print(n)\n"
    code += "{0}def load(s: {1}):\n    return {2}s.scalar(1)\n@router.get('/')\nasync def f(s: {1}):\n    {2}load(s)\n"
    for number, use in enumerate(USES):
        held = HOLDS[holds].format("{2}" + RESULTS[(number + len(one)) % len(RESULTS)])
        parts = [part.replace("{", "{{").replace("}", "}}") for part in (held, one, use.format(ITEMS[holds]))]
        code += WITH_RESULT.format(number, parts[0].replace("{{2}}", "{2}"), *parts[1:])
    before, after = code.format("", "Session", ""), code.format("async ", "AsyncSession", "await ")
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + before})
    assert project.files["src/app/m.py"].partition("async def fetch")[2] == after.partition("async def fetch")[2]
    assert project.entries == []


NAMED = [
    ("t = {}session.begin_nested()\n    do = [t.rollback]\n    do[0]()", "CV022", "Transaction.rollback"),
    (
        "t = {}session.begin()\n    with ExitStack() as stack:\n        stack.callback(t.rollback)",
        "CV011",
        "Transaction.rollback",
    ),
    ("c = {}engine.connect()\n    made.later(c.close)", "CV011", "`AsyncConnection.close`"),
    ("ts = [{}session.begin()]\n    made(ts[0].rollback)", "CV011", "Transaction.rollback"),
]


@pytest.mark.parametrize(("body", "code", "message"), NAMED)
def test_a_method_that_is_named(tmp_path: Path, body: str, code: str, message: str) -> None:
    """What it belongs to is awaited where it is made, and the method has an entry where it is named."""
    found, project = convert_route(tmp_path, body.format(""))
    [entry] = project.entries
    assert (found, entry.code) == (body.format("await "), code)
    assert message in entry.message


KEEPS = (
    "class Unit:\n    def __init__(self, s: Session):\n        self.s = s\n    def go(self):\n"
    "        self.t = self.s.begin()\n        self.s.flush()\n    def end(self):\n        self.t.commit()\n"
)


def test_a_transaction_in_an_attribute(tmp_path: Path) -> None:
    """It is followed through the objects of its class: here it is begun by one method and ended by another."""
    body, project = convert_route(tmp_path, "u = Unit(session)\n    u.go()\n    u.end()", KEEPS)
    assert (body, project.entries) == ("u = Unit(session)\n    await u.go()\n    await u.end()", [])
    assert "self.t = await self.s.begin()\n" in project.files["src/app/m.py"]
    assert "await self.t.commit()\n" in project.files["src/app/m.py"]


def test_a_transaction_that_no_type_shows(tmp_path: Path) -> None:
    """Its way from where it is made shows what ends it, and nothing in the code there does: the end is an entry."""
    unit = KEEPS.replace("self.t = self.s.begin()", "self.ts.append(self.s.begin())")
    unit = unit.replace("self.t.commit()", "self.ts.pop().commit()").replace(
        "self.s = s\n", "self.s, self.ts = s, []\n"
    )
    unit = unit.replace("self.s, self.ts = s, []\n", "self.s = s\n        self.ts = []\n")
    _, project = convert_route(tmp_path, "u = Unit(session)\n    u.go()\n    u.end()", unit)
    [entry] = project.entries
    assert (entry.code, entry.message.partition(":")[0]) == ("CV022", "`app.m.Unit.end` uses `commit` without awaiting")
    assert "self.ts.append(await self.s.begin())\n" in project.files["src/app/m.py"]


CLOSE_C = ", and close it with `await c.close()`"
STARTED = [
    (
        "",
        "c = engine.connect()\n    c.scalar(1)\n    with c:\n        pass",
        "`c`",
        "leave the `with` out, and close the connection by hand with `await c.close()`",
    ),
    # what ``with`` closed is closed by hand, but not the connection that the session goes on with
    (
        "def conn_of(s: Session):\n    return s.connection()\n",
        "with conn_of(session) as c:\n        c.scalar(1)",
        "`conn_of(...)`",
        "write `c = await conn_of(session)`, without a `with`",
    ),
    ("", "c = session.connection()\n    c.scalar(1)\n    with c:\n        pass", "`c`", "leave the `with` out"),
    (
        OPENED_1,
        "with opened() as c:\n        c.scalar(1)\n    d = opened()\n    d.scalar(1)",
        "`opened(...)`",
        f"write `c = await opened()`, without a `with`{CLOSE_C}",
    ),
    (
        OPENED_1,
        "with opened():\n        pass\n    d = opened()\n    d.scalar(1)",
        "`opened(...)`",
        f"write `connection = await opened()`, without a `with`{CLOSE_C.replace('c.', 'connection.')}",
    ),
    (
        "",
        "c = session.connection()\n    with c.execution_options(a=1) as d:\n        d.scalar(1)",
        "`AsyncConnection.execution_options`",
        "write `d = await c.execution_options(a=1)`, without a `with`",
    ),
    (
        "",
        "b = engine.connect()\n    b.scalar(1)\n    with b.execution_options(a=1) as c:\n        c.scalar(1)",
        "`AsyncConnection.execution_options`",
        f"write `c = await b.execution_options(a=1)`, without a `with`{CLOSE_C}",
    ),
]


@pytest.mark.parametrize(("before", "body", "entered", "fix"), STARTED)
def test_a_connection_that_is_open_already(tmp_path: Path, before: str, body: str, entered: str, fix: str) -> None:
    """No ``with`` can enter it, which is one entry there, and its other uses are awaited."""
    found, project = convert_route(tmp_path, body, before)
    [entry] = project.entries
    assert (entry.code, entry.message.partition(":")[0]) == ("CV022", f"`app.m.f` enters {entered}")
    assert entry.fix == fix
    assert "await c.scalar(1)" in found or "await d.scalar(1)" in found
    assert "async with" not in found


OUT_OF_SIGHT = [
    ("", "made.conn = {}engine.connect()\n    return made.conn.scalar(1)", "`made.conn`"),
    ("", "made.conns['a'] = {}engine.connect()\n    return made.conns['a'].scalar(1)", "`made.conns['a']`"),
    ("", "made.conns.append({}engine.connect())\n    return made.conns[-1].scalar(1)", "`made.conns.append(...)`"),
    ("", "made.set({}engine.connect())\n    return made.get().scalar(1)", "`made.set(...)`"),
    ("", "return made(1, {}engine.connect())", "`made(...)`"),
]


@pytest.mark.parametrize(("before", "body", "place"), OUT_OF_SIGHT)
def test_a_connection_that_goes_out_of_sight(tmp_path: Path, before: str, body: str, place: str) -> None:
    """It is open by then, and nothing says that what is called there is one of its methods."""
    found, project = convert_route(tmp_path, body.format(""), before.format())
    [entry] = project.entries
    assert (found, entry.code) == (body.format("await "), "CV032")
    assert f"gives it to {place}" in entry.message


GIVEN_TO_CALLS = [
    ("t = session.begin()\n    made(t)", "session.begin()", "`made(...)`"),
    ("made.append(session.begin_nested())", "session.begin_nested()", "`made.append(...)`"),
    ("t = made(session.begin())\n    t.commit()", "session.begin()", "`made(...)`"),
]


@pytest.mark.parametrize(("body", "call", "place"), GIVEN_TO_CALLS)
def test_a_transaction_that_other_code_gets(tmp_path: Path, body: str, call: str, place: str) -> None:
    """In 1.x it has begun by then, which nothing says of the code that gets it: in 2.0 that may begin it itself."""
    found, project = convert_route(tmp_path, body)
    [entry] = project.entries
    assert (found, entry.code) == (body, "CV032")
    assert f"has `{call}`, an async context manager, and gives it to {place}" in entry.message
    assert "`transaction = await " in (entry.fix or "")


WORK = "@dataclass\nclass Work:\n    s: Session\n    t: object = None\n"


@pytest.mark.parametrize("given", ["session, {}", "session, t={}", "t={}, s=session"])
def test_a_transaction_in_a_dataclass(tmp_path: Path, given: str) -> None:
    """It is followed to the field, as to an attribute that a constructor sets."""
    given = f"w = Work({given})"
    body = f"{given.format('session.begin_nested()')}\n    w.t.rollback()"
    found, project = convert_route(tmp_path, body, WORK)
    assert found.startswith(given.format("await session.begin_nested()"))
    [entry] = project.entries
    assert (entry.code, "uses `rollback` without awaiting" in entry.message) == ("CV022", True)


OF_CLASS = (
    "class Repo:\n    @classmethod\n    def open(cls):\n        cls.conn = engine.connect()\n"
    "    @classmethod\n    def read(cls):\n        return cls.conn.scalar(1)\n"
)
LINKED = (
    "def linked():\n    yield engine.connect()\n@router.get('/c')\ndef g(c=Depends(linked)):\n    return c.scalar(1)\n"
)


@pytest.mark.parametrize(
    ("before", "body"),
    [
        (OF_CLASS, "Repo.open()\n    return Repo.read()"),
        (OF_CLASS.replace("    @classmethod\n", "").replace("cls", "self"), "r = Repo()\n    r.open()\n    r.read()"),
        (LINKED, "return 1"),
    ],
)
def test_a_connection_whose_uses_are_known(tmp_path: Path, before: str, body: str) -> None:
    """What is called on it is awaited wherever a type or its class shows it, so nothing is left to say."""
    before = f"from fastapi import Depends\n{before}def other(x):\n    return x.conn\n"
    _, project = convert_route(tmp_path, body, before)
    source = project.files["src/app/m.py"]
    assert "await engine.connect()" in source
    assert "return await " in source
    assert project.entries == []


@pytest.mark.parametrize(
    ("use", "codes"),
    [
        ("with x.linked() as c:\n        c.execute(1)", ["CV010"]),
        ("c = x.linked()\n    c.execute(1)\n    c.close()", ["CV010", "CV010"]),
        ("async with x.linked() as c:\n        await c.execute(1)", []),
    ],
)
def test_a_connection_of_a_method_that_is_called_by_its_name(tmp_path: Path, use: str, codes: list[str]) -> None:
    """Nothing says that the call leads to it, so it stays unopened, and what is called on it has the entries."""
    used = "@router.get('/used')\ndef used():\n    with engine.connect() as c:\n        c.scalar(1)\n"
    repo = "class Repo:\n    def linked(self):\n        return engine.connect()\n"
    source = f"{OF_1}{used}{repo}@router.get('/')\nasync def f(x):\n    {use}\n"
    project = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    assert "    def linked(self):\n        return engine.connect()\n" in project.files["src/app/m.py"]
    assert project.codes == codes


def test_a_method_that_python_calls_and_that_begins_a_transaction(tmp_path: Path) -> None:
    """Nothing can await it there: that is a record of the analysis, and no entry of the special rewrites."""
    unit = KEEPS.replace("def go(", "def __enter__(").replace("def end(self", "def __exit__(self, *_")
    _, project = convert_route(tmp_path, "with Unit(session):\n        pass", unit)
    assert "self.t = self.s.begin()\n" in project.files["src/app/m.py"]
    assert "CV032" not in project.codes


# -- code that puts something back where it is from ------------------------------------------------------------

SAME = (
    "def same(x):\n    return x\ndef ping(x):\n    return pong(x)\ndef pong(x):\n    return ping(x)\n"
    "class Own:\n    def __init__(self, a):\n        self.a = a\n"
)
PLACES = ["x", "o.a", "o.b.a", "made().a", "d['k']", "o.d['k']", "own.a", "own.d['k']"]
"""A variable, attributes of what nothing says the class of, items, and an attribute of an object of the project."""
AGAIN = [
    "{0} = {0}",
    "{0} = same({0})",
    "{0} = ping({0})",
    "{0} = {0} or same({0})",
    "{0} = [{0}][0]",
    "y = {0}\n    {0} = y",
    "for {0} in [{0}]:\n        made({0})",
    "for y in [{0}]:\n        y = same(y)\n        {0} = y",
    "for y in [{0}]:\n        for y in [y]:\n            {0} = y",
    "{0} = [{0} for {0} in [{0}]]",
    "while o:\n        {0} = same({0})",
]


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("again", AGAIN)
def test_what_is_put_back_where_it_is_from(tmp_path: Path, place: str, again: str) -> None:
    """What is done with it leads back to the same question, which has an end; it converts as without that."""
    if again.startswith("{0} = [{0} for {0}") and place != "x":
        again = "{0} = [y for y in [{0}]]"
    body = f"own, d = Own(1), {{}}\n    {place} = session.scalar(1)\n    {again.format(place)}"
    found, project = convert_route(tmp_path, body, SAME)
    assert found == body.replace("session.scalar(1)", "await session.scalar(1)")
    assert project.entries == []


FIXTURE = "import pytest\n@pytest.fixture\ndef opening(engine):\n    return engine.connect()\n"
ENTERS_IT = "async def test_a(opening):\n    async with opening as c:\n        await c.commit()\n"


def test_a_connection_of_a_fixture_that_every_test_enters(tmp_path: Path) -> None:
    """Right code of 2.0 comes back as it is: ``async with`` opens the connection."""
    source = f"{FIXTURE}{ENTERS_IT}"
    project = convert_files(tmp_path / "all", {"tests/test_m.py": source})
    assert (project.files["tests/test_m.py"], project.entries) == (source, [])
    # Another test uses it as code of 1.x does, for which it has to be open.
    source += "def test_b(opening):\n    opening.commit()\n"
    project = convert_files(tmp_path / "one", {"tests/test_m.py": source})
    assert "    return await engine.connect()\n" in project.files["tests/test_m.py"]
    assert project.codes == ["CV032"]


# -- calls that give something to await ------------------------------------------------------------------------

LATER = "async def later(n):\n    return n\n"
START = f"{LATER}def start(s: Session):\n    s.flush()\n    return {{}}\n"


@pytest.mark.parametrize(
    "gives", ["asyncio.create_task(later(1))", "asyncio.gather(later(1), later(2))", "asyncio.to_thread(print, 1)"]
)
def test_a_call_that_is_awaited_for_what_it_gives(tmp_path: Path, gives: str) -> None:
    """Once its function is a coroutine, the ``await`` gives the task and not its result."""
    source = f"{OF_1}{START.format(gives)}async def g(s: Session):\n    return await start(s)\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    [entry] = project.entries
    assert entry.code == "CV011"
    assert "`app.m.start` becomes a coroutine, and `app.m.g` awaits it already" in entry.message
    assert "return await start(s)" in project.files["src/app/m.py"]


@pytest.mark.parametrize("gives", ["later(1)", "later(1) if s else later(2)"])
def test_a_call_that_is_awaited_for_a_coroutine(tmp_path: Path, gives: str) -> None:
    """The function awaits it itself once it is one, so the result is the same."""
    source = f"{OF_1}{START.format(gives)}async def g(s: Session):\n    return await start(s)\n"
    assert convert_files(tmp_path, {"src/app/m.py": source}).entries == []


def test_a_call_that_async_with_enters(tmp_path: Path) -> None:
    """Its function becomes a coroutine, which gives the context manager only when it is awaited."""
    scope = "@asynccontextmanager\nasync def scope(s: Session):\n    yield s\n"
    give = "def give(s: Session):\n    s.flush()\n    return scope(s)\n"
    source = f"{OF_1}{scope}{give}async def g(s: Session):\n    async with give(s) as t:\n        t.flush()\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    assert "    async with await give(s) as t:\n        await t.flush()\n" in project.files["src/app/m.py"]
    assert project.entries == []


@pytest.mark.parametrize(
    "body",
    [
        "r = TABLE['a'](s)\n    if inspect.isawaitable(r):\n        r = await r\n    return r",
        "r = TABLE['a'](s)\n    return await r if asyncio.iscoroutine(r) else r",
    ],
)
def test_a_result_that_code_asks_about(tmp_path: Path, body: str) -> None:
    """A dispatcher that awaits what has to be awaited is right for the functions that become coroutines."""
    load = "def load(s):\n    return crud_users.get(entity_id=1, context=None)\nTABLE = {'a': load}\n"
    source = f"{OF_1}{load}async def g(s):\n    {body}\n"
    assert convert_files(tmp_path, {"src/app/m.py": source}).entries == []


BY_BOTH = [
    "with begun({}):\n        pass",
    "t = begun({})\n    t.commit()",
]


@pytest.mark.parametrize("body", BY_BOTH)
def test_a_transaction_that_code_of_both_sides_gets(tmp_path: Path, body: str) -> None:
    """The function that begins it gets a sync session and an async one: one entry names both callers."""
    script = f"def script():\n    s = Session(plain('x'))\n    {body.format('s')}\n"
    source = f"{BEGUN_1}{script}"
    _, project = convert_route(tmp_path, body.format("session"), source)
    [entry] = [entry for entry in project.entries if entry.severity == "edit"]
    assert entry.code == "CV020"
    assert "`app.m.begun` is reached from `app.m.f`, which is async, and from `app.m.script`" in entry.message


def test_a_connection_that_code_of_both_sides_gets(tmp_path: Path) -> None:
    """The engine is the same one for both, and the helper is right: only the sync caller is not."""
    script = "def script():\n    with opened() as c:\n        c.execute(1)\n"
    script += "    s = Session(plain('x'))\n    begun(s).commit()\n"
    _, project = convert_route(tmp_path, "with opened() as c:\n        c.scalar(1)", f"{OPENED_1}{BEGUN_1}{script}")
    assert [(entry.code, entry.message.split("`")[1]) for entry in project.entries if entry.severity == "edit"] == [
        ("CV022", "app.m.script")
    ]


FOLLOWED = """
def f(data):
    made(1)
    made(2).x
    a = made(3)
    print(a.x, a[0])
    b: str = made(4)
    for c in made(5):
        c += made(6)
    return made(7) if made(8) else a

async def g(data):
    a = b = made(11)
    print(b)
    d: str = made(12) or None
    await d
    data.x = made(13)
    e, h = made(14)
    if i := made(15):
        asyncio.create_task(i)
    data.append((made(16), {1: made(17)}))
    j = made(18)
    async def inner():
        await j
    return [made(19) for _ in data], inner
"""


def test_what_is_followed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What becomes of a value is asked where code keeps it or gives it away: each question reads whole functions."""
    asked, fates = set(), Held.fates

    def ask(held: Held, site: Site, **options: bool) -> frozenset[Fate]:
        asked.update(int(arg.value.value) for arg in site.node.args if isinstance(arg.value, libcst.Integer))
        return fates(held, site, **options)

    monkeypatch.setattr(Held, "fates", ask)
    convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{FOLLOWED}"})
    assert asked == {*range(11, 20)}
