"""Tests of the pass over tests for the tasks of Celery that are split: their calls, and the names that tests patch."""

from pathlib import Path
from textwrap import dedent

import pytest
from kwik_migrate.convert.analysis import Analysis
from kwik_migrate.convert.celery import split_tasks
from kwik_migrate.convert.tests_rewrite import with_task_calls

from .conftest import analyse_, check_invariants, convert, write_files
from .snippets import Project, convert_files
from .test_tests_graph import of_tests
from .test_tests_rewrite import APP, CLIENTS, entries_at
from .test_tests_rewrite_runs import APP as APP_TO_RUN
from .test_tests_rewrite_runs import check

TASKS = {
    "src/app/tasks.py": """
        from celery import Celery
        from kwik.crud import Context
        from kwik.database import create_engine, create_session, session_scope
        from app.crud import crud_books
        from app.runner import make_settings
        queue, own = Celery("app"), make_settings()
        @queue.task
        def make(number):
            engine = create_engine(make_settings())
            s = create_session(engine)
            with session_scope(session=s, commit=True) as session:
                return crud_books.get(entity_id=number, context=Context(session=session))
    """,
    "src/app/runner.py": """
        from kwik.runner import AsyncRunner
        def make_settings(): return None
        runner = AsyncRunner(make_settings)
    """,
}


def test_a_task_is_called_through_its_body(convert_tests: Path) -> None:
    """The runner refuses to start inside the event loop of the test."""
    out = convert(convert_tests)[CLIENTS]
    assert "async def test_task(task_runner):\n    assert await _plain_body(1)\n" in out
    assert "from app.tasks import _plain_body\n" in out


def test_the_tables_of_the_analysis_hold(tmp_path: Path) -> None:
    """The requests and tasks are uses like all others, and the tasks that are split stay the same."""
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()}
    test = (
        "from app.tasks import make\ndef test_a(client):\n    assert client.get('/').json() == make(1) == make.run(2)\n"
    )
    write_files(tmp_path, files | {"tests/test_a.py": test})
    analysis = analyse_(tmp_path)
    with_tasks = with_task_calls(analysis)
    check_invariants(with_tasks)
    assert [split_tasks(one) for one in (analysis, with_tasks)] == [{"app.tasks.make": "app.tasks._make_body"}] * 2
    assert {"app.tasks._make_body", "kwik.testing.KwikClient.get"} <= set(with_tasks.await_sites.values())


PATCHED_TASKS = """
from celery import Celery
from kwik.crud import Context
from kwik.database import create_engine, create_session, session_scope
from app import config
from app.config import make_own, make_settings
from app.crud import crud_books
LIMIT = 1
queue, own = Celery("app"), make_own()
@queue.task
def make(number):
    engine = create_engine(make_settings())
    s = create_session(engine)
    with session_scope(session=s, commit=True) as session:
        return crud_books.get(entity_id=number, context=Context(session=session))
@queue.task
def make_other(number):
    with session_scope(session=create_session(create_engine(config.make_settings())), commit=True) as session:
        return crud_books.get(entity_id=number, context=Context(session=session))
"""


