"""
Tests for the pytest plugin that records lazy loads at runtime.

Every inner run uses ``runpytest_subprocess`` (or a subprocess script): the plugin patches SQLAlchemy and
Starlette classes and registers class-level ``Session`` listeners, which must not leak into this process.
"""

import json
from pathlib import Path

import pytest

PLUGIN = ("-p", "kwik_migrate.recorder")
TEST_ADDED_OBJECTS = 2
TEST_ADDED_AFTER_FIRST_REQUEST = 3
ONE_CLASS = 1
WORKERS = 2
WORKER_FILES = ("rec.json.gw0", "rec.json.gw1")

SQLITE_CONFTEST = """
import pytest
from sqlalchemy import ForeignKey, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, configure_mappers
class Base(DeclarativeBase): ...
class Parent(Base):
    __tablename__ = "parent"
    id: Mapped[int] = mapped_column(primary_key=True)
class Child(Base):
    __tablename__ = "child"
    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("parent.id"))
    parent: Mapped[Parent] = relationship()
configure_mappers()   # mappers configured at conftest import, before pytest_configure
@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s
"""

ACCESS_TEST = """
from conftest import Parent, Child
def test_access(session):
    p = Parent(id=1); c = Child(id=1, parent_id=1)
    session.add_all([p, c]); session.flush()
    session.expire(c, ["parent"])
    assert c.parent is p
"""

IDENTITY_MAP_CONFTEST = """
import pytest
from fastapi import FastAPI
from sqlalchemy import ForeignKey, create_engine, insert, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, configure_mappers
from sqlalchemy.pool import StaticPool
class Base(DeclarativeBase): ...
class Parent(Base):
    __tablename__ = "parent"
    id: Mapped[int] = mapped_column(primary_key=True)
class Child(Base):
    __tablename__ = "child"
    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("parent.id"))
    parent: Mapped[Parent] = relationship()
configure_mappers()
CURRENT = {}
app = FastAPI()
@app.get("/load")
def load():
    session = CURRENT["session"]
    children = session.scalars(select(Child)).all()
    session.info.setdefault("kept", []).extend(children)  # the identity map is weak: keep the rows loaded
    return {"count": len(children)}
@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(insert(Child), [{"id": i, "parent_id": 1} for i in (1, 2, 3)])
    with Session(engine) as s:
        CURRENT["session"] = s
        yield s
"""

IDENTITY_MAP_TEST = """
from fastapi.testclient import TestClient
from conftest import Parent, app
def test_requests(session):
    parents = [Parent(id=1), Parent(id=2)]
    session.add_all(parents); session.flush()
    client = TestClient(app)
    assert client.get("/load").json() == {"count": 3}
    third = Parent(id=3)
    session.add(third); session.flush()
    assert client.get("/load").json() == {"count": 3}
"""

COLUMN_TEST = """
from conftest import Parent, Child
def test_column(session):
    session.add_all([Parent(id=1), Child(id=1, parent_id=1)]); session.flush()
    child = session.get(Child, 1)
    session.refresh(child, ["parent_id"])
    session.expire(child, ["parent_id"])
    assert child.parent_id == 1  # column load
"""

NOOP_TESTS = """
def test_one(): pass
def test_two(): pass
"""

UNPATCH_SCRIPT = """
import sys
import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlalchemy.orm.strategies import _LazyLoader
from starlette.testclient import TestClient
original_load = _LazyLoader._load_for_state
original_request = TestClient.request
args = ["-p", "kwik_migrate.recorder", "--kwik-recorder-identity-map", "--kwik-recorder-out=rec.json", "-q"]
code = pytest.main(args)
from conftest import Child
from kwik_migrate import recorder
checks = {
    "exit": code == 0,
    "class": _LazyLoader._load_for_state is original_load,
    "callable": Child.parent.impl.callable_.__func__ is original_load,
    "request": TestClient.request is original_request,
    "execute": not event.contains(Session, "do_orm_execute", recorder._on_execute),
    "begin": not event.contains(Session, "after_begin", recorder._on_begin),
}
print("CHECKS", sorted(name for name, ok in checks.items() if not ok))
"""


