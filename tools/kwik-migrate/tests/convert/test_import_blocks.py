"""Tests for the layout of the import statements that change."""

import re

import libcst
import libcst.matchers as m
import pytest
from kwik_migrate.convert.import_blocks import Change, ImportEditor, NewImport, with_imports


def edited(source: str, *changes: tuple[str, str]) -> str:
    """
    Return a module with its import statements changed, each by the names it loses and those that are imported for it.

    ``("a b", "a>x.c x.d=e")`` is for a statement without ``a`` and ``b``: ``c`` of the module ``x`` takes the place of
    ``a``, and ``d as e`` is imported as well. No comment may be lost.
    """
    module = libcst.parse_module(source)
    statements = m.findall(module, m.Import() | m.ImportFrom())
    found = {}
    for statement, (removed, added) in zip(statements, changes, strict=False):
        if removed or added:
            parts = [re.fullmatch(r"(?:(\S+)>)?([^\s=]+)\.(\w+)(?:=(\w+))?", name) for name in added.split()]
            new = [NewImport(path, name, alias, old) for old, path, name, alias in (part.groups() for part in parts)]
            found[statement] = Change(set(removed.split()), new)
    code = module.visit(ImportEditor(found, "app")).code
    compile(code, "m", "exec")
    assert sorted(re.findall("#.*", code)) == sorted(re.findall("#.*", source))
    return code


NAMES = [
    # a new name of the same module takes the place of the old one, and is beside a statement that keeps it
    ("from x import A, c\n", ("A", "A>x.B"), "from x import B, c\n"),
    ("from x import d, b, c\n", ("b", "b>x.e"), "from x import d, e, c\n"),
    ("from x import b\n", ("b", "b>x.a=z"), "from x import a as z\n"),
    ("from x import b as y, c\n", ("y", "y>x.a"), "from x import a, c\n"),
    ("from x import b, c\n", ("", "b>x.a"), "from x import a\nfrom x import b, c\n"),
    ("from x import a, b\n", ("a b", "b>x.d a>x.c"), "from x import c, d\n"),
    ("from x import a, b\n", ("a b", "b>x.d"), "from x import d\n"),
    ("from x import a\n", ("a", "a>x.b a>x.c"), "from x import c\nfrom x import b\n"),
    ("from . import a, b\n", ("a", "a>app.c"), "from . import c, b\n"),
    # names that go
    ("from x import a, b, c\n", ("b", ""), "from x import a, c\n"),
    ("from x import a, b, c\n", ("c", ""), "from x import a, b\n"),
    ("from x import a, b, c\n", ("a c", ""), "from x import b\n"),
    ("from x import (a, b, c)\n", ("a b", ""), "from x import (c)\n"),
    ("from x import (a, b, c)\n", ("c", ""), "from x import (a, b)\n"),
    ("from x import a, \\\n    b\n", ("b", ""), "from x import a\n"),
    ("import a.b, c\n", ("a.b", ""), "import c\n"),
    ("import a.b, a.c\n", ("a.c", ""), "import a.b\n"),
    ("import a, c\n", ("c", ""), "import a\n"),
    # one name on each line
    ("from x import (\n    a,\n    c,\n)\n", ("a", ""), "from x import (\n    c,\n)\n"),
    ("from x import (\n    a,\n    c,\n)\n", ("c", ""), "from x import (\n    a,\n)\n"),
    ("from x import (\n    a,\n    c\n)\n", ("c", ""), "from x import (\n    a\n)\n"),
    ("from x import (\n    a, b,\n    c,\n)\n", ("a", ""), "from x import (\n    b,\n    c,\n)\n"),
    ("from x import (\n    a, b,\n    c,\n)\n", ("b", ""), "from x import (\n    a,\n    c,\n)\n"),
    ("from x import (a,\n               b)\n", ("a", ""), "from x import (\n               b)\n"),
    ("from x import (\n    a,\n\n    b,\n)\n", ("b", "b>y.c"), "from y import c\nfrom x import (\n    a,\n)\n"),
    # a name takes its comments with it: those above it, and the one at the end of its line
    (
        "from x import (\n    # one\n    a,\n    # two\n    b,\n)\n",
        ("a", "a>y.c"),
        "# one\nfrom y import c\nfrom x import (\n    # two\n    b,\n)\n",
    ),
    (
        "from x import (\n    a,  # one\n    # two\n    b,  # three\n)\n",
        ("b", "b>y.c"),
        "# two\n# three\nfrom y import c\nfrom x import (\n    a,  # one\n)\n",
    ),
    (
        "from x import (\n    a,  # one\n    b,  # two\n    c,  # three\n)\n",
        ("a b", "b>x.e a>x.d"),
        "from x import (\n    d,  # one\n    e,  # two\n    c,  # three\n)\n",
    ),
    (
        "from x import (  # all\n    a,\n    # end\n)\n",
        ("", "a>x.b"),
        "from x import b\nfrom x import (  # all\n    a,\n    # end\n)\n",
    ),
    (
        "from x import (  # all\n    a, b,  # both\n    # end\n)\n",
        ("b", "b>y.c"),
        "# both\nfrom y import c\nfrom x import (  # all\n    a,\n    # end\n)\n",
    ),
    ("from x import (\n    a,  # one\n    c)\n", ("c", ""), "from x import (\n    a  # one\n    )\n"),
    ("from x import (\n    a,\n    c  # one\n)\n", ("c", ""), "# one\nfrom x import (\n    a\n)\n"),
    (
        "from x import (  # all\n    # above\n    a,  # one\n    # end\n)  # last\n",
        ("a", "a>y.b"),
        "# above\n# one\n# all\n# end\nfrom y import b  # last\n",
    ),
]