@pytest.mark.parametrize(
    ("patches", "code"),
    [
        (
            """
            patch("app.tasks.session_scope")
            patch.object(tasks, "create_session")
            monkeypatch.setattr("app.tasks.create_engine", lambda _: None)
            patch("app.tasks.make_settings")
            patch.object(tasks, "make_settings", None)
            monkeypatch.setattr("app.tasks.make_settings", lambda: None)
            monkeypatch.setattr(tasks, "make_settings", lambda: None)
            patch("app.tasks.config.make_settings")
            patch("app.tasks.create_session", lambda _: crud_books.get(entity_id=1, context=None))
            """,
            "CV044",
        ),
        # What the module uses besides is still there, as is what Python has in every module and what another module
        # with a task uses; and what may be missing does not have to be there.
        (
            """
            patch("app.shouting.make_settings")
            patch("app.shouting.make_loud")
            monkeypatch.setattr("app.shouting.create_engine", lambda _: None)
            patch("app.tasks.LIMIT", 2)
            patch("app.tasks.make_own")
            patch("app.tasks.open", mock_open())
            patch("app.tasks.print")
            patch("app.files.open", mock_open())
            patch("app.files.create_engine")
            patch("app.tasks.create_session", create=True)
            monkeypatch.setattr(tasks, "make_settings", None, raising=False)
            """,
            None,
        ),
    ],
)
def test_patched_names_of_tasks(tmp_path: Path, patches: str, code: str | None) -> None:
    """What only the engine and the session needed is gone once the tasks have a runner."""
    lines = dedent(patches).strip().splitlines()
    tests = "".join(f"def test_{number}(monkeypatch): {line}\n" for number, line in enumerate(lines))
    source = (
        f"from unittest.mock import mock_open, patch\nfrom app import tasks\nfrom app.crud import crud_books\n{tests}"
    )
    files = APP | {
        "src/app/config.py": "def make_settings(): return None\ndef make_own(): return None\n",
        "src/app/files.py": """
            from celery import Celery
            from kwik.database import create_engine
            queue = Celery("app")
            @queue.task
            def export(): open("a").read()
            def make(): return create_engine(None).url
        """,
        "src/app/runner.py": """
            from kwik.runner import AsyncRunner
            from app.config import make_settings
            runner = AsyncRunner(make_settings)
        """,
        "src/app/tasks.py": PATCHED_TASKS,
        "src/app/shouting.py": f"""{PATCHED_TASKS.replace("config.make_settings()", "make_loud()")}
def make_loud(): return make_settings()
@queue.task
def shout(): return make_settings().SHOUT
def check(settings): return create_engine(settings).url
""",
        "tests/test_a.py": source,
    }
    found = of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()}))
    assert "async def _make_body(" in found.files["src/app/tasks.py"]
    at = entries_at(found, "test_a", source)
    assert at == ({} if code is None else dict.fromkeys(source.splitlines()[3:], code))


def test_a_test_that_patches_several_names_of_tasks(tmp_path: Path) -> None:
    """It has one finding, also for its decorators."""
    test = """
        from unittest.mock import patch
        from app import tasks
        from app.tasks import make
        @patch("app.tasks.session_scope")
        @patch.object(tasks, "create_session")
        def test_a(create_session, scope):
            with patch("app.tasks.create_engine"):
                make(1)
    """
    files = APP | TASKS | {"tests/test_a.py": test}
    found = of_tests(convert_files(tmp_path, {name: dedent(text).lstrip() for name, text in files.items()}))
    assert entries_at(found, "test_a", test) == {'@patch("app.tasks.session_scope")': "CV044"}
    [entry] = [one for one in found.entries if one.code == "CV044"]
    assert "request the fixture `task_runner`" in (entry.fix or "")
    assert "and `await session.refresh(x)` for each object `x` that the test holds, before it reads" in (
        entry.fix or ""
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("test_a()", "test_a(task_runner)"),
        ("test_a(session)", "test_a(session, task_runner)"),
        ("test_a(session, number=1)", "test_a(session, task_runner, number=1)"),
        ("test_a(*, session)", "test_a(task_runner, *, session)"),
        ("test_a(session: object) -> None", "test_a(session: object, task_runner: None) -> None"),
        ("test_a(\n    session,\n    client,\n)", "test_a(\n    session,\n    client,\n    task_runner,\n)"),
        ("test_a(session, task_runner)", "test_a(session, task_runner)"),
        ("test_a(with_runner)", "test_a(with_runner)"),
    ],
)
def test_the_runner_of_a_test(tmp_path: Path, before: str, after: str) -> None:
    """It is one more parameter, unless the test has it already."""
    test = f"from app.tasks import make\n\n\ndef {before}:\n    make(1)\n"
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()}
    files["tests/conftest.py"] += "@pytest.fixture\ndef with_runner(task_runner): ...\n"
    out = convert_files(tmp_path, files | {"tests/test_a.py": test}).files["tests/test_a.py"]
    assert out == f"from app.tasks import _make_body\n\n\nasync def {after}:\n    await _make_body(1)\n"


