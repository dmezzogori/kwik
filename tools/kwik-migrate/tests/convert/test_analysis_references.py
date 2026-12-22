"""Tests for the functions that are named and not called: in tables, in tests, and given to other functions."""

from pathlib import Path

import pytest
from kwik_migrate.convert.analysis import Analysis

from tests.conftest import write

from .conftest import analyse_, check_invariants, project
from .rewriting import assert_nothing_left
from .snippets import HEADER, KWIK, LOAD, awaited, blocked, codes, names, source_analysis

MORE = LOAD.replace("load", "more")


# -- tables ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    [
        "TABLE = [load, plain, more]",
        "TABLE = (load, more)",
        "TABLE = {'a': load, 'b': more, 'c': None}",
        "TABLE = {'a': [load], 'b': {'c': (more, plain)}}",
        "TABLE = [made(handler=load), made(handler=more, name='x')]",
        "TABLE = made({'a': load, 'b': more})",
        "TABLE = {'a': load, **{'b': more}}",
        "TABLE: dict = {'a': load if made() else more}",
    ],
)
def test_a_table_is_one_finding(tmp_path: Path, table: str) -> None:
    """It names the functions in it that become coroutines, however deep they are."""
    a = source_analysis(tmp_path, f"{LOAD}{MORE}def plain(): ...\n{table}\n")
    assert names(a) == {"load", "more"}
    [entry] = a.entries
    assert (entry.code, "`app.m.load` and `app.m.more` become coroutines" in entry.message) == ("CV022", True)
    assert "plain" not in entry.message
    assert "nothing in sight calls what is in it" in entry.message
    assert "`async_roots`" in (entry.fix or "")
    assert blocked(a) == [("load", "CV022"), ("more", "CV022")]
    assert {item.entry for item in a.blocked} == {entry}


def test_two_tables_with_one_function(tmp_path: Path) -> None:
    """Each is called from somewhere else, and has the finding on its own line."""
    a = source_analysis(tmp_path, f"{LOAD}ONE = [\n    load,\n]\nTWO = [load]\ndef f():\n    load()\n")
    assert [(entry.code, entry.line - HEADER.count("\n")) for entry in a.entries] == [("CV022", 3), ("CV022", 6)]


CALLERS = {
    "TABLE[name](x)": "TABLE = {'a': load}",
    "TABLE.get(name)(x)": "TABLE = {'a': load}",
    "fn = TABLE[name]\n    fn(x)": "TABLE = {'a': load}",
    "for fn in TABLE:\n        fn(x)": "TABLE = [load]",
    "table = TABLE\n    table[name](x)": "TABLE = {'a': load}",
    "for name, fn in TABLE.items():\n        fn(x)": "TABLE = {'a': load}",
    "[fn(x) for fn in TABLE.values()]": "TABLE = {'a': load}",
    "TABLE[name].handler(x)": "TABLE = {'a': made(handler=load)}",
    "TABLE[name]['run'](x)": "TABLE = {'a': {'run': load}}",
}


@pytest.mark.parametrize("call", CALLERS)
def test_the_place_that_calls_what_is_in_a_table(tmp_path: Path, call: str) -> None:
    """The finding names it when it is found."""
    a = source_analysis(tmp_path, f"{LOAD}{CALLERS[call]}\ndef run(name, x):\n    {call}\n")
    [entry] = a.entries
    line = next(n for n, text in enumerate((HEADER + LOAD + CALLERS[call]).splitlines(), 1) if "TABLE" in text)
    assert entry.line == line
    assert "`app.m.run` calls what is in it without awaiting, in line " in entry.message


def test_a_table_in_an_attribute_or_in_another_module(tmp_path: Path) -> None:
    """The variable is followed to where it is read."""
    source = f"{LOAD}class K:\n    def __init__(self):\n        self.table = {{'a': load}}\n"
    for body in ("return self.table[name]()", "table = self.table\n        return table[name]()"):
        a = source_analysis(tmp_path, f"{source}    def run(self, name):\n        {body}\n")
        assert "`app.m.K.run` calls what is in it" in a.entries[0].message
    other = "from app.m import TABLE\nfrom app import m\ndef run(name):\n    {}[name]()\n"
    for name in ("TABLE", "m.TABLE"):
        a = source_analysis(tmp_path, f"{LOAD}TABLE = {{'a': load}}\n", other=other.format(name))
        assert "`app.other.run` calls what is in it" in a.entries[0].message