@pytest.mark.parametrize(("source", "change", "expected"), NAMES)
def test_the_names_of_a_statement(source: str, change: tuple[str, str], expected: str) -> None:
    """A new name takes a place or a statement, each comment stays with its name, and the last line ends as it did."""
    assert edited(source, change) == expected


LINES = [
    # beside the old statement: before it, below what is above it
    ("import a\n\nfrom y import b, c\n", (("", ""), ("b", "x.d")), "import a\n\nfrom x import d\nfrom y import c\n"),
    (
        "import a\n\n# b\nfrom y import b, c\n",
        (("", ""), ("b", "x.d")),
        "import a\n\n# b\nfrom x import d\nfrom y import c\n",
    ),
    # in its place, with all that is around it
    (
        "import a\n\n# b\nfrom y import b  # why\n",
        (("", ""), ("b", "x.d")),
        "import a\n\n# b\nfrom x import d  # why\n",
    ),
    ("from y import b\n", (("b", "x.d z.e x.f"),), "from x import d, f\nfrom z import e\n"),
    ("from y import b, c\n", (("b", "x.d z.e"),), "from x import d\nfrom z import e\nfrom y import c\n"),
    ("import a.b\n", (("a.b", "x.d"),), "from x import d\n"),
    ("from x import *\nfrom y import c\n", (("", ""), ("c", "x.d")), "from x import *\nfrom x import d\n"),
    ("from y import c\nfrom w import e\n", (("c", "x.d"), ("e", "z.f")), "from x import d\nfrom z import f\n"),
    # what was above a line that goes, or at its end, is above the next one, or at the end
    ("import c\n# a\nimport a\nimport b\nx = 1\n", (("", ""), ("a", ""), ("b", "")), "import c\n# a\nx = 1\n"),
    ("import a\n\n# b\nfrom y import b  # c\nimport c\n", (("", ""), ("b", "")), "import a\n\n# b\n# c\nimport c\n"),
    ("import a\n\nfrom y import b\n\n# c\nimport c\n", (("", ""), ("b", "")), "import a\n\n\n# c\nimport c\n"),
    ("import a\n# b\nfrom y import b\n", (("", ""), ("b", "")), "import a\n# b\n"),
    ("import a\nimport b\nx = 1\n", (("a", ""), ("b", "")), "x = 1\n"),
    # what does not change keeps each character
    (
        "from y import b\na = 1; c = 2;\nif a: d = 3;\nif a:\n    e = 4 ; f = 5 ;\n",
        (("b", "x.d"),),
        "from x import d\na = 1; c = 2;\nif a: d = 3;\nif a:\n    e = 4 ; f = 5 ;\n",
    ),
    # several statements on a line stay on it
    ("import a; from y import b; c = 1\n", (("", ""), ("b", "")), "import a; c = 1\n"),
    ("import a; from y import b\n", (("", ""), ("b", "")), "import a\n"),
    ("\n# a\nimport a; from y import b  # b\n", (("", ""), ("b", "x.d")), "\n# a\nimport a; from x import d  # b\n"),
    (
        "import a; from y import b; c = b\n",
        (("", ""), ("", "x.d")),
        "import a; from x import d; from y import b; c = b\n",
    ),
    (
        "import a\n# b\nimport b; import c  # c\nd = 1\n",
        (("", ""), ("b", ""), ("c", "")),
        "import a\n# b\n# c\nd = 1\n",
    ),
    ("if a: from y import b; c = 1\n", (("b", "x.d x.e z.f"),), "if a: from x import d, e; from z import f; c = 1\n"),
    ("if a: from y import b\n", (("b", ""),), "if a: pass\n"),
    ("if a: from y import b\nelse: c = 1\n", (("", "y.a"),), "if a: from y import a; from y import b\nelse: c = 1\n"),
    (
        "if a: from y import (\n    b,  # one\n    c)  # two\nelse: c = 1\n",
        (("b", "x.d"),),
        "if a:\n    # one\n    from x import d; from y import (\n        c)  # two\nelse: c = 1\n",
    ),
    ("if a:\n    from y import b\n", (("b", ""),), "if a:\n    pass\n"),
    (
        "try:\n    from y import b\nexcept E:\n    b = 1\n",
        (("b", "x.d"),),
        "try:\n    from x import d\nexcept E:\n    b = 1\n",
    ),
]


