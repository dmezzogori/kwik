"""Tests for the conversion of a module: awaits, functions, sessions and imports."""

from pathlib import Path

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert

from .conftest import convert_snippet
from .snippets import convert_files, convert_module

HEADER = (
    "from kwik.crud import crud_users\n"
    "from app.crud import crud_books\n"
    "from kwik.database import session_scope\n"
    "from sqlalchemy.orm import Session\n"
)
CASES = [
    (
        "def list_books(ctx):\n    return crud_books.get_multi(context=ctx)\n",
        "async def list_books(ctx):\n    return await crud_books.get_multi(context=ctx)\n",
    ),
    (
        "def f(ctx):\n    return ctx.session.execute(stmt).scalars().all()\n",
        "async def f(ctx):\n    return (await ctx.session.execute(stmt)).scalars().all()\n",
    ),
    (
        "def f(ctx):\n    return crud_users.get(entity_id=1, context=ctx).name\n",
        "async def f(ctx):\n    return (await crud_users.get(entity_id=1, context=ctx)).name\n",
    ),
    (
        "def f(ctx):\n    return not crud_users.has_roles(user=u, roles=r, context=ctx)\n",
        "async def f(ctx):\n    return not await crud_users.has_roles(user=u, roles=r, context=ctx)\n",
    ),
    (
        "def f(ctx):\n    return ctx.session.get(A, 1) or default\n",
        "async def f(ctx):\n    return (await ctx.session.get(A, 1)) or default\n",
    ),
    (
        'def f(ctx):\n    return f"{crud_users.get(entity_id=1, context=ctx)}"\n',
        'async def f(ctx):\n    return f"{(await crud_users.get(entity_id=1, context=ctx))}"\n',
    ),
    (
        "def f(ctx):\n    return crud_books.get_multi(context=ctx)[1][0]\n",
        "async def f(ctx):\n    return (await crud_books.get_multi(context=ctx))[1][0]\n",
    ),
    (
        (
            "def job(session: Session):\n    with session_scope(session=session, commit=True) as s:\n"
            "        s.add(x)\n        s.flush()\n"
        ),
        (
            "async def job(session: AsyncSession):\n"
            "    async with async_session_scope(session=session, commit=True) as s:\n"
            "        s.add(x)\n        await s.flush()\n"
        ),
    ),
]


@pytest.mark.parametrize(("body", "expected_body"), CASES)
def test_rewrite(body: str, expected_body: str) -> None:
    """Coroutines are awaited, with parentheses where the operators around need them, in an ``async def``."""
    assert convert_snippet(HEADER, body).body == expected_body


@pytest.mark.parametrize(("body", "expected_body"), CASES)
def test_idempotent(body: str, expected_body: str) -> None:  # noqa: ARG001
    """Converted code stays as it is."""
    assert convert_snippet(HEADER, expected_body).body == expected_body


def test_imports_updated() -> None:
    """The names that the new code uses are imported."""
    result = convert_snippet(HEADER, CASES[-1][0])
    assert "async_session_scope" in result.header
    assert "AsyncSession" in result.header


def test_missing_added_param_reported() -> None:
    """A call that lacks a parameter of 2.0 is reported."""
    result = convert_snippet(
        HEADER, "def f(ctx, u, p):\n    return crud_users.has_permissions(user=u, permissions=p)\n"
    )
    assert "CV023" in result.codes


def test_pure_dependency_becomes_async_with_info(convert_basic: Path) -> None:
    """A dependency that only computes runs in the event loop."""
    result = convert(convert_basic, Config.load(convert_basic), Manifest.load())
    path = convert_basic / "src/app/deps.py"
    assert "async def page(skip: int = 0):" in result.sources[path]
    assert [entry.code for entry in result.entries if entry.path == path] == ["CV001"]


def test_dependency_reaching_sync_redis_stays_sync(convert_basic: Path) -> None:
    """A dependency that blocks stays in the thread pool, where it does no harm."""
    result = convert(convert_basic, Config.load(convert_basic), Manifest.load())
    assert "\ndef quota(request):" in result.sources[convert_basic / "src/app/deps.py"]
    assert [entry.code for entry in result.entries] == ["CV001"]


