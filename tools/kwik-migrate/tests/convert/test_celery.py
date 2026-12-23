"""Tests for the tasks of Celery: an async body that the runner of the application runs, and what is reported."""

import ast
import re
import shutil
from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert.celery import split_tasks
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import ConvertResult, convert

from .conftest import FIXTURES, analyse_, check_invariants, project
from .snippets import Project, convert_files

PLAIN = '''async def _plain_body(user_id: int) -> str:
    async with runner.transaction(commit=True) as session:
        user = await crud_users.get(entity_id=user_id, context=Context(session=session, user=None))
        return user.name


@queue.task
def plain(user_id: int) -> str:
    """Return the name of a user."""
    return runner.run(_plain_body, user_id)
'''
PLAIN_FINALLY = '''async def _plain_finally_body(user_id: int) -> str:
    async with runner.transaction(commit=True) as session:
        user = await crud_users.get(entity_id=user_id, context=Context(session=session, user=None))
        return user.name


@queue.task
def plain_finally(user_id: int) -> str:
    """Return the name of a user, and close the connections."""
    return runner.run(_plain_finally_body, user_id)
'''


@pytest.fixture
def convert_celery(tmp_path: Path) -> Path:
    """Return a copy of the fixture project with a task for each way to use a database."""
    return Path(shutil.copytree(FIXTURES / "convert_celery", tmp_path / "convert_celery"))


def _converted(root: Path) -> ConvertResult:
    config = Config.load(root)
    return convert(root, config, Manifest.load(overlays=config.manifest_overlays))


def _function(source: str, start: str) -> str:
    """Return the functions of a module from the one that starts with ``start`` to the end of its task."""
    before, found, after = source.partition(start)
    assert found, before
    body, wrapper, *_ = after.split("\n\n\n")
    return f"{start}{body}\n\n\n{wrapper}\n"


@pytest.mark.parametrize("expected", [PLAIN, PLAIN_FINALLY])
def test_plain_tasks(convert_celery: Path, expected: str) -> None:
    """The engine, session and scope become a transaction of the runner, in a coroutine that the task runs."""
    source = _converted(convert_celery).sources[convert_celery / "src/app/tasks.py"]
    assert _function(source, expected.partition("(")[0]) == expected
    assert "from app.jobs.runner import runner\nfrom app.jobs.runner import make_settings\n" in source


def _by_task(root: Path, result: ConvertResult) -> dict[str, str]:
    """Return the code of each entry by the task that its line is in."""
    lines = (root / "src/app/tasks.py").read_text().splitlines()
    names = [line.partition("(")[0].removeprefix("def ") if line.startswith("def ") else "" for line in lines]
    return {next(filter(None, reversed(names[: entry.line]))): entry.code for entry in result.entries}


def test_the_numbers_of_a_file_with_tasks(convert_celery: Path) -> None:
    """A task that is split counts as a converted function, and only what is left of its body counts."""
    stats = _converted(convert_celery).stats[convert_celery / "src/app/tasks.py"]
    assert (stats.functions_converted, stats.awaits_inserted) == (len([PLAIN, PLAIN_FINALLY]),) * 2


def test_the_numbers_of_a_task_that_closes_on_one_line(tmp_path: Path) -> None:
    """What the runner does itself is no ``await`` of the task, wherever it stands."""
    source, expected = SHAPES["a finally on one line"]
    [stats] = _convert(tmp_path, f"@queue.task\ndef t(x):\n{source}").result.stats.values()
    assert stats.awaits_inserted == expected.count("await ")


def test_tasks_that_are_reported(convert_celery: Path) -> None:
    """Each task of another shape has one entry, and keeps its source; so does one that uses no database, without."""
    result = _converted(convert_celery)
    assert _by_task(convert_celery, result) == {"bound": "CV040", "already_async": "CV041", "weird": "CV042"}
    path = convert_celery / "src/app/tasks.py"
    before, after = path.read_text(), result.sources[path]
    for start in ("@queue.task(bind=True)\ndef bound(", "async def _notify("):
        assert after.partition(start)[2] == before.partition(start)[2] != ""


def test_without_a_runner(convert_celery: Path) -> None:
    """A task that would be split is reported when nothing says which runner is that of the application."""
    (convert_celery / "pyproject.toml").write_text("")
    result = _converted(convert_celery)
    others = {"bound": "CV040", "already_async": "CV041", "weird": "CV042"}
    assert _by_task(convert_celery, result) == {"plain": "CV043", "plain_finally": "CV043"} | others
    assert result.sources == {}


# -- one task --------------------------------------------------------------------------------------------------

HEADER = (
    "from celery import Celery, shared_task\n"
    "from kwik.crud import crud_users\n"
    "from kwik.database import create_engine, create_session, session_scope\n"
    "from app.config import make_settings\n"
    "from vendor import audit, lock, log\n"
    "queue = Celery('x')\n"
)
SUPPORT = {
    "pyproject.toml": '[tool.kwik-migrate]\nrunner = "app.jobs:runner"\n',
    "src/app/config.py": "from vendor import Settings\ndef make_settings():\n    return Settings()\n",
    "src/app/jobs.py": (
        "from kwik.runner import AsyncRunner\nfrom app.config import make_settings\n"
        "runner = AsyncRunner(make_settings)\n"
    ),
}
ENGINE = "engine = create_engine(make_settings())"
GET = "crud_users.get(entity_id=1, context=None)"


def _convert(tmp_path: Path, source: str, **files: str) -> Project:
    """Convert a module ``app.tasks`` with the usual imports before ``source``, and other modules."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    return convert_files(tmp_path, SUPPORT | {"src/app/tasks.py": HEADER + source} | others)


def _split(tmp_path: Path, source: str, **files: str) -> tuple[str, str]:
    """Return the body and the wrapper of the only task in ``source``, which is split without any entry."""
    converted = _convert(tmp_path, source, **files)
    assert converted.codes == []
    changed = converted.files["src/app/tasks.py"]
    compile(changed, "tasks", "exec")
    before, found, after = changed.partition("async def _t")
    assert found, before
    body, wrapper = (found + after).split("\n\n\n")
    return f"{body}\n", wrapper


SCOPE = f"with session_scope(session=s, commit=True) as db:\n        {GET}\n        db.flush()\n"
TRANSACTION = f"async with runner.transaction(commit=True) as db:\n        await {GET}\n        await db.flush()\n"
SHAPES = {
    "without commit, which 1.x leaves out": (
        f"    {ENGINE}\n    s = create_session(engine)\n    with session_scope(session=s) as db:\n        db.flush()\n",
        "    async with runner.transaction(commit=False) as db:\n        await db.flush()\n",
    ),
    "commit from the arguments": (
        (
            f"    {ENGINE}\n    s = create_session(engine)\n"
            "    with session_scope(commit=not x, session=s) as db:\n        db.flush()\n"
        ),
        "    async with runner.transaction(commit=not x) as db:\n        await db.flush()\n",
    ),
    "the session keeps the name of its variable": (
        (
            f"    {ENGINE}\n    session = create_session(engine=engine)\n"
            "    with session_scope(session=session, commit=True):\n        session.flush()\n"
        ),
        "    async with runner.transaction(commit=True) as session:\n        await session.flush()\n",
    ),
    "the same name twice": (
        (
            f"    {ENGINE}\n    session = create_session(engine)\n"
            "    with session_scope(session=session, commit=True) as session:\n        session.flush()\n"
        ),
        "    async with runner.transaction(commit=True) as session:\n        await session.flush()\n",
    ),
    "the calls inside each other": (
        (
            "    with session_scope(session=create_session(create_engine(make_settings())), commit=True) as db:\n"
            "        db.flush()\n"
        ),
        "    async with runner.transaction(commit=True) as db:\n        await db.flush()\n",
    ),
    "a scope without a name": (
        (
            "    with session_scope(session=create_session(create_engine(make_settings())), commit=True):\n"
            f"        {GET}\n"
        ),
        f"    async with runner.transaction(commit=True):\n        await {GET}\n",
    ),
    "annotated variables, whose imports go with them": (
        (
            "    from sqlalchemy import Engine\n    from sqlalchemy.orm import Session\n"
            "    engine: Engine = create_engine(make_settings())\n    s: Session = create_session(engine)\n"
            f"    {SCOPE}"
        ),
        f"    {TRANSACTION}",
    ),
    "settings in a variable": (
        (
            "    # own\n    settings = make_settings()\n    engine = create_engine(settings)\n"
            f"    s = create_session(engine)\n    {SCOPE}"
        ),
        f"    # own\n    {TRANSACTION}",
    ),
    "settings in a variable that is read": (
        (
            "    settings = make_settings()\n    log(settings.url)\n    engine = create_engine(settings=settings)\n"
            f"    s = create_session(engine)\n    {SCOPE}"
        ),
        f"    settings = make_settings()\n    log(settings.url)\n    {TRANSACTION}",
    ),
    "settings in a variable that the scope and what is after it use": (
        (
            "    settings = make_settings()\n"
            "    with session_scope(session=create_session(create_engine(settings)), commit=True) as db:\n"
            "        db.flush()\n        log(settings.url)\n    settings.use('archive')\n    log(settings.url)\n"
        ),
        (
            "    settings = make_settings()\n    async with runner.transaction(commit=True) as db:\n"
            "        await db.flush()\n        log(settings.url)\n    settings.use('archive')\n    log(settings.url)\n"
        ),
    ),
    "code before, between and after": (
        (
            f"    log('start')\n    {ENGINE}\n    log('engine')\n    s = create_session(engine)\n    if not x:\n"
            f"        return 0\n    {SCOPE}    log('end')\n    return x\n"
        ),
        (
            f"    log('start')\n    log('engine')\n    if not x:\n        return 0\n    {TRANSACTION}"
            "    log('end')\n    return x\n"
        ),
    ),
    "the engine closed without a try": (
        f"    {ENGINE}\n    s = create_session(engine)\n    {SCOPE}    engine.dispose()\n    return x\n",
        f"    {TRANSACTION}    return x\n",
    ),
    "all of it in a try": (
        (
            f"    try:\n        {ENGINE}\n        s = create_session(engine)\n"
            "        with session_scope(session=s, commit=True) as db:\n            db.flush()\n        log('end')\n"
            "    finally:\n        s.close()\n        engine.dispose()\n    return x\n"
        ),
        (
            "    async with runner.transaction(commit=True) as db:\n        await db.flush()\n    log('end')\n"
            "    return x\n"
        ),
    ),
    "a finally with more in it": (
        (
            f"    {ENGINE}\n    try:\n        s = create_session(engine)\n"
            "        with session_scope(session=s, commit=True) as db:\n            db.flush()\n"
            "    finally:\n        log('end')\n        engine.dispose()\n        log(x)\n"
        ),
        (
            "    try:\n        async with runner.transaction(commit=True) as db:\n            await db.flush()\n"
            "    finally:\n        log('end')\n        log(x)\n"
        ),
    ),
    "a try with a handler": (
        (
            f"    {ENGINE}\n    try:\n        s = create_session(engine)\n"
            "        with session_scope(session=s, commit=True) as db:\n            db.flush()\n"
            "    except ValueError:\n        log('failed')\n        raise\n    finally:\n        engine.dispose()\n"
        ),
        (
            "    try:\n        async with runner.transaction(commit=True) as db:\n            await db.flush()\n"
            "    except ValueError:\n        log('failed')\n        raise\n"
        ),
    ),
    "a try in a try": (
        (
            f"    {ENGINE}\n    try:\n        s = create_session(engine)\n        try:\n"
            "            with session_scope(session=s, commit=True) as db:\n                db.flush()\n"
            "        finally:\n            log(1)\n    finally:\n        engine.dispose()\n"
        ),
        (
            "    try:\n        async with runner.transaction(commit=True) as db:\n            await db.flush()\n"
            "    finally:\n        log(1)\n"
        ),
    ),
    "a finally on one line": (
        (
            f"    {ENGINE}\n    try:\n        s = create_session(engine)\n"
            "        with session_scope(session=s, commit=True) as db:\n            db.flush()\n"
            "    finally: engine.dispose()  # done\n    return x\n"
        ),
        "    async with runner.transaction(commit=True) as db:\n        await db.flush()\n    # done\n    return x\n",
    ),
    "a rollback in a handler that raises again": (
        (
            f"    {ENGINE}\n    s = create_session(engine)\n    try:\n        with session_scope(session=s) as db:\n"
            "            db.flush()\n    except KeyError:\n        db.rollback()\n        raise\n"
            "    except ValueError as error:\n        s.rollback()\n        log('failed')\n        s.close()\n"
            "        raise ValueError(2) from error\n    finally:\n        engine.dispose()\n"
        ),
        (
            "    try:\n        async with runner.transaction(commit=False) as db:\n            await db.flush()\n"
            "    except KeyError:\n        raise\n    except ValueError as error:\n        log('failed')\n"
            "        raise ValueError(2) from error\n"
        ),
    ),
    "the runner imported in the task": (
        f"    from app.jobs import runner\n    {ENGINE}\n    s = create_session(engine)\n    {SCOPE}",
        f"    from app.jobs import runner\n    {TRANSACTION}",
    ),
    "inside another with": (
        (
            f"    with lock(x):\n        {ENGINE}\n        s = create_session(engine)\n"
            "        with session_scope(session=s, commit=True) as db:\n            db.flush()\n"
        ),
        (
            "    with lock(x):\n        async with runner.transaction(commit=True) as db:\n"
            "            await db.flush()\n"
        ),
    ),
    "among other items": (
        (
            f"    {ENGINE}\n    s = create_session(engine)\n"
            "    with lock(x) as key, session_scope(session=s, commit=True) as db, db.begin_nested(), log(key):\n"
            "        db.flush()\n"
        ),
        (
            "    with lock(x) as key:\n        async with runner.transaction(commit=True) as db, db.begin_nested():\n"
            "            with log(key):\n                await db.flush()\n"
        ),
    ),
    "a function in the task": (
        (
            f"    {ENGINE}\n    s = create_session(engine)\n    with session_scope(session=s, commit=True) as db:\n"
            "        def load(n):\n            return db.get(int, n)\n        return [load(n) for n in x]\n"
        ),
        (
            "    async with runner.transaction(commit=True) as db:\n        async def load(n):\n"
            "            return await db.get(int, n)\n        return [await load(n) for n in x]\n"
        ),
    ),
    "a function in the task that calls another": (
        (
            f"    {ENGINE}\n    s = create_session(engine)\n    with session_scope(session=s, commit=True) as db:\n"
            "        def load(n):\n            return db.get(int, n)\n        def load_all():\n"
            "            return [load(n) for n in x]\n        return load_all()\n"
        ),
        (
            "    async with runner.transaction(commit=True) as db:\n        async def load(n):\n"
            "            return await db.get(int, n)\n        async def load_all():\n"
            "            return [await load(n) for n in x]\n        return await load_all()\n"
        ),
    ),
}


@pytest.mark.parametrize("name", SHAPES)
def test_shapes(tmp_path: Path, name: str) -> None:
    """The runner does what the dropped statements did, and the others stay in their order."""
    source, expected = SHAPES[name]
    body, wrapper = _split(tmp_path, f"@queue.task\ndef t(x):\n{source}")
    assert body == f"async def _t_body(x):\n{expected}"
    assert wrapper == "@queue.task\ndef t(x):\n    return runner.run(_t_body, x)\n"


PLAIN_BODY = f"    {ENGINE}\n    s = create_session(engine)\n    {SCOPE}"
SIGNATURES = [
    ("()", "_t_body"),
    ("(x: int, y: str = 'a') -> int", "_t_body, x, y"),
    ("(x, /, y=1, *, z, w=2)", "_t_body, x, y, z=z, w=w"),
    ("(x, *args, y=None, **kwargs) -> None", "_t_body, x, *args, y=y, **kwargs"),
    ("(*, x)", "_t_body, x=x"),
    ("[T](x: T, *args: T) -> T", "_t_body, x, *args"),
]


@pytest.mark.parametrize(("signature", "given"), SIGNATURES)
def test_signatures(tmp_path: Path, signature: str, given: str) -> None:
    """The body has the parameters of the task, with their defaults, and the task passes each one on."""
    body, wrapper = _split(tmp_path, f"@queue.task\ndef t{signature}:\n{PLAIN_BODY}")
    assert body == f"async def _t_body{signature}:\n    {TRANSACTION}"
    assert wrapper == f"@queue.task\ndef t{signature}:\n    return runner.run({given})\n"


def test_what_stays_with_the_task(tmp_path: Path) -> None:
    """The decorators, the docstring and the comments above the task stay with it, and the others with the body."""
    source = (
        "\n\n# -- tasks --\n\n\n# every night\n@queue.task(name='t', bind=False)\n@audit  # who\n# last\n"
        "def t(x):  # note\n"
        '    """Say what it does.\n\n    More."""\n\n    # one engine\n'
        "    engine = create_engine(make_settings())  # own\n    try:\n        # one session\n"
        "        s = create_session(engine)\n\n"
        "        with session_scope(\n            session=s,  # it\n            commit=True,  # at the end\n"
        "        ) as db:\n            # first\n            db.flush()  # now\n\n        # done\n"
        "    finally:\n        engine.dispose()  # noqa: X100\n\n    # result\n    return x\n    # end\n"
    )
    changed = _convert(tmp_path, source).files["src/app/tasks.py"].partition("queue = Celery('x')\n")[2]
    assert changed == (
        "\n\n# -- tasks --\n\n\nasync def _t_body(x):\n    # one engine\n    # own\n    # one session\n\n"
        "    # it\n    # at the end\n    async with runner.transaction(commit=True) as db:\n"
        "        # first\n        await db.flush()  # now\n\n    # done\n\n    # result\n    return x\n    # end\n"
        "\n\n# every night\n@queue.task(name='t', bind=False)\n@audit  # who\n# last\n"
        "def t(x):  # note\n"
        '    """Say what it does.\n\n    More."""\n    return runner.run(_t_body, x)\n'
    )


def test_a_docstring_with_code_on_its_line(tmp_path: Path) -> None:
    """The code runs with the body, once."""
    body, wrapper = _split(tmp_path, f"@queue.task\ndef t(x):\n    'Doc.'; log(x)\n{PLAIN_BODY}")
    assert body == f"async def _t_body(x):\n    'Doc.'; log(x)\n    {TRANSACTION}"
    assert wrapper == "@queue.task\ndef t(x):\n    return runner.run(_t_body, x)\n"


# -- the names it needs ----------------------------------------------------------------------------------------


TASK = f"@queue.task\ndef t(x):\n{PLAIN_BODY}"


def _imports(source: str) -> str:
    return source.partition("queue = Celery('x')\n")[0]


def test_imports(tmp_path: Path) -> None:
    """The runner is imported from its module, and what made the sessions no longer is."""
    changed = _convert(tmp_path, TASK).files["src/app/tasks.py"]
    assert "from app.jobs import runner\n" in _imports(changed)
    assert "kwik.database" not in changed
    assert "make_settings" not in changed


@pytest.mark.parametrize("source", ["runner = 1\n", "def f(runner): ...\n", "from vendor import runner\n"])
def test_the_name_of_the_runner_is_taken(tmp_path: Path, source: str) -> None:
    """The runner gets a name that the module does not have yet."""
    changed = _convert(tmp_path, f"{source}{TASK}").files["src/app/tasks.py"]
    assert "from app.jobs import runner as app_runner\n" in changed
    assert "async with app_runner.transaction(" in changed
    assert "return app_runner.run(_t_body, x)" in changed


def test_a_parameter_with_the_name_of_the_runner(tmp_path: Path) -> None:
    """Neither does it take that of a parameter, which would hide it."""
    source = f"from app.jobs import runner\nprint(runner)\n@queue.task\ndef t(runner):\n{PLAIN_BODY}"
    changed = _convert(tmp_path, source).files["src/app/tasks.py"]
    assert "from app.jobs import runner as app_runner\nfrom app.jobs import runner\n" in changed
    assert "return app_runner.run(_t_body, runner)" in changed


@pytest.mark.parametrize(
    ("header", "call"),
    [
        ("from app.jobs import runner\n", "runner"),
        ("from app.jobs import runner as r\n", "r"),
        ("from app.jobs import run_config\n", "runner"),
    ],
)
def test_the_runner_is_there_already(tmp_path: Path, header: str, call: str) -> None:
    """A name that the module has for it is used, and a new import stands beside one from its module."""
    jobs = f"{SUPPORT['src/app/jobs.py']}run_config = 1\n"
    changed = _convert(tmp_path, f"{header}print(1)\n{TASK}", jobs=jobs).files["src/app/tasks.py"]
    assert f"return {call}.run(_t_body, x)" in changed
    own = "from app.jobs import runner\n" if "run_config" in header else ""
    assert f"{own}{header}print(1)\n" in changed
    assert changed.count("from app.jobs import") == len([*filter(None, [own, header])])


def test_the_runner_comes_from_another_module(tmp_path: Path) -> None:
    """It may be there under its own name, or is imported from the module that the setting names."""
    files = {"core": SUPPORT["src/app/jobs.py"], "jobs": "from app.core import runner as runner\n"}
    changed = _convert(tmp_path / "one", f"from app.core import runner as own\nprint(own)\n{TASK}", **files)
    assert "return own.run(_t_body, x)" in changed.files["src/app/tasks.py"]
    changed = _convert(tmp_path / "two", TASK, **files)
    assert "from app.jobs import runner\n" in changed.files["src/app/tasks.py"]


def test_the_runner_of_the_same_module(tmp_path: Path) -> None:
    """No import is needed."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nrunner = "app.tasks:runner"\n',
        "src/app/tasks.py": f"from kwik.runner import AsyncRunner\n{HEADER}runner = AsyncRunner(make_settings)\n{TASK}",
    }
    changed = convert_files(tmp_path, SUPPORT | files).files["src/app/tasks.py"]
    assert "app.tasks" not in changed
    assert "return runner.run(_t_body, x)" in changed