@pytest.mark.parametrize(("source", "changes", "expected"), LINES)
def test_the_lines_of_a_block(source: str, changes: tuple[tuple[str, str], ...], expected: str) -> None:
    """New statements are beside the old ones, one for each module, and what is around them stays."""
    assert edited(source, *changes) == expected


STARTS = [
    ("", "from x import a"),
    ("b = 1\n", "from x import a\nb = 1\n"),
    ("# header\n\nb = 1\n", "# header\n\nfrom x import a\nb = 1\n"),
    ('"""Doc."""\nb = 1\n', '"""Doc."""\n\nfrom x import a\nb = 1\n'),
    ('"""Doc."""\n', '"""Doc."""\n\nfrom x import a\n'),
    (
        '"""Doc."""\nfrom __future__ import annotations\n\nimport b\n\nb.c()\nimport d\n',
        '"""Doc."""\nfrom __future__ import annotations\n\nimport b\nfrom x import a\n\nb.c()\nimport d\n',
    ),
    ("import b; b.c()\n", "from x import a\nimport b; b.c()\n"),
]


@pytest.mark.parametrize(("source", "expected"), STARTS)
def test_the_start_of_a_module(source: str, expected: str) -> None:
    """The names that are beside no other come after the docstring and the first imports, before all other code."""
    assert with_imports(libcst.parse_module(source), [NewImport("x", "a")]).code == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("def f():\n    b()\n", "def f():\n    from x import a, c as d\n    b()\n"),
        ('def f():\n    """Doc."""\n    b()\n', 'def f():\n    """Doc."""\n    from x import a, c as d\n    b()\n'),
        ("def f(): b(); c()\n", "def f(): from x import a, c as d; b(); c()\n"),
        ('def f(): "Doc."\n', 'def f(): "Doc."; from x import a, c as d\n'),
    ],
)
def test_the_start_of_a_function(body: str, expected: str) -> None:
    """A function has them after its docstring."""
    module = libcst.parse_module(body)
    function = with_imports(module.body[0], [NewImport("x", "a"), NewImport("x", "c", "d")])
    code = module.with_changes(body=[function]).code
    compile(code, "m", "exec")
    assert code == expected