USERS = "from kwik.crud import crud_users\n"
GET = "crud_users.get(entity_id=1, context=ctx)"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("return({get})", "return(await {get})"),
        ("return not({get})", "return not(await {get})"),
        ("return 1 if({get})else 2", "return 1 if(await {get})else 2"),
        ("return(({get}))", "return((await {get}))"),
        ("return(ctx).session.scalar(1)", "return(await (ctx).session.scalar(1))"),
        ("return ctx and(ctx).session.scalar(1)", "return ctx and(await (ctx).session.scalar(1))"),
        ("return 1 if x else(ctx).session.scalar(1)", "return 1 if x else(await (ctx).session.scalar(1))"),
        ("return {get} + 1", "return (await {get}) + 1"),
        ("return 2 ** {get}", "return 2 ** (await {get})"),
        ("return 1 < {get} < 3", "return 1 < (await {get}) < 3"),
        ("return x and {get}", "return x and (await {get})"),
        ("return x in {get}", "return x in (await {get})"),
        ("return -{get}", "return -await {get}"),
        ("return {get}(1)", "return (await {get})(1)"),
        ("return {get}[0]", "return (await {get})[0]"),
        ("return x[{get}]", "return x[await {get}]"),
        ("return x[{get}:{get}]", "return x[await {get}:await {get}]"),
        ("return f'{{{get}!r:>{{{get}}}}}'", "return f'{{(await {get})!r:>{{(await {get})}}}}'"),
        ("return f'{{{get}.name}}'", "return f'{{(await {get}).name}}'"),
        ("print(*{get}, **{get})", "print(*await {get}, **await {get})"),
        ("print({get}, sep={get})", "print(await {get}, sep=await {get})"),
        ("return [*{get}], {{**{get}}}", "return [*await {get}], {{**await {get}}}"),
        ("return [x for x in {get}]", "return [x for x in await {get}]"),
        ("return sum(x for x in {get})", "return sum(x for x in await {get})"),
        ("return [{get} for _ in x if {get}]", "return [await {get} for _ in x if await {get}]"),
        ("return {get} if {get} else {get}", "return await {get} if await {get} else await {get}"),
        ("return (y := {get})", "return (y := await {get})"),
        ("return {get}, 1", "return await {get}, 1"),
        ("yield {get}", "yield await {get}"),
        ("x[{get}] = y = {get}", "x[await {get}] = y = await {get}"),
        ("x += {get}", "x += await {get}"),
        ("assert {get}, {get}", "assert await {get}, await {get}"),
        ("raise {get} from {get}", "raise await {get} from await {get}"),
        ("return (\n        {get}\n        .name\n    )", "return (\n        (await {get})\n        .name\n    )"),
        # a word right after the call
        ("return {get}if x else 1", "return (await {get})if x else 1"),
        ("return 1 if {get}else 2", "return 1 if (await {get})else 2"),
        ("return [{get}for _ in x]", "return [(await {get})for _ in x]"),
        ("return [y for y in {get}if y]", "return [y for y in (await {get})if y]"),
        ("return [z for y in {get}for z in y]", "return [z for y in (await {get})for z in y]"),
        ("return -{get}if x else 1", "return -(await {get})if x else 1"),
        ("with {get}as y:\n        pass", "with (await {get})as y:\n        pass"),
        ("raise {get}from x", "raise (await {get})from x"),
        ("return({get})if x else 1", "return(await {get})if x else 1"),
    ],
)
def test_where_an_await_stands(tmp_path: Path, line: str, expected: str) -> None:
    """The ``await`` takes the call alone, and Python can read the line."""
    route = "from fastapi import Depends\ndef used(x=Depends(f)): ...\n" if line.startswith("yield") else ""
    source = f"{USERS}def f(ctx, x=0):\n    {line.format(get=GET)}\n{route}"
    changed = f"{USERS}async def f(ctx, x=0):\n    {expected.format(get=GET)}\n{route}"
    assert convert_module(tmp_path, source) == changed
    compile(changed, "m", "exec")


def test_a_call_of_two_coroutines(tmp_path: Path) -> None:
    """The argument of a coroutine is awaited before it."""
    source = f"{USERS}def g(ctx, x):\n    return {GET}\ndef f(ctx):\n    return g(ctx, g(ctx, 1))\n"
    assert convert_module(tmp_path, source).endswith("async def f(ctx):\n    return await g(ctx, await g(ctx, 1))\n")


FUNCTIONS = [
    # one line, a method, a nested function, comments, blank lines and decorators
    ("def f(ctx): return {get}\n", "async def f(ctx): return await {get}\n"),
    ("def f(ctx): x = {get}; return x\n", "async def f(ctx): x = await {get}; return x\n"),
    (
        (
            "class A:\n    # first\n\n    @staticmethod  # why\n    # more\n    def f(ctx):  # note\n"
            '        """Doc."""\n\n        # here\n        return {get}  # end\n'
        ),
        (
            "class A:\n    # first\n\n    @staticmethod  # why\n    # more\n    async def f(ctx):  # note\n"
            '        """Doc."""\n\n        # here\n        return await {get}  # end\n'
        ),
    ),
    (
        "def f(ctx):\n    def g():\n        return {get}\n    def h(): ...\n    return g()\n",
        "async def f(ctx):\n    async def g():\n        return await {get}\n    def h(): ...\n    return await g()\n",
    ),
    ("def  f ( ctx ) :\n  return {get}\n", "async def  f ( ctx ) :\n  return await {get}\n"),
    # every definition of a name, stubs of ``overload`` too
    (
        (
            "from typing import overload\n@overload\n"
            "def f(ctx: int) -> int: ...\n@overload\ndef f(ctx: str) -> str: ...\n"
            "def f(ctx):\n    return {get}\ndef g(ctx):\n    return f(ctx)\n"
        ),
        (
            "from typing import overload\n@overload\nasync def f(ctx: int) -> int: ...\n"
            "@overload\nasync def f(ctx: str) -> str: ...\n"
            "async def f(ctx):\n    return await {get}\nasync def g(ctx):\n    return await f(ctx)\n"
        ),
    ),
    (
        "if ctx:\n    def f(ctx):\n        return {get}\nelse:\n    def f(ctx):\n        return 0\n",
        "if ctx:\n    async def f(ctx):\n        return await {get}\nelse:\n    async def f(ctx):\n        return 0\n",
    ),
]