def with_tasks(tmp_path: Path, test: str) -> Project:
    """Convert the application with its tasks and one module of tests."""
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()}
    found = of_tests(convert_files(tmp_path, files | {"tests/test_a.py": test}))
    assert "async def _make_body(" in found.files["src/app/tasks.py"]
    return found


@pytest.mark.parametrize(
    "test",
    [
        "def test_a():\n    assert (lambda: make(1))()\n",
        "def test_a():\n    assert sum(make(number) for number in range(2))\n",
        "def test_a():\n    assert make.apply(args=[1]).get()\n",
        "class TestOld(unittest.TestCase):\n    def test_a(self): assert make(1)\n",
        "def run(): return make(1)\nclass TestOld(unittest.TestCase):\n    def setUp(self): run()\n",
        "@pytest.fixture(scope='module')\ndef made(): return make(1)\ndef test_a(made): assert made\n",
    ],
)
def test_tasks_that_run_without_a_loop(tmp_path: Path, test: str) -> None:
    """The runner starts there as before, so there is nothing to change or to report."""
    test = f"import unittest\nimport pytest\nfrom app.tasks import make\n{test}"
    found = with_tasks(tmp_path, test)
    assert found.files["tests/test_a.py"] == test
    assert found.codes == []


LOOPS = """
import pytest
from app.tasks import make
def helper(): return (lambda: make(4))()
def test_a(engine):
    make(1)
    (lambda: make(2))()
    helper()
    sum(make(number) for number in range(2))
    make.apply(args=[5])
@pytest.fixture(scope="module")
def made(engine):
    engine.dispose()
    return make(3)
def run(): return make(6), make.run(7)
@pytest.fixture(scope="module")
def run_twice(engine):
    engine.dispose()
    return run(), make(8)
@pytest.fixture
def prepared(engine): engine.dispose()
def test_b(prepared): make(9)
SCOPE = "function"
@pytest.fixture(scope=SCOPE)
def chosen(engine, task_runner):
    engine.dispose()
    return make(10)
"""
"""Tasks where an event loop runs for another reason, or only because of them."""


def test_a_task_where_a_loop_runs_for_another_reason(tmp_path: Path) -> None:
    """
    What stays in a function that becomes async would start a loop inside another one.

    In a second run the task is split already, and the same is said of each place.
    """
    test = LOOPS.lstrip()
    found = with_tasks(tmp_path, test)
    out = found.files["tests/test_a.py"]
    assert "async def test_a(engine, task_runner):\n    await _make_body(1)\n" in out
    assert "    return await _make_body(3)\n" in out
    assert "async def run(): return await _make_body(6), await _make_body(7)\n" in out
    assert "async def test_b(prepared, task_runner): await _make_body(9)\n" in out
    again = of_tests(convert_files(tmp_path / "again", found.files))
    for project, source in ((found, test), (again, out)):
        at = entries_at(project, "test_a", source).items()
        assert {(line.replace("async ", "").replace("await ", ""), code) for line, code in at} == {
            ("def helper(): return (lambda: make(4))()", "CV042"),
            ("(lambda: make(2))()", "CV042"),
            ("sum(make(number) for number in range(2))", "CV042"),
            ("make.apply(args=[5])", "CV042"),
            ("def made(engine):", "CV042"),
            ("def run_twice(engine):", "CV042"),
            # ``task_runner`` has the tables created for the others.
            ("def prepared(engine): engine.dispose()", "CV083"),
        }
    where = ("make the lambda an `async def` function", "use a list comprehension")
    for how in where:
        assert any(f"in a test with the fixture `task_runner`: {how}" in (entry.fix or "") for entry in found.entries)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        # What takes the place of a coroutine function is called by async code, whatever the test is.
        ("monkeypatch.setattr(services, 'add_book', lambda _: make(1))", "CV042"),
        ("services.add_book = lambda _: make(1)", "CV042"),
        ("monkeypatch.setattr(services, 'one', lambda: make(1))", None),
        ("session.flush(); event.listen(session, 'after_commit', lambda _: make(1))", "CV072"),
        ("Holder()", None),
        ("session.flush(); Holder()", "CV042"),
    ],
)
def test_a_task_in_what_is_called_elsewhere(tmp_path: Path, body: str, code: str | None) -> None:
    """The entry is the one that says what takes the place of the task there."""
    test = (
        "from sqlalchemy import event\nfrom app import services\nfrom app.tasks import make\n"
        "class Holder:\n    def __init__(self):\n        self.one = make(1)\n"
        f"def test_a(monkeypatch, session):\n    {body}\n"
    )
    found = with_tasks(tmp_path, test)
    at = "self.one = make(1)" if "Holder" in body else body
    assert entries_at(found, "test_a", test) == ({} if code is None else {at: code})
    again = of_tests(convert_files(tmp_path / "again", found.files))
    assert again.codes == found.codes