ASKING = (
    "import inspect\nTABLE = {'a': load}\nasync def run(name):\n    fn = TABLE[name]\n"
    "    if inspect.iscoroutinefunction(fn):\n        return await fn()\n    return fn()\n"
)


@pytest.mark.parametrize(
    ("source", "is_reported"),
    [
        (ASKING, False),
        (ASKING.replace("(fn)", "(TABLE[name])"), False),
        (ASKING.replace("return await fn()", "return fn()"), True),
        (ASKING.replace("(fn)", "(name)"), True),
        (f"{ASKING}def again():\n    TABLE['a']()\n", True),
        ("TABLE = {'a': load}\nasync def run(name):\n    return await TABLE[name]()\n", False),
        # A method of the table calls nothing that is in it.
        ("TABLE = {'a': load}\nasync def run(name):\n    TABLE.clear()\n    await TABLE[name]()\n", False),
        ("TABLE = {'a': load}\nasync def run(name):\n    t = TABLE\n    t.clear()\n    await t[name]()\n", False),
        ("TABLE = {'a': load}\nasync def run(name):\n    TABLE = made()\n    await TABLE[name]()\n", True),
    ],
)
def test_a_table_whose_functions_are_awaited(tmp_path: Path, source: str, *, is_reported: bool) -> None:
    """There is nothing to change where a coroutine function is asked for and awaited."""
    a = source_analysis(tmp_path, LOAD + source)
    assert (names(a), codes(a)) == ({"load"}, ["CV022"] * is_reported)


# -- given to a function of the project ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("receiver", "code", "text"),
    [
        ("def use(fn, x=1):\n    return fn(x)\n", "CV022", "calls it without awaiting it"),
        ("def use(fn):\n    return sorted('ab', key=fn)\n", "CV022", "calls it without awaiting it"),
        ("def use(fn):\n    pool = made()\n    pool.submit(fn, 1)\n", "CV022", "runs it in a thread"),
        ("async def use(fn):\n    return await asyncio.to_thread(fn)\n", "CV022", "runs it in a thread"),
        ("def inner(fn):\n    fn()\ndef use(fn):\n    inner(fn=fn)\n", "CV022", "calls it without awaiting it"),
        (
            "import inspect\ndef use(fn):\n    if inspect.iscoroutinefunction(fn):\n        made()\n    fn()\n",
            "CV022",
            "calls it without awaiting it",
        ),
        ("def use(fn):\n    return fn.__name__\n", None, ""),
        ("def use(fn):\n    return fn.__name__ if callable(fn) and fn is not None else str(fn)\n", None, ""),
        ("def use(fn): ...\n", None, ""),
        ("async def use(fn):\n    return await fn()\n", None, ""),
        ("async def use(fn):\n    return await asyncio.gather(fn(), fn())\n", None, ""),
        (
            (
                "import inspect\nasync def use(fn):\n    if inspect.iscoroutinefunction(fn):\n"
                "        return await fn()\n    return fn()\n"
            ),
            None,
            "",
        ),
        ("def use(fn):\n    return fn\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    made(fn)\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    return lambda: fn()\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    fn = made() or fn\n    fn()\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    fn = made()\n    fn()\n", "CV011", "what it does with it must await it"),
        ("def use(*fns):\n    made()\n", "CV011", "what it does with it must await it"),
        ("@made()\ndef use(fn):\n    made()\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    use(fn)\n", None, ""),
    ],
)
@pytest.mark.parametrize("given", ["load", "partial(load, 1)"])
def test_a_function_that_the_project_gives_to_another(
    tmp_path: Path, receiver: str, code: str | None, text: str, given: str
) -> None:
    """What that one does with it decides, also when the function is called elsewhere."""
    called = "def f():\n    load()\n"
    for source in ("", called):
        a = source_analysis(tmp_path, f"{LOAD}{receiver}{source}def g():\n    use({given})\n")
        assert "load" in names(a)
        assert codes(a) == ([] if code is None else [code])
        assert all("`app.m.use`" in entry.message and text in entry.message for entry in a.entries)