@pytest.mark.parametrize(("body", "expected"), FUNCTIONS)
def test_functions(tmp_path: Path, body: str, expected: str) -> None:
    """Each definition of a converted function is ``async def``, with everything around it as it was."""
    changed = convert_module(tmp_path, f"{USERS}{body.format(get=GET)}")
    assert changed == f"{USERS}{expected.format(get=GET)}"


WITHS = [
    # one async item among sync ones: each run of items of one kind has its own ``with``, in their order
    (
        "with lock() as a, session_scope(session=db) as b:\n        b.scalar(a)",
        "with lock() as a:\n        async with async_session_scope(session=db) as b:\n            await b.scalar(a)",
    ),
    (
        (
            "with session_scope(session=db) as b, lock(b) as a, lock(a), b.begin():  # note\n"
            "        # first\n        b.scalar(a)"
        ),
        (
            "async with async_session_scope(session=db) as b:\n        with lock(b) as a, lock(a):\n"
            "            async with b.begin():  # note\n                # first\n                await b.scalar(a)"
        ),
    ),
    (
        "with session_scope(session=db) as b, b.begin():\n        b.scalar(1)",
        "async with async_session_scope(session=db) as b, b.begin():\n        await b.scalar(1)",
    ),
    (
        "with (lock() as a, session_scope(session=db) as b): b.scalar(a)",
        "with (lock() as a):\n        async with (async_session_scope(session=db) as b): await b.scalar(a)",
    ),
    (
        (
            "with (\n        lock() as a,  # sync\n"
            "        session_scope(session=db) as b,  # async\n    ):\n        b.scalar(a)"
        ),
        (
            "with (\n        lock() as a,  # sync\n    ):\n"
            "        async with (\n            async_session_scope(session=db) as b,  # async\n        ):\n"
            "            await b.scalar(a)"
        ),
    ),
    (
        "with (  # both\n        lock() as a, session_scope(session=db) as b\n    ):\n        b.scalar(a)",
        (
            "with (  # both\n        lock() as a):\n        async with (\n"
            "            async_session_scope(session=db) as b\n        ):\n            await b.scalar(a)"
        ),
    ),
    (
        (
            "with (  # all\n        # the file\n        lock() as a,  # sync\n        # the session\n"
            "        session_scope(session=db) as b,  # async\n        # the last\n        lock(b),\n"
            "        # end\n    ):\n"
            "        b.scalar(a)"
        ),
        (
            "with (  # all\n        # the file\n        lock() as a,  # sync\n    ):\n        async with (\n"
            "            # the session\n            async_session_scope(session=db) as b,  # async\n        ):\n"
            "            with (\n                # the last\n                lock(b),\n"
            "                # end\n            ):\n"
            "                await b.scalar(a)"
        ),
    ),
    (
        "with (lock() as a,\n        # the session\n        session_scope(session=db) as b):\n        b.scalar(a)",
        (
            "with (lock() as a):\n        async with (\n            # the session\n"
            "            async_session_scope(session=db) as b):\n            await b.scalar(a)"
        ),
    ),
    (
        "with (lock() as a,  # sync\n          session_scope(session=db) as b):  # async\n        b.scalar(a)",
        (
            "with (lock() as a,  # sync\n          ):\n        async with (async_session_scope(session=db) as b):"
            "  # async\n            await b.scalar(a)"
        ),
    ),
    # what is entered is a session that a coroutine gives
    ("with opened(db) as b:\n        b.scalar(1)", "async with await opened(db) as b:\n        await b.scalar(1)"),
    ("with opened(db)as b:\n        b.scalar(1)", "async with (await opened(db))as b:\n        await b.scalar(1)"),
    ("with lock(db.scalar(1)):\n        pass", "with lock(await db.scalar(1)):\n        pass"),
    # the context manager of the tests is an async one under the same name
    (
        "with rolled_back_session(engine) as b:\n        b.scalar(1)",
        "async with rolled_back_session(engine) as b:\n        await b.scalar(1)",
    ),
    (
        "with old.connect().execution_options(x=1) as c:\n        db.scalar(c.scalar(1))",
        "with old.connect().execution_options(x=1) as c:\n        await db.scalar(c.scalar(1))",
    ),
    # a connection cannot be entered once it is open, as it is when it gets options: the engine takes them
    (
        "with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as c:\n        c.scalar(1)",
        "async with engine.execution_options(isolation_level='AUTOCOMMIT').connect() as c:\n        await c.scalar(1)",
    ),
    # a session factory opens a session with its transaction
    ("with factory.begin() as b:\n        b.scalar(1)", "async with factory.begin() as b:\n        await b.scalar(1)"),
    (
        "with maker.begin() as b:\n        db.scalar(b.scalar(1))",
        "with maker.begin() as b:\n        await db.scalar(b.scalar(1))",
    ),
    (
        (
            "with engine.connect().execution_options(  # each on its own\n"
            "        isolation_level='AUTOCOMMIT',\n    ) as c:\n        c.scalar(1)"
        ),
        (
            "async with engine.execution_options(  # each on its own\n"
            "        isolation_level='AUTOCOMMIT',\n    ).connect() as c:\n        await c.scalar(1)"
        ),
    ),
]


