"""Tests for the functions that are named and not called: in tables, in tests, and given to other functions."""

import importlib.util
import shutil
import time
from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert.analysis import Analysis, analyse
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.unresolved import UnresolvedCalls

from tests.conftest import write

from .conftest import analyse_, check_invariants, project, roots_of, write_files
from .snippets import (
    HEADER,
    KWIK,
    LOAD,
    ROUTE,
    assert_nothing_left,
    awaited,
    blocked,
    codes,
    names,
    source_analysis,
    text_at,
)

MORE = LOAD.replace("load", "more")


def _before(source: str) -> str:
    """Return the code of 1.x: ``<def>`` and ``<await>`` are where somebody has to correct it."""
    return source.replace("<def>", "def").replace("<await>", "")


def _after(source: str) -> str:
    return source.replace("<def>", "async def").replace("<await>", "await ")


# -- tables ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    [
        "TABLE = [load, plain, more]",
        "TABLE = (load, more)",
        "TABLE = {'a': load, 'b': more, 'c': None}",
        "TABLE = {'a': [load], 'b': {'c': (more, plain)}}",
        "TABLE = dict([('a', load), ('b', more)])",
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
    "TABLE[name].__call__(x)": "TABLE = {'a': load}",
    "both = {**TABLE, 'b': x}\n    both[name](x)": "TABLE = {'a': load}",
    "TABLE[name](x, 1)": "TABLE = {'a': partial(load, 2)}",
    "TABLE['a'].handler(x)": "TABLE = {'a': made.Spec(handler=load)}",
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


def messages(analysis: Analysis) -> list[str]:
    """Return the messages of the entries."""
    return [entry.message for entry in analysis.entries]


AWAITED = "TABLE = {'a': load}\nasync def run(name):\n    await TABLE[name](1)\n"


@pytest.mark.parametrize(
    "use",
    [
        "made(TABLE['a'], 1)",
        "made().error(TABLE['a'])",
        "made(TABLE)",
        "made(*TABLE)",
        "return TABLE[name]",
        "return TABLE.get(name)",
        "return list(map(made, TABLE))",
        "return list(TABLE.values())",
        "return sorted(TABLE.items())",
        "return copy.copy(TABLE)",
        "return [*TABLE.values()]",
        "both = {**TABLE, 'b': made}\n    made(both)",
        "call(TABLE[name])",
        "fn = TABLE[name]\n    made(fn)",
        "for fn in TABLE.values():\n        made(fn)",
        "table = TABLE\n    made(table)",
    ],
)
def test_a_table_whose_functions_go_somewhere_else_too(tmp_path: Path, use: str) -> None:
    """That one place awaits says nothing of the others, so the table is there to review."""
    call = "def call(fn):\n    return made(fn)\n"
    a = source_analysis(tmp_path, f"{LOAD}{AWAITED}{call}def other(name):\n    {use}\n")
    [entry] = a.entries
    assert (entry.code, "`app.m.load` becomes a coroutine" in entry.message) == ("CV011", True)
    assert "`app.m.other` gives what is in it to other code" in entry.message


@pytest.mark.parametrize(
    "use",
    [
        "TABLE.clear()",
        "len(TABLE)",
        "return name in TABLE",
        "if TABLE and not TABLE.get(name):\n        made()",
        "return TABLE[name].__name__",
        "print(TABLE[name], f'{TABLE}')",
        "print(f\"one of {', '.join(TABLE)}\")",
        "print(f\"one of {', '.join(sorted(TABLE))}\")",
        "return sorted(TABLE)",
        "return [list(TABLE), set({**TABLE}), tuple({name: TABLE[name] for name in TABLE})]",
        "made().warning('%s of %s', TABLE[name], TABLE)",
        "for name in TABLE:\n        made(name)",
        "for name, fn in TABLE.items():\n        made(name, fn.__doc__)",
        "copy = {name: TABLE[name] for name in TABLE}\n    return len(copy)",
        "return [name for name in TABLE.keys()]",
        "TABLE['b'] = made()\n    del TABLE[name]",
        "both = {**TABLE, 'b': made}\n    all = [*both.values(), None]",
        "table = TABLE\n    fn = table[name]\n    return fn is None or fn == made",
        "call(TABLE[name])",
        "assert callable(TABLE[name]), 'x'",
        "match TABLE.get(name):\n        case None:\n            made()\n        case fn if fn:\n            return",
        "made(COUNTS[TABLE[name]])",
    ],
)
def test_a_table_that_is_only_read(tmp_path: Path, use: str) -> None:
    """What looks at the table, or awaits what it takes out of it, changes nothing."""
    call = "COUNTS = made()\nasync def call(fn):\n    return await fn()\n"
    a = source_analysis(tmp_path, f"{LOAD}{AWAITED}{call}def other(name):\n    {use}\n")
    assert (names(a), codes(a)) == ({"load"}, [])


SPEC = (
    "import inspect\nfrom dataclasses import dataclass\n@dataclass\nclass Spec:\n    handler: object\n"
    "    prepare: object = None\n    def info(self):\n        return 1\nasync def prepare(ctx): ...\n"
)
PREPARED = "async def go(name, ctx):\n    spec = SPECS[name]\n    await spec.prepare(ctx)\n    return run(spec, ctx)\n"
NOWHERE = "nothing in sight calls what is in it"


@pytest.mark.parametrize(
    ("spec", "run", "text"),
    [
        (
            "Spec",
            "def run(spec: Spec, ctx):\n    return spec.handler(ctx)\n",
            "`app.m.run` calls what is in it without",
        ),
        ("Spec", "def run(spec, ctx):\n    return made(ctx)\n", NOWHERE),
        ("made", "def run(spec, ctx):\n    return made(ctx)\n", NOWHERE),
        ("Spec", "def run(_, ctx):\n    return [spec.info() for spec in SPECS.values()]\n", NOWHERE),
        ("made", "def run(_, ctx):\n    return [spec.info() for spec in SPECS.values()]\n", NOWHERE),
    ],
)
def test_the_place_of_a_function_in_a_table(tmp_path: Path, spec: str, run: str, text: str) -> None:
    """A call of another attribute of the object with the function says nothing of the function."""
    source = f"{LOAD}{SPEC}SPECS = {{'a': {spec}(handler=load, prepare=prepare)}}\n{run}{PREPARED}"
    a = source_analysis(tmp_path, source)
    [entry] = a.entries
    assert (entry.code, text in entry.message) == ("CV022", True)


def test_functions_in_one_table_with_different_findings(tmp_path: Path) -> None:
    """Each entry is true for all functions that it names."""
    run = "def run(spec: Spec):\n    spec.handler()\n"
    a = source_analysis(tmp_path, f"{LOAD}{MORE}{SPEC}SPECS = {{'a': Spec(load), 'b': Spec(more)}}\n{run}")
    assert codes(a) == ["CV022"]
    assert "`app.m.load` and `app.m.more` become coroutines" in a.entries[0].message
    a = source_analysis(tmp_path, f"{LOAD}{MORE}{SPEC}SPECS = [Spec(load, more)]\n{run}")
    assert [("load` becomes" in m, "`app.m.run` calls" in m) for m in messages(a)] == [(True, True), (False, False)]
    assert [("more` becomes" in m, NOWHERE in m) for m in messages(a)] == [(False, False), (True, True)]


def test_the_place_that_does_not_await(tmp_path: Path) -> None:
    """It is the one that the finding names, also when others come first."""
    source = f"{LOAD}{AWAITED}def later(name):\n    fn = TABLE[name]\n    fn(1)\n"
    [entry] = source_analysis(tmp_path, source).entries
    line = (HEADER + source).splitlines().index("    fn(1)") + 1
    assert f"`app.m.later` calls what is in it without awaiting, in line {line}" in entry.message


@pytest.mark.parametrize(
    "loop",
    [
        "for step in {}:\n        step(ctx)",
        "[step(ctx) for step in {}]",
        "for n, step in enumerate({}):\n        step(ctx)",
        "for step, n in zip({}, 'ab'):\n        step(ctx)",
        "for step in reversed({}):\n        step(ctx)",
        "for step in [one for one in {} if one]:\n        step(ctx)",
    ],
)
def test_loops_over_tables(tmp_path: Path, loop: str) -> None:
    """Each loop goes over its own, also when their variables have one name."""
    body = f"    {loop.format('(load, more)')}\n    {loop.format('LAST')}\n"
    source = f"{LOAD}{MORE}LAST = [load]\ndef run(ctx):\n{body}"
    a = source_analysis(tmp_path, source)
    lines = [n for n, text in enumerate((HEADER + source).splitlines(), 1) if "step(ctx)" in text]
    found = {entry.line: entry.message.rpartition("in line ")[2] for entry in a.entries}
    start = len((HEADER + LOAD + MORE).splitlines())
    assert found == {start + 1: str(lines[1]), lines[0] - (loop[0] == "f"): str(lines[0])}
    awaited_ = source.replace("def run", "async def run").replace("step(ctx)", "await step(ctx)")
    assert codes(source_analysis(tmp_path, awaited_)) == []


@pytest.mark.parametrize(
    "marks",
    [
        "'fn', [load, more]",
        "'fn', (load, pytest.param(more, id='x'))",
        "'fn, n', [(load, 1), (more, 2)]",
        "['fn', 'n'], [(load, 1), pytest.param(more, 2)]",
    ],
)
def test_the_functions_that_a_test_is_parametrized_with(tmp_path: Path, marks: str) -> None:
    """The test calls them."""
    write(tmp_path / "pyproject.toml", "")
    test = f"import pytest\nfrom app.m import load, more\n@pytest.mark.slow\n@pytest.mark.parametrize({marks})\n"
    for keyword, call, expected in (("", "fn()", ["CV022"]), ("async ", "await fn()", [])):
        files = {"src/app/m.py": f"{HEADER}{LOAD}{MORE}"}
        files["tests/test_m.py"] = f"{test}{keyword}def test_a(fn, n=0):\n    assert {call} == n\n"
        a = analyse_(tmp_path, project(tmp_path, files))
        check_invariants(a)
        assert codes(a) == expected
        assert all("`tests.test_m.test_a` calls what is in it" in entry.message for entry in a.entries)


@pytest.mark.parametrize("table", ["dict(a=load)", "dict({'a': load})", "MappingProxyType({'a': load})"])
def test_a_table_that_a_call_makes(tmp_path: Path, table: str) -> None:
    """Its items are those of what it is made of."""
    source = f"from types import MappingProxyType\n{LOAD}TABLE = {table}\nasync def run(name):\n    CALL\n"
    assert codes(source_analysis(tmp_path, source.replace("CALL", "await TABLE[name]()"))) == []
    [entry] = source_analysis(tmp_path, source.replace("CALL", "TABLE[name]()")).entries
    assert "`app.m.run` calls" in entry.message


def test_a_table_that_something_unknown_gets(tmp_path: Path) -> None:
    """What it makes of the table has its items, and may do more with them."""
    source = f"{LOAD}TABLE = made({{'a': load}})\nasync def run(name):\n    await TABLE[name]()\n"
    a = source_analysis(tmp_path, source)
    assert (codes(a), "`app.m` gives what is in it to other code" in a.entries[0].message) == (["CV011"], True)


FILLED = (
    ("{}", "TABLE['a'] = load", "TABLE['a']()"),
    ("dict()", "TABLE.setdefault('a', load)", "TABLE.get('a')()"),
    ("{}", "TABLE.update(a=1)\nTABLE.update({'a': load})", "[one() for one in TABLE.values()]"),
    ("[]", "TABLE.append(load)", "[one() for one in TABLE]"),
    ("defaultdict(list)", "TABLE['a'].append(load)", "[one() for one in TABLE['a']]"),
    ("[]", "TABLE.append(('a', load))", "[one() for _, one in TABLE]"),
    ("dict(b=None)", "TABLE.update(a=load, c=1)", "TABLE['a']()"),
    ("{}", "OTHER = {'a': load}\nTABLE.update(OTHER)", "TABLE['a']()"),
    ("[]", "OTHER = [load]\nTABLE.extend(OTHER)", "[one() for one in TABLE]"),
)