def test_a_task_in_a_test_that_was_corrected(tmp_path: Path) -> None:
    """It was left as a whole, and once it is async the task starts a loop inside another one."""
    kept = "def total(session): return session.scalar(1)\n"
    test = "from app.kept import total\nfrom app.tasks import make\n{}def test_a(session):\n    {}\n    make(1)\n"
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()} | {"src/app/kept.py": kept}
    files["pyproject.toml"] = f'{files["pyproject.toml"]}keep_sync = ["app.kept"]\n'
    for kind in ("async ", ""):
        before = of_tests(convert_files(tmp_path, files | {"tests/test_a.py": test.format(kind, "total(session)")}))
        assert before.codes == ["CV054"]
    corrected = test.format("async ", "await session.run_sync(total)")
    after = of_tests(convert_files(tmp_path / "again", before.files | {"tests/test_a.py": corrected}))
    assert entries_at(after, "test_a", corrected) == {"make(1)": "CV042"}


def test_a_task_that_the_calls_in_tests_would_leave(tmp_path: Path) -> None:
    """
    A test is only given the body of a task that is split in the end.

    When ``helper`` awaits the body, ``test_a`` gives an async session to sync code and is left. Nothing converts
    ``put`` then, which the task passes on with its session, so the task would be left too, and have no body.
    """
    store = (
        "from kwik.database import create_engine, create_session\nfrom sqlalchemy.orm import Session\n"
        "def put(session: Session): session.flush()\ndef retry(f, db): return f(db)\n"
        "def new_session(): return create_session(create_engine(1))\n"
    )
    task = """
        @queue.task
        def store(number):
            engine = create_engine(make_settings())
            s = create_session(engine)
            with session_scope(session=s, commit=True) as session:
                retry(put, session)
    """
    test = """
        from app.kept import total
        from app.store import new_session, put
        from app.tasks import store
        def helper():
            own = new_session()
            store(1)
            total(own)
        def helper_twice(session): helper()
        def made(engine): return new_session()
        def test_a(session):
            put(session)
            helper_twice(made)
        def test_b(session):
            session.flush()
            store(2)
    """
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()}
    files["pyproject.toml"] = f'{files["pyproject.toml"]}keep_sync = ["app.kept"]\n'
    files["src/app/tasks.py"] = f"from app.store import put, retry\n{files['src/app/tasks.py']}{dedent(task)}"
    files |= {
        "src/app/kept.py": "def total(session): return session.scalar(1)\n",
        "src/app/store.py": store,
        "tests/test_a.py": dedent(test).lstrip(),
    }
    found = of_tests(convert_files(tmp_path, files))
    assert "async def _store_body(" in found.files["src/app/tasks.py"]
    assert "_store_body" not in found.files["tests/test_a.py"]
    assert entries_at(found, "test_a", test) == {"store(1)": "CV042", "store(2)": "CV042"}


JOBS = (
    "from celery import Celery\nfrom app.runner import runner\nqueue = Celery('app')\n"
    "async def load(*_, **__): ...\ndef plain(*_): ...\n"
)


def in_jobs(tmp_path: Path, source: str, test: str) -> dict[str, str]:
    """Return the code of each entry of a test that has the module ``app.jobs`` at hand, by its line."""
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()}
    found = of_tests(convert_files(tmp_path, files | {"src/app/jobs.py": JOBS + source, "tests/test_a.py": test}))
    for entry in found.entries:
        assert "`await load(...)` in " in (entry.fix or "")
    return entries_at(found, "test_a", test)