def _records(path: Path) -> list[dict[str, object]]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_records_identity_map_many_to_one_after_early_configure(pytester: pytest.Pytester) -> None:
    """A many-to-one load answered from the identity map is recorded, with mappers configured before the plugin."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile(ACCESS_TEST)
    out = pytester.path / "rec.json"
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}")
    result.assert_outcomes(passed=1)
    record = _records(out)[0]
    assert (record["kind"], record["attribute"], record["nodeid"].endswith("test_access")) == (
        "relationship",
        "parent",
        True,
    )
    assert (record["model"], record["owner"]) == ("conftest.Child", "conftest.Child")
    assert record["path"] == str(
        pytester.path.resolve() / "test_records_identity_map_many_to_one_after_early_configure.py"
    )
    assert record["line"] == ACCESS_TEST.splitlines().index("    assert c.parent is p")


def test_records_when_plugin_loads_after_configure(pytester: pytest.Pytester) -> None:
    """A plugin imported after ``configure_mappers()`` still records, by re-pointing ``impl.callable_``."""
    # the plugin is listed in conftest's pytest_plugins, so it is imported after configure_mappers():
    # only the re-pointing of impl.callable_ can catch the load
    pytester.makeconftest(SQLITE_CONFTEST + '\npytest_plugins = ("kwik_migrate.recorder",)\n')
    pytester.makepyfile(ACCESS_TEST)
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert _records(out)[0]["attribute"] == "parent"


def test_identity_map_probe_counts_objects_the_test_added(pytester: pytest.Pytester) -> None:
    """The probe counts only the objects the test added, not the rows the application loaded."""
    pytester.makeconftest(IDENTITY_MAP_CONFTEST)
    pytester.makepyfile(IDENTITY_MAP_TEST)
    out = pytester.path / "rec.json"
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", "--kwik-recorder-identity-map")
    result.assert_outcomes(passed=1)
    records = [r for r in _records(out) if r["kind"] == "identity_map"]
    assert [r["objects"] for r in records] == [TEST_ADDED_OBJECTS, TEST_ADDED_AFTER_FIRST_REQUEST]
    assert [r["classes"] for r in records] == [ONE_CLASS, ONE_CLASS]
    assert all(r["nodeid"].endswith("test_requests") for r in records)


def test_identity_map_probe_off_by_default(pytester: pytest.Pytester) -> None:
    """Without ``--kwik-recorder-identity-map`` no identity-map record is written."""
    pytester.makeconftest(IDENTITY_MAP_CONFTEST)
    pytester.makepyfile(IDENTITY_MAP_TEST)
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert not [r for r in _records(out) if r["kind"] == "identity_map"]


def test_explicit_refresh_not_recorded(pytester: pytest.Pytester) -> None:
    """``Session.refresh`` is an explicit load and is not recorded."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile("""
        from conftest import Parent, Child
        def test_refresh(session):
            session.add_all([Parent(id=1), Child(id=1, parent_id=1)]); session.flush()
            c = session.get(Child, 1); session.refresh(c, ["parent"])
    """)
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert _records(out) == []


def test_column_load_recorded_and_refresh_not(pytester: pytest.Pytester) -> None:
    """Loading an expired column on access is recorded as a column load; the explicit refresh before it is not."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile(test_column=COLUMN_TEST)
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    [record] = _records(out)
    expected_line = COLUMN_TEST.splitlines().index("    assert child.parent_id == 1  # column load")
    assert record == {
        "kind": "column",
        "model": "conftest.Child",
        "owner": "conftest.Child",
        "attribute": "parent_id",
        "path": str(pytester.path.resolve() / "test_column.py"),
        "line": expected_line,
        "nodeid": "test_column.py::test_column",
    }


def test_empty_file_when_nothing_lazy(pytester: pytest.Pytester) -> None:
    """The output file is written even when nothing loads lazily."""
    pytester.makepyfile("def test_noop(): pass")
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert _records(out) == []


def test_default_output_path(pytester: pytest.Pytester) -> None:
    """Without ``--kwik-recorder-out`` the records go to ``.kwik-migrate/lazy-loads.json``."""
    pytester.makepyfile("def test_noop(): pass")
    pytester.runpytest_subprocess(*PLUGIN).assert_outcomes(passed=1)
    assert _records(pytester.path / ".kwik-migrate" / "lazy-loads.json") == []