@pytest.mark.parametrize(("block", "expected"), WITHS)
def test_with(tmp_path: Path, block: str, expected: str) -> None:
    """A ``with`` of async items is ``async with``; one of both kinds is split, so that each item sees the others."""
    header = (
        "from kwik.database import create_engine, create_session_factory, session_scope\n"
        "from kwik.testing.fixtures import rolled_back_session\nfrom sqlalchemy.orm import Session, sessionmaker\n"
        "from sqlalchemy import create_engine as plain\nfrom vendor import lock\n"
        "engine = create_engine(1)\nold = plain('x')\nfactory = create_session_factory(engine)\n"
        "maker = sessionmaker(old)\n"
        "def opened(db: Session) -> Session:\n    db.scalar(1)\n    return db\n"
    )
    changed = convert_module(tmp_path, f"{header}def f(db: Session):\n    {block}\n")
    assert changed.partition("async def f(db: AsyncSession):\n    ")[2] == f"{expected}\n"
    compile(changed, "m", "exec")


OFFLOADS = [
    ("await anyio.to_thread.run_sync(partial(load, ctx, 1))", "await load(ctx, 1)"),
    ("await asyncio.to_thread(load, ctx)", "await load(ctx)"),
    ("await run_in_threadpool(load, ctx, x=1)", "await load(ctx, x=1)"),
    ("await run_in_threadpool(func=load, ctx=ctx)", "await load(ctx=ctx)"),
    ("await run_in_threadpool(ctx=ctx, func=load)", "await load(ctx=ctx)"),
    ("await anyio.to_thread.run_sync(load, ctx, limiter=LIMIT, cancellable=True)", "await load(ctx)"),
    ("await asyncio.to_thread(partial(load, ctx, x=1), 2)", "await load(ctx, 2, x=1)"),
    ("await asyncio.to_thread(partial(load, x=1, y=2), ctx, y=3, **more)", "await load(ctx, x=1, y=3, **more)"),
    ("await asyncio.to_thread(partial(load, *more), ctx)", "await load(*more, ctx)"),
    ("(await asyncio.to_thread(load, ctx)).name", "(await load(ctx)).name"),
    ("await asyncio.gather(asyncio.to_thread(load, ctx), load2(ctx))", "await asyncio.gather(load(ctx), load2(ctx))"),
    ("await asyncio.to_thread(m.load, ctx)", "await m.load(ctx)"),
    (
        "await asyncio.to_thread(\n        load,  # slow\n        ctx,\n        x=[1,  # one\n           2],\n    )",
        "await load(ctx, x=[1,  # one\n           2])",
    ),
    # a coroutine of kwik, and a method of an async session
    ("await run_in_threadpool(crud_users.get, entity_id=1, context=ctx)", f"await {GET}"),
    (
        "await anyio.to_thread.run_sync(partial(crud_users.get, entity_id=1, context=ctx), limiter=LIMIT)",
        f"await {GET}",
    ),
    (
        "await asyncio.gather(asyncio.to_thread(crud_users.get, entity_id=1, context=ctx))",
        f"await asyncio.gather({GET})",
    ),
    ("await asyncio.to_thread(ctx.session.commit)", "await ctx.session.commit()"),
    ("await run_in_threadpool(partial(ctx.session.scalar, more), 1)", "await ctx.session.scalar(more, 1)"),
]


@pytest.mark.parametrize(("call", "expected"), OFFLOADS)
def test_offloads(tmp_path: Path, call: str, expected: str) -> None:
    """What ran in a thread is called where it stands, with the arguments of ``partial`` and those of the call."""
    header = (
        "import asyncio\nimport anyio\nfrom functools import partial\n"
        "from starlette.concurrency import run_in_threadpool\n"
        f"from app import m\nfrom vendor import LIMIT, more\n{USERS}"
        "print(asyncio, anyio, partial, run_in_threadpool, LIMIT)\n"
        f"def load(ctx, *args, **kwargs):\n    return {GET}\ndef load2(ctx):\n    return 1\n"
    )
    changed = convert_module(tmp_path, f"{header}async def f(ctx):\n    y = {call}\n    return y\n")
    comment = "# slow\n    " if "# slow" in call else ""
    assert changed.partition("async def f(ctx):\n    ")[2] == f"{comment}y = {expected}\n    return y\n"
    compile(changed, "m", "exec")