@pytest.mark.parametrize(
    "body",
    [
        "def go(number, *others, by, **more): return runner.run(load, number, *others, by=by, **more)",
        'def go():\n    """Go."""\n    from app.runner import runner\n    return runner.run(load)',
        # One that somebody has split, and that does something else as well.
        "def go(number): return runner.run(load, number + 1)",
        "def go(number): return runner.run(load)",
        "def go(number):\n    number = 2\n    return runner.run(load, number)",
        "def go(): return [runner.run(load)]",
        "def go(): return runner.script(load)",
        "def go():\n    try:\n        return runner.run(load)\n    except KeyError:\n        return None",
    ],
)
@pytest.mark.parametrize("decorator", ["", "@queue.task\n", "@queue.task(bind=True)\n"])
def test_a_function_that_starts_a_runner(tmp_path: Path, body: str, decorator: str) -> None:
    """The runner refuses to start in the event loop of a test, whatever else the function does, and a task or not."""
    body = body.replace("go(", "go(self, " if "bind" in decorator else "go(").replace("(self, )", "(self)")
    test = "from app.jobs import go\nasync def test_a(task_runner):\n    go()\ndef test_b(task_runner):\n    go()\n"
    assert in_jobs(tmp_path, f"{decorator}{body}\n", test) == {"go()": "CV042"}


def test_a_function_that_starts_no_runner(tmp_path: Path) -> None:
    """It has something else that is called ``run``, or nothing at all."""
    source = '@queue.task\ndef go(): """Go."""\ndef other(x): return x.run(load)\n'
    test = "from app.jobs import go, other\nasync def test_a(task_runner):\n    go(), other(1)\n"
    assert in_jobs(tmp_path, source, test) == {}


def test_a_test_that_starts_a_runner(tmp_path: Path) -> None:
    """It does so itself, by a helper, or by what the application has for others; a thread has no loop."""
    source = "def go(x): return runner.run(load, x)\ndef through(x): return go(x)\n"
    test = (
        "import asyncio\nfrom app.jobs import go, load, runner, through\n"
        "def helper():\n    return runner.run(load, 2)\n"
        "async def test_a(task_runner):\n    runner.run(load, 1)\n    helper()\n    through(1)\n"
        "    await asyncio.to_thread(go, 1)\n    await asyncio.to_thread(lambda: go(1))\n    await load(1)\n"
        "def test_b(task_runner):\n    runner.run(load, 3), through(3)\n"
    )
    expected = {"runner.run(load, 1)": "CV042", "return runner.run(load, 2)": "CV042", "through(1)": "CV042"}
    assert in_jobs(tmp_path, source, test) == expected


def test_what_to_do_with_a_function_that_leads_to_a_runner(tmp_path: Path) -> None:
    """What the runner runs is no test of such a function, which becomes a coroutine function, but for a task."""
    source = "def go(x): return runner.run(load, x)\ndef total(): return go(1) + go(2)\n"
    source += "def report(): return total() + 1\n@queue.task\ndef nightly(): return total()\n"
    test = "from app.jobs import go, nightly, report\ndef test_a(session):\n    session.flush()\n    go(1)\n"
    test += "    nightly()\n    report()\n"
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()}
    found = of_tests(convert_files(tmp_path, files | {"src/app/jobs.py": JOBS + source, "tests/test_a.py": test}))
    in_its_place = "`await load(...)` in its place, in a test with the fixture `task_runner`"
    of_report = (
        "make `report` an `async def` function, with `await load(...)` in the place of what starts the runner, and "
        "await it here, in a test with the fixture `task_runner`"
    )
    assert [entry.fix for entry in found.entries] == [in_its_place, in_its_place, of_report]


def test_a_helper_that_runs_a_task_with_and_without_a_loop(tmp_path: Path) -> None:
    """A test of ``unittest`` keeps it sync, and in a test that becomes async its runner would refuse to start."""
    test = (
        "import unittest\nfrom app.tasks import make\ndef run(): return make(1)\n"
        "class TestOld(unittest.TestCase):\n    def test_a(self): assert run()\n"
        "def test_b(session):\n    session.flush()\n    assert run()\n"
    )
    found = with_tasks(tmp_path, test)
    assert found.codes == ["CV054"]
    assert "    def test_a(self): assert run()\n" in found.files["tests/test_a.py"]