@pytest.mark.parametrize(("made", "fill", "call"), FILLED)
def test_a_table_that_is_filled_later(tmp_path: Path, made: str, fill: str, call: str) -> None:
    """What calls a function from there decides, as for a table that is written out."""
    start = f"from collections import defaultdict\n{LOAD}TABLE = {made}\n"
    awaits = call.replace("one()", "await one()") if "one()" in call else f"await {call}"
    a = source_analysis(tmp_path, f"{start}{fill}\nasync def go():\n    {awaits}\n")
    assert (names(a), codes(a)) == ({"load"}, [])
    [entry] = source_analysis(tmp_path, f"{start}{fill}\ndef go():\n    {call}\n").entries
    assert (entry.code, "`app.m.go` calls " in entry.message, "without awaiting" in entry.message) == (
        "CV022",
        True,
        True,
    )
    # The same in a function, in a class, and in another module.
    inside = "\n    ".join(fill.split("\n"))
    a = source_analysis(tmp_path, f"{start}async def go():\n    TABLE = {made}\n    {inside}\n    {awaits}\n")
    assert codes(a) == []
    fills, calls = (code.replace("TABLE", "self.all") for code in (inside.replace("\n", "\n    "), awaits))
    cls = f"class Bus:\n    def __init__(self):\n        self.all = {made}\n        {fills}\n"
    assert codes(source_analysis(tmp_path, f"{start}{cls}    async def go(self):\n        {calls}\n")) == []
    other = f"from app.m import TABLE\nasync def go():\n    {awaits}\n"
    assert codes(source_analysis(tmp_path, f"{start}{fill}\n", other=other)) == []


@pytest.mark.parametrize(
    "source",
    [
        "TABLE = {}\nTABLE['a'] = load\n",
        "TABLE = made()\nTABLE['a'] = load\nasync def go():\n    await TABLE['a']()\n",
        "TABLE = []\nTABLE.append(load)\nmade(TABLE)\n",
        "def fill(table):\n    table['a'] = load\n",
        "def fill(table: list):\n    table.append(load)\n",
    ],
)
def test_a_table_that_is_filled_for_other_code(tmp_path: Path, source: str) -> None:
    """Nothing in sight calls the function, or its table is not one of the project."""
    a = source_analysis(tmp_path, f"{LOAD}{source}")
    assert (names(a), codes(a)) == ({"load"}, ["CV022"])


@pytest.mark.parametrize("use", ["made(TABLE)", "def give():\n    return made(TABLE)", "OTHER = [made(TABLE)]"])
def test_a_table_that_is_filled_and_given_away(tmp_path: Path, use: str) -> None:
    """What gets it may call the function too, also when another module gives it."""
    source = f"{LOAD}TABLE = {{}}\nTABLE['a'] = load\nasync def go():\n    await TABLE['a']()\n"
    for a in (
        source_analysis(tmp_path / "one", f"{source}{use}\n"),
        source_analysis(tmp_path / "two", source, other=f"from app.m import TABLE\n{use}\n"),
    ):
        [entry] = a.entries
        assert (entry.code, "gives it to other code" in entry.message) == ("CV011", True), entry


def test_a_table_made_of_itself(tmp_path: Path) -> None:
    """What is in it is found once."""
    source = f"{LOAD}TABLE = [load]\nTABLE = [TABLE, load]\nasync def run():\n    await TABLE[1]()\n    made(TABLE)\n"
    assert codes(source_analysis(tmp_path, source)) == ["CV011", "CV011"]


@pytest.mark.parametrize(
    "line",
    [
        "rows = [*rows, plain]",
        "rows = (*rows, plain)",
        "rows = [row for row in rows]",
        "rows = {**rows, 'x': plain}",
        "rows = sorted(rows)",
        "rows = list(rows)",
        "rows = tuple(reversed(rows))",
        "rows = dict(rows)",
        "rows = rows.copy()",
        "rows = [rows, *rows]",
        "rows = {'x': rows, **rows}",
        "rows = zip(rows, rows)",
        "rows = rows.items()",
        "rows = replace(rows, steps=(*rows.steps, rows))",
        "for rows in rows:\n            made()",
    ],
)
def test_a_table_that_grows_in_a_loop(tmp_path: Path, line: str) -> None:
    """It is made of itself: what is in it is found all the same, and the search ends."""
    start = "{'a': load}" if "**" in line or "dict" in line or "items" in line else "[load]"
    source = f"{LOAD}def plain(): ...\ndef run(path):\n    rows = {start}\n    for _ in 'ab':\n        {line}\n"
    source += "    for row in rows:\n        row.strip()\n    return rows[0](1)\n"
    a = source_analysis(tmp_path, source)
    assert names(a) == {"load"}
    [entry] = a.entries
    assert (entry.code, "`app.m.run` calls what is in it without awaiting" in entry.message) == ("CV022", True)
    # Tables that nothing converted is in are read as well.
    other = f"def names(rows):\n    for _ in 'ab':\n        {line}\n    for row in rows:\n        row.strip()\n"
    a = source_analysis(tmp_path, f"{LOAD}TABLE = [load]\nasync def run():\n    await TABLE[0]()\n{other}")
    assert a.entries == ()


@pytest.mark.parametrize("library", ["h11", "pluggy", "starlette"])
def test_the_source_of_a_library(tmp_path: Path, library: str) -> None:
    """A function in a table, and one that is given to a method, have every shape of code read."""
    [source] = importlib.util.find_spec(library).submodule_search_locations  # type: ignore[union-attr]
    shutil.copytree(source, tmp_path / "src" / library, ignore=shutil.ignore_patterns("__pycache__"))
    runner = "class Runner:\n    def run(self, fn):\n        fn()\n"
    code = f"{HEADER}{LOAD}TABLE = [load]\n{runner}def go():\n    Runner().run(load)\n"
    a = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": code, "pyproject.toml": ""}))
    own = [(entry.code, entry.line) for entry in a.entries if entry.path.name == "m.py"]
    lines = code.splitlines()
    assert own == [("CV022", lines.index(line) + 1) for line in ("TABLE = [load]", "    Runner().run(load)")]


def test_the_items_of_a_row(tmp_path: Path) -> None:
    """Their places are known, unless something unknown is unpacked before them."""
    for row, is_called in (("(1, load)", False), ("(load, 1)", True), ("(*made(), load)", True)):
        a = source_analysis(tmp_path, f"{LOAD}def run():\n    for step, n in [{row}]:\n        step(n)\n")
        assert ("`app.m.run` calls" in a.entries[0].message) == is_called
    a = source_analysis(tmp_path, f"{LOAD}def run():\n    for pair in zip('ab', [load]):\n        pair[-1](1)\n")
    assert "`app.m.run` calls" in a.entries[0].message


def test_the_named_arguments_of_something_unknown(tmp_path: Path) -> None:
    """They are attributes of what it gives, and no items."""
    [entry] = source_analysis(tmp_path, f"{LOAD}TABLE = made(a=load)\ndef run(name):\n    TABLE[name]()\n").entries
    assert "nothing in sight calls it" in entry.message


def test_a_function_with_two_references(tmp_path: Path) -> None:
    """That one of them is right says nothing of the other."""
    source = f"{LOAD}{AWAITED}def other(fn=load):\n    made(fn)\n"
    assert codes(source_analysis(tmp_path, source)) == ["CV022"]


def test_a_table_that_is_only_compared_with(tmp_path: Path) -> None:
    """Nothing can call what is in it."""
    for test in ("rule in (load, more)", "rule not in [load]", "(rule, 1) == (load, 1)"):
        a = source_analysis(tmp_path, f"{LOAD}{MORE}def f(rule):\n    return 1 if {test} else 2\n")
        assert (names(a), codes(a)) == ({"load", "more"}, [])


@pytest.mark.parametrize(
    "test",
    [
        "any(rule is one for one in TABLE)",
        "[rule == one for one in reversed(TABLE)]",
        "not any(one != rule for one in TABLE)",
        "rule in TABLE",
        "rule not in TABLE and len(TABLE)",
        "TABLE[0] is rule or TABLE[1] is rule",
        "any(call is one for call in rule for one in TABLE)",
        "any(one in rule for one in TABLE)",
        "is_one(rule, TABLE)",
    ],
)
def test_a_table_with_a_name_that_is_only_compared_with(tmp_path: Path, test: str) -> None:
    """So it is when the table is made somewhere else, also when a function gets it that does nothing else with it."""
    source = f"{LOAD}{MORE}TABLE = (load, more)\ndef is_one(rule, table):\n    return rule in table\n"
    a = source_analysis(tmp_path, f"{source}def f(rule):\n    return {test}\n")
    assert (names(a), codes(a)) == ({"load", "more"}, [])


@pytest.mark.parametrize(
    ("made", "test"),
    [
        # a key, and the table itself
        ("{'a': load}", "rule in TABLE"),
        ("{'a': load}", "TABLE is None"),
        ("[load]", "TABLE == rule"),
        ("[load]", "rule > len(TABLE)"),
        # another table, and one that something else gets as well
        ("[load]", "rule in (more, None)"),
        ("[load]", "rule in TABLE or made(TABLE)"),
        ("[load]", "[one(1) for one in TABLE if one is not rule]"),
        # what is compared with it is called, so it may be one of these
        ("[load]", "rule in TABLE and rule(1)"),
        ("[load]", "[rule(1) for one in TABLE if one is rule]"),
        ("[load]", "[made(one) for one in rule if one in TABLE and one(1)]"),
    ],
)
def test_a_table_of_which_something_else_is_compared(tmp_path: Path, made: str, test: str) -> None:
    """That says nothing of what the functions are there for."""
    a = source_analysis(tmp_path, f"{LOAD}{MORE}TABLE = {made}\ndef f(rule):\n    return {test}\n")
    assert codes(a) == ["CV022"]


KEPT = "class Kept{bases}:\n    rules = (load, more)\n    def has(self, rule):\n        return rule in self.rules\n"


@pytest.mark.parametrize(
    ("source", "is_reported"),
    [
        (KEPT.format(bases=""), False),
        (f"class Base: ...\n{KEPT.format(bases='(Base, Protocol)')}", False),
        (KEPT.format(bases="(Worker)"), True),
        (f"class Base(Worker): ...\n{KEPT.format(bases='(Base)')}", True),
        (KEPT.format(bases="(made())"), True),
        (f"{KEPT.format(bases='')}class Own(Kept, Worker): ...\n", True),
        (f"RULES = [load, more]\n{KEPT.format(bases='(Worker)').replace('(load, more)', 'RULES')}", True),
        (
            (
                "class Kept(Worker):\n    def __init__(self):\n        self.rules = [load, more]\n"
                "    def has(self, rule):\n        return rule in self.rules\n"
            ),
            True,
        ),
        # The base does not see what a method has for itself.
        (
            "class Kept(Worker):\n    def has(self, rule):\n        rules = [load]\n        return rule in rules\n",
            False,
        ),
    ],
)
def test_a_table_of_a_class_that_is_only_compared_with(tmp_path: Path, source: str, *, is_reported: bool) -> None:
    """A base that is not in sight may call what is in it."""
    first = "from typing import Protocol\nfrom jobs import Worker\n"
    a = source_analysis(tmp_path, f"{first}{LOAD}{MORE}{source}")
    assert codes(a) == ["CV022"] * is_reported


# -- kept by a decorator ---------------------------------------------------------------------------------------


