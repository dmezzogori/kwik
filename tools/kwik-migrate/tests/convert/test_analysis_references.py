"""Tests for the functions that are named and not called: in tables, in tests, and given to other functions."""

from pathlib import Path

import pytest

from .snippets import HEADER, LOAD, blocked, codes, names, source_analysis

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
    a = source_analysis(tmp_path, f"{source}    def run(self, name):\n        return self.table[name]()\n")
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
        ("TABLE = {'a': load}\nasync def run(name):\n    TABLE = made()\n    await TABLE[name]()\n", True),
    ],
)
def test_a_table_whose_functions_are_awaited(tmp_path: Path, source: str, *, is_reported: bool) -> None:
    """There is nothing to change where a coroutine function is asked for and awaited."""
    a = source_analysis(tmp_path, LOAD + source)
    assert (names(a), codes(a)) == ({"load"}, ["CV022"] * is_reported)