def test_stale_files_removed_at_session_start(pytester: pytest.Pytester) -> None:
    """Stale worker files from an earlier run are removed; unrelated files next to them are kept."""
    pytester.makepyfile("def test_noop(): pass")
    out = pytester.path / "rec.json"
    out.write_text("stale", encoding="utf-8")
    stale_worker = pytester.path / "rec.json.gw7"
    stale_worker.write_text("stale", encoding="utf-8")
    unrelated = pytester.path / "rec.json.bak"
    unrelated.write_text("keep", encoding="utf-8")
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert _records(out) == []
    assert not stale_worker.exists()
    assert unrelated.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("option", ["--collect-only", "--help", "--fixtures"])
def test_informational_runs_keep_earlier_recordings(pytester: pytest.Pytester, option: str) -> None:
    """A collect-only or help run neither removes earlier recordings nor writes a file."""
    pytester.makepyfile("def test_noop(): pass")
    out = pytester.path / "rec.json"
    out.write_text("[]\n", encoding="utf-8")
    worker = pytester.path / "rec.json.gw0"
    worker.write_text("[]\n", encoding="utf-8")
    absent = pytester.path / "other.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", option)
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={absent}", option)
    assert (out.exists(), worker.exists(), absent.exists()) == (True, True, False)


@pytest.mark.parametrize("option", ["--collect-only", "--setup-plan", "--setup-only"])
def test_informational_runs_under_xdist_neither_fail_nor_touch_files(pytester: pytest.Pytester, option: str) -> None:
    """With xdist the controller and the workers are inactive: no internal error, no file written or removed."""
    pytester.makepyfile(test_noop=NOOP_TESTS)
    out = pytester.path / "rec.json"
    out.write_text("[]\n", encoding="utf-8")
    stale_worker = pytester.path / "rec.json.gw0"
    stale_worker.write_text("[]\n", encoding="utf-8")
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", option, "-n", str(WORKERS))
    assert result.ret != pytest.ExitCode.INTERNAL_ERROR
    result.stdout.no_fnmatch_line("*INTERNALERROR*")
    assert sorted(p.name for p in pytester.path.glob("rec.json*")) == ["rec.json", "rec.json.gw0"]
    assert out.read_text(encoding="utf-8") == stale_worker.read_text(encoding="utf-8") == "[]\n"


def test_xdist_workers_write_one_file_each(pytester: pytest.Pytester) -> None:
    """Under xdist each worker writes ``PATH.<workerid>`` and the controller writes nothing."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile(test_access=ACCESS_TEST, test_noop=NOOP_TESTS)
    out = pytester.path / "rec.json"
    out.write_text("stale", encoding="utf-8")
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", "-n", str(WORKERS))
    result.assert_outcomes(passed=3)
    assert not out.exists()
    records = [r for name in WORKER_FILES for r in _records(pytester.path / name)]
    assert [(r["kind"], r["attribute"], r["nodeid"]) for r in records] == [
        ("relationship", "parent", "test_access.py::test_access")
    ]


def test_xdist_nothing_lazy_writes_empty_list_per_worker(pytester: pytest.Pytester) -> None:
    """Under xdist with no lazy loads every worker writes an empty list."""
    pytester.makepyfile(test_noop=NOOP_TESTS)
    out = pytester.path / "rec.json"
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", "-n", str(WORKERS))
    result.assert_outcomes(passed=2)
    assert not out.exists()
    assert [_records(pytester.path / name) for name in WORKER_FILES] == [[], []]


def test_patches_removed_after_session(pytester: pytest.Pytester) -> None:
    """After the inner session every class patch, re-pointed callable and listener is gone."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile(test_access=ACCESS_TEST)
    script = pytester.makepyfile(run_inner=UNPATCH_SCRIPT)
    result = pytester.runpython(script)
    assert "CHECKS []" in result.stdout.lines


def test_immediate_loader_not_recorded(pytester: pytest.Pytester) -> None:
    """``lazy="immediate"`` loads during the query through the lazy loader; that is eager, not recorded."""
    pytester.makeconftest(SQLITE_CONFTEST.replace("relationship()", 'relationship(lazy="immediate")'))
    pytester.makepyfile("""
        from sqlalchemy import select
        from conftest import Parent, Child
        def test_immediate(session):
            session.add_all([Parent(id=1), Child(id=1, parent_id=1)]); session.flush(); session.expunge_all()
            assert session.scalars(select(Child)).one().parent.id == 1
    """)
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert _records(out) == []