OPTIONAL = (
    "ALL = {}\ndef on(function=None, *, key=None):\n    if function is None:\n        return partial(on, key=key)\n"
    "    ALL[key or function.__name__] = function\n    return function\n"
)
KEPT_BY = {
    "in a dictionary": (
        (
            "HANDLERS = {}\ndef on(key):\n    def decorate(function):\n        HANDLERS[key] = function\n"
            "        return function\n    return decorate\n"
        ),
        "@on('a')\n",
        "HANDLERS[key] = function",
    ),
    "in a list": ("ALL = []\ndef reg(fn):\n    ALL.append(fn)\n    return fn\n", "@reg\n", "ALL.append(fn)"),
    "in a list for each key": (
        "ALL = {}\ndef reg(fn):\n    if made():\n        ALL.setdefault('a', []).append(fn)\n    return fn\n",
        "@reg\n",
        "ALL.setdefault",
    ),
    "in an object": (
        "ALL = []\ndef reg(fn):\n    ALL.append(made(fn, name=fn.__name__))\n    return fn\n",
        "@reg\n",
        "ALL.append(made(fn",
    ),
    "in a tuple": ("ALL = {}\ndef reg(fn):\n    ALL[1] = (1, fn)\n    return fn\n", "@reg\n", "ALL[1] ="),
    "in a new list": (
        "ALL = []\ndef reg(fn):\n    global ALL\n    ALL += [fn]\n    return fn\n",
        "@reg\n",
        "ALL +=",
    ),
    "the wrapper": (
        (
            "ALL = {}\ndef reg(fn):\n    @functools.wraps(fn)\n    def inner(*args):\n        return fn(*args)\n"
            "    ALL['a'] = inner\n    return inner\n"
        ),
        "@reg\n",
        "ALL['a'] = inner",
    ),
    "something else with it": (
        (
            "ALL = {}\ndef reg(fn):\n    def inner(*args):\n        return fn(*args)\n    name = inner\n"
            "    ALL['a'] = name\n    return fn\n"
        ),
        "@reg\n",
        "ALL['a'] = name",
    ),
    "in a method": (
        (
            "class Bus:\n    def __init__(self): self.all = {}\n    def on(self, key):\n        def decorate(fn):\n"
            "            self.all[key] = fn\n            return fn\n        return decorate\nBUS = Bus()\n"
        ),
        "@BUS.on('a')\n",
        "self.all[key] = fn",
    ),
    "in another function": (
        "ALL = []\ndef add(key, fn):\n    ALL.append((key, fn))\ndef reg(fn):\n    add('a', fn)\n    return fn\n",
        "@reg\n",
        "ALL.append((key",
    ),
    "in a library": (
        "import vendor\ndef reg(fn):\n    vendor.connect(fn)\n    return fn\n",
        "@reg\n",
        "vendor.connect",
    ),
    "without giving it back": ("ALL = []\ndef reg(fn):\n    ALL.append(fn)\n", "@reg\n", "ALL.append(fn)"),
    "by calling it": (
        "def call(fn):\n    fn(1)\ndef reg(fn):\n    call(fn)\n    return fn\n",
        "@reg\n",
        "    call(fn)",
    ),
    "in a method whose result it gives": (
        (
            "class Bus:\n    def __init__(self): self.all = {}\n    def add(self, key, fn):\n"
            "        self.all[key] = fn\n        return fn\n    def on(self, key):\n        def decorate(fn):\n"
            "            return self.add(key, fn)\n        return decorate\nBUS = Bus()\n"
        ),
        "@BUS.on('a')\n",
        "self.all[key] = fn",
    ),
    "with an argument that may be left out": (OPTIONAL, "@on(key='a')\n", "ALL[key or"),
    "without the argument": (OPTIONAL, "@on\n", "ALL[key or"),
    "in a decorator of its own": (
        (
            "ALL = []\ndef on(function=None):\n    def decorate(fn):\n        ALL.append(fn)\n        return fn\n"
            "    if function is None:\n        return decorate\n    return decorate(function)\n"
        ),
        "@on\n",
        "ALL.append(fn)",
    ),
    "in a function whose result it keeps": (
        "ALL = []\ndef add(fn):\n    ALL.append(fn)\n    return fn\ndef reg(fn):\n    x = add(fn)\n    return x\n",
        "@reg\n",
        "ALL.append(fn)",
    ),
    "in a condition": (
        (
            "class Bus:\n    def __init__(self): self.all = []\n    def add(self, fn):\n        self.all.append(fn)\n"
            "        return len(self.all)\nBUS = Bus()\ndef reg(fn):\n    if BUS.add(fn) > 1:\n        made()\n"
            "    return fn\n"
        ),
        "@reg\n",
        "self.all.append(fn)",
    ),
}


@pytest.mark.parametrize("kept", KEPT_BY)
@pytest.mark.parametrize("use", ["", f"{ROUTE}load(1), more(1)\n"])
def test_a_function_that_its_decorator_keeps(tmp_path: Path, kept: str, use: str) -> None:
    """The place has one finding, which names all of them, also when they are called elsewhere too."""
    decorator, name, text = KEPT_BY[kept]
    functions = "".join(name + one.replace("()", "(x)", 1) for one in (LOAD, MORE))
    a = source_analysis(tmp_path, f"{decorator}{functions}{use}")
    assert {"load", "more"} <= names(a)
    [entry] = [entry for entry in a.entries if entry.code == "CV011"]
    line = next(n for n, line in enumerate((HEADER + decorator).splitlines(), 1) if text in line)
    assert (entry.line, entry.severity) == (line, "review")
    assert "`app.m.load` and `app.m.more` become coroutines" in entry.message
    assert "what calls them from there must await them" in entry.message
    # The name of a function that its decorator does not give back is None. One of several ways to use a decorator does
    # not show what the others give: the caller has a finding too.
    is_hidden = "without giving" in kept or "argument" in kept or "of its own" in kept
    assert codes(a) == (["CV011", "CV022"] if use and is_hidden else ["CV011"])


@pytest.mark.parametrize(
    "decorator",
    [
        "def reg(fn):\n    fn.key = 1\n    return fn\n",
        "def reg(fn):\n    setattr(fn, 'key', 1)\n    print(fn)\n    return fn\n",
        "ALL = []\ndef reg(fn):\n    ALL.append(fn.__name__)\n    return fn\n",
        "ALL = {}\ndef reg(fn):\n    ALL[fn.__name__] = 1\n    return fn\n",
        "import inspect\nALL = {}\ndef reg(fn):\n    ALL[1] = inspect.signature(fn)\n    return fn\n",
        (
            "def reg(fn):\n    @functools.wraps(fn)\n    def inner(*args):\n        return fn(*args)\n"
            "    inner.original = fn\n    return inner\n"
        ),
        "def mark(fn):\n    fn.key = 1\ndef reg(fn):\n    mark(fn)\n    return fn\n",
        (
            "def log(fn):\n    def inner(*args):\n        return fn(*args)\n    return inner\n"
            "def reg(fn):\n    found = log(fn)\n    return found\n"
        ),
        (
            "def log(fn):\n    def inner(*args):\n        return fn(*args)\n    return inner\n"
            "def reg(fn):\n    return log(fn)\n"
        ),
        "import logging\nLOG = logging.getLogger('a')\ndef reg(fn):\n    LOG.debug('around %s', fn)\n    return fn\n",
        "import logging\ndef reg(fn):\n    logging.warning('around %s', fn)\n    return fn\n",
        "from loguru import logger\ndef reg(fn):\n    logger.info(f'around {{}}', fn)\n    return fn\n",
        "def name(fn):\n    return fn.__name__\ndef reg(fn):\n    if name(fn) == 'a': made()\n    return fn\n",
    ],
)
def test_a_decorator_that_does_not_keep_a_function(tmp_path: Path, decorator: str) -> None:
    """It says something of it, reads it, or puts something around it."""
    a = source_analysis(tmp_path, f"{decorator}@reg\n{LOAD}{ROUTE}load()\n")
    assert (names(a), codes(a)) == ({"load", "route"}, [])


TWO_TABLES = "ONE = {}\nTWO = []\n"
TWICE = {
    "by two decorators": (
        TWO_TABLES
        + "def one(fn):\n    ONE['a'] = fn\n    return fn\ndef two(fn):\n    TWO.append(fn)\n    return fn\n",
        "@one\n@two\n",
    ),
    "by one decorator": (TWO_TABLES + "def on(fn):\n    ONE['a'] = fn\n    TWO.append(fn)\n    return fn\n", "@on\n"),
    "through another function": (
        TWO_TABLES + "def add(fn):\n    TWO.append(fn)\ndef on(fn):\n    ONE['a'] = fn\n    add(fn)\n    return fn\n",
        "@on\n",
    ),
}


@pytest.mark.parametrize("kept", TWICE)
def test_a_function_that_is_kept_in_two_tables(tmp_path: Path, kept: str) -> None:
    """Each of them has to be right: the entry is at the one that is not."""
    decorator, name = TWICE[kept]
    source = f"{decorator}{name}{LOAD}async def good():\n    await ONE['a']()\n"
    runs = "async def other():\n    for fn in TWO:\n        {}\n"
    a = source_analysis(tmp_path / "one", source + runs.format("fn()"))
    [entry] = a.entries
    line = next(n for n, text in enumerate((HEADER + source).splitlines(), 1) if "TWO.append(fn)" in text)
    assert (entry.code, entry.line) == ("CV022", line)
    assert codes(source_analysis(tmp_path / "two", source + runs.format("await fn()"))) == []


BUS = (
    "class Bus:\n    def __init__(self): self.items = {}\n    def on(self, key):\n        def decorate(fn):\n"
    "            self.items[key] = fn\n            return fn\n        return decorate\n"
    "    async def call(self, key): await self.items[key]()\n"
)


@pytest.mark.parametrize("held", ["def __init__(self): self.items = {}", "items = {}"])
@pytest.mark.parametrize(
    ("more", "code"),
    [
        ("class Sub(Bus):\n    def emit(self, key): self.items[key]()\nBUS = Sub()\n", "CV022"),
        ("class Sub(Bus):\n    def emit(self):\n        for fn in self.items.values(): fn()\nBUS = Sub()\n", "CV022"),
        (
            "class Sub(Bus):\n    def emit(self, key):\n        fn = self.items.get(key)\n        fn()\nBUS = Sub()\n",
            "CV022",
        ),
        (
            "class Mid(Bus): ...\nclass Sub(Mid):\n    def emit(self, key): made(self.items[key])\nBUS = Sub()\n",
            "CV011",
        ),
        ("BUS = Bus()\ndef emit(bus, key): bus.items[key]()\n", "CV011"),
        ("BUS = Bus()\ndef emit(key): made().items[key]()\n", "CV011"),
        (
            (
                "BUS = Bus()\nclass Hub:\n    def __init__(self, bus): self.bus = bus\n"
                "    def go(self): self.bus.items[1]()\n"
            ),
            "CV011",
        ),
        ("BUS = Bus()\ndef emit(bus: Bus, key): bus.items[key]()\n", "CV022"),
        ("class Sub(Bus):\n    def emit(self, key): type(self).items[key]()\nBUS = Sub()\n", "CV022"),
        ("class Sub(Bus):\n    def emit(self, key): self.__class__.items[key]()\nBUS = Sub()\n", "CV022"),
        ("class Sub(Bus):\n    def emit(self, key): getattr(self, 'items')[key]()\nBUS = Sub()\n", "CV011"),
        ("BUS = Bus()\nmade(BUS)\n", "CV011"),
        ("BUS = Bus()\nmade(buses=[BUS])\n", "CV011"),
        ("class Sub(Bus):\n    def start(self): made(self)\nBUS = Sub()\n", "CV011"),
    ],
)
def test_a_registry_that_other_code_may_call_from(tmp_path: Path, more: str, held: str, code: str) -> None:
    """That one method awaits its functions is not enough: one in sight that does not is certain, others may exist."""
    bus = BUS.replace("def __init__(self): self.items = {}", held)
    a = source_analysis(tmp_path, f"{bus}{more}@BUS.on('a')\n{LOAD}")
    assert (names(a), codes(a)) == ({"load"}, [code])


@pytest.mark.parametrize(
    "more",
    [
        "BUS = Bus()\n",
        "class Sub(Bus):\n    async def emit(self, key): await self.items[key]()\nBUS = Sub()\n",
        "BUS = Bus()\ndef other(x): return x.name, x.items()\n",
        "BUS = Bus()\nprint(BUS), isinstance(BUS, Bus)\n",
        "BUS = Bus()\nmade().info('%s', BUS)\nBUSES = []\nBUSES.append(BUS)\n",
        "BUS = Bus()\nclass Page:\n    items: list\n    def count(self): return len(self.items)\n",
        "BUS = Bus()\nimport vendor\ndef f(): return vendor.items, vendor.pages.items, {}.items\n",
        "BUS = Bus()\nclass Go:\n    def __init__(self, b): self.b = b\n    async def go(self): await self.b.call(1)\n",
        "BUS = Bus()\ndef get_bus(): return BUS\ndef add(bus: Bus): bus.items.clear()\nadd(BUS)\n",
    ],
)
def test_a_registry_that_nothing_else_calls_from(tmp_path: Path, more: str) -> None:
    """What only looks at it, or has an attribute of that name in another class, does not count."""
    assert codes(source_analysis(tmp_path, f"{BUS}{more}@BUS.on('a')\n{LOAD}")) == []


@pytest.mark.parametrize(
    ("more", "text"),
    [
        ("def emit(bus, key): bus.items[key]()\n", "`app.m.emit` uses the `items` of an object that is not known"),
        ("made(BUS)\n", "`app.m` gives it to other code"),
    ],
)
def test_an_attribute_that_is_filled_and_read_elsewhere(tmp_path: Path, more: str, text: str) -> None:
    """The entry is where the function is put in, and names the other place."""
    source = f"{LOAD}{BUS}BUS = Bus()\nBUS.items['a'] = load\n"
    assert codes(source_analysis(tmp_path / "one", source)) == []
    [entry] = source_analysis(tmp_path / "two", source + more).entries
    assert (entry.code, text in entry.message) == ("CV011", True), entry.message


@pytest.mark.parametrize(
    ("decorator", "is_known"),
    [
        (OPTIONAL.replace("partial(on, key=key)", "lambda fn: on(fn, key=key)") + "@on(key='a')\n", False),
        (OPTIONAL.replace("partial(on, key=key)", "made(on, key=key)") + "@on(key='a')\n", False),
        ("def reg(fn):\n    def inner(*args):\n        return made(*args)\n    return inner\n@reg\n", False),
        ("def same(fn):\n    return fn\n@same\n@same\n", True),
        ("import tenacity\n@tenacity.retry\n", True),
        (
            (
                "import inspect\ndef on(fn=None, *, key=1):\n    if fn is None:\n        return partial(on, key=key)\n"
                "    if inspect.iscoroutinefunction(fn):\n        async def wrapper(*args):\n"
                "            return await fn(*args)\n        return wrapper\n    def inner(*args):\n"
                "        return fn(*args)\n    return inner\n@on(key='a')\n"
            ),
            True,
        ),
    ],
)
def test_a_function_that_only_its_decorators_have(tmp_path: Path, decorator: str, *, is_known: bool) -> None:
    """It has a finding when one of them does something with it that is not known, and none when all are understood."""
    a = source_analysis(tmp_path, f"{decorator}{LOAD}")
    assert (names(a), codes(a)) == ({"load"}, [] if is_known else ["CV022"])
    assert all("a decorator that is not known calls it" in entry.message for entry in a.entries)