OFFLOADED_SESSIONS = [
    # what the thread uses says that the session, and what makes it, have to be async
    (
        "s = create_session(engine)\n    await asyncio.to_thread(s.commit)",
        "s = create_async_session(engine)\n    await s.commit()",
    ),
    (
        "s = create_session(engine)\n    await asyncio.to_thread(crud_users.get, context=Context(session=s))",
        "s = create_async_session(engine)\n    await crud_users.get(context=Context(session=s))",
    ),
    # a sync one is used in the thread as before, and so is a method that is not awaited
    ("await asyncio.to_thread(old.commit)", None),
    ("await asyncio.to_thread(ctx.session.add, 1)", None),
    ("await asyncio.to_thread(ctx.session.begin)", None),
    ("await asyncio.to_thread(get_password_hash, 'x')", None),
    ("await asyncio.to_thread(partial(partial(old.scalar, 1), 2))", None),
]


@pytest.mark.parametrize(("body", "expected"), OFFLOADED_SESSIONS)
def test_offloaded_sessions(tmp_path: Path, body: str, expected: str | None) -> None:
    """A session that a thread used is async when what makes it is; one that stays sync stays in the thread."""
    header = (
        "import asyncio\nfrom functools import partial\nfrom kwik.crud import Context, crud_users\n"
        "from kwik.database import create_session\nfrom kwik.security import get_password_hash\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy.orm import Session\nold = Session(create_engine('x'))\n"
    )
    changed = convert_module(tmp_path, f"{header}async def f(ctx, engine):\n    {body}\n")
    assert changed.partition("async def f(ctx, engine):\n    ")[2] == f"{expected or body}\n"


USES_ENGINE = "def used():\n    with engine.connect() as c:\n        c.scalar(1)\n"
IN_THREADS = "await asyncio.to_thread(c.scalar, 1)\n    await asyncio.to_thread(c.commit)"
IN_EXECUTORS = [
    # nothing shows what these give back
    ("await loop.run_in_executor(None, engine.connect)", "engine"),
    ("await loop.run_in_executor(None, ctx.session.commit)", "session"),
    ("await loop.run_in_executor(None, partial(ctx.session.scalar, 1))", "session"),
    ("pool.submit(ctx.session.scalar, 1)", "session"),
    ("await loop.run_in_executor(None, partial(crud_users.get, entity_id=1, context=ctx))", "session"),
]
CONNECTION_HEADER = (
    "import asyncio\nfrom functools import partial\nfrom kwik.database import create_engine\n"
    f"from vendor import loop, made, pool\n{USERS}engine = create_engine(1)\n"
)
WRITES = "def write(c):\n    c.scalar(1)\n"


@pytest.mark.parametrize(("body", "of"), IN_EXECUTORS)
def test_a_thread_that_is_left(tmp_path: Path, body: str, of: str) -> None:
    """The engine that only a thread uses stays sync, and an async one, like a session, has the one entry there."""
    header = f"{CONNECTION_HEADER}{WRITES if 'write' in body else ''}"
    function = f"async def f(ctx):\n    {body}\n"
    alone = convert_files(tmp_path / "alone", {"src/app/m.py": f"{header}{function}"})
    assert alone.files["src/app/m.py"] == f"{header}{function}"
    assert alone.codes == ([] if of == "engine" else ["CV022"])
    shared = convert_files(tmp_path / "shared", {"src/app/m.py": f"{header}{USES_ENGINE}{function}"})
    assert shared.files["src/app/m.py"].endswith(f"        await c.scalar(1)\n{function}")
    assert [entry.message.partition(": ")[2] for entry in shared.entries] == [
        "it runs in a thread, where nothing awaits it"
    ]


GIVES_CONNECTION = [
    # what the connection does later is awaited too, also in a thread; what a helper does with it has its own entry
    (f"c = await asyncio.to_thread(engine.connect)\n    {IN_THREADS}", "await c.scalar(1)\n    await c.commit()", []),
    ("c = await asyncio.to_thread(partial(engine.connect))\n    c.scalar(1)", "await c.scalar(1)", []),
    ("c = await asyncio.to_thread(engine.connect)\n    write(c)", "write(c)", ["CV022"]),
]


