"""Tests for functions of the application that nothing async leads to but a test."""

from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis

from .conftest import analyse_, check_invariants, project
from .snippets import HEADER, ROUTE, assert_nothing_left

SIZE = "def size(url):\n    engine = create_engine(url)\n    with engine.connect() as c:\n        return c.scalar(1)\n"
GAUGE = "def register(meter, url):\n    meter.create_gauge(callbacks=[lambda _: [size(url)]])\n"
TEST = "from app.m import size\ndef test_size():\n    assert size('x') > 0\n"


def analyse_with_test(tmp_path: Path, source: str, test: str) -> Analysis:
    """Analyse the module ``app.m`` with one of tests."""
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + source, "tests/test_m.py": test}))
    check_invariants(a)
    assert_nothing_left(a)
    return a


@pytest.mark.parametrize(
    "used",
    [
        GAUGE,
        "def main():\n    print(size('y'))\n",
        "import signal\ndef stop(*_):\n    size('y')\nsignal.signal(1, stop)\n",
        "SIZES = {'a': size}\n",
    ],
)
def test_a_function_that_only_sync_code_uses(tmp_path: Path, used: str) -> None:
    """It makes a session of its own, so it works in the test as it did."""
    a = analyse_with_test(tmp_path, f"{SIZE}{used}{ROUTE}return session.scalar(1)\n", TEST)
    assert a.to_async == {"app.m.route"}
    assert (a.blocked, a.entries) == ((), ())


@pytest.mark.parametrize(
    ("used", "converted"),
    [
        ("", {"app.m.size", "tests.test_m.test_size"}),
        (f"{ROUTE}return size('y')\n", {"app.m.size", "app.m.route", "tests.test_m.test_size"}),
        (f"{GAUGE}{ROUTE}return size('y')\n", {"app.m.size", "app.m.route", "tests.test_m.test_size"}),
    ],
)
def test_a_function_that_the_event_loop_runs(tmp_path: Path, used: str, converted: set[str]) -> None:
    """Async code of the application runs it, or nothing but the test shows what does."""
    a = analyse_with_test(tmp_path, f"{SIZE}{used}", TEST)
    assert a.to_async == converted


def test_a_function_that_uses_the_engine_of_the_module(tmp_path: Path) -> None:
    """What async code uses too becomes async, and the test shows that the function may."""
    source = (
        "engine = create_engine(1)\ndef size():\n    return create_session(engine).scalar(1)\ndef main():\n    size()\n"
    )
    a = analyse_with_test(tmp_path, source, TEST.replace("'x'", ""))
    assert "app.m.size" in a.to_async


def test_a_function_that_a_test_gives_a_factory(tmp_path: Path) -> None:
    """Its session is no more its own than the factory."""
    source = (
        "from collections.abc import Callable\nengine = create_engine(1)\n"
        "def new():\n    return create_session(engine)\n"
        "def count(make: Callable[[], Session]):\n    with make() as s:\n        return s.scalar(1)\n"
        "def main():\n    print(count(new))\n"
    )
    test = "from app.m import count, new\ndef test_count():\n    assert count(new) == 0\n"
    assert "app.m.count" in analyse_with_test(tmp_path, source, test).to_async


def test_a_function_that_a_test_gives_a_session(tmp_path: Path) -> None:
    """It gets the async one of the test, so it is converted with all that calls it."""
    source = "def count(db: Session):\n    return db.scalar(1)\ndef main(db: Session):\n    print(count(db))\n"
    test = "from app.m import count\ndef test_count(session):\n    assert count(session) == 0\n"
    a = analyse_with_test(tmp_path, source, test)
    assert "app.m.count" in a.to_async


@pytest.mark.parametrize("annotation", [": Session", ""])
def test_a_function_that_passes_on_the_session_of_a_test(tmp_path: Path, annotation: str) -> None:
    """It has a session of its own as well, but what it gives to another function is the async one of the test."""
    source = (
        f"def count(db: Session):\n    return db.scalar(1)\n"
        f"def both(db{annotation}):\n    with create_session(create_engine('x')) as own:\n        own.scalar(1)\n"
        "    return count(db)\ndef main(db):\n    print(both(db))\n"
    )
    test = "from app.m import both\ndef test_both(session):\n    assert both(session) == 0\n"
    a = analyse_with_test(tmp_path, source, test)
    assert {"app.m.both", "app.m.count"} <= a.to_async


def test_a_test_does_not_hide_what_the_application_gives_a_function(tmp_path: Path) -> None:
    """A library calls it too, so it stays sync: that a test leads to it takes nothing from its edit."""
    source = (
        "from kwik.dependencies import Session as Db\nfrom vendor import made_of\n"
        "class Spec:\n    def __init__(self, function):\n        self.function = function\n"
        "    def run(self, session: Session):\n        return self.function(session)\n"
        "def leaf(session: Session):\n    return session.scalar(1)\n"
        "def total(session: Db):\n    return 1 + leaf(made_of('x'))\n"
        "class Base:\n    def __init__(self, session: Session):\n        self.session = session\n"
        "    @property\n    def size(self):\n        return total(self.session)\n"
        "class Own(Hook):\n    def _aid(self, session: Session):\n        return total(session)\n"
        "@router.get('/0')\ndef route(session: Db):\n    return 1 + Spec(leaf).run(session)\n"
    )
    test = "from app.m import Base\ndef test_size(session):\n    assert Base(session).size\n"
    a = analyse_with_test(tmp_path, source, test)
    assert "gives an async session to what may be this function" in a.out_of_sight["app.m.leaf"]