PAIR = (
    "import inspect\ndef pair(fn=None, *, key=1):\n    if fn is None:\n        return partial(pair, key=key)\n"
    "    if inspect.iscoroutinefunction(fn):\n        async def wrapper(*args):\n            return await fn(*args)\n"
    "        return wrapper\n    def inner(*args):\n        return fn(*args)\n    return inner\n@{}\n@pair(key='a')\n"
)
READING = "def reads(fn):\n    def inner(*args):\n        return str(fn(*args))\n    return inner\n@{}\n@reads\n"
CACHED = (
    "def once(fn):\n    @functools.lru_cache\n    def inner():\n        return fn()\n    return inner\n@{}\n@once\n"
)
RIGHT_TABLE = "ALL = []\ndef on(fn):\n    ALL.append(fn)\n    return fn\nasync def go():\n    for one in ALL:\n"
RIGHT_TABLE += "        await one()\n@{}\n@on\n"


@pytest.mark.parametrize(("below", "others"), [(PAIR, 0), (READING, 1), (CACHED, 1), (RIGHT_TABLE, 0)])
@pytest.mark.parametrize("library", ["made.command()", "wrap"])
def test_a_library_above_a_decorator_of_the_project(tmp_path: Path, below: str, others: int, library: str) -> None:
    """What is said of the one below, or is right there, says nothing of what the library does."""
    a = source_analysis(tmp_path, f"{below.format(library)}{LOAD}")
    assert codes(a) == ["CV022"] * (1 + others)
    assert sum("a decorator that is not known calls it" in entry.message for entry in a.entries) == 1


def test_a_function_whose_wrapper_has_the_finding(tmp_path: Path) -> None:
    """Nothing more is said of the function itself."""
    decorator = (
        "def reg(fn):\n    @functools.lru_cache\n    def inner(*args):\n        return fn(*args)\n    return inner\n"
    )
    a = source_analysis(tmp_path, f"{decorator}@reg\n{LOAD}")
    assert blocked(a) == [("fn(*args)", "CV022")]
    assert len(a.entries) == 1


@pytest.mark.parametrize(
    "kept",
    [
        *("in a dictionary", "in a method", "in another function", "the wrapper"),
        *("with an argument that may be left out", "in a decorator of its own"),
    ],
)
@pytest.mark.parametrize(
    ("run", "found"),
    [
        ("await one(1)", []),
        ("if inspect.iscoroutinefunction(one):\n            await one(1)\n        else:\n            one(1)", []),
        ("one(1)", ["CV022"]),
        ("await one(1)\n        made(one)", ["CV011"]),
    ],
)
def test_a_registry_whose_functions_are_awaited(tmp_path: Path, kept: str, run: str, found: list[str]) -> None:
    """Then there is nothing to do, when all that is done with them is in sight."""
    decorator, name, _ = KEPT_BY[kept]
    tables = {"in a dictionary": "HANDLERS.values()", "in a method": "BUS.all.values()"}
    tables |= {"in another function": "[one for _, one in ALL]", "in a decorator of its own": "ALL"}
    table = tables.get(kept, "ALL.values()")
    load = LOAD.replace("()", "(x)", 1)
    source = f"import inspect\n{decorator}{name}{load}async def go():\n    for one in {table}:\n        {run}\n"
    a = source_analysis(tmp_path, source)
    assert (names(a), codes(a)) == ({"load"}, found)


def test_a_function_that_a_decorator_keeps_and_the_framework_calls(tmp_path: Path) -> None:
    """It is as for a root whose name is written in a table."""
    source = f"{KEPT_BY['in a list'][0]}@router.get('/')\n@reg\n{LOAD}"
    assert codes(source_analysis(tmp_path, source)) == []


# -- kept in an object -----------------------------------------------------------------------------------------


CLASSES = {
    "a dataclass": (
        "from dataclasses import dataclass\n@dataclass\nclass Spec:\n    handler: object\n    name: str = ''\n"
    ),
    "a frozen dataclass": (
        "from dataclasses import dataclass\n@dataclass(frozen=True, slots=True)\nclass Spec:\n"
        "    handler: object\n    name: str = ''\n"
    ),
    "a named tuple": (
        "from typing import NamedTuple\nclass Spec(NamedTuple):\n    handler: object\n    name: str = ''\n"
    ),
    "a model": "class Spec(BaseModel):\n    handler: object\n    name: str = ''\n",
    "a constructor": (
        "class Spec:\n    def __init__(self, handler, name=''):\n        self.handler = handler\n"
        "        self.name = name\n"
    ),
    "a constructor with other names": "class Spec:\n    def __init__(self, fn, name=''):\n        self.handler = fn\n",
}
READS = {
    "the variable": ("def run(ctx):\n    return LOAD.handler(ctx)\n", "run"),
    "a dispatcher": ("def run(spec: Spec, ctx):\n    return spec.handler(ctx)\n", "run"),
    "a variable": ("def run(spec: Spec, ctx):\n    call = spec.handler\n    return call(ctx)\n", "run"),
    "a subclass": ("class Own(Spec): ...\ndef run(spec: Spec, ctx):\n    return spec.handler(ctx)\n", "run"),
}


@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("read", READS)
def test_a_function_in_an_object(tmp_path: Path, cls: str, read: str) -> None:
    """The reads of the attribute decide, wherever an object of the class is."""
    given = "fn=load" if "other names" in cls else "handler=load" if "model" in cls else "load"
    source, name = READS[read]
    start = f"{LOAD}{CLASSES[cls]}LOAD = Spec({given}, name='x')\n"
    a = source_analysis(tmp_path, f"{start}{source}")
    [entry] = a.entries
    lines = (HEADER + start + source).splitlines()
    line = next(n for n, text in enumerate(lines, 1) if "return" in text and text.endswith("(ctx)"))
    assert entry.code == "CV022"
    assert f"`app.m.{name}` calls it from there without awaiting, in line {line}" in entry.message
    awaited_ = source.replace("def run", "async def run").replace("return ", "return await ")
    assert codes(source_analysis(tmp_path, f"{start}{awaited_}")) == []
    # One that asks whether it has a coroutine function is right for both.
    asked = awaited_.replace(
        "    return await", "    if inspect.iscoroutinefunction(spec.handler):\n        return await"
    )
    asked = f"import inspect\n{asked}    return spec.handler(ctx)\n".replace(
        "spec.", "LOAD." if "the" in read else "spec."
    )
    assert codes(source_analysis(tmp_path, f"{start}{asked}")) == []


@pytest.mark.parametrize(
    ("calls", "ends"),
    [
        (["{}()"], ""),
        (["{}()", "made(1, {}())"], "; the same goes for `app.m.f1` in line {}"),
        (
            ["{}()", "return [{}()]", "x = {}(); {}()"],
            "; the same goes for `app.m.f1` in line {} and `app.m.f2` in line {}",
        ),
        (["{}()"] * 4, "; the same goes for `app.m.f1` in line {}, `app.m.f2` in line {} and `app.m.f3` in line {}"),
        (
            ["{}()"] * 6,
            "; the same goes for `app.m.f1` in line {}, `app.m.f2` in line {}, `app.m.f3` in line {} and 2 more",
        ),
    ],
)
@pytest.mark.parametrize(
    ("kept", "read"),
    [
        (f"{LOAD}{SPEC}LOAD = Spec(load)\n", "LOAD.handler"),
        (f"{LOAD}{SPEC}LOAD = Spec(partial(load))\n", "LOAD.handler"),
        (f"async def load():\n    return await {KWIK}\n{SPEC}LOAD = Spec(load)\n", "LOAD.handler"),
        (f"async def load():\n    return await {KWIK}\nbound = partial(load)\n", "bound"),
    ],
)
def test_each_call_of_a_function_that_is_kept(
    tmp_path: Path, kept: str, read: str, calls: list[str], ends: str
) -> None:
    """The entry names those that do not await it: none of them has one of its own."""
    awaits = "async def right():\n    await READ()\nasync def asks():\n    if asyncio.iscoroutinefunction(READ):\n"
    awaits += "        return await READ()\n    return READ()\n"
    drops = "".join(f"def f{number}():\n    {call.replace('{}', 'READ')}\n" for number, call in enumerate(calls))
    source = f"{kept}{awaits}{drops}".replace("READ", read)
    a = source_analysis(tmp_path, source)
    [entry] = a.entries
    lines = [number for number, line in enumerate((HEADER + source).splitlines(), 1) if line.startswith("def f")]
    first, *others = (number + 1 for number in lines)
    assert entry.message.endswith(
        f"`app.m.f0` calls it from there without awaiting, in line {first}{ends.format(*others)}"
    )
    assert not [one for one in UnresolvedCalls(a).found if one.called.site.caller.startswith("app.m.f")]


@pytest.mark.parametrize(
    "source",
    [
        "    spec = next(one for one in BOOKS if one.name == name)\n    {}spec.handler()\n",
        "    {}BY_NAME[name].handler()\n",
        "    for spec in BY_NAME.values():\n        {}spec.handler()\n",
        "    for _, spec in sorted(BY_NAME.items()):\n        {}spec.handler()\n",
        "    if spec := BY_NAME.get(name):\n        {}spec.handler()\n",
    ],
)
def test_objects_that_are_looked_up(tmp_path: Path, source: str) -> None:
    """An object of a library is followed as well, as far as its tables are in sight."""
    start = f"{LOAD}from vendor import Spec\nBOOKS = (Spec(name='a', handler=load),)\n"
    start += "BY_NAME = {spec.name: spec for spec in BOOKS}\n"
    a = source_analysis(tmp_path, f"{start}def run(name):\n{source.format('')}")
    assert codes(a) == ["CV022"]
    assert "`app.m.run` calls what is in it without awaiting" in a.entries[0].message
    # What else a library does with the function is not known.
    a = source_analysis(tmp_path, f"{start}async def run(name):\n{source.format('await ')}")
    assert codes(a) == ["CV011"]
    a = source_analysis(
        tmp_path, f"{start.replace('from vendor import Spec', SPEC)}async def run(name):\n{source.format('await ')}"
    )
    assert codes(a) == []


def test_a_registry_of_objects(tmp_path: Path) -> None:
    """The dispatcher gets each of them as a parameter."""
    source = (
        f"{LOAD}{MORE}{SPEC}SAVE = Spec(more)\nBOOKS = (Spec(handler=load), SAVE)\n"
        "async def run(spec: Spec, args, ctx):\n    if inspect.iscoroutinefunction(spec.handler):\n"
        "        return await spec.handler(args, ctx)\n    return spec.handler(args, ctx)\n"
        "async def go(name, ctx):\n    for spec in BOOKS:\n        await run(spec, None, ctx)\n"
    )
    a = source_analysis(tmp_path, source)
    assert (names(a), codes(a)) == ({"load", "more"}, [])
    a = source_analysis(tmp_path, f"{source}def other(spec: Spec):\n    spec.handler(1)\n")
    assert codes(a) == ["CV022", "CV022"]
    assert all("`app.m.other` calls" in entry.message for entry in a.entries)


@pytest.mark.parametrize(
    ("use", "code", "text"),
    [
        ("call(LOAD)", "CV011", "`app.m.other` gives it to other code"),
        ("call(ALL)", None, ""),
        ("each(ALL)", "CV022", "`app.m.each` calls it from there without awaiting"),
        ("run(LOAD)", None, ""),
        ("made().append(LOAD)", None, ""),
        ("call(len(ALL))", None, ""),
        ("print(*ALL)", None, ""),
        ("return LOAD", None, ""),
        ("return LOAD.handler", "CV011", "`app.m.other` gives it to other code"),
        ("made(LOAD.handler)", "CV011", "`app.m.other` gives it to other code"),
        ("return LOAD.info()", None, ""),
        ("return LOAD.handler.__name__", None, ""),
        ("made().prepare(1)", None, ""),
        ("made().handler(1)", "CV011", "`app.m.other` uses the `handler` of an object that is not known"),
    ],
)
def test_an_object_with_a_function_that_goes_somewhere_else(
    tmp_path: Path, use: str, code: str | None, text: str
) -> None:
    """The class of an object shows who reads it, but not where a function of the project has it without a type."""
    source = f"{LOAD}{SPEC}LOAD = Spec(load)\nALL = [LOAD]\nasync def run(spec: Spec):\n    await spec.handler()\n"
    source += "def each(specs):\n    for spec in specs:\n        spec.handler(1)\n" * ("each" in use)
    source += f"def call(spec):\n    return made(spec)\ndef other():\n    {use}\n"
    a = source_analysis(tmp_path, source)
    assert codes(a) == ([] if code is None else [code])
    assert all(text in entry.message for entry in a.entries)