def test_a_method_that_is_given_a_function(tmp_path: Path) -> None:
    """The object comes before the function."""
    source = f"{LOAD}class K:\n    def use(self, fn, other):\n        other()\n        return fn.__name__\nk = K()\n"
    assert codes(source_analysis(tmp_path, f"{source}k.use(load, 1)\n")) == []
    assert codes(source_analysis(tmp_path, f"{source}k.use(1, load)\n")) == ["CV022"]


# -- spies -----------------------------------------------------------------------------------------------------


APP = f"class Rules:\n    def check(self):\n        return {KWIK}\nrules = Rules()\n{LOAD}def plain(): ...\n"
SPY = "    def spy(*args):\n        return load()\n"
IDLE = "    def spy(*args):\n        return 1\n"


def with_test(tmp_path: Path, body: str) -> Analysis:
    """Analyse an application and one test, which has a spy."""
    imports = (
        "import mock\nfrom unittest.mock import AsyncMock, Mock, patch\nfrom app import m\n"
        "from app.m import load, rules\nfrom kwik.crud import crud_users\n"
    )
    write(tmp_path / "pyproject.toml", "")
    files = {"src/app/m.py": HEADER + APP, "tests/test_m.py": f"{imports}def test_a(monkeypatch, mocker):\n{body}\n"}
    a = analyse_(tmp_path, project(tmp_path, files))
    check_invariants(a)
    assert_nothing_left(a)
    return a


@pytest.mark.parametrize(
    "use",
    [
        "monkeypatch.setattr({0}, {1!r}, spy)",
        "monkeypatch.setattr(target={0}, name={1!r}, value=spy)",
        "monkeypatch.setattr('{2}', spy)",
        "patch.object({0}, {1!r}, spy).start()",
        "patch.object({0}, {1!r}, new=spy).start()",
        "mocker.patch.object({0}, {1!r}, side_effect=spy)",
        "mock.patch('{2}', side_effect=spy).start()",
        "patch.object({0}, {1!r}, Mock(side_effect=spy)).start()",
        "monkeypatch.setattr({0}, {1!r}, AsyncMock(side_effect=spy))",
    ],
)
def test_a_spy(tmp_path: Path, use: str) -> None:
    """One that becomes a coroutine is right in the place of one that does as well."""
    for target in (("m", "load", "app.m.load"), ("rules", "check", "app.m.rules.check")):
        a = with_test(tmp_path, f"{SPY}    {use.format(*target)}")
        assert "tests.test_m.test_a.<locals>.spy" in a.to_async
        assert (a.blocked, a.entries) == ((), ())
    # What stays sync is called without being awaited, and what is not known may be.
    for target in (("m", "plain", "app.m.plain"), ("m", "other", "app.m.other"), ("rules", "x", "nowhere.rules.x")):
        a = with_test(tmp_path, f"{SPY}    {use.format(*target)}")
        assert blocked(a) == [("spy", "CV022")]


def test_a_spy_of_a_coroutine_of_kwik(tmp_path: Path) -> None:
    """It is awaited too."""
    a = with_test(tmp_path, f"{SPY}    monkeypatch.setattr(crud_users, 'get', spy)")
    assert (awaited(a)[-1], a.entries) == ("load()", ())


def test_a_spy_that_stays_sync(tmp_path: Path) -> None:
    """The analysis has no coroutine to report there: a later rule compares the two."""
    a = with_test(tmp_path, f"{IDLE}    monkeypatch.setattr(m, 'load', spy)")
    assert ("tests.test_m.test_a.<locals>.spy" in a.to_async, a.entries) == (False, ())