@pytest.mark.parametrize(("body", "uses", "codes"), GIVES_CONNECTION)
def test_a_thread_that_gives_a_connection(tmp_path: Path, body: str, uses: str, codes: list[str]) -> None:
    """The coroutine takes its place when the engine is async, and what the thread gave has the same type."""
    source = f"{CONNECTION_HEADER}{WRITES if 'write' in body else ''}{USES_ENGINE}async def f(ctx):\n    {body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    expected = f"async def f(ctx):\n    c = await engine.connect()\n    {uses}\n"
    assert project.files["src/app/m.py"].endswith(expected)
    assert project.codes == codes


@pytest.mark.parametrize(
    "body",
    [
        "c = await asyncio.to_thread(engine.connect)\n    made(c)",
        "job = asyncio.to_thread(engine.connect)\n    c = await job\n    c.scalar(1)",
        "c, d = await asyncio.gather(asyncio.to_thread(engine.connect), made())\n    c.scalar(1)",
    ],
)
def test_an_engine_that_only_a_thread_uses(tmp_path: Path, body: str) -> None:
    """It works as before, where nothing shows what is done with its connection."""
    source = f"{CONNECTION_HEADER}async def f(ctx):\n    {body}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    assert (project.files["src/app/m.py"], project.entries) == (source, [])


@pytest.mark.parametrize(
    "body",
    [
        # what the entries ask for
        "c = await engine.connect()\n    await c.scalar(1)\n    await c.commit()\n    await c.close()",
        "job = asyncio.create_task(engine.connect())\n    c = await job\n    await c.close()",
        "c = await session.connection()\n    await c.scalar(1)\n    await session.commit()",
        "d = await (await session.connection()).execution_options(x=1)\n    await d.scalar(1)",
        # sync objects next to the async ones
        f"c = await asyncio.to_thread(old.connect)\n    {IN_THREADS}",
        "c = await loop.run_in_executor(None, old.connect)\n    await loop.run_in_executor(None, c.scalar, 1)",
        "with old.connect() as c:\n        pool.submit(partial(c.scalar, 1))",
    ],
)
def test_threads_and_connections_of_kwik_2(tmp_path: Path, body: str) -> None:
    """They stay as they are."""
    source = (
        "import asyncio\nfrom functools import partial\nfrom kwik.database import create_async_engine\n"
        "from sqlalchemy import create_engine\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "from vendor import loop, pool\nengine = create_async_engine(1)\nold = create_engine('x')\n"
        f"async def f(session: AsyncSession):\n    {body}\n"
    )
    project = convert_files(tmp_path, {"src/app/m.py": source})
    assert (project.files["src/app/m.py"], project.codes) == (source, [])


def test_a_thread_that_gives_options_to_a_connection(tmp_path: Path) -> None:
    """It gives the connection back, which is awaited then like the one that the block has."""
    body = "with engine.connect() as c:\n        {}\n        {}d.scalar(1)"
    header = "import asyncio\nfrom kwik.database import create_engine\nengine = create_engine(1)\n"
    source = f"{header}async def f():\n    {body.format('d = await asyncio.to_thread(c.execution_options, x=1)', '')}\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    expected = body.format("d = await c.execution_options(x=1)", "await ")
    assert project.files["src/app/m.py"].endswith(f"async def f():\n    async {expected}\n")
    assert project.codes == []