def test_an_object_that_nothing_reads(tmp_path: Path) -> None:
    """The function is named there and not called."""
    for made in ("Spec(load)", "made(handler=load)"):
        [entry] = source_analysis(tmp_path, f"{LOAD}{SPEC}LOAD = {made}\ndef f(x):\n    x.prepare()\n").entries
        assert (entry.code, "nothing in sight calls it" in entry.message) == ("CV022", True)


REG = (
    "class Reg:\n    def __init__(self):\n        self.specs = []\n    def add(self, spec):\n"
    "        self.specs.append(spec)\n    {}def run(self, n, s):\n        {}\n"
)
FIND = "def find(name):\n    return made(name)\n{}def run(s):\n    {}\n"
KNOWN = "async def go(spec: Spec):\n    await spec.handler(1)\n"


@pytest.mark.parametrize(
    ("source", "call"),
    [
        ("class Reg:\n    specs: dict\n    {}def run(self, n, s):\n        {}\n", "self.specs[n].handler(s)"),
        (REG, "self.specs[n].handler(s)"),
        (REG, "self.specs[n].handler.__call__(s)"),
        (REG.replace("{}\n", "for spec in self.specs:\n            {}\n"), "spec.handler(s)"),
        (REG.replace("        {}\n", "        return [{} for spec in self.specs]\n"), "spec.handler(s)"),
        (FIND, "find('a').handler(s)"),
        (FIND.replace("    {}\n", "    spec = find('a')\n    {}\n"), "spec.handler(s)"),
        (FIND.replace("    {}\n", "    fn = find('a').handler\n    {}\n"), "fn(s)"),
        ("{}def run(spec, s):\n    {}\n", "spec.handler(s)"),
        ("SPEC = made()\n{}def run(s):\n    {}\n", "SPEC.handler(s)"),
    ],
)
def test_an_object_of_which_nothing_says_what_it_is(tmp_path: Path, source: str, call: str) -> None:
    """It may be the one that has the function, whatever the other reads of the attribute do."""
    kept = (
        "LOAD = Spec(load)",
        "ALL = {'a': Spec(handler=partial(load, 1))}",
        "ALL = [Spec(load if made() else None)]",
    )
    name = "Reg.run" if "Reg" in source else "run"
    for table in kept:
        for known in ("", KNOWN):
            code = f"{LOAD}{SPEC}{table}\n{known}{source.format('', call)}"
            [entry] = source_analysis(tmp_path, code).entries
            line = next(n for n, text in enumerate((HEADER + code).splitlines(), 1) if call in text)
            assert entry.code == "CV011"
            assert f"`app.m.{name}` uses the `handler` of an object that is not known, in line {line}:" in entry.message
    # Where the call is awaited, there is nothing more to say than that no other one is known.
    awaits = source.format("async ", f"await {call}")
    assert codes(source_analysis(tmp_path, f"{LOAD}{SPEC}LOAD = Spec(load)\n{KNOWN}{awaits}")) == []
    assert codes(source_analysis(tmp_path, f"{LOAD}{SPEC}LOAD = Spec(load)\n{awaits}")) == ["CV011"]
    # Another attribute says nothing of the function, and neither does one of an object that is known.
    other = source.format("", call.replace("handler", "prepare")) if "handler" in call else ""
    other += "OWN = made(handler=made)\ndef own():\n    OWN.handler(1)\n"
    assert codes(source_analysis(tmp_path, f"{LOAD}{SPEC}LOAD = Spec(load)\n{KNOWN}{other}")) == []


COMMANDS = "def main():\n    parser = made()\n    parser.{}\n    args = parser.parse_args()\n    return {}\n"


@pytest.mark.parametrize("setting", ["app.m", "app.m:load"])
@pytest.mark.parametrize("keep", ["set_defaults(run=load)", "add(Spec(run=load))", "add(Spec(load))"])
def test_a_root_that_a_call_in_sight_drops(tmp_path: Path, keep: str, setting: str) -> None:
    """The setting speaks for code that is not in sight: a call that may be of the function keeps its entry."""
    spec = "class Spec:\n    def __init__(self, run):\n        self.run = run\n"

    def report(name: str, call: str, root: str) -> list[tuple[str, int, bool]]:
        source = f"{HEADER}{LOAD}{spec}{COMMANDS.format(keep, call)}"
        path = tmp_path / name
        write_files(path, {"pyproject.toml": f'[tool.kwik-migrate]\nasync_roots = ["{root}"]\n'})
        write_files(path, {"src/app/m.py": source})
        found = analyse_(path, project(path, {}))
        line = next(n for n, text in enumerate(source.splitlines(), start=1) if keep in text)
        return [(one.code, one.line - line, "`app.m.main` uses the `run` of" in one.message) for one in found.entries]

    assert report("dropped", "args.run(args)", setting) == [("CV011", 0, True)]
    assert report("run", "asyncio.run(args.run(args))", setting) == []
    assert report("without", "args.run(args)", "app.other") == [("CV011", 0, True)]


def test_a_function_that_a_helper_registers(tmp_path: Path) -> None:
    """No call in sight is its own: the entry says to await it where it is called, before the setting ends it."""
    source = f"{LOAD}def add(name, run):\n    made(name).set_defaults(run=run)\nadd('load', load)\n"
    [entry] = source_analysis(tmp_path, source).entries
    assert (entry.code, "`app.m.add` gets it" in entry.message) == ("CV011", True)
    assert (entry.fix or "").startswith("add it to `async_roots` when what calls it awaits it")
    assert "await it there" in (entry.fix or "")


@pytest.mark.parametrize("use", ["return made(spec.handler)", "return spec.handler", "self.last = spec.handler"])
def test_an_object_that_is_not_known_whose_function_goes_somewhere_else(tmp_path: Path, use: str) -> None:
    """What it is given to may call it."""
    source = f"{LOAD}{SPEC}LOAD = Spec(load)\n{KNOWN}def run(self, spec):\n    {use}\n"
    [entry] = source_analysis(tmp_path, source).entries
    assert (entry.code, "`app.m.run` uses the `handler` of an object" in entry.message) == ("CV011", True)
    looked = "def run(spec):\n    return spec.handler.__name__, spec.handler is None\n"
    assert codes(source_analysis(tmp_path, f"{LOAD}{SPEC}LOAD = Spec(load)\n{KNOWN}{looked}")) == []


OTHERS = "SPECS = [Spec(load)]\nasync def run(ctx):\n    for spec in SPECS:\n        await spec.handler(ctx)\n"


@pytest.mark.parametrize(
    "use",
    [
        "data = {'a': 1}\n    data.handler(1)",
        "data = [1] if text else {}\n    data.handler(1)",
        "data = 'a'\n    if text:\n        data = (1, 2)\n    data.handler(1)",
        "data = dict(a=1)\n    data.handler(1)",
        "json.loads(text).handler(1)",
        "given.handler(1)",
        "others.handler(1)",
        "CLIENT.handler(1)",
        "vendor.Client().handler(1)",
        "with vendor.Client() as client, open(text) as file:\n        client.handler(1), file.handler(1)",
        "Holder().client.handler(1)",
        "given = given or {'a': 1}\n    given.handler(1)",
        "others = others or ('a',)\n    others.handler(1)",
        "data = []\n    data = data if text else [1]\n    data.handler(1)",
        "data = {}\n    more = data or {}\n    data = more or {}\n    data.handler(1)",
        "named = named or {}\n    named.handler(1)",
        "data = {'a': 1}.copy()\n    data.handler(1)",
        "data = {}\n    more = data.copy()\n    more.handler(1)",
        "rows = ['a', 'b']\n    rows[0].handler(1)",
        "rows = {'a': 1}\n    rows['a'].handler(1)",
        "for row in ('a', 'b'):\n        row.handler(1)",
        "rows = [{}, {'a': 1}]\n    for row in rows: row.handler(1)",
        "[row.handler(1) for row in ['a', vendor.Client()]]",
    ],
)
def test_an_object_that_is_known_to_be_another_one(tmp_path: Path, use: str) -> None:
    """A dictionary that is written out, or an object of a library, has no function of the project."""
    rest = "class Holder:\n    def __init__(self): self.client = vendor.Client()\nCLIENT = vendor.Client()\n"
    rest += f"def other(text, *others, named: dict | None = None, **given):\n    {use}\n"
    source = f"import json, vendor\n{LOAD}{SPEC}{OTHERS}"
    assert codes(source_analysis(tmp_path, source + rest)) == []
    # It is no call of the function either.
    a = source_analysis(tmp_path, f"import json, vendor\n{LOAD}{SPEC}SPECS = [Spec(load)]\n{rest}")
    assert (codes(a), "nothing in sight calls what is in it" in a.entries[0].message) == (["CV022"], True)


@pytest.mark.parametrize(
    "use",
    [
        "text.handler(1)",
        "data = {}\n    data = made(data)\n    data.handler(1)",
        "made().handler(1)",
        "data = {}\n    data = data or text\n    data.handler(1)",
        "data = {}\n    more = data or text\n    data = more or {}\n    data.handler(1)",
        "text = text or {}\n    text.handler(1)",
        "text.copy().handler(1)",
        "rows = ['a', made()]\n    rows[0].handler(1)",
        "rows = []\n    rows.append(made())\n    rows[0].handler(1)",
        "for row in (text, 1):\n        row.handler(1)",
        "for row in made():\n        row.handler(1)",
        "rows = [text]\n    [row.handler(1) for row in rows]",
        "rows = []\n    made(rows)\n    rows[0].handler(1)",
    ],
)
def test_an_object_that_may_be_one_with_a_function(tmp_path: Path, use: str) -> None:
    """A parameter without a type may be any, and so may what a function of a library gives."""
    a = source_analysis(tmp_path, f"{LOAD}{SPEC}{OTHERS}def other(text):\n    {use}\n")
    assert (codes(a), "of an object that is not known" in a.entries[0].message) == (["CV011"], True)


@pytest.mark.parametrize(
    "use",
    [
        "INFO = {'doc': inspect.getdoc(load)}\n",
        "INFO = [{'a': (1, inspect.signature(load))}]\n",
        "def info():\n    return inspect.signature(load), 1\n",
        "@router.get('/x', description=inspect.getdoc(load))\ndef other(): ...\n",
        "made(1, doc=str(inspect.getdoc(load)))\n",
    ],
)
def test_what_is_read_of_a_function_in_a_table_or_call(tmp_path: Path, use: str) -> None:
    """The function is not there, and nothing calls it from there."""
    assert codes(source_analysis(tmp_path, f"import inspect\n{LOAD}{use}")) == []
    # One that is there itself has its finding.
    assert codes(source_analysis(tmp_path, f"import inspect\n{LOAD}{use}OTHER = [load]\n")) == ["CV022"]


@pytest.mark.parametrize("read", ["inspect.getsource", "inspect.isfunction", "inspect.getfile", "get_type_hints"])
def test_a_function_whose_source_is_read(tmp_path: Path, read: str) -> None:
    """Nothing calls it there."""
    source = f"from typing import get_type_hints\n{LOAD}{SPEC}{OTHERS}"
    a = source_analysis(tmp_path, f"{source}def lines():\n    return [{read}(spec.handler) for spec in SPECS]\n")
    assert (names(a), codes(a)) == ({"load"}, [])


@pytest.mark.parametrize(
    "run", ["for spec in SPECS.values():\n        {}spec.handler(1)", "spec = SPECS.get(1)\n    {}spec.handler(1)"]
)
def test_an_object_that_an_annotated_function_makes(tmp_path: Path, run: str) -> None:
    """It is one of that class, also in a table beside one that is written out."""
    source = f"{LOAD}{MORE}{SPEC}def entry(n) -> Spec:\n    return Spec(partial(more, n))\n"
    source += "SPECS = {'a': Spec(load), 'b': entry(2)}\n"
    a = source_analysis(tmp_path, f"{source}def run():\n    {run.format('')}\n")
    assert codes(a) == ["CV022", "CV022"]
    assert all("`app.m.run` calls" in entry.message for entry in a.entries)
    assert codes(source_analysis(tmp_path, f"{source}async def run():\n    {run.format('await ')}\n")) == []


ASK = (
    "async def run(spec{}, args, ctx):\n    if inspect.iscoroutinefunction({}):\n"
    "        return await spec.handler(args, ctx)\n"
)
THREAD = "anyio.to_thread.run_sync(partial(spec.handler, args, ctx))"