def test_dist_without_workers_records_in_process(pytester: pytest.Pytester) -> None:
    """``--dist load`` without ``-n`` runs the tests in this process, which writes ``PATH``."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile(test_access=ACCESS_TEST)
    out = pytester.path / "rec.json"
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", "--dist", "load")
    result.assert_outcomes(passed=1)
    assert [r["attribute"] for r in _records(out)] == ["parent"]


def test_full_expiry_records_only_columns(pytester: pytest.Pytester) -> None:
    """After a commit expires everything, reading a column records the columns, not the relationships."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile(
        test_commit="""
        from conftest import Parent, Child
        def test_commit(session):
            child = Child(id=1, parent_id=1)
            session.add_all([Parent(id=1), child]); session.commit()
            assert child.parent_id == 1
    """
    )
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert [(r["kind"], r["attribute"]) for r in _records(out)] == [("column", "id"), ("column", "parent_id")]


FAILING_CALL_SITE = """
import kwik_migrate.recorder
def _broken(frame):
    raise ValueError("call site unavailable")
kwik_migrate.recorder._call_site = _broken
"""


def test_recording_failures_are_written_under_xdist(pytester: pytest.Pytester) -> None:
    """A recorder failure leaves the test outcome alone and is written to the worker file as an error record."""
    pytester.makeconftest(SQLITE_CONFTEST + FAILING_CALL_SITE)
    pytester.makepyfile(test_access=ACCESS_TEST, test_noop=NOOP_TESTS)
    out = pytester.path / "rec.json"
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", "-n", str(WORKERS))
    result.assert_outcomes(passed=3)
    records = [r for name in WORKER_FILES for r in _records(pytester.path / name)]
    assert records == [
        {"kind": "error", "message": "ValueError: call site unavailable", "nodeid": "test_access.py::test_access"}
    ]


def test_closed_session_is_freed_without_gc(pytester: pytest.Pytester) -> None:
    """Recording a column load keeps no reference cycle alive: a closed session is freed with gc disabled."""
    pytester.makeconftest(SQLITE_CONFTEST)
    pytester.makepyfile(
        test_gc="""
        import gc
        import weakref
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from conftest import Base, Child, Parent
        def test_freed():
            engine = create_engine("sqlite://")
            Base.metadata.create_all(engine)
            gc.collect()
            gc.disable()
            try:
                session = Session(engine)
                child = Child(id=1, parent_id=1)
                session.add_all([Parent(id=1), child]); session.flush()
                session.expire(child, ["parent_id"])
                assert child.parent_id == 1
                ref = weakref.ref(session)
                session.close()
                del session, child
                assert ref() is None
            finally:
                gc.enable()
    """
    )
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert [r["attribute"] for r in _records(out)] == ["parent_id"]


BROKEN_TEST_CLIENT = """
import sys
class _BrokenTestClient:
    def find_spec(self, name, path=None, target=None):
        if name == "starlette.testclient":
            raise RuntimeError("the test client needs an HTTP client package")
        return None
sys.modules.pop("starlette.testclient", None)
sys.meta_path.insert(0, _BrokenTestClient())
"""


def test_identity_map_probe_without_usable_test_client(pytester: pytest.Pytester) -> None:
    """A test client import that raises ``RuntimeError`` turns the probe off with a warning instead of crashing."""
    pytester.makeconftest(SQLITE_CONFTEST + BROKEN_TEST_CLIENT)
    pytester.makepyfile(test_access=ACCESS_TEST)
    out = pytester.path / "rec.json"
    result = pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}", "--kwik-recorder-identity-map")
    result.assert_outcomes(passed=1, warnings=1)
    result.stdout.fnmatch_lines(["*identity-map probe is off*"])
    assert [r["attribute"] for r in _records(out)] == ["parent"]


def test_load_on_pending_recorded(pytester: pytest.Pytester) -> None:
    """A load on a pending object with ``load_on_pending=True`` is recorded, as SQLAlchemy runs it."""
    pytester.makeconftest(SQLITE_CONFTEST.replace("relationship()", "relationship(load_on_pending=True)"))
    pytester.makepyfile(
        test_pending="""
        from conftest import Parent, Child
        def test_pending(session):
            parent = Parent(id=1)
            session.add(parent); session.flush()
            child = Child(id=1, parent_id=1)
            session.add(child)
            assert child.parent is parent
    """
    )
    out = pytester.path / "rec.json"
    pytester.runpytest_subprocess(*PLUGIN, f"--kwik-recorder-out={out}").assert_outcomes(passed=1)
    assert [(r["kind"], r["attribute"]) for r in _records(out)] == [("relationship", "parent")]