def test_an_offload_in_code_that_stays_sync(tmp_path: Path) -> None:
    """In a module that is kept sync, nothing changes, and the coroutine that no thread can run is reported."""
    source = (
        f"import asyncio\nfrom sqlalchemy.orm import Session\n{USERS}"
        "def f(ctx):\n    return asyncio.to_thread(crud_users.get, entity_id=1, context=ctx)\n"
        "def g(session: Session):\n    return asyncio.to_thread(session.commit)\n"
        "async def h(ctx):\n    await asyncio.to_thread(crud_users.get, entity_id=1, context=ctx)\n"
    )
    files = {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.m"]\n', "src/app/m.py": source}
    project = convert_files(tmp_path, files)
    assert project.files["src/app/m.py"] == source
    assert project.codes == ["CV022", "CV022"]


ENTERED_LATER = [
    "c = engine.connect()\n    async with c:\n        await c.scalar(1)",
    "c = engine.connect()\n    async with (c if stack else engine.connect()) as d:\n        await d.scalar(1)",
    "c = await stack.enter_async_context(engine.connect())\n    await c.scalar(1)",
    "c = await engine.connect()\n    await c.close()",
]


@pytest.mark.parametrize("body", ENTERED_LATER)
def test_a_connection_that_is_entered_later(tmp_path: Path, body: str) -> None:
    """Code of 2.0 stays as it is: what ``async with`` enters must not be open already."""
    header = "from kwik.database import create_async_engine\nengine = create_async_engine(1)\n"
    source = f"{header}async def f(stack):\n    {body}\n"
    assert convert_module(tmp_path, source) == source


LOOPS = [
    ("asyncio.run(load(ctx))", "await load(ctx)"),
    ("asyncio.run(main=load(ctx), debug=True)", "await load(ctx)"),
    ("asyncio.run(load(ctx)).name", "(await load(ctx)).name"),
    ("asyncio.run((load(ctx)))", "await (load(ctx))"),
    ("asyncio.run(debug=True, main=load(ctx))", "await load(ctx)"),
    ("asyncio.run((load(ctx) if ctx else load(1)))", "await (load(ctx) if ctx else load(1))"),
    ("asyncio.run(load(ctx) if ctx else load(1))", "await (load(ctx) if ctx else load(1))"),
    ("asyncio.run(asyncio.gather(load(ctx), load(1)))", "await asyncio.gather(load(ctx), load(1))"),
    ("asyncio.run(\n        load(ctx),  # all\n    )", "await load(ctx)"),
    ("asyncio.run(load(ctx))if ctx else 1", "(await load(ctx))if ctx else 1"),
]


@pytest.mark.parametrize(("call", "expected"), LOOPS)
def test_loops(tmp_path: Path, call: str, expected: str) -> None:
    """A loop cannot be started in one that runs: the coroutine is awaited."""
    header = f"import asyncio\n{USERS}print(asyncio)\nasync def load(ctx):\n    return await {GET}\n"
    footer = "async def main(ctx):\n    return f(ctx)\n"
    changed = convert_module(tmp_path, f"{header}def f(ctx):\n    y = {call}\n    return y\n{footer}")
    comment = "# all\n    " if "# all" in call else ""
    assert changed.partition("async def f(ctx):\n    ")[2].startswith(f"{comment}y = {expected}\n    return y\n")


@pytest.mark.parametrize("given", ["*[load(ctx)]", "**{'main': load(ctx)}", "*ctx"])
def test_a_loop_whose_coroutine_is_not_in_sight(tmp_path: Path, given: str) -> None:
    """The call stays, with one entry, and the rest of the file is converted."""
    source = (
        f"import asyncio\n{USERS}async def load(ctx):\n    return await {GET}\n"
        f"def f(ctx):\n    {GET}\n    return asyncio.run({given})\n"
    )
    project = convert_files(tmp_path, {"src/app/m.py": source})
    changed = source.replace(f"def f(ctx):\n    {GET}", f"async def f(ctx):\n    await {GET}")
    assert project.files["src/app/m.py"] == changed
    assert [(entry.code, entry.line) for entry in project.entries] == [("CV022", len(source.splitlines()))]


HELD = [
    # what runs the coroutine is in sight
    ("y = schedule(notify(1))", "y = schedule(notify(1))", []),
    ("y = schedule(coro=give(ctx))", "y = schedule(coro=give(ctx))", []),
    ("job = notify(1)\n    y = schedule(job)", "job = notify(1)\n    y = schedule(job)", []),
    ("y = [schedule(job) for job in [notify(1)]]", "y = [schedule(job) for job in [notify(1)]]", []),
    ("job = give(ctx)\n    y = asyncio.run(job)", "job = give(ctx)\n    y = await job", []),
    # it goes out of sight
    ("y = made(notify(1))", "y = made(notify(1))", ["CV011"]),
    ("y = made(give(ctx))", "y = made(give(ctx))", ["CV011"]),
    ("y = Box()\n    y.coro = notify(1)", "y = Box()\n    y.coro = notify(1)", ["CV011"]),
    ("y = asyncio.run(made(notify(1)))", "y = await made(notify(1))", ["CV011"]),
    # the result is needed, there or for the coroutine
    ("y = str(notify(1)) + 'a'", "y = str(await notify(1)) + 'a'", []),
    ("y = schedule(notify(load(ctx)))", "y = schedule(notify(await load(ctx)))", []),
    ("y = made(notify(load(ctx)))", "y = made(notify(await load(ctx)))", ["CV011"]),
    ("y = schedule(asyncio.to_thread(load, ctx))", "y = schedule(load(ctx))", []),
    # a function that is a coroutine now gives what is still to be awaited
    ("y = schedule(start(ctx))", "y = schedule(await start(ctx))", []),
    ("y = asyncio.gather(start(ctx), give(ctx))", "y = asyncio.gather(await start(ctx), give(ctx))", []),
    ("y = asyncio.gather(*[start(ctx)])", "y = asyncio.gather(*[await start(ctx)])", []),
    ("job = start(ctx)\n    y = asyncio.run(job)", "job = await start(ctx)\n    y = await job", []),
    ("y = asyncio.run(start(ctx))", "y = await (await start(ctx))", []),
    (
        "y = asyncio.run(main=start(ctx) if ctx else give(ctx))",
        "y = await (await start(ctx) if ctx else give(ctx))",
        [],
    ),
]


@pytest.mark.parametrize(("body", "expected", "codes"), HELD)
def test_a_coroutine_that_is_not_awaited_where_it_is_made(
    tmp_path: Path, body: str, expected: str, codes: list[str]
) -> None:
    """No ``await`` stands before one that something else runs, or may run; the second is reported."""
    header = (
        f"import asyncio\nfrom vendor import made\n{USERS}print(asyncio)\n"
        "async def notify(n):\n    return n\ndef schedule(coro):\n    return asyncio.create_task(coro)\n"
        f"class Box:\n    coro = None\ndef load(ctx):\n    return {GET}\n"
        f"def start(ctx):\n    {GET}\n    return schedule(notify(1))\n"
        f"def give(ctx):\n    {GET}\n    return notify(1)\n"
    )
    source = f"{header}def f(ctx):\n    {GET}\n    {body}\n    return y\n"
    project = convert_files(tmp_path, {"src/app/m.py": source})
    changed = project.files["src/app/m.py"].partition("async def f(ctx):\n")[2]
    assert changed == f"    await {GET}\n    {expected}\n    return y\n"
    assert project.codes == codes


THREAD = "await asyncio.to_thread(load,  # {}\n                                ctx)"
COMMENTS = [
    # the header of a compound statement has them above it, and not in its body
    ("for y in {one}: print(y)", "# one\n    for y in await load(ctx): print(y)"),
    ("if {one}:\n        print(1)", "# one\n    if await load(ctx):\n        print(1)"),
    (
        "if ctx:\n        print(1)\n    elif {one}:\n        print(2)",
        "if ctx:\n        print(1)\n    # one\n    elif await load(ctx):\n        print(2)",
    ),
    (
        "while {one}:\n        # in\n        {two}",
        "# one\n    while await load(ctx):\n        # in\n        # two\n        await load(ctx)",
    ),
    ("async with make({one}) as y:\n        pass", "# one\n    async with make(await load(ctx)) as y:\n        pass"),
    (
        "match {one}:\n        case 1 if {two}:\n            pass",
        "# one\n    # two\n    match await load(ctx):\n        case 1 if await load(ctx):\n            pass",
    ),
    (
        "try:\n        {one}\n    finally:\n        {two}",
        "try:\n        # one\n        await load(ctx)\n    finally:\n        # two\n        await load(ctx)",
    ),
    (
        "if ctx: y = {one}\n    else: y = {two}",
        "# one\n    # two\n    if ctx: y = await load(ctx)\n    else: y = await load(ctx)",
    ),
    # decorators, defaults and bases, with what is above them already
    ("# deco\n    @make({one})\n    def g(): ...", "# deco\n    # one\n    @make(await load(ctx))\n    def g(): ..."),
    ("def g(y={one}):\n        return y", "# one\n    def g(y=await load(ctx)):\n        return y"),
    ("class A(make({one})):\n        y = 1", "# one\n    class A(make(await load(ctx))):\n        y = 1"),
    # the last statement of its block, and one call in another
    ("if ctx:\n        return {one}", "if ctx:\n        # one\n        return await load(ctx)"),
    ("y = await asyncio.to_thread(load, {one})", "# one\n    y = await load(await load(ctx))"),
    (
        "y = await asyncio.to_thread(load,  # two\n        {one})  # one",
        "# one\n    # two\n    y = await load(await load(ctx))  # one",
    ),
    (
        "y = await asyncio.to_thread(load,  # same\n        [1,  # same\n         2])",
        "# same\n    y = await load([1,  # same\n         2])",
    ),
]


@pytest.mark.parametrize(("code", "expected"), COMMENTS)
def test_the_comments_of_a_call_that_is_replaced(tmp_path: Path, code: str, expected: str) -> None:
    """They go above the statement that has the call, each once."""
    source = code.format(one=THREAD.format("one"), two=THREAD.format("two"))
    header = f"import asyncio\nfrom vendor import make\n{USERS}print(asyncio)\ndef load(ctx):\n    return {GET}\n"
    changed = convert_module(tmp_path, f"{header}async def f(ctx):\n    {source}\nclass B:\n    x = 1\n")
    assert changed.partition("async def f(ctx):\n    ")[2] == f"{expected}\nclass B:\n    x = 1\n"
    compile(changed, "m", "exec")


def test_the_comments_of_a_result_that_loses_an_argument(tmp_path: Path) -> None:
    """Each stays with its argument; that of the one that goes is above the function."""
    header = (
        "from collections.abc import Generator\nfrom fastapi import Depends\nfrom sqlalchemy.orm import Session\n"
        "from app.db import make\n"
    )
    source = (
        "# gives one\ndef g(s: Session) -> Generator[  # all\n    # the item\n    Session,  # one\n    None,  # sent\n"
        "    None,  # returned\n]:\n    yield s\n    s.close()\ndef h(s=Depends(g)): ...\n"
    )
    changed = convert_module(tmp_path, header + source, db="make = 1\n")
    assert changed.partition("import make\n")[2] == (
        "# gives one\n# returned\nasync def g(s: AsyncSession) -> AsyncGenerator[  # all\n    # the item\n"
        "    AsyncSession,  # one\n    None,  # sent\n]:\n    yield s\n    await s.close()\ndef h(s=Depends(g)): ...\n"
    )