@pytest.mark.parametrize("asked", ["spec.handler", "inspect.unwrap(spec.handler)"])
@pytest.mark.parametrize("type_", [": Spec", ""])
@pytest.mark.parametrize(
    "other",
    [
        THREAD,
        "anyio.to_thread.run_sync(spec.handler, args, ctx)",
        "asyncio.to_thread(spec.handler, args, ctx)",
        "made(spec.handler)",
    ],
)
def test_a_dispatcher_with_a_thread_for_plain_functions(tmp_path: Path, asked: str, type_: str, other: str) -> None:
    """It awaits a coroutine function: what it does with the others is right for them."""
    run = f"{ASK.format(type_, asked)}    return await {other}\n"
    tables = f"{LOAD}{MORE}{SPEC}SAVE = Spec(more)\nBOOKS = (Spec(handler=load), SAVE)\n{KNOWN}"
    assert codes(source_analysis(tmp_path, f"{tables}{run}")) == []
    # That says nothing of another function.
    late = f"async def late(spec: Spec, args, ctx):\n    return await {other}\n"
    assert set(codes(source_analysis(tmp_path, f"{tables}{run}{late}"))) == (
        {"CV011"} if "made" in other else {"CV022"}
    )


@pytest.mark.parametrize("asked", ["fn", "inspect.unwrap(fn)"])
def test_a_function_that_asks_and_has_a_thread_for_the_others(tmp_path: Path, asked: str) -> None:
    """The same goes for one that gets the function itself."""
    use = f"async def use(fn, x):\n    if inspect.iscoroutinefunction({asked}):\n        return await fn(x)\n"
    use += "    return await asyncio.to_thread(fn, x)\n"
    assert codes(source_analysis(tmp_path, f"import inspect\n{LOAD}{use}def g():\n    use(load, 1)\n")) == []


@pytest.mark.parametrize("asked", ["fn", "self.fn", "inspect.unwrap(fn)"])
def test_an_object_that_asks_when_it_is_made(tmp_path: Path, asked: str) -> None:
    """It keeps the answer, and its methods choose by it."""
    job = "import inspect\nclass Job:\n    def __init__(self, fn):\n        self.fn = fn\n"
    job += f"        self.is_async = inspect.iscoroutinefunction({asked})\n    async def __call__(self, x):\n"
    job += "        if self.is_async:\n            return await self.fn(x)\n        return await {}\n"
    source = f"{LOAD}{job}JOB = Job(load)\nasync def run():\n    await JOB(1)\n"
    assert codes(source_analysis(tmp_path, source.format("asyncio.to_thread(self.fn, x)"))) == []
    # A method that does not await is no better for it.
    other = "class Other(Job):\n    def now(self): return self.fn(1)\nOTHER = Other(load)\n"
    a = source_analysis(tmp_path, source.format("asyncio.to_thread(self.fn, x)") + other)
    assert set(codes(a)) == {"CV022"}
    assert all("`app.m.Other.now` calls it from there without awaiting" in entry.message for entry in a.entries)


def test_a_dispatcher_that_only_has_a_thread(tmp_path: Path) -> None:
    """The finding names the line that gives it the function."""
    run = f"async def run(spec: Spec, args, ctx):\n    return await {THREAD}\n"
    for table, text in (
        ("LOAD = Spec(load)", "runs it in a thread"),
        ("T = [Spec(load)]", "runs what is in it in a thread"),
    ):
        code = f"{LOAD}{SPEC}{table}\n{run}"
        [entry] = source_analysis(tmp_path, code).entries
        line = next(n for n, line in enumerate((HEADER + code).splitlines(), 1) if THREAD in line)
        assert (entry.code, f"`app.m.run` {text}, in line {line}" in entry.message) == ("CV022", True)


NAMED = "from typing import NamedTuple\nclass Rule(NamedTuple):\n    name: str\n    fn: object\n"


@pytest.mark.parametrize(
    "loop",
    [
        "for name, fn in RULES:\n        {}",
        "for rule in RULES:\n        name, fn = rule\n        {}",
        "fn = RULES[0][1]\n    {}",
    ],
)
def test_named_tuples_that_are_unpacked(tmp_path: Path, loop: str) -> None:
    """Each field has its place."""
    start = f"{LOAD}{MORE}{NAMED}RULES = [Rule('a', load), Rule(fn=more, name='b')]\n"
    a = source_analysis(tmp_path, f"{start}async def run(s):\n    {loop.format('await fn(s)')}\n")
    assert codes(a) == []
    a = source_analysis(tmp_path, f"{start}def run(s):\n    {loop.format('fn(s)')}\n")
    [entry] = a.entries
    assert (entry.code, "`app.m.run` calls what is in it" in entry.message) == ("CV022", True)
    a = source_analysis(tmp_path, f"{start}def run(s):\n    {loop.format('name(s)')}\n")
    assert "nothing in sight calls what is in it" in a.entries[0].message


@pytest.mark.parametrize("given", ["RULES", "rules=RULES", "[load, more]"])
def test_a_table_that_a_function_gets(tmp_path: Path, given: str) -> None:
    """What that does with its parameter is done with the table."""
    code = f"{LOAD}{MORE}RULES = [load, more]\n{{}}def run(s, rules):\n    for rule in rules:\n        {{}}\n"
    code += f"def go(s):\n    run(s, {given})\n"
    a = source_analysis(tmp_path, code.format("", "rule(s)"))
    texts = [entry.message for entry in a.entries]
    assert ["`app.m.run` calls what is in it without awaiting" in text for text in texts][-1]
    a = source_analysis(tmp_path, code.format("async ", "await rule(s)"))
    assert codes(a) == ["CV022"] * (given == "[load, more]")  # the variable then has no use
    a = source_analysis(tmp_path, code.format("", "made(rule)\n        rule(s) if made() else made(rules)"))
    assert "`app.m.run` calls what is in it without awaiting" in a.entries[-1].message


CALL = "async def call(fn, *args):\n    return await fn(*args)\n"


@pytest.mark.parametrize(
    ("helper", "use", "code", "text"),
    [
        (CALL, "await call(TABLE[name], 1)", None, ""),
        (CALL, "fn = TABLE.get(name)\n    await call(fn, 1)", None, ""),
        (f"{CALL}async def twice(fn):\n    return await call(fn)\n", "await twice(TABLE[name])", None, ""),
        (CALL, "await call(TABLE[name], 1)\n    made(TABLE)", "CV011", "gives what is in it to other code"),
        (
            "def show(fn):\n    print(fn.__name__)\n",
            "show(TABLE[name])",
            "CV022",
            "nothing in sight calls what is in it",
        ),
        (CALL.replace("await fn", "fn"), "await call(TABLE[name], 1)", "CV022", "calls what is in it without awaiting"),
    ],
)
def test_an_item_that_a_function_awaits(tmp_path: Path, helper: str, use: str, code: str | None, text: str) -> None:
    """It is called there, and rightly so; one that only reads it does not call it."""
    a = source_analysis(tmp_path, f"{LOAD}{helper}TABLE = {{'a': load}}\nasync def run(name):\n    {use}\n")
    assert codes(a) == ([] if code is None else [code])
    assert all(text in entry.message for entry in a.entries)


def test_a_method_that_gets_a_table(tmp_path: Path) -> None:
    """The object comes before it."""
    source = f"{LOAD}RULES = [load]\nclass K:\n    def run(self, rules, others):\n        rules[0](1)\nk = K()\n"
    a = source_analysis(tmp_path, f"{source}def go():\n    k.run(RULES, 1)\n")
    assert "`app.m.K.run` calls what is in it without awaiting" in a.entries[0].message
    a = source_analysis(tmp_path, f"{source}def go():\n    k.run(1, RULES)\n")
    assert "nothing in sight calls what is in it" in a.entries[0].message


def test_a_function_that_gives_away_a_table_it_gets(tmp_path: Path) -> None:
    """The finding is about that place, also in another module."""
    other = "def run(rules):\n    return made(rules)\n"
    source = f"{LOAD}from app.other import run\nRULES = [load]\nasync def go():\n    await RULES[0]()\n    run(RULES)\n"
    [entry] = source_analysis(tmp_path, source, other=other).entries
    assert (entry.code, "`app.other.run` gives what is in it to other code" in entry.message) == ("CV011", True)


@pytest.mark.parametrize("made", ["Steps([load])", "Steps(all=[load])", "Steps({'a': load})"])
def test_an_object_with_a_table_that_another_module_gives_away(tmp_path: Path, made: str) -> None:
    """The name of its attribute leads there."""
    steps = "from dataclasses import dataclass\n@dataclass\nclass Steps:\n    all: object\n"
    source = f"{LOAD}{steps}STEPS = {made}\nasync def go():\n    await STEPS.all[0]()\n"
    a = source_analysis(tmp_path, source, other="from app.m import Steps\ndef run(x: Steps):\n    made(x.all)\n")
    assert (codes(a), "`app.other.run` gives" in a.entries[0].message) == (["CV011"], True)


def test_the_functions_that_a_class_of_tests_is_parametrized_with(tmp_path: Path) -> None:
    """Its methods get them like a test."""
    write(tmp_path / "pyproject.toml", "")
    test = "import pytest\nfrom app.m import load, more\n@pytest.mark.parametrize('fn', [load, more])\nclass TestAll:\n"
    files = {
        "src/app/m.py": f"{HEADER}{LOAD}{MORE}",
        "tests/test_m.py": f"{test}    def test_a(self, fn):\n        fn()\n",
    }
    a = analyse_(tmp_path, project(tmp_path, files))
    check_invariants(a)
    [entry] = a.entries
    assert "`tests.test_m.TestAll.test_a` calls what is in it" in entry.message


def test_what_a_function_makes_of_another_one_in_a_table(tmp_path: Path) -> None:
    """The table has what it gives: what it does with the function counts, as outside of a table."""
    label = "def label(fn):\n    return fn.__name__\n"
    a = source_analysis(tmp_path, f"{LOAD}{label}TABLE = {{'load': label(load)}}\n")
    assert (names(a), codes(a)) == ({"load"}, [])
    a = source_analysis(tmp_path, f"{LOAD}def call(fn):\n    return fn()\nTABLE = [call(load)]\n")
    assert "`app.m.call`, which gets it, calls it without awaiting it" in a.entries[0].message


def test_another_name_of_a_function(tmp_path: Path) -> None:
    """Its calls are awaited like those of the function."""
    label = "def label(fn):\n    return fn.__name__\n"
    body = "service = load\n    print(label(service))\n    session.flush()\n    return service()"
    a = source_analysis(tmp_path, f"{LOAD}{label}{ROUTE}{body}\n")
    assert (names(a), codes(a)) == ({"load", "route"}, [])
    assert "service()" in awaited(a)
    a = source_analysis(tmp_path, f"{LOAD}{label}{ROUTE}service = load if made() else made\n    return service()\n")
    assert codes(a) == ["CV022"]


MANY = 150
SECONDS = 6


@pytest.mark.parametrize("tables", [1, MANY])
def test_many_functions_in_tables(tmp_path: Path, tables: int) -> None:
    """The calls of the project are read once, however many functions and tables there are."""
    source = "".join(LOAD.replace("load", f"load{n}") for n in range(MANY))
    source += "".join(f"def idle{n}(x):\n    return str(x).strip().join(repr(x))\n" for n in range(4 * MANY))
    rows = [f"load{n}" for n in range(MANY)]
    size = MANY // tables
    for n in range(tables):
        source += f"T{n} = [{', '.join(rows[n * size : (n + 1) * size])}]\ndef run{n}(name):\n    T{n}[name]()\n"
    symbols = project(tmp_path, {"src/app/m.py": HEADER + source, "pyproject.toml": ""})
    roots = roots_of(tmp_path, symbols)
    start = time.process_time()
    a = analyse(symbols, roots, Config.load(tmp_path), symbols.manifest)
    assert time.process_time() - start < SECONDS
    assert codes(a) == ["CV022"] * tables