def analyse_tasks(root: Path, test: str) -> Analysis:
    """Analyse the application with its tasks and one module of tests."""
    files = {name: dedent(text).lstrip() for name, text in (APP | TASKS).items()}
    write_files(root, files | {"tests/test_a.py": test})
    return analyse_(root)


def test_tasks(tmp_path: Path) -> None:
    """A task runs through its body on the connection of the test, whatever calls it."""
    out = check(
        tmp_path,
        {
            "src/app/files.py": """
                from celery import Celery
                queue = Celery("app")
                @queue.task
                def export(path):
                    with open(path, "w") as file: file.write("a")
                    return path
            """,
            "src/app/loud.py": APP_TO_RUN["src/app/tasks.py"]
            + """
        @queue.task
        def shout(): return make_settings().upper()
            """,
            "tests/test_a.py": """
                import unittest
                from unittest.mock import mock_open, patch
                import pytest
                from app import tasks
                from app.files import export
                from app.loud import shout
                from app.tasks import make

                def test_called(): assert make(1) == 1
                def test_run(admin_context): assert make.run(2) == 2
                def test_module(session: object, number: int = 3): assert tasks.make(number) == 3
                def run_it(number): return make(number)
                def test_helper(): assert run_it(4) == 4
                @pytest.fixture
                def made(): return make(5)
                def test_fixture(made): assert made == 5
                def test_closure():
                    def again(): return make(6)
                    assert again() == 6
                def test_applied(): assert make.apply(args=[7]).get() == 7
                @pytest.mark.parametrize("number", [8])
                def test_given(number): assert make(number) == 8
                def test_applied_in_a_loop(session):
                    session.flush()
                    assert make.apply(args=[9]).get() == 9
                @pytest.fixture(scope="module")
                def once(): return make(10)
                def test_once(once): assert once == 10
                @pytest.fixture(scope="module")
                def late(engine):
                    engine.dispose()
                    return make(12)
                def test_once_in_a_loop(late): assert late == 12
                def test_lambda(): assert (lambda: make(13))() == 13
                class TestOld(unittest.TestCase):
                    def test_old(self): assert make(14) == 14
                def test_file():
                    with patch("app.files.open", mock_open()) as opened: assert export("b") == "b"
                    opened.assert_called_once_with("b", "w")
                def test_settings():
                    with patch("app.loud.make_settings", return_value="a"): assert shout() == "A"
                def test_print():
                    with patch("app.tasks.print") as printed: assert make(15) == 15
                    printed.assert_not_called()
                def test_patched():
                    with patch("app.tasks.create_engine"), patch("app.tasks.create_session") as create:
                        create.return_value.new = []
                        assert make(11) == 11
            """,
        },
        {"test_applied_in_a_loop": "CV042", "test_once_in_a_loop": "CV042", "test_patched": "CV044"},
        {
            "make.apply(args=[9]).get()": "await _make_body(9)",
            "test_applied_in_a_loop(session)": "test_applied_in_a_loop(session, task_runner)",
            '@pytest.fixture(scope="module")\nasync def late(engine)': (
                "@pytest.fixture\nasync def late(engine, task_runner)"
            ),
            """    with patch("app.tasks.create_engine"), patch("app.tasks.create_session") as create:
        create.return_value.new = []
        assert""": "    if True:\n        assert",
        },
    )["tests/test_a.py"]
    assert "from app.tasks import _make_body\n" in out
    assert "from app.tasks import make\n" in out
    assert "async def test_called(task_runner): assert (await _make_body(1)) == 1\n" in out
    assert "async def test_module(session: object, task_runner: None, number: int = 3):" in out
    assert "assert (await tasks._make_body(number)) == 3\n" in out
    assert "async def run_it(number): return await _make_body(number)\n" in out
    assert "def test_applied(): assert make.apply(args=[7]).get() == 7\n" in out
    assert "\ndef once(): return make(10)\n" in out