CIRCLES = {
    "directly": {"jobs": "import app.tasks\n"},
    "through a module": {"jobs": "from app import other\n", "other": "from app.tasks import t\n"},
    "with a relative import": {"jobs": "from .tasks import t\n"},
    "at run time": {
        "jobs": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    pass\nelse:\n    import app.tasks\n"
    },
    "through a package": {"jobs": "import app.more.one\n", "more/__init__": "import app.tasks\n", "more/one": ""},
}
NO_CIRCLES = {
    "in a function": {"jobs": "def f():\n    import app.tasks\n"},
    "for typing": {"jobs": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import app.tasks\n"},
    "of the package they are both in": {"__init__": "import app.tasks\n"},
    "of that package, for another module of it": {
        "__init__": "import app.tasks\n",
        "jobs": "from app import other\nprint(other)\n",
        "other": "",
    },
}


def with_runner(files: dict[str, str]) -> dict[str, str]:
    """Return modules with that of the runner, which starts with what they have for it."""
    return files | {"jobs": f"{files.get('jobs', '')}{SUPPORT['src/app/jobs.py']}"}


@pytest.mark.parametrize("name", CIRCLES)
def test_the_module_of_the_runner_imports_the_tasks(tmp_path: Path, name: str) -> None:
    """An import at the top would close a circle: each function has its own."""
    body, wrapper = _split(
        tmp_path, f'@queue.task\ndef t(x):\n    """Doc."""\n{PLAIN_BODY}', **with_runner(CIRCLES[name])
    )
    assert body == f"async def _t_body(x):\n    from app.jobs import runner\n\n    {TRANSACTION}"
    assert wrapper == (
        '@queue.task\ndef t(x):\n    """Doc."""\n    from app.jobs import runner\n\n    return runner.run(_t_body, x)\n'
    )


@pytest.mark.parametrize("name", NO_CIRCLES)
def test_imports_that_close_no_circle(tmp_path: Path, name: str) -> None:
    """What runs later, or not at all, does not count."""
    changed = _convert(tmp_path, TASK, **with_runner(NO_CIRCLES[name])).files["src/app/tasks.py"]
    assert "from app.jobs import runner\n" in _imports(changed)


def test_a_parameter_with_the_name_of_the_body(tmp_path: Path) -> None:
    """It would hide the function in the task."""
    body, wrapper = _split(tmp_path, f"@queue.task\ndef t(_t_body):\n{PLAIN_BODY}")
    assert body.startswith("async def _t_body_2(_t_body):\n")
    assert "return runner.run(_t_body_2, _t_body)" in wrapper


def test_the_name_of_the_body_is_taken(tmp_path: Path) -> None:
    """Another one is made from it."""
    converted = _convert(tmp_path, f"def _t_body(): ...\n{TASK}")
    assert "return runner.run(_t_body_2, x)" in converted.files["src/app/tasks.py"]


def test_a_soft_time_limit_around_the_runner(tmp_path: Path) -> None:
    """A task that catches it there, as its entry asks for, has nothing left to report."""
    source = (
        "from celery.exceptions import SoftTimeLimitExceeded\nfrom app.jobs import runner\n"
        "async def _t(x):\n    async with runner.transaction(commit=False) as db:\n        await db.flush()\n"
        "@queue.task\ndef t(x):\n    try:\n        return runner.run(_t, x)\n"
        "    except SoftTimeLimitExceeded:\n        return None\n"
    )
    converted = _convert(tmp_path, source)
    assert (converted.codes, converted.files["src/app/tasks.py"]) == ([], HEADER + source)


def test_the_table_of_split_tasks(convert_celery: Path) -> None:
    """It has the function with the body of each task that is split."""
    assert split_tasks(analyse_(convert_celery)) == {
        "app.tasks.plain": "app.tasks._plain_body",
        "app.tasks.plain_finally": "app.tasks._plain_finally_body",
    }


# -- tasks that are left as they are ---------------------------------------------------------------------------


MADE = f"    {ENGINE}\n    s = create_session(engine)\n"
DATACLASSES = "from dataclasses import dataclass, field\nfrom sqlalchemy.orm import Session\n"
KEEPS = (
    "ACTIONS = {'a': go}\nSTEPS = [log, go]\ndef act(kind):\n    return ACTIONS[kind](1)\n"
    "def each(items, function):\n    for item in items:\n        function(item)\n"
    "def hold(function):\n    return log(lambda: function(1))\n"
    "class Step:\n    def __init__(self, function):\n        self.run = function\n"
    "    def work(self):\n        return self.run(1)\n"
)
"""Tables and an object that have the function ``go``, and code that calls it from there."""
GIVES = (
    "from sqlalchemy.orm import Session\ndef again(function, session, *args):\n    return function(session, *args)\n"
    "def put(session: Session, n=0):\n    session.scalar(n)\ndef put_late(session: Session, n):\n    put(session, n)\n"
    "def untyped(session, n):\n    return session.get(int, n)\ndef untyped_attribute(ctx):\n    ctx.session.flush()\n"
    "def of_context(ctx: Context):\n    ctx.session.flush()\n"
    "class Repo:\n    def __init__(self, session: Session):\n        self.session = session\n"
    "    def put(self):\n        self.session.flush()\n    def each(self, function):\n        function(self.session)\n"
    "class Now:\n    def __init__(self, function, session: Session):\n        function(session)\n"
    "class Late(Repo): ...\ndef make(cls, session: Session):\n    return cls(session)\n"
    "class Step:\n    def __init__(self, function):\n        self.function = function\n"
    "    def run(self, session: Session):\n        self.function(session)\ndef give(functions, session: Session):\n"
    "    log(functions, session)\nSTEPS = [log, put]\nSTEP = Step(put)\n"
)
"""Functions and a class that nothing but the task leads to, and what gets one of them with a session."""
SHARED = "create_engine(make_settings())"
HUB = (
    "from sqlalchemy.orm import Session\nclass Hub:\n    kept: Session | None\n    def __init__(self):\n"
    "        self.kept = None\n    def load(self):\n"
    f"        self.kept = self.kept or create_session({SHARED})\n        return self.kept\n"
)
"""A class whose objects make a session when it is first asked for."""
LEFT = {
    "bound": (f"@queue.task(bind=True)\ndef t(self):\n{PLAIN_BODY}", "CV040", "is a bound task"),
    "bound in a way that is not known": (f"@shared_task(bind=log)\ndef t(x):\n{PLAIN_BODY}", "CV040", "bound"),
    "bound, with a loop": (
        "import asyncio\n@queue.task(bind=True)\ndef t(self):\n    asyncio.run(log())\n",
        "CV041",
        "`asyncio.run`",
    ),
    "a loop beside a scope": (
        f"import asyncio\n@queue.task\ndef t(x):\n{PLAIN_BODY}    asyncio.run(log())\n",
        "CV041",
        "`asyncio.run`",
    ),
    "a loop for one coroutine": (
        "from asgiref.sync import async_to_sync\n@queue.task\ndef t(x):\n    async_to_sync(log)()\n",
        "CV041",
        "`asgiref.sync.async_to_sync`",
    ),
    "a loop of its own": (
        f"import asyncio\n@queue.task\ndef t(x):\n{PLAIN_BODY}    asyncio.new_event_loop().run_until_complete(log())\n",
        "CV041",
        "run_until_complete",
    ),
    "the runner in the scope": (
        f"from app.jobs import runner\n@queue.task\ndef t(x):\n{PLAIN_BODY}        runner.run(log)\n",
        "CV042",
        "or starts the runner itself",
    ),
    "no scope": (f"@queue.task\ndef t(x):\n    return {GET}\n", "CV042", "no `with session_scope(...)`"),
    "a session without a scope": (
        f"@queue.task\ndef t(x):\n{MADE}    s.scalar(1)\n    s.commit()\n    s.close()\n",
        "CV042",
        "no `with session_scope(...)`",
    ),
    "two scopes": (f"@queue.task\ndef t(x):\n{PLAIN_BODY}    {SCOPE}", "CV042", "more than one"),
    "two engines": (
        f"@queue.task\ndef t(x):\n    other = create_engine(make_settings())\n{PLAIN_BODY}    log(other)\n",
        "CV042",
        "more than one",
    ),
    "an engine of the module": (
        f"engine = create_engine(make_settings())\n@queue.task\ndef t(x):\n    s = create_session(engine)\n    {SCOPE}",
        "CV042",
        "its engine itself",
    ),
    "a session of a function": (
        f"def new():\n    return log()\n@queue.task\ndef t(x):\n    s = new()\n    {SCOPE}",
        "CV042",
        "its session itself",
    ),
    "one of two engines": (
        (
            "@queue.task\ndef t(x):\n    engine = log(1)\n    if x:\n        engine = create_engine(make_settings())\n"
            f"    s = create_session(engine)\n    {SCOPE}"
        ),
        "CV042",
        "its engine itself",
    ),
    "in a loop": (
        (
            f"@queue.task\ndef t(x):\n{MADE}    for _ in x:\n        with session_scope(session=s) as db:\n"
            "            db.flush()\n"
        ),
        "CV042",
        "in a loop or a branch",
    ),
    "in a branch": (
        f"@queue.task\ndef t(x):\n{MADE}    if x:\n        with session_scope(session=s):\n            s.flush()\n",
        "CV042",
        "in a loop or a branch",
    ),
    "in a function of the task": (
        (
            f"@queue.task\ndef t(x):\n{MADE}    def go():\n        with session_scope(session=s) as db:\n"
            "            db.flush()\n    go()\n"
        ),
        "CV042",
        "in a loop or a branch",
    ),
    "the engine used for more": (
        f"@queue.task\ndef t(x):\n{MADE}    log(engine)\n    {SCOPE}",
        "CV042",
        "its engine for",
    ),
    "the engine closed on a condition": (
        f"@queue.task\ndef t(x):\n{PLAIN_BODY}    if engine:\n        engine.dispose()\n",
        "CV042",
        "its engine for",
    ),
    "the engine closed on a line with other code": (
        (
            f"@queue.task\ndef t(x):\n    {ENGINE}\n    try:\n        s = create_session(engine)\n"
            "        with session_scope(session=s) as db:\n            db.flush()\n"
            "    finally: engine.dispose(); log(1)\n"
        ),
        "CV042",
        "`engine.dispose()` on a line of its own",
    ),
    "a rollback in a handler that goes on": (
        (
            f"@queue.task\ndef t(x):\n{MADE}    try:\n        with session_scope(session=s) as db:\n"
            "            db.flush()\n    except ValueError:\n        s.rollback()\n"
        ),
        "CV042",
        "outside the `session_scope`",
    ),
    "the session used before": (
        f"@queue.task\ndef t(x):\n{MADE}    s.scalar(1)\n    {SCOPE}",
        "CV042",
        "outside the `session_scope`",
    ),
    "the session used after": (
        f"@queue.task\ndef t(x):\n{PLAIN_BODY}    return db.scalar(1)\n",
        "CV042",
        "outside the `session_scope`",
    ),
    "the method of a transaction given away": (
        f"{TASK}        tx = db.begin_nested()\n        log(tx.commit)\n",
        "CV042",
        "it passes on a function or method that uses its session",
    ),
    "two names": (f"@queue.task\ndef t(x):\n{PLAIN_BODY}        s.scalar(1)\n", "CV042", "or under two names"),
    "the name bound again": (
        f"@queue.task\ndef t(x):\n{PLAIN_BODY}        db = log(1)\n",
        "CV042",
        "binds the name of its session",
    ),
    "no variable": (
        f"@queue.task\ndef t(x):\n{MADE}    with session_scope(session=s) as x.db:\n        {GET}\n",
        "CV042",
        "to something else than a variable",
    ),
    "options of the scope": (
        f"@queue.task\ndef t(x):\n{MADE}    with session_scope(session=s, **x) as db:\n        db.flush()\n",
        "CV042",
        "`session_scope` with other arguments",
    ),
    "options of the engine": (
        (
            "@queue.task\ndef t(x):\n    engine = create_engine(make_settings(), **x)\n    s = create_session(engine)\n"
            f"    {SCOPE}"
        ),
        "CV042",
        "`create_engine` with other arguments",
    ),
    "a session in a thread": (
        f"@queue.task\ndef t(x):\n{PLAIN_BODY}        x.submit(log, db)\n",
        "CV042",
        "gives its session to a thread",
    ),
    "a session in a function for a thread": (
        (
            f"from threading import Thread\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
            "        Thread(target=lambda: log(db)).start()\n"
        ),
        "CV042",
        "gives its session to a thread",
    ),
    "a session in a thread of asyncio": (
        (
            f"import asyncio\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
            "        async def go():\n            await asyncio.to_thread(log, db)\n        log(go())\n"
        ),
        "CV042",
        "gives its session to a thread",
    ),
    "an object with the session in a thread": (
        (
            f"from kwik.crud import Context\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
            "        ctx = Context(session=db, user=None)\n        x.submit(log, ctx)\n"
        ),
        "CV042",
        "gives its session to a thread",
    ),
    **{
        f"a function of the task in a thread: {use}": (
            (
                f"from threading import Thread, Timer\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
                "        def store(n):\n            db.get(int, n)\n        def go(n):\n            store(n)\n"
                f"        {use}\n"
            ),
            "CV042",
            "gives its session to a thread",
        )
        for use in ("Thread(target=store, args=(1,)).start()", "x.submit(go, 1)", "Timer(1, store, [1]).start()")
    },
    **{
        f"a function of the task that is not called by its name: {use}": (
            (
                f"from kwik.crud import Context\nfrom vendor import retry\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
                "        ctx = Context(session=db, user=None)\n        def store(n):\n"
                "            crud_users.get(entity_id=n, context=ctx)\n"
                f"{indent(use, ' ' * 8)}\n"
            ),
            "CV042",
            "passes on a function or method that uses its session, or the session itself",
        )
        for use in (
            "list(map(store, x))",
            "log(store).close()",
            "x.start(store)",
            "todo = [store]",
            "x.callback = store",
            "return store",
            "f = store\nf(1)",
            "f = lambda: list(map(store, x))\nf()",
            "log(lambda: db.get(int, 1))",
            "def go(own=db):\n    own.flush()\nlog(go)",
            "@retry\ndef load():\n    db.flush()\nload()",
            "class Store:\n    def run(self):\n        db.flush()\nStore().run()",
        )
    },
    **{
        f"a method or a function that gets the session elsewhere: {use}": (
            (
                "from concurrent.futures import ThreadPoolExecutor\nfrom functools import partial\n"
                "from itertools import repeat, starmap\nimport vendor\n"
                "from kwik.crud import Context\nfrom sqlalchemy.orm import Session\n"
                "def load(session: Session, n=1):\n    return session.get(int, n)\n"
                "class Loader:\n    def __init__(self, session: Session):\n        self.session = session\n"
                "    def load(self, n):\n        return self.session.get(int, n)\n"
                "class Report(vendor.Report): ...\nclass Sales(Report): ...\nclass Mixed(vendor.Mixin, Loader): ...\n"
                "class Own(vendor.Report):\n    session: Session\n    def __init__(self, session: Session):\n"
                "        self.session = session\nclass Late(Loader, vendor.Mixin): ...\n"
                "class Box: ...\n"
                f"@queue.task\ndef t(x):\n{PLAIN_BODY}        ctx = Context(session=db, user=None)\n"
                f"        loader = Loader(db)\n{indent(use, ' ' * 8)}\n"
            ),
            "CV042",
            "passes on a function or method that uses its session, or the session itself",
        )
        for use in (
            "run = db.execute\nrun(1)",
            "list(map(db.delete, x))",
            "log(ctx.session.scalar)",
            "nested = db.begin_nested\nlog(nested)",
            "def go():\n    return [db.flush]\ngo()",
            "list(map(partial(load, db), x))",
            "one = partial(crud_users.get, context=ctx)\none(entity_id=1)",
            "run = loader.load\nrun(1)",
            "list(map(Loader(db).load, x))",
            "ThreadPoolExecutor().map(loader.load, x)",
            "list(map(load, [db]))",
            "with ThreadPoolExecutor() as pool:\n    pool.map(load, (db,))",
            "x.apply(load, {'session': db})",
            "log([(1, ctx)])",
            "with ThreadPoolExecutor(1) as pool:\n    list(pool.map(load, repeat(db), x))",
            "ThreadPoolExecutor().map(load, [db for _ in x], x)",
            "ThreadPoolExecutor().map(load, (db for _ in x), x)",
            "list(starmap(load, zip(repeat(db), x)))",
            "todo = zip([db for _ in x], x)\nlog(todo)",
            "log(repeat(loader))",
            "log(repeat(object=Loader(db)))",
            "todo = [Loader(db) for _ in x]\nlog(todo)",
            "log({db for _ in x}, {Loader(db)})",
            "log({n: ctx for n in x})",
            "x.map(log, db)",
            "log(session=db)",
            "log(ctx.session if x else None)",
            "log(x or db)",
            "log(own := db)",
            "other = db\nprint(other)",
            "log(db.connection())",
            "x[0](db)",
            "go = lambda session: session.get(int, 1)\ngo(db)",
            "def go(f):\n    return f(db)\ngo(log)",
            "Report(db).run()",
            "Sales(session=db).run()",
            "Mixed(db)",
            "x.session = db",
            "x['session'] = db",
            "own = x.loader = Loader(db)",
            "x.session: Session = db if x else None",
            "vendor.read_sql('select 1', db.bind)",
            "log(ctx.session.get_bind())",
            "own = db.get_bind()\nlog('select 1', con=own)",
            "x.engine = db.bind",
            "Own(db).run()",
            "own = Own(db)\nown.run(1)",
            "Late(db).run()",
            "box = Box()\nbox.session = db",
            "own = Own(1)\nown.session = db",
            "loader['session'] = db",
            "x.session = loader.session = db",
            "first, second = loader",
        )
    },
    **{
        f"a soft time limit: {limit}": (
            (
                f"{imports}\n@queue.task\ndef t(x):\n{MADE}    try:\n        with session_scope(session=s) as db:\n"
                f"            db.flush()\n    except {limit}:\n        log(1)\n"
            ),
            "CV042",
            "names `SoftTimeLimitExceeded`",
        )
        for imports, limit in (
            ("from celery.exceptions import SoftTimeLimitExceeded", "SoftTimeLimitExceeded"),
            ("from billiard import SoftTimeLimitExceeded", "(ValueError, SoftTimeLimitExceeded)"),
            ("from billiard.exceptions import SoftTimeLimitExceeded as Limit", "Limit"),
            ("import celery.exceptions", "celery.exceptions.SoftTimeLimitExceeded"),
        )
    },
    "a soft time limit in the scope": (
        (
            "from contextlib import suppress\nfrom celery.exceptions import SoftTimeLimitExceeded\n"
            f"@queue.task\ndef t(x):\n{PLAIN_BODY}        with suppress(SoftTimeLimitExceeded):\n"
            "            db.flush()\n"
        ),
        "CV042",
        "names `SoftTimeLimitExceeded`",
    ),
    "a generator": (f"@queue.task\ndef t(x):\n{PLAIN_BODY}        yield 1\n", "CV042", "is a generator"),
    "not at the top": (
        "def make():\n    @queue.task\n    def t(x):\n" + indent(PLAIN_BODY, "    ") + "    return t\n",
        "CV042",
        "at the top of its module",
    ),
    "in a class": (
        "class Jobs:\n    @queue.task\n    def t(x):\n" + indent(PLAIN_BODY, "    "),
        "CV042",
        "at the top of its module",
    ),
    "defined twice": (
        f"if log:\n    @queue.task\n    def t(x):\n{indent(PLAIN_BODY, '    ')}else:\n    def t(x): ...\n",
        "CV042",
        "is defined more than once",
    ),
    "calls a task": (
        f"@queue.task\ndef t(x):\n{PLAIN_BODY}        u(1)\n@queue.task(bind=True)\ndef u(self, x):\n    {GET}\n",
        "CV042",
        "it calls `app.tasks.u`, which is a task",
    ),
    "calls itself": (
        f"@queue.task\ndef t(x):\n{PLAIN_BODY}        t(1)\n",
        "CV042",
        "it calls `app.tasks.t`, which is a task",
    ),
    "runs a task in its place": (
        f"@queue.task\ndef t(x):\n{PLAIN_BODY}        u.apply((1,))\n@queue.task\ndef u(x):\n    {GET}\n",
        "CV042",
        "it calls `app.tasks.u`, which is a task",
    ),
    **{
        f"runs a task in its place: {use}": (
            (
                f"from celery import chain, group\n@queue.task\ndef t(x):\n{PLAIN_BODY}{indent(use, ' ' * 8)}\n"
                f"@queue.task\ndef u(x):\n    {GET}\n"
            ),
            "CV042",
            "it calls `app.tasks.u`, which is a task",
        )
        for use in (
            "u.s(1)()",
            "u.si(1).apply()",
            "u.signature((1,))()",
            "chain(u.s(1), log.s()).apply()",
            "group(u.s(n) for n in x).apply()",
            "(log.s(1) | u.s()).apply()",
            "later = u.s(1)\nlater()",
            "later = chain(log.s(), u.s(1))\nlater.apply()",
        )
    },
    "calls a task in a function of its own": (
        (
            f"@queue.task\ndef t(x):\n{PLAIN_BODY}        def go():\n            u(1)\n        log(go)\n"
            f"@queue.task\ndef u(x):\n    {GET}\n"
        ),
        "CV042",
        "it calls `app.tasks.u`, which is a task",
    ),
    "calls what starts the runner": (
        (
            f"from app.jobs import runner\n@queue.task\ndef t(x):\n{PLAIN_BODY}        go()\n"
            "def go():\n    runner.run(log)\n"
        ),
        "CV042",
        "it calls `app.tasks.go`, which starts an event loop",
    ),
    "calls a task through a function": (
        (
            f"@queue.task\ndef t(x):\n{PLAIN_BODY}        go()\ndef go():\n    u(1)\n"
            f"@queue.task(bind=True)\ndef u(self, x):\n    {GET}\n"
        ),
        "CV042",
        "it calls `app.tasks.u`, which is a task",
    ),
    "calls what starts a loop": (
        f"import asyncio\n@queue.task\ndef t(x):\n{PLAIN_BODY}        go()\ndef go():\n    asyncio.run(log())\n",
        "CV042",
        "it calls `app.tasks.go`, which starts an event loop",
    ),
    "gives what starts a loop to what calls it": (
        (
            f"import asyncio\n@queue.task\ndef t(x):\n{PLAIN_BODY}        list(map(go, x))\n"
            "def go(n):\n    asyncio.run(log())\n"
        ),
        "CV042",
        "it calls `app.tasks.go`, which starts an event loop",
    ),
    "calls what uses an engine of the module": (
        (
            f"shared = create_engine(make_settings())\n@queue.task\ndef t(x):\n{PLAIN_BODY}        go()\ndef go():\n"
            "    with create_session(shared) as other:\n        return other.scalar(1)\n"
        ),
        "CV042",
        "it calls `app.tasks.go`, which uses `app.tasks.shared`",
    ),
    "uses an object of the module that has a session": (
        (
            "class Repo:\n    def __init__(self, session):\n        self.session = session\n"
            f"repo = Repo(create_session(create_engine(make_settings())))\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
            "        log(repo)\n"
        ),
        "CV042",
        "it uses `app.tasks.repo`",
    ),
    **{
        f"uses what a class keeps: {kept}": (
            (
                "from sqlalchemy.orm import Session\n"
                f"class Repo:\n    {kept}\n    def load(self):\n        return self.kept\n"
                f"@queue.task\ndef t(x):\n{PLAIN_BODY}        Repo().load()\n"
            ),
            "CV042",
            "it calls `app.tasks.Repo.load`, which uses `app.tasks.Repo.kept`",
        )
        for kept in (
            "kept = create_engine(make_settings())",
            "kept: Session = create_session(create_engine(make_settings()))",
        )
    },
    **{
        f"uses an object of the module that has a session: {kept}": (
            (
                "from dataclasses import dataclass\nfrom functools import cache\nfrom sqlalchemy.orm import Session\n"
                "@dataclass\nclass Repo:\n    session: Session\n"
                "    def load(self):\n        return self.session.scalar(1)\n@dataclass\nclass Shelf:\n    repo: Repo\n"
                f"{kept}\n@queue.task\ndef t(x):\n{PLAIN_BODY}        go()\ndef go():\n    {used}\n"
            ),
            "CV042",
            "it calls `app.tasks.go`, which uses `app.tasks.kept`",
        )
        for kept, used in (
            ("kept = Repo(create_session(create_engine(make_settings())))", "kept.load()"),
            ("kept = Repo(session=create_session(create_engine(make_settings())))", "kept.load()"),
            ("kept = Shelf(Repo(create_session(create_engine(make_settings()))))", "kept.repo.load()"),
            (
                ("shelf = Shelf(repo=Repo(session=create_session(create_engine(make_settings()))))\nkept = shelf.repo"),
                "kept.load()",
            ),
            (
                (
                    "def make() -> Repo:\n    repo = Repo(create_session(create_engine(make_settings())))\n"
                    "    return repo\nkept = make()"
                ),
                "kept.load()",
            ),
            (
                "@cache\ndef kept() -> Repo:\n    return Repo(create_session(create_engine(make_settings())))",
                "kept().load()",
            ),
        )
    },
    **{
        f"makes an object whose default is a session on an engine of the module: {default}, {used}": (
            (
                f"{DATACLASSES}shared = create_engine(make_settings())\ndef new():\n    return create_session(shared)\n"
                f"@dataclass\nclass Repo:\n    session: Session = field(default_factory={default})\n    size: int = 0\n"
                "    def load(self):\n        return self.session.scalar(1)\n@dataclass\nclass More(Repo): ...\n"
                "@dataclass\nclass Shelf:\n    repo: Repo = field(default_factory=Repo)\n"
                "@dataclass\nclass Case:\n    repo: Repo = field(default_factory=lambda: Repo())\n"
                f"{TASK}        {used}\n"
            ),
            "CV042",
            f"it {why}",
        )
        for default, used, why in (
            ("new", "Repo().load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("new", "Repo(size=1).load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("new", "More().load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("new", "Shelf().repo.load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("new", "Case().repo.load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("new, init=False", "Repo(1).load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("new", "Repo(**x).load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("lambda: new()", "Repo().load()", "calls `app.tasks.new`, which uses `app.tasks.shared`"),
            ("lambda: create_session(shared)", "Repo().load()", "uses `app.tasks.shared`"),
        )
    },
    **{
        f"calls what may be another function: {other}": (
            (
                "import asyncio\nfrom sqlalchemy.orm import Session\nshared = create_engine(make_settings())\n"
                "def around(function):\n    def wrapper(*args):\n        with shared.connect() as c:\n"
                "            c.scalar(1)\n        return function(*args)\n    return wrapper\n"
                "class Base:\n    def run(self): ...\n"
                "class Left(Base):\n    def run(self):\n        asyncio.run(log())\n"
                "class Right(Base):\n    def run(self):\n        create_session(shared).flush()\n"
                "def pick(n) -> Base: ...\n@around\ndef go(): ...\n"
                f"{TASK}        {call}\n"
            ).replace(f"class {left_out}(Base)", f"class {left_out}"),
            "CV042",
            f"it calls `app.tasks.{why}",
        )
        for other, call, left_out, why in (
            ("a method that starts a loop", "pick(x).run()", "Right", "Left.run`, which starts an event loop"),
            ("a method with the engine", "pick(x).run()", "Left", "Right.run`, which uses `app.tasks.shared`"),
            ("a wrapper", "go()", "Left", "around.<locals>.wrapper`, which uses `app.tasks.shared`"),
        )
    },
    **{
        f"calls a function that is kept or passed on, {what}: {use}": (
            (
                f"import asyncio\nshared = create_engine(make_settings())\ndef go(n):\n    {body}\n{KEEPS}"
                f"{TASK}        {use}\n"
            ),
            "CV042",
            f"it calls `app.tasks.go`, which {why}",
        )
        for what, body, why in (
            ("which starts a loop", "asyncio.run(log(n))", "starts an event loop"),
            ("with the engine", "create_session(shared).flush()", "uses `app.tasks.shared`"),
        )
        for use in (
            "ACTIONS[x](1)",
            "ACTIONS.get(x, log)(1)",
            "act(x)",
            "for step in (log, go):\n            step(1)",
            "for step in STEPS:\n            step(1)",
            "each(x, go)",
            "hold(go)",
            "Step(go).run(1)",
            "Step(function=go).work()",
        )
    },
    **{
        f"uses an engine of the module through {way}": (
            f"{made}\ndef go(n{given}):\n    with {used} as other:\n        other.scalar(1)\n{TASK}        go(1)\n",
            "CV042",
            f"it calls `app.tasks.go`, which uses `app.tasks.{name}`",
        )
        for way, name, made, given, used in (
            ("a default", "shared", f"shared = {SHARED}", ", engine=shared", "create_session(engine)"),
            ("a default by name", "shared", f"shared = {SHARED}", ", *, engine=shared", "engine.connect()"),
            ("a dictionary", "KEPT", f"KEPT = {{'a': {SHARED}}}", "", "create_session(KEPT['a'])"),
            ("a dictionary in another", "KEPT", f"KEPT = {{'a': {{'b': {SHARED}}}}}", "", "KEPT['a']['b'].connect()"),
            ("a comprehension", "KEPT", f"KEPT = {{n: {SHARED} for n in 'ab'}}", "", "create_session(KEPT[n])"),
            ("a call of dict", "KEPT", f"KEPT = dict(a={SHARED})", "", "create_session(KEPT['a'])"),
            ("a list", "KEPT", f"shared = {SHARED}\nKEPT = [shared]", "", "create_session(KEPT[0])"),
            ("a table of objects", "KEPT", f"{HUB}KEPT = {{'a': Hub()}}", "", "KEPT['a'].load()"),
        )
    },
    **{
        f"gives its session to what gets a function as well: {use}": (
            (
                f"from functools import partial\nfrom kwik.crud import Context\n{GIVES}"
                f"{TASK}        ctx = Context(session=db, user=None)\n{indent(use, ' ' * 8)}\n"
            ),
            "CV042",
            f"it gives `{callee}` its session and {what} in one call",
        )
        for use, callee, what in (
            ("again(put, db, 1)", "again", "`app.tasks.put`"),
            ("again(session=db, function=put)", "again", "`app.tasks.put`"),
            ("again(put, db, 1)\nagain(untyped, db, 1)", "again", "`app.tasks.put`"),
            ("again([lambda own: own.scalar(1)], db)", "again", "a lambda"),
            ("again(put_late, db, 1)", "again", "`app.tasks.put_late`"),
            ("again(untyped, db, 1)", "again", "`app.tasks.untyped`"),
            ("again(untyped_attribute, ctx)", "again", "`app.tasks.untyped_attribute`"),
            ("again(of_context, ctx)", "again", "`app.tasks.of_context`"),
            ("again(Repo.put, Repo(db))", "again", "`app.tasks.Repo.put`"),
            ("again(partial(put, n=1), db)", "again", "`app.tasks.put`"),
            ("again(log(put), db)", "again", "`app.tasks.put`"),
            ("again(lambda own: own.scalar(1), db)", "again", "a lambda"),
            ("again([log, put], db)", "again", "`app.tasks.put`"),
            ("steps = [log, put]\nagain(steps, db)", "again", "`app.tasks.put`"),
            ("again(STEPS, db)", "again", "`app.tasks.put`"),
            ("step = put\nagain(step, db)", "again", "`app.tasks.put`"),
            ("Now(put, db)", "Now", "`app.tasks.put`"),
            ("Step(put).run(db)", "Step(put).run", "`app.tasks.put`"),
            ("STEP.run(db)", "STEP.run", "`app.tasks.put`"),
            ("give(STEPS, db)", "give", "`app.tasks.put`"),
            ("Repo(db).each(put)", "Repo(db).each", "`app.tasks.put`"),
            ("make(Repo, db).put()", "make", "`app.tasks.Repo`"),
            ("make(Late, db).put()", "make", "`app.tasks.Late`"),
            ("def go(own: Session):\n    again(put, own, 1)\ngo(db)", "again", "`app.tasks.put`"),
            ("def go(own: Context):\n    again(of_context, own)\ngo(ctx)", "again", "`app.tasks.of_context`"),
            (
                "def store(own):\n    with own.begin_nested():\n        own.add(1)\nagain(store, db)",
                "again",
                "`app.tasks.t.<locals>.store`",
            ),
            (
                "def store(own: Session, n):\n    own.get(int, n)\nagain(store, db, 1)",
                "again",
                "`app.tasks.t.<locals>.store`",
            ),
        )
    },
    "calls a function that makes an object with such a default": (
        (
            f"{DATACLASSES}shared = create_engine(make_settings())\n@dataclass\nclass Repo:\n"
            "    session: Session = field(default_factory=lambda: create_session(shared))\n"
            f"{TASK}        go()\ndef go():\n    Repo().session.flush()\n"
        ),
        "CV042",
        "it calls `app.tasks.go`, which uses `app.tasks.shared`",
    ),
    **{
        f"uses an object of the module that gives a session to another one: {made}": (
            (
                f"{DATACLASSES}from functools import cache\n@dataclass\nclass Notes:\n    {session}\n"
                "    def store(self, n):\n        self.session.add(n)\n        self.session.flush()\n"
                f"def new():\n    return create_session(create_engine(make_settings()))\n{made}\n"
                f"{TASK}        {used}.store(1)\n@queue.task\ndef u(x):\n{PLAIN_BODY}        Notes(db).store(1)\n"
            ),
            "CV042",
            "it uses `app.tasks.kept`",
        )
        for session, made, used in (
            (
                "session: Session",
                "class Hub:\n    def __init__(self):\n        self.notes = Notes(new())\nkept = Hub()",
                "kept.notes",
            ),
            (
                "session: Session",
                (
                    "class Hub:\n    def __init__(self):\n        notes = Notes(session=new())\n"
                    "        self.notes = notes\nclass More(Hub): ...\nkept = More()"
                ),
                "kept.notes",
            ),
            (
                "session: Session",
                (
                    "class Hub:\n    def __init__(self):\n        self.notes = Notes(new())\n"
                    "@cache\ndef kept():\n    return Hub()"
                ),
                "kept().notes",
            ),
            ("session: Session = field(default_factory=new)", "kept = Notes()", "kept"),
            ("session: Session = field(default_factory=lambda: new())", "kept = Notes()", "kept"),
        )
    },
    **{
        f"uses an object of the module that makes its session later: {made}": (
            (
                "from sqlalchemy.orm import Session\nclass Hub:\n    def __init__(self):\n        self.kept = None\n"
                f"    def load(self):\n        if self.kept is None:\n            {made}\n        {used}\n"
                f"kept = Hub()\n{TASK}        kept.load()\n"
            ),
            "CV042",
            "it uses `app.tasks.kept`",
        )
        for made, used in (
            ("self.kept = create_session(create_engine(make_settings()))", "return self.kept.scalar(1)"),
            ("made = create_engine(make_settings()); self.kept = made", "return create_session(self.kept).scalar(1)"),
        )
    },
    "uses an engine that the module only declares": (
        (
            f"from sqlalchemy.ext.asyncio import AsyncEngine\nshared: AsyncEngine\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
            "        log(shared)\n"
        ),
        "CV042",
        "it uses `app.tasks.shared`",
    ),
    "uses an engine of the module as well": (
        (
            f"shared = create_engine(make_settings())\n@queue.task\ndef t(x):\n{PLAIN_BODY}"
            "        with shared.connect() as c:\n            c.scalar(1)\n"
        ),
        "CV042",
        "it uses `app.tasks.shared`",
    ),
    **{
        f"uses what a function keeps, under {cache}": (
            (
                "from functools import cache, lru_cache\nfrom kwik.database import create_session_factory\n"
                f"@{cache}\ndef kept():\n    return {made}\n@queue.task\ndef t(x):\n"
                f"{PLAIN_BODY}        go()\ndef go():\n    with {used} as other:\n        other.scalar(1)\n"
            ),
            "CV042",
            "it calls `app.tasks.go`, which uses `app.tasks.kept`",
        )
        for cache, made, used in (
            ("lru_cache", "create_engine(make_settings())", "create_session(kept())"),
            ("lru_cache(maxsize=1)", "create_engine(make_settings())", "kept().connect()"),
            ("cache", "create_session_factory(create_engine(make_settings()))", "kept()()"),
        )
    },
    "uses what a function keeps itself": (
        (
            "from functools import cache\n@cache\ndef kept():\n    return create_engine(make_settings())\n"
            f"@queue.task\ndef t(x):\n{PLAIN_BODY}        with kept().connect() as c:\n            c.scalar(1)\n"
        ),
        "CV042",
        "it uses `app.tasks.kept`",
    ),
    "settings from outside": (
        f"@queue.task\ndef t(x):\n    engine = create_engine(x)\n    s = create_session(engine)\n    {SCOPE}",
        "CV042",
        "the settings of the runner `app.jobs.runner`",
    ),
}


CONFIG = (
    "import os\nfrom functools import cache, lru_cache\nfrom vendor import patched\nclass Settings:\n"
    "    def __init__(self, url='x', **options):\n        self.url = url\n"
    "    def use(self, url):\n        self.url = url\n"
    "    @classmethod\n    def load(cls):\n        return cls()\nclass Archive(Settings): ...\n"
    "def make_settings():\n    return Settings()\n"
    "def other_settings():\n    'Say it.'\n    return Settings()\n"
    "@cache\ndef cached():\n    return Settings()\n"
    "@lru_cache(maxsize=1)\ndef kept():\n    'Say it.'\n    return Settings()\n"
    "@cache\ndef cached_archive():\n    settings = Settings()\n    settings.url = 'archive'\n    return settings\n"
    "@patched\ndef patched_settings():\n    return Settings()\n"
    "def archive_settings():\n    settings = make_settings()\n    settings.url = 'archive'\n    return settings\n"
    "def environment_settings():\n    os.environ['URL'] = 'archive'\n    return Settings()\n"
    "def of(name):\n    return Settings(name)\n"
    "class Holder:\n    def __init__(self, url):\n        self.settings = Settings(url)\n"
    "    def load(self):\n        return self.settings\n    def make(self):\n        return Settings()\n"
    "first = Holder('x')\nsecond = Holder('archive')\nsettings = make_settings()\n"
    "def current():\n    return settings\n"
    "def nothing():\n    return\n"
    "if patched:\n    def defined():\n        return Settings()\nelse:\n    def defined():\n        return Archive()\n"
    "def either():\n    if patched:\n        return make_settings()\n    return Settings('archive')\n"
)
CONFIG_NAMES = (
    "import vendor.config\nfrom app import jobs\nfrom app.config import (\n"
    "    Archive, Settings, archive_settings, cached, cached_archive, current, defined, either, environment_settings,\n"
    "    first, kept, make_settings, nothing, of, other_settings, patched_settings, second, settings\n)\n"
)
SETTINGS = {
    "the class itself": ("Settings", "Settings()"),
    "a function that makes the class": ("Settings", "make_settings()"),
    "two functions that make the class": ("other_settings", "make_settings()"),
    "a variable of a module": ("lambda: settings", "settings"),
    "a variable that a function gives": ("current", "settings"),
    "a cached function": ("lambda: cached()", "cached()"),
    "a cached function that makes the class": ("Settings", "cached()"),
    "a cached function of the runner": ("kept", "Settings()"),
    "a named argument": ("settings_factory=make_settings", "make_settings()"),
    "a function that does more": ("archive_settings", "archive_settings()"),
    "a method of a class": ("Settings.load", "Settings.load()"),
    "a function that another module imports": ("make_settings", "jobs.make_settings()"),
    "a class in a module outside": ("vendor.config.Settings", "vendor.config.Settings()"),
    "equal arguments": ("lambda: Settings('y', files=('a', 'b'))", 'Settings("y", files=("a", "b"))'),
    "arguments in another order": ("lambda: Settings('y', a=1, b=2)", "Settings('y', b=2, a=1)"),
    "an equal argument in a function": ("lambda: of('y')", "of('y')"),
}


def _with_settings(tmp_path: Path, given: str, *used: str, more: str = "", before: str = "") -> Project:
    """Convert a task for each of ``used``, which it gives to ``create_engine``, and a runner made with ``given``."""
    jobs = f"from kwik.runner import AsyncRunner\n{CONFIG_NAMES}runner = AsyncRunner({given})\n"
    tasks = "".join(
        TASK.replace("def t(", f"def {name}(").replace(ENGINE, f"{before}engine = create_engine({one})")
        for name, one in zip("tuv", used, strict=False)
    )
    return _convert(tmp_path, f"{CONFIG_NAMES}{tasks}", jobs=jobs, config=CONFIG, more=more)


@pytest.mark.parametrize("name", SETTINGS)
def test_settings_that_are_those_of_the_runner(tmp_path: Path, name: str) -> None:
    """The runner may be given in another way what the engine of the task is."""
    converted = _with_settings(tmp_path, *SETTINGS[name])
    assert converted.codes == []
    assert "return runner.run(_t_body, x)" in converted.files["src/app/tasks.py"]


OTHER_SETTINGS = {
    "a function that changes them": ("make_settings", "archive_settings()"),
    "a function of the runner that changes them": ("archive_settings", "make_settings()"),
    "a cached function that changes them": ("Settings", "cached_archive()"),
    "a function that changes the environment": ("make_settings", "environment_settings()"),
    "a function under a decorator": ("Settings", "patched_settings()"),
    "a function with two results": ("make_settings", "either()"),
    "a function that is defined twice": ("Settings", "defined()"),
    "a variable that a function fills": ("make_settings", "settings"),
    "a variable of the runner that a function fills": ("lambda: settings", "make_settings()"),
    "other arguments": ("lambda: Settings('y')", "Settings('z')"),
    "arguments in another place": ("lambda: Settings('y', 'z')", "Settings('z', 'y')"),
    "an argument more": ("lambda: Settings('y')", "Settings('y', files='a')"),
    "an argument under another name": ("lambda: Settings(url='y')", "Settings(name='y')"),
    "a function that gives nothing": ("make_settings", "nothing()"),
    "a function with an argument": ("Settings", "of('archive')"),
}


@pytest.mark.parametrize("name", OTHER_SETTINGS)
def test_settings_that_may_be_others(tmp_path: Path, name: str) -> None:
    """A task keeps its engine unless both name the same thing, and the runner is what has to change for them all."""
    given, used = OTHER_SETTINGS[name]
    for count, tasks in ((1, "1 task is"), (2, "2 tasks are")):
        converted = _with_settings(tmp_path / str(count), given, *[used] * count)
        [entry] = converted.entries
        assert (entry.code, entry.path.name, entry.line) == ("CV043", "jobs.py", CONFIG_NAMES.count("\n") + 2)
        assert "`app.jobs.runner`" in entry.message
        assert f"the settings that the tasks give to `create_engine`, and {tasks} not split" in entry.message
        assert "when the call has arguments, put it into a function that both use" in str(entry.fix)
        assert "for another database, make a runner with its settings" in str(entry.fix)
        assert "runner.run(" not in converted.files["src/app/tasks.py"]


UNKNOWN_SETTINGS = {
    "arguments that are not literals": ("make_settings", "Settings(x)"),
    "arguments in a dictionary": ("lambda: Settings({'url': 'y'})", "Settings(**{'url': 'y'})"),
    "a method of an object": ("make_settings", "second.load()"),
    "a method of an object that another class may have": ("Settings", "second.make()"),
    "a method of another class": ("Settings.load", "Archive.load()"),
    "an attribute of an object": ("make_settings", "second.settings"),
}


@pytest.mark.parametrize("name", UNKNOWN_SETTINGS)
def test_settings_that_are_not_known(tmp_path: Path, name: str) -> None:
    """Another runner would not help, so the entry is for the task."""
    converted = _with_settings(tmp_path, *UNKNOWN_SETTINGS[name])
    [entry] = converted.entries
    assert (entry.code, entry.path.name) == ("CV042", "tasks.py")
    assert "the settings of the runner `app.jobs.runner`" in entry.message
    assert "for another database, make a runner with its settings" in str(entry.fix)


@pytest.mark.parametrize(
    ("given", "before"),
    [
        ("Settings", "own = Settings()"),
        ("make_settings", "own: Settings = make_settings()"),
        ("cached", "own = cached()"),
        ("cached", "own = Settings()"),
        ("Settings", "own = cached()\nlog(own.url, x[own.url], own.names['a'])"),
        ("lambda: settings", "own = settings"),
        ("lambda: settings", "own = jobs.settings"),
        ("lambda: settings", "from app.config import settings as own"),
    ],
)
def test_settings_in_a_variable_of_the_task(tmp_path: Path, given: str, before: str) -> None:
    """It counts as what it was given, when the task has only read its attributes since."""
    converted = _with_settings(tmp_path, given, "own", before=f"{before}\n".replace("\n", "\n    "))
    assert converted.codes == []
    assert ("own" in converted.files["src/app/tasks.py"].partition("async def _t_body")[2]) == ("log" in before)


@pytest.mark.parametrize(
    "change",
    [
        "own.use('archive')",
        "own.url = 'archive'",
        "own.url += 'archive'",
        "own.nested.url = 'archive'",
        "own.names['url'] = 'archive'",
        "own.nested.use('archive')",
        "del own.url",
        "use = own.use\nuse('archive')",
        "log(own)",
        "other = own",
        "log(f'{own}')",
        "own = archive_settings()",
        "if x:\n    own = archive_settings()",
        "from app.config import settings as own",
        "def change():\n    own.use('archive')\nchange()",
        "def change():\n    nonlocal own\n    own = archive_settings()\nchange()",
        "with log(own):\n    pass",
    ],
)
def test_settings_that_the_task_may_have_changed(tmp_path: Path, change: str) -> None:
    """The task is left, whatever the runner has."""
    before = f"own = Settings()\n{change}\n".replace("\n", "\n    ")
    [entry] = _with_settings(tmp_path, "Settings", "own", before=before).entries
    assert (entry.code, entry.path.name) == ("CV042", "tasks.py")
    assert "the settings of the runner `app.jobs.runner`" in entry.message


@pytest.mark.parametrize(
    ("used", "codes"),
    [
        (("settings", "make_settings()"), {"t": "CV042"}),
        (("settings", "archive_settings()"), {"t": "CV042", "u": "CV042"}),
        (("settings", "Settings(x)", "settings"), {"runner": "CV043", "u": "CV042"}),
        (("cached()", "kept()"), {"runner": "CV043"}),
    ],
)
def test_tasks_with_different_settings(tmp_path: Path, used: tuple[str, ...], codes: dict[str, str]) -> None:
    """No runner is right for them all, so each has an entry of its own; what they have in common counts."""
    given = "make_settings" if used[0] == "settings" else "archive_settings"
    converted = _with_settings(tmp_path, given, *used)
    found = {
        str(re.findall(r"`app\.(?:tasks|jobs)\.(\w+)`", entry.message)[0]): entry.code for entry in converted.entries
    }
    assert (found, len(converted.entries)) == (codes, len(codes))


@pytest.mark.parametrize(
    ("called", "codes"),
    [("runner", ["CV042", "CV042"]), ("jobs.runner", ["CV042", "CV042"]), ("second", ["CV043"]), ("other", ["CV043"])],
)
def test_a_runner_that_is_called_already(tmp_path: Path, called: str, codes: list[str]) -> None:
    """Tasks that agree do not ask for a change of a runner that is in use; a call of another one says nothing of it."""
    more = (
        "from kwik.runner import AsyncRunner\nfrom app import jobs\nfrom app.config import archive_settings\n"
        "from app.jobs import runner\nsecond = AsyncRunner(archive_settings)\n"
        f"def script(other: AsyncRunner):\n    {called}.run(print)\n"
    )
    converted = _with_settings(tmp_path, "make_settings", "archive_settings()", "archive_settings()", more=more)
    assert converted.codes == codes


@pytest.mark.parametrize("change", ["settings.use('archive')", "settings.url = 'archive'", "print(lambda: settings)"])
def test_a_variable_that_the_project_uses(tmp_path: Path, change: str) -> None:
    """It is the same as itself, whatever is done with it, and never what gave it its value."""
    more = f"from app.config import settings\n{change}\n"
    assert _with_settings(tmp_path / "one", "make_settings", "settings", more=more).codes == ["CV043"]
    assert _with_settings(tmp_path / "two", "lambda: settings", "settings", more=more).codes == []


MAKES = {
    "with a function of the project": ("def make(f):\n    return AsyncRunner(f)\nrunner = make(make_settings)\n", 2),
    "with what is not known": ("from vendor import path\nrunner = AsyncRunner(lambda: Settings(path))\n", 1),
    "with a method of an object": (
        "class Own:\n    def load(self): ...\nrunner = AsyncRunner(Own().load)\n",
        2,
    ),
    "with a method of an object that has another name": (
        "class Own:\n    def load(self): ...\nown = Own()\nload = own.load\nrunner = AsyncRunner(load)\n",
        4,
    ),
    "with a function made there": ("from functools import partial\nrunner = AsyncRunner(partial(Settings, 'y'))\n", 1),
    "without settings": ("runner = AsyncRunner(**{})\n", 0),
    "in two ways": ("runner = AsyncRunner(Settings)\nif Settings:\n    runner = AsyncRunner(make_settings)\n", 0),
    "as something else": ("runner = Settings()\n", 0),
}


@pytest.mark.parametrize("name", MAKES)
def test_a_runner_that_cannot_be_read(tmp_path: Path, name: str) -> None:
    """It has one entry, for all the tasks that wait for it; they keep their source."""
    source, line = MAKES[name]
    header = "from kwik.runner import AsyncRunner\nfrom app.config import make_settings\nfrom vendor import Settings\n"
    other = TASK.replace("def t(", "def u(").replace("make_settings()", "x")
    tasks = f"{TASK}{other}@queue.task(bind=True)\ndef v(self):\n{PLAIN_BODY}"
    converted = _convert(tmp_path, tasks, jobs=header + source)
    assert converted.files["src/app/tasks.py"] == HEADER + tasks
    bound, entry = sorted(converted.entries, key=lambda entry: entry.code)
    assert (bound.code, entry.code, entry.path.name) == ("CV040", "CV043", "jobs.py")
    assert entry.line == header.count("\n") + line + 1
    assert "`app.jobs.runner`" in entry.message
    assert "does not show where its settings come from, and 2 tasks are not split" in entry.message


def test_a_runner_from_outside_the_project(tmp_path: Path) -> None:
    """The entry is for the module that the setting names."""
    [entry] = _convert(tmp_path, TASK, jobs="from vendor import runner\n").entries
    assert (entry.code, entry.path.name, entry.line, "1 task " in entry.message) == ("CV043", "jobs.py", 1, True)


@pytest.mark.parametrize(
    ("setting", "fragment"),
    [
        ("", "is not set"),
        ("app.jobs.runner", "is `app.jobs.runner`, which is not a variable"),
        ("app.jobs:other", "is `app.jobs:other`, which is not a variable"),
        ("app.job:runner", "is `app.job:runner`, which is not a variable"),
    ],
)
def test_a_runner_that_is_not_there(tmp_path: Path, setting: str, fragment: str) -> None:
    """The entry says what is wrong with the setting."""
    config = f'[tool.kwik-migrate]\nrunner = "{setting}"\n'
    converted = convert_files(tmp_path, SUPPORT | {"pyproject.toml": config, "src/app/tasks.py": HEADER + TASK})
    [entry] = converted.entries
    assert (entry.code, fragment in entry.message) == ("CV043", True), entry.message


def _task_in(source: str) -> str:
    """Return the text of the task ``t``."""
    found = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef) and node.name == "t"]
    [task] = [node for node in found if node.decorator_list]
    return str(ast.get_source_segment(source, task))


@pytest.mark.parametrize("name", LEFT)
def test_tasks_of_other_shapes(tmp_path: Path, name: str) -> None:
    """Each has one entry, which says what is different, and keeps every line."""
    source, code, fragment = LEFT[name]
    converted = _convert(tmp_path, source)
    [entry] = [
        entry for entry in converted.entries if re.match(r"`app\.tasks\.(\w+\.(<locals>\.)?)?t` ", entry.message)
    ]
    assert (entry.code, fragment in entry.message) == (code, True), entry.message
    assert _task_in(converted.files["src/app/tasks.py"]) == _task_in(source)


API = (
    "from fastapi import APIRouter\nfrom kwik.dependencies import Session as Db\nfrom sqlalchemy import create_engine\n"
    "from sqlalchemy.orm import Session\nrouter = APIRouter()\nold = create_engine(1)\n"
)


@pytest.mark.parametrize(
    ("kept", "call"),
    [
        ("KEPT = {'load': load}", "KEPT['load'](db)"),
        ("class Command:\n    def __init__(self, go):\n        self.go = go\nKEPT = Command(load)", "KEPT.go(db)"),
    ],
)
def test_a_kept_function_that_gets_the_session(tmp_path: Path, kept: str, call: str) -> None:
    """
    The entry of the task is about that call, and the function has none for it.

    It has one when other code does not await it either, and when the task is left for another reason. The analysis has
    the call in its list, as every other one of a coroutine that is left in a task.
    """
    api = (
        f"{API}def load(session: Session):\n    session.flush()\n{kept}\n"
        "@router.get('/')\ndef route(session: Db):\n    load(session)\n"
    )
    source = f"from app.api import KEPT\n{TASK}        {call}\n"
    entries = _convert(tmp_path / "one", source, api=api).entries
    assert [entry.code for entry in entries if "`app.tasks.t`" in entry.message] == ["CV042"]
    assert not any(entry.code == "CV022" for entry in entries)
    files = SUPPORT | {"src/app/tasks.py": HEADER + source, "src/app/api.py": api}
    a = analyse_(tmp_path / "read", project(tmp_path / "read", files))
    check_invariants(a)
    assert ("app.tasks.t", "app.api.load", None) in {(item.holder, item.target, item.code) for item in a.blocked}
    others = {
        "bound": (source.replace("@queue.task\ndef t(x)", "@queue.task(bind=True)\ndef t(self, x)"), ["CV040"]),
        "engine": (f"{source}        create_engine(1)\n", ["CV042"]),
        "untouched": (f"from app.api import KEPT\n@queue.task\ndef t(db):\n    {call}\n", []),
    }
    for name, (other, codes) in others.items():
        entries = _convert(tmp_path / name, other, api=api).entries
        assert [entry.code for entry in entries if "`app.tasks.t`" in entry.message] == ["CV022", *codes], name
    other = f"from app.api import KEPT, Session, old\ndef u():\n    {call.replace('db', 'Session(old)')}\n"
    entries = _convert(tmp_path / "two", source, api=api, other=other).entries
    assert [entry.code for entry in entries if "`app.tasks.t`" in entry.message] == ["CV042"]
    assert [entry.code for entry in entries if "`app.other.u`" in entry.message] == ["CV022"]


def test_a_function_that_gets_sessions_of_both_kinds(tmp_path: Path) -> None:
    """
    In a task that is left both are sync, so the entry of the function names the code that has one of each.

    That is a route, which stays in its thread: the sync session would block the event loop.
    """
    routes = (
        f"{API}def copy(first: Session, second: Session):\n    second.add(first.scalar(1))\n    second.flush()\n"
        "@router.get('/')\ndef route(session: Db):\n    copy(Session(old), session)\n"
    )
    source = (
        "from app.web import Session, copy, old\n"
        f"@queue.task(bind=True)\ndef t(self):\n{PLAIN_BODY}        copy(Session(old), db)\n"
    )
    entries = _convert(tmp_path, source, web=routes).entries
    assert [entry.code for entry in entries] == ["CV040", "CV020", "CV021"]
    assert "from one call in `app.web.route`" in entries[1].message


def test_a_default_in_another_module(tmp_path: Path) -> None:
    """It is read where the class is, and the entry is at the call in the task."""
    repo = (
        f"{HEADER}{DATACLASSES}shared = create_engine(make_settings())\n@dataclass\nclass Repo:\n"
        "    session: Session = field(default_factory=lambda: create_session(shared))\n"
    )
    source = f"from app.repo import Repo\n{TASK}        Repo().session.flush()\n"
    [entry] = _convert(tmp_path, source, repo=repo).entries
    assert (entry.code, entry.line) == ("CV042", (HEADER + source).count("\n"))
    assert "it uses `app.repo.shared`" in entry.message


def test_a_task_that_the_configuration_keeps_sync(tmp_path: Path) -> None:
    """It is a function like any other that stays sync: only what it cannot await is reported."""
    config = f'{SUPPORT["pyproject.toml"]}keep_sync = ["app.tasks"]\n'
    source = (
        f"{HEADER}@queue.task\ndef t(x):\n{PLAIN_BODY}"
        f"@queue.task\ndef u(x):\n{MADE}    with session_scope(session=s):\n        s.flush()\n"
    )
    converted = convert_files(tmp_path, SUPPORT | {"pyproject.toml": config, "src/app/tasks.py": source})
    assert converted.files["src/app/tasks.py"] == source
    [entry] = converted.entries
    assert (entry.code, "`app.tasks.t` uses `kwik.crud" in entry.message) == ("CV022", True)


# -- the code around a task ------------------------------------------------------------------------------------


def test_sync_code_that_calls_a_task(tmp_path: Path) -> None:
    """The task starts an event loop there, so neither the task nor what it calls has to stay sync."""
    files = {
        "pyproject.toml": f'{SUPPORT["pyproject.toml"]}keep_sync = ["app.kept"]\n',
        "src/app/kept.py": "from app.tasks import t\ndef go():\n    t(1)\n",
        "src/app/tasks.py": (
            f"{HEADER}from sqlalchemy.orm import Session\n{TASK}        load(db)\n"
            "def load(session: Session):\n    session.flush()\nif __name__ == '__main__':\n    t(1)\n"
        ),
    }
    converted = convert_files(tmp_path, SUPPORT | files)
    assert converted.codes == []
    changed = converted.files["src/app/tasks.py"]
    assert "        await load(db)\n" in changed
    assert "async def load(session: AsyncSession):\n    await session.flush()\n" in changed


def test_async_code_that_calls_a_task(tmp_path: Path) -> None:
    """The runner cannot start an event loop where one runs: the task is split, and its first such call reported."""
    api = (
        "import asyncio\nfrom fastapi import APIRouter\nfrom app.tasks import t, u\nrouter = APIRouter()\n"
        "@router.get('/1')\ndef sent():\n    t.delay(1)\n    u(1)\n"
        "@router.get('/2')\nasync def apart():\n    await asyncio.to_thread(t, 1)\n"
        "@router.get('/3')\ndef direct():\n    t(1)\n    print(1)\n    t.run(1), t.run(2)\n    t.apply((1,))\n"
        "@router.get('/4')\ndef applied():\n    t.apply((1,))\n"
        "@router.get('/5')\ndef signed():\n    t.s(1)()\n    t.s(1).delay()\n"
    )
    converted = _convert(tmp_path, f"{TASK}@queue.task\ndef u(x): ...\n", api=api)
    [entry] = converted.entries
    assert (entry.code, entry.path.name, entry.line) == (
        "CV042",
        "api.py",
        api[: api.index("    t(1)")].count("\n") + 1,
    )
    assert entry.message.endswith(
        "in `app.api.direct` (lines 14, 16 and 17), `app.api.applied` (line 20) and `app.api.signed` (line 23)"
    )
    assert "runner.run(_t_body, x)" in converted.files["src/app/tasks.py"]
    assert _converted(tmp_path).entries == [entry]


BY_HAND = """
from app.jobs import runner
async def load(x):
    return await crud_users.get(entity_id=x, context=None)
@queue.task(bind=True)
def bound(self, x):
    try:
        return runner.run(load, x)
    except KeyError as error:
        raise self.retry(exc=error)
def plain(x):
    log(x)
    return runner.run(load, int(x))
def main():
    log(plain(1))
    runner.script(load)
"""
"""What the entries of tasks lead to, and a function that is no task; a script may call both."""
SERVES = (
    "import asyncio, functools, threading\nfrom fastapi import APIRouter, BackgroundTasks, Depends, FastAPI\n"
    "from app.jobs import runner\nfrom app.tasks import bound, load, plain\napp = FastAPI()\nrouter = APIRouter()\n"
)


@pytest.mark.parametrize(
    "source",
    [
        "@router.get('/')\nasync def route():\n    return bound(1)  # CV042\n",
        "@router.get('/')\nasync def route():\n    return plain(1)  # CV042\n",
        "@router.get('/')\nasync def route():\n    return bound(1), plain(1)  # CV042 CV042\n",
        # One that stays sync runs in a thread that works for the loop, where the runner refuses to start as well.
        "@router.get('/')\ndef route():\n    return plain(1)  # CV042\n",
        "def helper():\n    return plain(1)  # CV042\n@router.get('/')\ndef route():\n    return helper()\n",
        "@router.get('/')\ndef route():\n    return max([1], key=lambda x: plain(x))  # CV042\n",
        (
            "from starlette.concurrency import run_in_threadpool\n@router.get('/')\nasync def route():\n"
            "    await run_in_threadpool(bound, 1)  # CV042\n    await run_in_threadpool(plain, 1)  # CV042\n"
        ),
        # The function that has the runner is the one that is served.
        "@router.get('/')\ndef route():\n    return runner.run(load, 1)  # CV042\n",
        "@router.get('/')\nasync def route():\n    x = runner.run(load, 1)  # CV042\n    return runner.run(load, x)\n",
        (
            "@router.get('/1')\ndef route():\n    return runner.run(load, 1)  # CV042\n"
            "@router.get('/2')\ndef other():\n    return route()\n"
        ),
        (
            "def get():\n    return runner.run(load, 1)  # CV042\n"
            "@router.get('/')\ndef route(given=Depends(get)):\n    return given\n"
        ),
        (
            "def later():\n    runner.run(load, 1)  # CV042\n"
            "@router.get('/')\ndef route(tasks: BackgroundTasks):\n    tasks.add_task(later)\n"
        ),
        "@app.on_event('startup')\ndef start():\n    runner.run(load, 1)  # CV042\n",
        # Where no loop runs: a thread, a script, a task, and what only code out of sight calls.
        (
            "@router.get('/')\nasync def route():\n    threading.Thread(target=plain, args=(1,)).start()\n"
            "    await asyncio.get_running_loop().run_in_executor(None, plain, 1)\n"
            "    await asyncio.to_thread(lambda: (bound(1), plain(1)))\n"
            "    return await asyncio.to_thread(functools.partial(plain, 1))\n"
        ),
        "@router.get('/')\ndef route():\n    return later(lambda: plain(1))\n",
        "def helper():\n    return plain(1)\nif __name__ == '__main__':\n    helper()\n    runner.run(load, 1)\n",
        "@router.get('/')\ndef route():\n    bound.delay(1)\n    return threading.Thread(target=lambda: plain(1))\n",
        "@router.get('/')\nasync def route():\n    return await load(1)\n",
        "def unused():\n    log = plain(1)\n    return runner.run(load, log)\n",
    ],
)
def test_a_runner_that_starts_where_a_loop_runs(tmp_path: Path, source: str) -> None:
    """It refuses to, whatever else the function does that has it, and whether or not that is a task."""
    files = SUPPORT | {"src/app/tasks.py": f"{HEADER}{BY_HAND}", "src/app/api.py": SERVES + source}
    entries = convert_files(tmp_path, files).entries
    lines = enumerate((SERVES + source).splitlines(), start=1)
    expected = [number for number, line in lines for _ in range(line.count("CV042"))]
    assert [(entry.path.name, entry.line, entry.code) for entry in entries] == [
        ("api.py", line, "CV042") for line in expected
    ]


def test_messages_on_a_runner_that_starts_where_a_loop_runs(tmp_path: Path) -> None:
    """Only a task is called one, and only a task can be sent."""
    source = (
        "@router.get('/1')\nasync def one():\n    return bound(1), plain(1)\n"
        "@router.get('/2')\ndef two():\n    return runner.run(load, 1)\n"
    )
    files = SUPPORT | {"src/app/tasks.py": f"{HEADER}{BY_HAND}", "src/app/api.py": SERVES + source}
    direct, task, plain = sorted(convert_files(tmp_path, files).entries, key=lambda entry: entry.message)
    assert task.message.startswith("`app.tasks.bound` is a task whose runner starts an event loop")
    assert "send it with `.delay(...)`" in (task.fix or "")
    place = "in `app.api.one` (line 9)"
    assert plain.message == (
        f"`app.tasks.plain` starts an event loop with its runner, and it is called where one runs already, {place}"
    )
    assert direct.message == "`app.api.two` starts an event loop with its runner, and it runs where one runs already"
    assert plain.fix == direct.fix
    assert plain.fix == (
        "await there what `load` does, in an `async def` function that takes the session of the caller: the "
        "`transaction` of a runner works only in what the runner runs"
    )


def test_async_code_that_gives_a_task_away(tmp_path: Path) -> None:
    """It has an entry when it calls the task from a table, or gives it to what calls it; what sends it needs none."""
    api = (
        "from fastapi import APIRouter\nfrom app.tasks import TASKS, t\nrouter = APIRouter()\n"
        "def enqueue(task, *args):\n    return task.delay(*args)\n"
        "def later(task, *args):\n    return lambda: task.apply_async(args)\n"
        "def call(task, *args):\n    return task(*args)\n"
        "@router.get('/1')\ndef sent():\n    enqueue(t, 1)\n    later(t, 1)\n    TASKS['t'].delay(1)\n"
        "@router.get('/2')\ndef kept():\n    TASKS['t'](1)\n@router.get('/3')\ndef given():\n    call(t, 1)\n"
    )
    [entry] = _convert(tmp_path, f"{TASK}TASKS = {{'t': t}}\n", api=api).entries
    assert (entry.code, entry.line) == ("CV042", api[: api.index("    TASKS['t'](1)")].count("\n") + 1)
    assert entry.message.endswith("in `app.api.kept` (line 17) and `app.api.given` (line 20)")


EAGER = (
    "queue.conf.task_always_eager = True",
    "queue.conf.update(task_always_eager=x)",
    "queue.conf['task_always_eager'] = True",
    "task_always_eager: bool = True",
    "CELERY_TASK_ALWAYS_EAGER = True",
    "queue.config_from_object({'task_always_eager': True})",
)


@pytest.mark.parametrize("source", EAGER)
def test_tasks_that_run_where_they_are_sent(tmp_path: Path, source: str) -> None:
    """The setting has an entry, and still has it once the tasks are split; without such a task it has none."""
    test = f"from app.tasks import queue\nx = 1\n{source}\n"
    files = SUPPORT | {"src/app/tasks.py": HEADER + TASK, "tests/conftest.py": test}
    [entry] = convert_files(tmp_path / "one", files).entries
    assert (entry.code, entry.path.name, entry.line) == ("CV042", "conftest.py", test.count("\n"))
    assert "`task_always_eager`" in entry.message
    assert _converted(tmp_path / "one").entries == [entry]
    assert convert_files(tmp_path / "two", files | {"src/app/tasks.py": HEADER}).codes == []


@pytest.mark.parametrize(
    "source",
    ["task_always_eager = False", "task_always_eager: bool", "print(queue.conf.task_always_eager)", "eager = True"],
)
def test_a_setting_that_makes_no_task_run_in_place(tmp_path: Path, source: str) -> None:
    """Only one that is set, and not to False."""
    test = f"from app.tasks import queue\n{source}\n"
    assert convert_files(tmp_path, SUPPORT | {"src/app/tasks.py": HEADER + TASK, "tests/conftest.py": test}).codes == []


@pytest.mark.parametrize(
    "given",
    [
        *("queue.task(t)", "queue.task(name='t')(t)", "shared_task(t)"),
        "queue.task(t)\nfrom fastapi import APIRouter\nAPIRouter().get('/')(t)",
    ],
)
def test_a_function_that_is_made_a_task_by_a_call(tmp_path: Path, given: str) -> None:
    """It becomes a coroutine, and the entry says what to give Celery in its place."""
    converted = _convert(tmp_path, f"def t(x):\n{PLAIN_BODY}{given}\n")
    [entry] = converted.entries
    assert (entry.code, "`runner.run(t, ...)`" in str(entry.fix)) == ("CV022", True)
    assert '`name="app.tasks.t"`' in str(entry.fix)
    [again] = _converted(tmp_path).entries
    assert (again.code, again.fix) == (entry.code, entry.fix)


CALLS = {
    "what starts an event loop in a thread": "import asyncio\nfrom threading import Thread\n"
    f"{TASK}        Thread(target=go).start()\n        x.submit(go)\ndef go():\n    asyncio.run(log())\n",
    "what stays sync, with an engine of its own": f"from app.kept import old\n{TASK}        old()\n",
    "a task that uses no database": f"{TASK}        u(1)\n@queue.task\ndef u(x): ...\n",
    "what sends a task": (
        f"from celery import chain\n{TASK}        u.delay(1)\n        t.apply_async((1,))\n        t.s(1).delay()\n"
        "        later = chain(t.s(1), u.s())\n        later()\n        later.apply_async()\n        t.s(1)\n"
        "@queue.task\ndef u(x): ...\n"
    ),
    **{
        f"a task that a function of the project sends: {body}": (
            f"def send(task, *args):\n    {body}\ndef send_all(*tasks):\n    for one in tasks:\n        one.delay(1)\n"
            f"{TASK}        send(u, x)\n        send_all(u, t)\n        TASKS['u'].delay(1)\n"
            "@queue.task\ndef u(x): ...\n@queue.task\ndef v(x):\n"
            f"{PLAIN_BODY}        send(t, x)\n        TASKS['t'].delay(1)\nTASKS = {{'t': t, 'u': u}}\n"
        )
        for body in ("return task.delay(*args)", "log(lambda: task.apply_async(args))", "return log(task.name)")
    },
    "a function that is given to one that only reads its name": (
        f"import asyncio\ndef go():\n    asyncio.run(log())\ndef name(function):\n    return function.__name__\n"
        f"{TASK}        log(name(go))\n"
    ),
    "functions that do nothing with the session, given with it": (
        f"{DATACLASSES}from app.kept import old\n@dataclass\nclass Book:\n    name: str\n"
        "    def title(self):\n        return self.name.title()\n"
        "def every(session: Session, function, *args):\n    return [function(one) for one in args]\n"
        "def name(row):\n    return row.name, row.get('a'), row.get('a', 1), row.get(log), row.close()\n"
        "def typed(row: dict[str, int]):\n    return row.get(1, 2)\ndef keep(session: Session):\n    session.add(1)\n"
        "def keep_it(session):\n    session.add(1)\n"
        "async def hand_made(function, session: Session):\n    await function(session)\n"
        "async def store(session: Session):\n    await session.flush()\n"
        "def note(session: Session, function):\n    log(function.__name__)\n"
        f"{TASK}        every(db, name)\n        every(db, typed)\n        every(db, keep)\n        every(db, old)\n"
        "        every(db, Book, 'a')\n        every(db, lambda session: session.name)\n"
        "        every(db, keep_it)\n        hand_made(store, db)\n"
        "        note(db, store)\n"
    ),
    "an object with the session where only its class or its text counts": (
        "class Notes:\n    def __init__(self, session):\n        self.session = session\n"
        f"{TASK}        notes = Notes(db)\n        assert isinstance(notes, Notes) and bool(notes)\n"
        "        print(notes, repr(notes), id(notes), len(str(notes)), type(notes).__name__)\n"
    ),
    "a parameter that has the name of an engine of the module": (
        f"engine = create_engine(make_settings())\nSIZES = {{'a': 1, 'b': [log(engine)]}}\n"
        f"def go(engine, size=SIZES):\n    log(engine)\n{TASK}        go(1)\n"
    ),
    "what looks like running a signature": (
        f"{TASK}        frame = log(t.delay(1))\n        frame.apply(log)\n        log.run(t)\n"
        "        log(t.s(1)).run()\n"
    ),
    "data of the session in a thread": (
        f"from threading import Thread\n{TASK}        row = db.get(int, 1)\n"
        "        Thread(target=log, args=(row.name,)).start()\n        rows = [one.name for one in db.scalars(1)]\n"
        "        x.submit(log, rows)\n"
    ),
    "the session given to functions that are converted": (
        "import vendor\nfrom abc import ABC\nfrom dataclasses import dataclass\nfrom typing import Generic, TypeVar\n"
        "T = TypeVar('T')\nfrom sqlalchemy import inspect\n"
        "from sqlalchemy.orm import Session\nfrom kwik.crud import AutoCRUD, Context\n"
        "def load(session: Session, n=1):\n    return n\n@vendor.retry\ndef again(session: Session): ...\n"
        "again = vendor.retry(again)\nsame = load\n"
        "class Loader:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    @classmethod\n    def of(cls, session: Session) -> 'Loader':\n        return cls(session)\n"
        "    def load(self, other): ...\n"
        "@dataclass\nclass Pair:\n    session: Session\n"
        "class Users(AutoCRUD): list_allowed_fields = set()\nusers = Users()\n"
        "class Report(vendor.Report):\n    def __init__(self, session: Session):\n        self.session = session\n"
        "class Sales(Report): ...\nclass Mixed(Loader, vendor.Mixin): ...\nclass Shelf(Generic[T], ABC): ...\n"
        f"{TASK}        def store(session: Session, n):\n            return n\n"
        "        store(db, 1)\n        load(db)\n        [load(db, n) for n in x]\n        log(load(session=db))\n"
        "        again(db)\n        same(db)\n        Loader.of(db).load(Loader(db))\n        Pair(db)\n"
        "        ctx = Context(session=db, user=None)\n        users.get(entity_id=1, context=ctx)\n"
        "        inspect(db.get(int, 1))\n        Hook(db)(1)\n"
        "        Report(db)\n        Sales(db)\n        Sales(1).run()\n        Mixed(db)\n        Shelf[int](db)\n"
        "class Hook:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    def __call__(self, n): ...\n"
    ),
    "an object with the session that a context manager gives": (
        "from sqlalchemy.orm import Session\nclass Unit:\n    def __init__(self, session: Session):\n"
        "        self.session = session\n    def __enter__(self):\n        return self\n"
        "    def __exit__(self, *args): ...\n    def load(self, n):\n        return self.session.get(int, n)\n"
        f"{TASK}        with Unit(db) as unit:\n            unit.load(1)\n"
    ),
    "methods of the session that are not awaited, and data of it": (
        f"from kwik.crud import Context\n{TASK}        ctx = Context(session=db, user=None)\n        add = db.add\n"
        "        add(1)\n        list(map(db.add, x))\n        log([one for one in db.new], [ctx.user, db.info])\n"
        "        rows = [db.get(int, 1), db.get(int, 2)]\n        log([rows, rows[0].name])\n"
        "        count = total(db)\n        log({'count': count}, count, len([count]), count.bit_length())\n"
        "def total(session):\n    return log(session)\n"
    ),
    **{
        f"a class with a session that is declared: {declared}": (
            "from dataclasses import dataclass, field\nfrom sqlalchemy.orm import Session\n"
            f"@dataclass\nclass Notes:\n    {declared}\n    def load(self, n):\n"
            f"        return self.session.get(int, n)\n{TASK}        notes = Notes(db)\n        notes.load(1)\n"
            "        notes.session.flush()\n"
        )
        for declared in (
            "session: Session",
            "session: Session | None = None",
            "session: Session = field(repr=False)",
        )
    },
    **{
        f"an object that gets the session in the place of a default: {given}": (
            f"{DATACLASSES}shared = create_engine(make_settings())\ndef new():\n    return create_session(shared)\n"
            f"@dataclass\nclass Notes:\n    session: Session = field(default_factory={default})\n"
            "    names: list[str] = field(default_factory=list)\n"
            f"    def load(self, n):\n        return self.session.get(int, n)\n{TASK}        Notes({given}).load(1)\n"
        )
        for default, given in (("new", "db"), ("new", "session=db"), ("lambda: create_session(shared)", "db, []"))
    },
    "an object whose default is another one of its class": (
        f"{DATACLASSES}@dataclass\nclass Book:\n    size: int\n"
        "    next: object = field(default_factory=lambda: Book(1) if log(1) else None)\n"
        f"{TASK}        log(Book(1).size)\n"
    ),
    "an object of the task that makes its session later": (
        "from sqlalchemy.orm import Session\nclass Hub:\n    def __init__(self):\n"
        "        self.kept: Session | None = None\n    def load(self):\n        if self.kept is None:\n"
        "            self.kept = create_session(create_engine(make_settings()))\n        return self.kept.scalar(1)\n"
        f"{TASK}        Hub().load()\n"
    ),
    "an object of the module that gets the session of the task": (
        "from sqlalchemy.orm import Session\nclass Hub:\n    session: Session\n    def use(self, session: Session):\n"
        "        self.session = session\n    def load(self):\n        return self.session.scalar(1)\nkept = Hub()\n"
        f"{TASK}        kept.use(db)\n        kept.load()\n"
    ),
    "an object of the module that makes a session for itself": (
        "class Hub:\n    def __init__(self):\n        self.session = create_session(create_engine(make_settings()))\n"
        "    def load(self):\n        with lock(1) as self.key:\n            return self.session.scalar(1)\n"
        f"kept = Hub()\n{TASK}        kept.load()\n"
    ),
    "an object that gets the session later": (
        "from sqlalchemy.orm import Session\nclass Loader:\n    session: Session\n    def load(self, n):\n"
        "        return self.session.get(int, n)\nclass Shelf:\n    loader: Loader\n"
        f"{TASK}        loader = Loader()\n        loader.session = db\n        loader.load(1)\n"
        "        shelf = Shelf()\n        shelf.loader = loader\n        shelf.loader.load(1)\n"
    ),
    "methods of objects with the session": (
        "import vendor\nfrom functools import cache\nfrom sqlalchemy.orm import Session\n"
        "from kwik.crud import Context\n"
        "class Loader:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "        self.rows, self.hook = [], vendor.hook()\n"
        "    @cache\n    def label(self, n): ...\n    def load(self, n):\n        return self.session.get(int, n)\n"
        "class Mixed(Loader, vendor.Mixin): ...\n"
        "class Shelf:\n    def __init__(self, session: Session):\n        self.loader = Loader(session)\n"
        f"{TASK}        Mixed(db).load(1)\n        shelf = Shelf(db)\n        shelf.loader.load(1)\n"
        "        shelf.loader.rows.append(1)\n        shelf.loader.hook.run()\n"
        "        shelf.loader.label.cache_clear()\n        shelf.loader.session.flush()\n"
        "        Context(session=db, user=None).session.flush()\n"
    ),
    "data that a module makes with an engine": (
        "def size(engine):\n    return log(engine)\nSIZE = size(create_engine(make_settings()))\n"
        f"{TASK}        go()\ndef go():\n    log(SIZE)\n"
    ),
    "data in what goes to another library": (
        f"from functools import partial\nfrom itertools import repeat, starmap\n{TASK}"
        "        rows = [row.name for row in db.scalars(1)]\n        log(len([1, 2]), len(rows), repeat(1))\n"
        "        list(starmap(log, zip(repeat(rows), x)))\n        x.map(log, [db.get(int, n) for n in x])\n"
        "        log(partial(log, db.get(int, 1)), db.get(int, 1).name)\n        log({n: n for n in x}, db.info)\n"
        "        x.name = x['name'] = db.get(int, 1).name\n        x.add = db.add\n        other = db\n"
        "        other.flush()\n        bind = db.get_bind()\n        log(bind.dialect.name, db.bind.url)\n"
    ),
    "what an object with the session has": (
        "class Loader:\n    def __init__(self, session):\n        self.session = session\n        self.size = 1\n"
        "    @property\n    def name(self):\n        return 'a'\n"
        f"{TASK}        loader = Loader(db)\n        log([loader.name, loader.size])\n"
        "        other = Loader(1)\n        log([other])\n"
    ),
    "a function of the task that does not use the session": (
        f"{TASK}        def show(n):\n            log(n)\n        x.submit(show, 1)\n        list(map(show, x))\n"
    ),
    "functions that do not have the session yet": (
        f"from functools import partial\nfrom app import config\n{TASK}"
        "        run = crud_users.get\n        run(entity_id=1, context=None)\n"
        "        log(partial(log, 1), config.make_settings)\n"
    ),
    "a function beside the task that gives a method away": (
        f"from sqlalchemy.orm import Session\n{TASK}def other(session: Session):\n    return [session.flush]\n"
    ),
    "what a function without a cache makes": (
        "def new():\n    return create_engine(make_settings())\n"
        f"{TASK}        go()\ndef go():\n    with new().connect() as c:\n        c.scalar(1)\n"
    ),
}


@pytest.mark.parametrize("name", CALLS)
def test_calls_that_a_split_task_may_have(tmp_path: Path, name: str) -> None:
    """None of these needs the event loop of the task, or another engine in it."""
    kept = (
        f"{HEADER}engine = create_engine(make_settings())\ndef old():\n"
        "    with create_session(engine) as s:\n        return s.scalar(1)\n"
    )
    files = {
        "pyproject.toml": f'{SUPPORT["pyproject.toml"]}keep_sync = ["app.kept"]\n',
        "src/app/kept.py": kept,
        "src/app/tasks.py": f"{HEADER}{CALLS[name]}",
    }
    converted = convert_files(tmp_path, SUPPORT | files)
    assert converted.files["src/app/kept.py"] == kept
    assert converted.entries == []
    assert "return runner.run(_t_body, x)" in converted.files["src/app/tasks.py"]


@pytest.mark.parametrize(
    "use",
    [
        "again(put, 1)",
        "Step(put)\n        Repo(db)",
        "note(put, db)",
        "all_of([put], db)",
        "at_once([put], db)",
        "Own([put]).run(db)",
        "made(Repo, db)",
        "make(Repo, db)\n        Repo(db).put()",
        "make(Repo, 1)",
        "Shelf.of(db).put()",
        "db.get(Repo, 1)",
        "isinstance(Repo(db), Repo)",
        "send(v, db)",
    ],
)
def test_a_function_that_does_not_get_the_session(tmp_path: Path, use: str) -> None:
    """
    A call that passes no session, or is none of the project, or only reads the name of the function, is no obstacle.

    Neither is a coroutine function that gets both, a class whose methods other calls convert, or a task, which has a
    session of its own. The plain function that the first one awaits has the entry for the session that it gets there.
    """
    source = (
        f"import asyncio\nfrom kwik.crud import Context\n{GIVES}"
        "def note(function, session: Session):\n    log(function.__name__)\n"
        "async def all_of(functions, own: Session):\n    for function in functions:\n        await function(own)\n"
        "async def at_once(functions, own: Session):\n    count = len(functions)\n    own.add(count)\n"
        "    await asyncio.gather(*[function(own) for function in functions])\n"
        "class Own:\n    def __init__(self, functions):\n        self.first = functions[0]\n    def note(self):\n"
        "        log(1)\n    async def run(self, own: Session):\n        self.note()\n        await self.first(own)\n"
        "async def made(make, own: Session):\n    def note():\n        log(1)\n    note()\n    await make(own)\n"
        "class Shelf(Repo):\n    @classmethod\n    def of(cls, own: Session) -> 'Shelf':\n        return cls(own)\n"
        "    def other(self):\n        self.session.flush()\n"
        "def send(task, session: Session):\n    log(lambda: task.delay(session.info))\n"
        "def mark(session: Session):\n    session.flush()\n"
        f"{TASK}        {use}\n@queue.task\ndef v(x):\n{PLAIN_BODY}        mark(db)\n"
    )
    converted = _convert(tmp_path, source)
    assert {entry.code for entry in converted.entries} <= {"CV021"}
    given = [entry for entry in converted.entries if "`app.tasks.all_of` gives an async session" in entry.message]
    assert [entry.severity for entry in given] == ["edit"] * use.startswith("all_of")
    assert "return runner.run(_t_body, x)" in converted.files["src/app/tasks.py"]


LOOP = "import asyncio\nfrom fastapi import APIRouter\nfrom kwik.crud import crud_users\nfrom app.kept import old\n"
LOOP += (
    "router = APIRouter()\nasync def load(n):\n    return n\ndef tell(n):\n    {}\ndef pick(n):\n    return tell(n)\n"
)
LOOPS = {
    "a function that a coroutine calls": ("asyncio.run(load(n))", "tell(1)", True),
    "one that is converted for something else as well": (f"{GET}\n    asyncio.run(load(n))", "pick(1)", True),
    "one that starts it in another way too": (
        "asyncio.run(load(n))\n    asyncio.run(*[load(n)])",
        "tell(1)",
        False,
    ),
    "one that only the task calls": ("asyncio.run(load(n))", "load(1)", False),
}
"""What a function that starts an event loop has, what a coroutine calls, and whether ``await`` takes its place."""


@pytest.mark.parametrize("name", LOOPS)
def test_a_task_beside_an_event_loop_that_the_conversion_takes_out(tmp_path: Path, name: str) -> None:
    """The task is split in the first run then, as it would be in the next one, and else it is left in both."""
    body, called, is_split = LOOPS[name]
    source = f"{LOOP.format(body)}@router.get('/')\nasync def route():\n    await load(2)\n    {called}\n"
    files = {"loops": source, "kept": "def old(): ...\n"}
    converted = _convert(tmp_path, f"from app.loops import tell\n{TASK}        tell(x)\n", **files)
    task = converted.files["src/app/tasks.py"]
    assert ("        await tell(x)\n" in task, "return runner.run(_t_body, x)" in task) == (is_split, is_split)
    assert ("CV042" in converted.codes) == (not is_split)


def test_a_coroutine_that_a_task_keeps(tmp_path: Path) -> None:
    """The function was ``async def`` before: its coroutine may be meant in an attribute, and cannot be in a result."""
    source = f"async def tell(n):\n    return n\n{TASK}        log.later = tell(1)\n        return [tell(2)]\n"
    converted = _convert(tmp_path, source)
    assert converted.codes == ["CV011"]
    assert "        log.later = tell(1)\n        return [await tell(2)]\n" in converted.files["src/app/tasks.py"]


def test_an_engine_that_a_task_shares_with_a_route(tmp_path: Path) -> None:
    """The task is left, and still is when the engine is an async one already, as in a second conversion."""
    source = f"{TASK}        go()\ndef go():\n    with create_session(shared) as other:\n        other.flush()\n"
    api = "from fastapi import APIRouter\nfrom app.tasks import go\nrouter = APIRouter()\nrouter.get('/')(go)\n"
    converted = _convert(tmp_path, f"shared = create_engine(make_settings())\n{source}", api=api)
    assert "shared = create_async_engine(make_settings())\n" in converted.files["src/app/tasks.py"]
    assert "async def go():\n" in converted.files["src/app/tasks.py"]
    [entry] = converted.entries
    assert (entry.code, "it calls `app.tasks.go`, which uses `app.tasks.shared`" in entry.message) == ("CV042", True)


def test_a_test_that_calls_a_task(tmp_path: Path) -> None:
    """Nothing is said of it here."""
    test = "from app.tasks import t\ndef test_t():\n    t(1)\nasync def test_async():\n    t(1)\n"
    files = {"src/app/tasks.py": HEADER + TASK, "tests/test_tasks.py": test}
    assert "CV042" not in convert_files(tmp_path, SUPPORT | files).codes


@pytest.mark.parametrize(
    ("work", "codes"), [("s.scalar(1)", []), (GET, ["CV030"])], ids=["a sync session", "a coroutine"]
)
def test_decorators_of_the_project(tmp_path: Path, work: str, codes: list[str]) -> None:
    """What a decorator does runs around the event loop, with its own session: it has no part in the split."""
    source = (
        "shared = create_engine(make_settings())\ndef timed(function):\n    def wrapper(*args):\n"
        f"        with create_session(shared) as s:\n            {work}\n        return function(*args)\n"
        "    return wrapper\n"
    )
    tasks = f"@queue.task\n@timed\ndef t(x):\n{PLAIN_BODY}@queue.task\n@timed\ndef u(x): ...\n"
    a = analyse_(tmp_path, project(tmp_path, SUPPORT | {"src/app/tasks.py": f"{HEADER}{source}{tasks}"}))
    assert [item.code for item in a.blocked] == codes
    assert {name: task.state for name, task in a.tasks.items()} == {"app.tasks.t": "split", "app.tasks.u": "untouched"}
    changed = _convert(tmp_path, f"{source}{tasks}").files["src/app/tasks.py"]
    assert source in changed
    assert "@queue.task\n@timed\ndef t(x):\n    return runner.run(_t_body, x)\n" in changed


def test_what_the_body_cannot_await(tmp_path: Path) -> None:
    """A task is split like any function is converted: each place that cannot await has its own finding."""
    source = (
        f"from vendor import wrap\n{TASK}        load = lambda: db.scalar(1)\n        load()\n"
        "        sum(db.scalar(n) for n in x)\n"
        f"        wrapped()\n@wrap\ndef wrapped():\n    return {GET}\n"
    )
    a = analyse_(tmp_path, project(tmp_path, SUPPORT | {"src/app/tasks.py": HEADER + source}))
    check_invariants(a)
    assert a.tasks["app.tasks.t"].state == "split"
    assert [(item.holder, item.code) for item in a.blocked] == [
        ("app.tasks.t", "CV030"),
        ("app.tasks.t", "CV034"),
        ("app.tasks.t", "CV022"),
    ]


def test_an_annotation_beside_what_cannot_await(tmp_path: Path) -> None:
    """What is reported in a task does not keep the class of its session."""
    source = (
        f"from sqlalchemy.orm import Session\n{TASK}        sum(db.scalar(n) for n in x)\n        other: Session = db\n"
    )
    assert "        other: AsyncSession = db\n" in _convert(tmp_path, source).files["src/app/tasks.py"]


UNRESOLVED = "class Repo:\n    def load(self, key):\n        return crud_users.get(entity_id=1, context=None)\n"
"""A method that is converted, for calls on objects of which nothing is known."""
REPORTED_ELSEWHERE = [
    # what the report of calls says of code that is not in a task
    ("x.load(1)", ["CV010"]),
    (f"log(lambda: {GET})", ["CV030"]),
    ("any(db.scalar(n) for n in x)", ["CV034"]),
    ("log(lambda: x.load(1))", ["CV010"]),
    ("def go():\n            return x.load(1)\n        go()", ["CV010"]),
    # what needs the sync object, or asks for its class
    ("event.listen(db.bind, 'x', log)", ["CV030"]),
    ("event.listen(db, 'after_commit', log)", ["CV072"]),
    ("Base.metadata.create_all(db.get_bind())", ["CV030"]),
    ("log(isinstance(x, Session))", ["CV033"]),
    ("log(create_session)", ["CV011"]),
    ("listens(db)", ["CV072"]),
    ("Audit(db)", ["CV030"]),
    ("creates(db)", ["CV030"]),
    ("asks(db)", ["CV033"]),
    ("made(create_session)", ["CV011"]),
]
IN_REPO = (
    "from sqlalchemy import event\nfrom sqlalchemy.orm import Session\nfrom app.models import Base\n"
    "def listens(s):\n    event.listen(s, 'after_commit', log)\n"
    "class Audit:\n    def __init__(self, s):\n        self.s = s\n        event.listen(s, 'before_commit', self.on)\n"
    "    def on(self, s):\n        self.s.scalar(1)\n"
    "def creates(s):\n    Base.metadata.create_all(s.get_bind())\n"
    "def asks(s):\n    return isinstance(s, Session)\n"
    "def made(new):\n    return new(1).scalar(1)\n"
)
"""Functions of another module that a task gives its session, or a factory of kwik."""
REASONS = {
    "CV040": "@queue.task(bind=True)\ndef t(self, x):\n",
    "CV041": f"{ENGINE}\n@queue.task\ndef t(x):\n    asyncio.run(log(1))\n",
    "CV042": f"{ENGINE}\n@queue.task\ndef t(x):\n",
    "CV043": "@queue.task\ndef t(x):\n",
}
"""The start of a task for each reason to leave it; the engine of a module is one."""


@pytest.mark.parametrize("code", REASONS)
@pytest.mark.parametrize(("line", "codes"), REPORTED_ELSEWHERE)
def test_a_task_that_is_left_has_one_entry(tmp_path: Path, line: str, codes: list[str], code: str) -> None:
    """No report says more of what is in it: once the task is split, what is left to do there has its own entries."""
    body = PLAIN_BODY if code in {"CV040", "CV043"} else PLAIN_BODY.partition("\n")[2]
    source = f"import asyncio\nfrom app.repo import *\n{REASONS[code]}{body}        {line}\n"
    files = SUPPORT | {"src/app/repo.py": HEADER + IN_REPO + UNRESOLVED, "src/app/tasks.py": HEADER + source}
    files["src/app/models.py"] = "from kwik.models import Base\n"
    if code == "CV043":
        files["pyproject.toml"] = ""
    left = convert_files(tmp_path / "left", files)
    assert left.codes == [code]
    again = convert_files(tmp_path / "again", files | left.files)
    assert again.codes == [code]
    if code == "CV043":
        split = convert_files(tmp_path / "split", files | left.files | {"pyproject.toml": SUPPORT["pyproject.toml"]})
        assert split.codes == codes
        assert convert_files(tmp_path / "split", {"pyproject.toml": SUPPORT["pyproject.toml"]}).codes == codes


GIVES_AWAY = [
    "log(asyncio.gather(asyncio.to_thread(db.scalar, 1), asyncio.to_thread(db.scalar, 2)))",
    "log(asyncio.to_thread(Base.metadata.create_all, db.get_bind()))",
    "log(list(map(db.scalar, x)))",
    "log(db.scalar)",
    "log(db.begin_nested())",
    "log.t = db.begin_nested()\n        log.t.commit()",
    "log.c = db.connection()\n        log.c.execute(1)",
]
"""What a task does with its session that nothing follows: a thread, a function or an object gets it."""


@pytest.mark.parametrize("code", REASONS)
@pytest.mark.parametrize("line", GIVES_AWAY)
def test_a_task_that_gives_its_session_away(tmp_path: Path, line: str, code: str) -> None:
    """It is left for that, whatever else keeps it from being split, and nothing else is said of the line."""
    body = PLAIN_BODY if code in {"CV040", "CV043"} else PLAIN_BODY.partition("\n")[2]
    source = f"import asyncio\nfrom app.models import Base\n{REASONS[code]}{body}        {line}\n"
    files = SUPPORT | {"src/app/tasks.py": HEADER + source, "src/app/models.py": "from kwik.models import Base\n"}
    left = convert_files(tmp_path / "left", files)
    assert left.codes == ["CV042" if code == "CV043" else code]
    assert convert_files(tmp_path / "again", files | left.files).codes == left.codes


PASSES = "def call(function, *args):\n    function(*args)\ndef put(session: Session):\n    session.scalar(1)\n"
KEEPS = (
    "HANDLERS = {}\ndef on(function):\n    HANDLERS['a'] = function\n    return function\n"
    "@on\ndef save(session: Session):\n    session.scalar(1)\n"
)
"""Functions that only a task gives its session: by a call, from a table, or from where a decorator keeps it."""


@pytest.mark.parametrize("code", ["CV042", "CV043"])
@pytest.mark.parametrize(
    ("helpers", "line"),
    [
        (PASSES, "call(put, db)"),
        (PASSES, "log(put, db)"),
        (f"{PASSES}T = {{'a': put}}\n", "T['a'](db)"),
        (
            f"{PASSES}class Spec:\n    def __init__(self, run):\n        self.run = run\nT = [Spec(put)]\n",
            "T[0].run(db)",
        ),
        (f"{PASSES}def job(own: Session, function):\n    function(own)\n", "job(db, put)"),
        (KEEPS, "HANDLERS['a'](db)"),
    ],
)
def test_what_only_a_task_that_is_left_passes_on(tmp_path: Path, helpers: str, line: str, code: str) -> None:
    """The entry of the task says what to do about it: no other one says that nothing in sight runs the function."""
    body = f"{PLAIN_BODY if code == 'CV043' else PLAIN_BODY.partition(chr(10))[2]}        {line}\n"
    files = SUPPORT | {
        "src/app/repo.py": f"{HEADER}from sqlalchemy.orm import Session\n{helpers}",
        "src/app/tasks.py": f"{HEADER}from app.repo import *\n{REASONS[code]}{body}",
    }
    if code == "CV043":
        files["pyproject.toml"] = ""
    left = convert_files(tmp_path / "left", files)
    assert len(left.codes) == 1
    assert convert_files(tmp_path / "again", files | left.files).codes == left.codes
    # Another caller may give it an async session: then it has an entry too.
    others = f"from app.repo import *\n{HEADER}def other(session):\n    {line.replace('db', 'session')}\n"
    assert "CV021" in convert_files(tmp_path / "other", files | {"src/app/other.py": others}).codes


@pytest.mark.parametrize("line", ["add(Session(old), 1)", "log(shared.dispose())", "T[x](1)", "retry(size, 1)"])
def test_a_left_task_beside_what_is_async_already(tmp_path: Path, line: str) -> None:
    """What it does with coroutines and engines of 2.0 waits for the task as well."""
    source = (
        "from sqlalchemy import create_engine as plain\nfrom sqlalchemy.ext.asyncio import AsyncSession\n"
        "from sqlalchemy.orm import Session\nfrom kwik.database import create_async_engine\nold = plain('x')\n"
        "shared = create_async_engine('y')\nasync def add(session: AsyncSession, n):\n    await session.flush()\n"
        f"async def load(n):\n    return await {GET}\ndef size(n):\n    return 1\n"
        "async def retry(function, n):\n    return await function(n)\n"
        f"@queue.task(bind=True)\ndef t(self, x):\n    T = {{'a': load}}\n    {GET}\n    {line}\n"
    )
    assert _convert(tmp_path, source).codes == ["CV040"]


def test_an_object_with_a_session_of_its_own(tmp_path: Path) -> None:
    """In a task it works as before; where async code uses it as well, it blocks the event loop of the application."""
    hub = (
        "class Hub:\n    def __init__(self):\n        self.session = create_session(create_engine(make_settings()))\n"
        "    def load(self):\n        return self.session.scalar(1)\nkept = Hub()\n"
    )
    assert _convert(tmp_path / "task", f"{hub}{TASK}        kept.load()\n").codes == []
    route = f"{hub}{TASK}        kept.load()\nfrom fastapi import APIRouter\nrouter = APIRouter()\n"
    route += f"@router.get('/')\ndef route():\n    {GET}\n    kept.load()\n"
    assert _convert(tmp_path / "both", route).codes == ["CV030"]


@pytest.mark.parametrize("is_split", [True, False])
def test_a_function_in_a_task_with_a_sync_session(tmp_path: Path, *, is_split: bool) -> None:
    """In a task that is split it counts as one in any converted function, in the first run as in the next one."""
    source = (
        "from sqlalchemy import create_engine as plain\nfrom sqlalchemy.orm import Session\nold = plain('x')\n"
        f"{TASK}        def go():\n            with Session(old) as own:\n                own.scalar(1)\n        go()\n"
    )
    files = SUPPORT | {"src/app/tasks.py": HEADER + source} | ({} if is_split else {"pyproject.toml": ""})
    codes = ["CV021" if is_split else "CV043"]
    first = convert_files(tmp_path / "first", files)
    assert first.codes == codes
    assert convert_files(tmp_path / "again", files | first.files).codes == codes


def test_an_unresolved_call_in_a_task(tmp_path: Path) -> None:
    """In one that is split it is awaited in its place; one that reaches nothing else has no entry of its own."""
    files = {"repo": HEADER + UNRESOLVED}
    [entry] = _convert(tmp_path / "split", f"{TASK}        x.load(1)\n", **files).entries
    assert (entry.code, (entry.fix or "").partition(";")[0]) == ("CV010", "if it is, await the call")
    [entry] = _convert(tmp_path / "other", "@queue.task\ndef t(x):\n    x.load(1)\n", **files).entries
    assert (entry.code, entry.message.partition("` in ")[0]) == ("CV010", "`x.load")


@pytest.mark.parametrize(("last", "expected"), [("put(db)", ["CV054"]), ("retry(put, db)", [])])
def test_a_test_beside_a_task_that_is_left_after_all(tmp_path: Path, last: str, expected: list[str]) -> None:
    """What only the split of a task would make async stays sync with it, and so the test of sync code is right."""
    books = (
        "from kwik.database import create_engine, create_session\nfrom sqlalchemy.orm import Session\n"
        "def new_session():\n    return create_session(create_engine(1))\n"
        "def audited():\n    with new_session() as s:\n        s.flush()\n"
        "def retry(f, db):\n    return f(db)\ndef put(db: Session):\n    db.flush()\n"
    )
    task = (
        f"from app.books import audited, put, retry\n@queue.task\ndef t(x):\n    {ENGINE}\n"
        "    s = create_session(engine)\n    with session_scope(session=s, commit=True) as db:\n"
        f"        audited()\n        {last}\n"
    )
    files = SUPPORT | {
        "pyproject.toml": '[tool.kwik-migrate]\nrunner = "app.jobs:runner"\nkeep_sync = ["app.kept"]\n',
        "src/app/kept.py": "from sqlalchemy.orm import Session\ndef total(s: Session):\n    return s.scalar(1)\n",
        "src/app/books.py": books,
        "src/app/tasks.py": HEADER + task,
        "tests/test_m.py": (
            "from app.books import new_session\nfrom app.kept import total\n"
            "def test_a():\n    assert total(new_session()) == 1\n"
        ),
    }
    found = convert_files(tmp_path, files)
    assert [entry.code for entry in found.entries if entry.path.name == "test_m.py"] == expected
    assert ("CV042" in found.codes) is not bool(expected)