def test_many_objects_and_reads_of_unknown_ones(tmp_path: Path) -> None:
    """The functions of the project are listed once, and not for each object with one."""
    source = "class Spec:\n    def __init__(self, handler): self.handler = handler\nSPECS = []\n"
    source += "".join(LOAD.replace("load", f"load{n}") + f"SPECS.append(Spec(load{n}))\n" for n in range(2 * MANY))
    source += "".join(f"async def run{n}(x, s):\n    await x.handler(s)\n" for n in range(2 * MANY))
    symbols = project(tmp_path, {"src/app/m.py": HEADER + source, "pyproject.toml": ""})
    roots = roots_of(tmp_path, symbols)
    start = time.process_time()
    a = analyse(symbols, roots, Config.load(tmp_path), symbols.manifest)
    assert time.process_time() - start < SECONDS
    assert codes(a) == ["CV011"] * 2 * MANY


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
        ("def use(fn, x):\n    x.sort(key=fn)\n", "CV022", "calls it without awaiting it"),
        ("def use(fn):\n    return fn.__call__(1)\n", "CV022", "calls it without awaiting it"),
        ("async def use(fn):\n    return await fn.__call__(1)\n", None, ""),
        ("def use(fn):\n    return made(fn.__call__)\n", "CV011", "what it does with it must await it"),
        # Through ``partial``, a lambda or another name.
        ("async def use(fn, *a):\n    await asyncio.to_thread(partial(fn, *a))\n", "CV022", "runs it in a thread"),
        ("async def use(fn, *a):\n    await asyncio.to_thread(lambda: fn(*a))\n", "CV022", "runs it in a thread"),
        ("async def use(fn):\n    call = partial(fn)\n    await asyncio.to_thread(call)\n", "CV022", "in a thread"),
        ("def use(fn, *a):\n    return partial(fn, *a)()\n", "CV022", "calls it without awaiting it"),
        ("async def use(fn, *a):\n    return await partial(fn, *a)()\n", None, ""),
        ("def use(fn, *a):\n    call = partial(fn, *a)\n    return call()\n", "CV022", "calls it without awaiting"),
        ("async def use(fn, *a):\n    call = partial(fn, *a)\n    return await call()\n", None, ""),
        ("def use(fn, *a):\n    fn = partial(fn, *a)\n    return fn()\n", "CV022", "calls it without awaiting it"),
        ("def use(fn):\n    return sorted('ab', key=lambda x: fn(x))\n", "CV022", "calls it without awaiting it"),
        ("def inner(fn):\n    fn()\ndef use(fn):\n    inner(partial(fn, 1))\n", "CV022", "calls it without awaiting"),
        ("async def inner(fn):\n    await fn()\nasync def use(fn):\n    await inner(lambda: fn(1))\n", None, ""),
        ("def use(fn):\n    return partial(fn, 1)\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    made(lambda: fn)\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    return fn.__call__\n", "CV011", "what it does with it must await it"),
        ("def use(fn):\n    call = fn\n    call = made()\n    call()\n", "CV011", "what it does with it must"),
        ("def use(fn):\n    made(lambda: made())\n    return fn.__name__\n", None, ""),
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


def test_a_function_with_several_definitions_that_is_given_another(tmp_path: Path) -> None:
    """Which of them runs is not known, so none of them is named."""
    source = f"{LOAD}if made():\n    def use(fn):\n        fn()\nelse:\n    def use(fn): ...\ndef g():\n    use(load)\n"
    [entry] = source_analysis(tmp_path, source).entries
    assert (entry.code, "gets it" in entry.message) == ("CV022", False)


def test_a_method_that_is_given_a_function(tmp_path: Path) -> None:
    """The object comes before the function."""
    source = f"{LOAD}class K:\n    def use(self, fn, other):\n        other()\n        return fn.__name__\nk = K()\n"
    assert codes(source_analysis(tmp_path, f"{source}k.use(load, 1)\n")) == []
    assert codes(source_analysis(tmp_path, f"{source}k.use(1, load)\n")) == ["CV022"]
    assert codes(source_analysis(tmp_path, f"{source}k.use(other=1, fn=load)\n")) == []
    assert codes(source_analysis(tmp_path, f"{source}k.use(other=load, fn=1)\n")) == ["CV022"]
    # With ``super()`` too, and not where a module comes before the function.
    own = "class Own(K):\n    def go(self):\n        super().use({})\n"
    assert codes(source_analysis(tmp_path, f"{source}{own.format('load, 1')}")) == []
    assert codes(source_analysis(tmp_path, f"{source}{own.format('1, load')}")) == ["CV022"]
    plain = f"{LOAD}def use(fn, other):\n    other()\n    return fn.__name__\n"
    for given, expected in (("load, 1", []), ("1, load", ["CV022"])):
        other = f"from app import m\nfrom app.m import load\ndef go():\n    m.use({given})\n"
        assert codes(source_analysis(tmp_path, plain, other=other)) == expected
    # Of a method under another name, it is not known here what it gets first.
    a = source_analysis(tmp_path, f"{source}def go():\n    use = k.use\n    use(load, 1)\n")
    assert ["gets it" in message for message in messages(a)] == [False]


STUB = "    def run(self, fn, s): ...\n"
NOW = "class Now(Runner):\n    def run(self, fn, s):\n        return fn(s) + 1\n"
LATER_ON = "class Now(Runner):\n    async def run(self, given, s):\n        return await given(s)\n"


@pytest.mark.parametrize(
    ("runner", "code", "receiver"),
    [
        # What takes the place of the method counts, whether or not it is known to be there.
        (f"class Runner(Protocol):\n{STUB}", "CV011", "Runner.run"),
        (f"class Runner(Protocol):\n{STUB}{NOW}", "CV022", "Now.run"),
        (f"class Runner(ABC):\n    @abstractmethod\n{STUB}", "CV011", "Runner.run"),
        ("class Runner(Protocol):\n    def run(self, fn, s):\n        return s\n", "CV011", "Runner.run"),
        (
            "class Runner(ABC):\n    @abstractmethod\n    def run(self, fn, s):\n        return s\n",
            "CV011",
            "Runner.run",
        ),
        (f"class Runner(ABC):\n    @abstractmethod\n{STUB}{NOW}", "CV022", "Now.run"),
        (f"class Runner(ABC):\n    @abstractmethod\n{STUB}{LATER_ON}", "CV011", "Runner.run"),
        (
            "class Runner:\n    def run(self, fn, s):\n        'Run it.'\n        raise NotImplementedError\n",
            "CV011",
            "Runner.run",
        ),
        ("class Runner:\n    def run(self, fn, s):\n        raise NotImplementedError('x')\n", "CV011", "Runner.run"),
        (f"class Runner:\n    def run(self, fn, s):\n        return s\n{NOW}", "CV022", "Now.run"),
        (f"class Runner:\n    def run(self, fn, s):\n        return s\n{NOW.replace('def run', 'def go')}", None, ""),
        (f"class Runner:\n    async def run(self, fn, s):\n        return await fn(s)\n{LATER_ON}", None, ""),
    ],
)
def test_a_method_that_other_classes_override(tmp_path: Path, runner: str, code: str | None, receiver: str) -> None:
    """A function that is given to it may be called by any of them."""
    source = f"from abc import ABC, abstractmethod\nfrom typing import Protocol\n{LOAD}{runner}"
    for given in ("load", "partial(load, 1)"):
        a = source_analysis(tmp_path, f"{source}def use(r: Runner, s: Session):\n    return r.run({given}, s)\n")
        assert codes(a) == ([] if code is None else [code])
        assert all(f"`app.m.{receiver}`" in entry.message for entry in a.entries)
    # A method that gives it to another one does what that one does.
    passed = "class Outer:\n    def go(self, fn, r: Runner):\n        return r.run(fn, 1)\n"
    a = source_analysis(tmp_path, f"{source}{passed}def use(o: Outer, r: Runner):\n    o.go(load, r)\n")
    assert codes(a) == ([] if code is None else [code])


@pytest.mark.parametrize(
    "body",
    [
        "with s:\n            return fn(s)",
        "if s:\n            return fn(s)",
        "for _ in s:\n            fn(s)",
        "try:\n            fn(s)\n        finally:\n            made()",
        "'Run it.'\n        if s:\n            raise NotImplementedError\n        return fn(s)",
    ],
)
def test_a_method_with_a_compound_statement(tmp_path: Path, body: str) -> None:
    """It is no stub, whatever its first statement is."""
    runner = f"class Runner:\n    def run(self, fn, s):\n        {body}\n"
    a = source_analysis(tmp_path, f"{LOAD}{runner}def use(r: Runner):\n    r.run(load, 1)\n")
    [entry] = a.entries
    assert (entry.code, "`app.m.Runner.run`, which gets it, calls it without" in entry.message) == ("CV022", True)


def test_a_method_of_a_class_that_has_no_certain_name(tmp_path: Path) -> None:
    """All that take its place count then."""
    source = f"{LOAD}class Runner:\n    def run(self, fn, s):\n        return s\nRunner = made(Runner)\n{NOW}"
    a = source_analysis(tmp_path, f"{source}def use(r: Runner):\n    r.run(load, 1)\n")
    assert codes(a) == ["CV022"]
    assert "`app.m.Now.run`" in a.entries[0].message


@pytest.mark.parametrize("call", ["Runner().run(load, 1)", "Runner.run(Runner(), load, 1)", "Now(1).same(load)"])
def test_a_method_whose_class_is_certain(tmp_path: Path, call: str) -> None:
    """Of an object that is made there, or for ``super()``, no other class counts."""
    runner = "class Runner:\n    def run(self, fn, s):\n        return s\n"
    own = f"{NOW}    def same(self, fn):\n        return super().run(fn, 1)\n"
    a = source_analysis(tmp_path, f"{LOAD}{runner}{own}def use():\n    {call}\n")
    assert codes(a) == []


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


# -- lambdas ---------------------------------------------------------------------------------------------------


GUARDED = "def guarded(read):\n    try:\n        return read()\n    except ValueError:\n        return None\n"
GET = LOAD.replace("load()", "load(ctx, x)", 1)


def test_the_lambdas_that_a_function_of_the_project_calls(tmp_path: Path) -> None:
    """The one place to change is the call in that function, whatever number of lambdas it gets."""
    source = f"{GET}{GUARDED}{ROUTE}return guarded(lambda: load(ctx, 1))\n"
    source += "@router.get('/b')\ndef other(ctx: Context):\n    return guarded(read=lambda: load(ctx, 2))\n"
    a = source_analysis(tmp_path, source)
    assert blocked(a) == [("load(ctx, 1)", "CV022"), ("load(ctx, 2)", "CV022")]
    [entry] = a.entries
    line = next(n for n, text in enumerate((HEADER + source).splitlines(), 1) if "return read()" in text)
    assert (entry.code, entry.line) == ("CV022", line)
    assert "`app.m.guarded` calls a lambda that it is given without awaiting it" in entry.message
    assert "`app.m.load`" in entry.message
    assert "await it in `app.m.guarded`" in (entry.fix or "")


def test_a_lambda_whose_coroutine_is_awaited(tmp_path: Path) -> None:
    """The function awaits what the lambda gives, so nothing is wrong."""
    awaiting = GUARDED.replace("def", "async def").replace("return read()", "return await read()")
    a = source_analysis(tmp_path, f"{GET}{awaiting}{ROUTE}load(ctx, 2)\n    return guarded(lambda: load(ctx, 1))\n")
    assert codes(a) == []
    assert "load(ctx, 1)" in {text_at(a, site) for site in a.run_sites}


@pytest.mark.parametrize(
    "use", ["made(lambda: load(ctx, 1))", "guarded(lambda: load(ctx, 1) or 2)", "x = lambda: load(ctx, 1)"]
)
def test_a_lambda_that_gives_something_else_or_goes_elsewhere(tmp_path: Path, use: str) -> None:
    """It is at fault itself: it cannot await."""
    a = source_analysis(tmp_path, f"{GET}{GUARDED}{ROUTE}{use}\n")
    assert (blocked(a), codes(a)) == ([("load(ctx, 1)", "CV030")], [])


@pytest.mark.parametrize("override", ["lambda: 5", "lambda: made(1)", f"lambda: {KWIK}"])
def test_a_lambda_for_a_dependency(tmp_path: Path, override: str) -> None:
    """There is nothing to follow in it; a coroutine in it is a finding of its own."""
    source = "from fastapi import FastAPI\napp = FastAPI()\ndef name(): return 1\n"
    a = source_analysis(tmp_path, f"{source}app.dependency_overrides[name] = {override}\n")
    assert codes(a) == []
    assert blocked(a) == ([(KWIK, "CV030")] if KWIK in override else [])


# -- what an annotation says of the items ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "run",
    [
        "spec = self.specs[name]\n        {}spec.handler(1)",
        "{}self.specs[name].handler(1)",
        "spec = self.specs.get(name)\n        {}spec.handler(1)",
        "for spec in self.specs.values():\n            {}spec.handler(1)",
    ],
)
def test_the_items_of_a_registry_that_is_annotated(tmp_path: Path, run: str) -> None:
    """They are objects of that class, and no unknown ones."""
    source = f"{LOAD}{SPEC}class Reg:\n    def __init__(self): self.specs: dict[str, Spec] = dict()\n"
    source += "    def add(self, spec: Spec): self.specs[1] = spec\n    {}def run(self, name):\n        {}\n"
    source += "REG = Reg()\nREG.add(Spec(load))\n"
    [entry] = source_analysis(tmp_path, source.format("", run.format(""))).entries
    assert (entry.code, "`app.m.Reg.run` calls it from there without awaiting" in entry.message) == ("CV022", True)
    assert codes(source_analysis(tmp_path, source.format("async ", run.format("await ")))) == []


@pytest.mark.parametrize("other", ["made(load, 1)", "{'a': made}.get('b', load)(1)", "made().add(load)"])
def test_a_function_in_a_table_and_somewhere_else(tmp_path: Path, other: str) -> None:
    """The entry of the table is about what is called from there: another place that may call it has its own."""
    a = source_analysis(tmp_path, f"{LOAD}T = [load]\ndef f():\n    {other}\n")
    assert codes(a) == ["CV022", "CV022"]
    # Nor does it matter which place comes first.
    b = source_analysis(tmp_path / "b", f"{LOAD}def f():\n    {other}\nT = [load]\n")
    assert codes(b) == ["CV022", "CV022"]


# -- what a function gets with a star --------------------------------------------------------------------------

STEPS = (
    "class Line:\n    def __init__(self, {}*steps):\n        self.steps = {}\n    <def> run(self, x):\n"
    "        for step in self.steps:\n            <await>step(x)\n"
)
RUN_ALL = "<def> run_all(x, *steps):\n    for step in steps:\n        <await>step(x)\n"
BUS_OF_NAMES = (
    "class Bus:\n    def __init__(self, **all):\n        self.all = all\n"
    "    <def> emit(self, name, x):\n        <await>self.all[name](x)\n"
)
WITH_STARS = {
    "a constructor": (f"{STEPS.format('', 'steps')}LINE = Line(load, more)\n", "LINE.run(x)"),
    "after another one": (f"{STEPS.format('name, ', 'steps')}LINE = Line('a', load, more)\n", "LINE.run(x)"),
    "a copy": (f"{STEPS.format('', 'list(steps)')}LINE = Line(load, more)\n", "LINE.run(x)"),
    "a function": (RUN_ALL, "run_all(x, load, more)"),
    "a list": (f"{RUN_ALL}ALL = [load, more]\n", "run_all(x, *ALL)"),
    "one that gives it on": (
        f"{RUN_ALL}<def> outer(x, *steps):\n    <await>run_all(x, *steps)\n",
        "outer(x, load, more)",
    ),
    "names": (f"{BUS_OF_NAMES}BUS = Bus(a=load, b=more)\n", "BUS.emit('a', x)"),
    "a dictionary": (f"{BUS_OF_NAMES}ALL = {{'a': load, 'b': more}}\nBUS = Bus(**ALL)\n", "BUS.emit('a', x)"),
}
"""Functions that give a table with ``load`` and ``more`` to what calls them, and the call that leads there."""


@pytest.mark.parametrize("where", WITH_STARS)
def test_functions_that_are_given_with_a_star(tmp_path: Path, where: str) -> None:
    """They are in a table: the call from there has one entry until something awaits it."""
    source, use = WITH_STARS[where]
    source = f"{LOAD}{MORE}".replace("()", "(x)") + f"{source}<def> f(x):\n    <await>{use}\n"
    [entry] = source_analysis(tmp_path / "a", _before(source)).entries
    assert (entry.code, entry.message.startswith("`app.m.load` and `app.m.more` become coroutines")) == ("CV022", True)
    assert "calls what is in it without awaiting" in entry.message
    assert codes(source_analysis(tmp_path / "b", _after(source))) == []


@pytest.mark.parametrize("where", WITH_STARS)
def test_sessions_for_functions_that_are_given_with_a_star(tmp_path: Path, where: str) -> None:
    """The entry of each function says which call gives it the session, or asks for an annotation first."""
    source, use = WITH_STARS[where]
    route = _before(f"{source}{ROUTE}{use.replace('x', 'session')}\n")
    typed = "def load(x: Session):\n    x.scalar(1)\ndef more(x: Session):\n    x.scalar(2)\n"
    a = source_analysis(tmp_path / "a", f"{typed}{route}")
    reasons = [a.out_of_sight[name] for name in ("app.m.load", "app.m.more")]
    assert all("gives an async session to what may be this function" in reason for reason in reasons)
    b = source_analysis(tmp_path / "b", f"{typed.replace('x: Session', 'x')}{route}")
    assert blocked(b) == [("x.scalar(1)", "CV022"), ("x.scalar(2)", "CV022")]


def test_what_comes_before_a_star(tmp_path: Path) -> None:
    """It is no part of it, nor is what has a name."""
    source = "def go(first, *others, last=None):\n    for one in others:\n        one(1)\n    made({})\n"
    for use, given in (("first", "load, print"), ("last", "print, print, last=load")):
        a = source_analysis(tmp_path / use, f"{LOAD}{source.format(use)}go({given})\n")
        assert codes(a) == ["CV011"]


# -- what the framework calls as well --------------------------------------------------------------------------

IN_REGISTRY = "ALL = {}\ndef on(fn):\n    ALL['a'] = fn\n    return fn\n"
PING = f"@router.get('/ping')\ndef ping():\n    return {KWIK}\n"
CALLS_PING = "def f():\n    {}\n"


@pytest.mark.parametrize(
    "source",
    [
        f"{IN_REGISTRY}@on\n{PING}{CALLS_PING.format("ALL['a']()")}",
        f"{IN_REGISTRY}{PING.replace('def ping', '@on\ndef ping')}{CALLS_PING.format("ALL['a']()")}",
        f"{PING}T = {{'a': ping}}\n{CALLS_PING.format("T['a']()")}",
        f"{PING}def call(fn):\n    fn()\n{CALLS_PING.format('call(ping)')}",
    ],
)
def test_a_route_that_other_code_calls_too(tmp_path: Path, source: str) -> None:
    """A call in sight that drops its coroutine has the entry of any function; what is not in sight has none."""
    assert codes(source_analysis(tmp_path / "a", source)) == ["CV022"]
    awaited = source.replace("def f", "async def f").replace("    ALL['a']()", "    await ALL['a']()")
    awaited = awaited.replace("    T['a']()", "    await T['a']()").replace("    call(ping)", "    await call(ping)")
    awaited = awaited.replace("def call(fn):\n    fn()", "async def call(fn):\n    await fn()")
    assert codes(source_analysis(tmp_path / "b", awaited)) == []
    alone = source.partition("def f()")[0].partition("def call")[0]
    assert codes(source_analysis(tmp_path / "c", alone)) == []


# -- methods that code finds by a name made when it runs --------------------------------------------------------

JOB = f"class Job:\n    def on_a(self):\n        return {KWIK}\n    def on_b(self):\n        return {KWIK}\n"
RUN = "    def run(self, kind):\n        "
BASE = f"class Base:\n{RUN}return getattr(self, f'on_{{kind}}')()\n"
MARKED = (
    "def marks(fn):\n    fn.key = 'a'\n    return fn\n"
    f"{JOB.replace('    def on_a', '    @marks\n    def on_a')}{RUN}for name in dir(self):\n            made(name)\n"
)


@pytest.mark.parametrize(
    "source",
    [
        f"{JOB}{RUN}return getattr(self, f'on_{{kind}}')()\n",
        f"{JOB}{RUN}go = getattr(self, 'on_' + kind, None)\n        go()\n",
        f"{JOB}{RUN}getattr(self, kind)()\n",
        f"{JOB}{RUN}made(getattr(self, f'on_{{kind}}'))\n",
        f"{JOB}def run(kind):\n    getattr(Job(), f'on_{{kind}}')()\n",
        f"{JOB}def run(job, kind):\n    getattr(job, f'on_{{kind}}')()\n",
        f"{JOB}def run(kind):\n    getattr(Job, f'on_{{kind}}')(1)\n",
        f"{BASE}{JOB.replace('Job:', 'Job(Base):')}",
        MARKED,
    ],
)
def test_methods_that_are_found_by_name(tmp_path: Path, source: str) -> None:
    """
    There is one entry for each class, at the place that may find them.

    Once they are in the setting, there is one as long as a call in sight drops the coroutine: what is not in sight
    awaits it then, or what a function gives it back to.
    """
    a = source_analysis(tmp_path / "a", source)
    [entry] = a.entries
    assert (entry.code, entry.severity) == ("CV011", "review")
    assert entry.message.startswith("`app.m.Job.on_a` and `app.m.Job.on_b` become coroutines, and `app.m.")
    assert "getattr(" in (line := entry.path.read_text().splitlines()[entry.line - 1]) or "dir(self)" in line
    roots = '[tool.kwik-migrate]\nasync_roots = ["app.m.Job.on_a", "app.m.Job.on_b"]\n'
    files = {"pyproject.toml": roots, "src/app/m.py": (tmp_path / "a/src/app/m.py").read_text()}
    is_dropped = (")()" in source and "return getattr" not in source) or ")(1)" in source or "go()" in source
    assert codes(analyse_(tmp_path / "b", project(tmp_path / "b", files))) == ["CV011"] * is_dropped


TYPED = "def on_a(session: Session):\n    session.scalar(1)\n"
HANDLER = f"class Job:\n{indent(TYPED.replace('(', '(self, ', 1), '    ')}"
RUNS = "    <def> run(self, name, session: Session):\n        {}<await>getattr(self, f'on_{{name}}')(session)\n"
FOUND_BY_NAME = {
    "self": (HANDLER + RUNS.format(""), "<await>Job().run('a', session)"),
    "gives back": (HANDLER + RUNS.format("return "), "return <await>Job().run('a', session)"),
    "a variable": (HANDLER, "go = getattr(Job(), name)\n    <await>go(session)"),
    "the class": (HANDLER, "<await>getattr(Job, 'on_' + name)(Job(), session)"),
    "a module": ("from app import jobs\n", "<await>getattr(jobs, name)(session)"),
    "a package": ("import app.jobs\n", "<await>getattr(app.jobs, f'on_{name}')(session)"),
    "globals": (TYPED, "<await>globals()[f'on_{name}'](session)"),
    "a variable of globals": (TYPED, "go = globals()[name]\n    <await>go(session)"),
    "its own module": (f"import sys\n{TYPED}", "<await>getattr(sys.modules[__name__], 'on_' + name)(session)"),
    "a variable of its own module": (
        f"import sys\n{TYPED}this = sys.modules[__name__]\n",
        "go = getattr(this, f'on_{name}', None)\n    if go is not None:\n        <await>go(session)",
    ),
    "a loaded module": ("from sys import modules\n", "<await>getattr(modules['app.jobs'], name)(session)"),
}
"""What finds a function by its name, and what calls that, before and after somebody has corrected them."""


@pytest.mark.parametrize("where", FOUND_BY_NAME)
def test_a_session_for_what_is_found_by_name(tmp_path: Path, where: str) -> None:
    """The function has an edit that says where, and once it is a coroutine the place has an entry until it awaits."""
    source, use = FOUND_BY_NAME[where]
    source += f"@router.get('/')\n<def> route(session: Session, name: str):\n    {use}\n"
    first, right = _before(source), _after(source)
    a = source_analysis(tmp_path / "a", first, jobs=TYPED)
    [reason] = {reason for name, reason in a.out_of_sight.items() if name.endswith(".on_a")}
    assert "gives an async session to what may be this function" in reason

    def coroutine(text: str) -> str:
        return text.replace("def on_a", "async def on_a").replace("session.scalar", "await session.scalar")

    b = source_analysis(tmp_path / "b", coroutine(first), jobs=coroutine(TYPED))
    [entry] = b.entries
    assert (entry.code, "may find it by a name that is made when it runs" in entry.message) == ("CV011", True)
    assert codes(source_analysis(tmp_path / "c", coroutine(right), jobs=coroutine(TYPED))) == []


@pytest.mark.parametrize(
    "source",
    [
        JOB,  # they may have no use
        f"{JOB}{RUN}return getattr(self, kind)\n",
        f"{JOB}{RUN}return getattr(self, 'other')()\n",
        f"{JOB}{RUN}return getattr(self, f'at_{{kind}}')()\n",
        f"{JOB}def run(job, kind):\n    getattr(job, kind)()\n",
        f"{JOB}class Other:\n{RUN}return getattr(self, f'on_{{kind}}')()\n",
        f"{JOB}    async def run(self, kind):\n        return await getattr(self, f'on_{{kind}}')()\n",
        f"{JOB}    async def run(self, kind):\n        go = getattr(self, f'on_{{kind}}')\n        return await go()\n",
        (
            f"import inspect\n{JOB}    async def run(self, kind):\n        x = getattr(self, f'on_{{kind}}')()\n"
            "        return await x if inspect.isawaitable(x) else x\n"
        ),
    ],
)
def test_methods_that_nothing_finds_by_name(tmp_path: Path, source: str) -> None:
    """Nothing is said of what nothing calls, nor where the coroutine is awaited."""
    a = source_analysis(tmp_path, source)
    assert ({"Job.on_a", "Job.on_b"} <= names(a), codes(a)) == (True, [])
