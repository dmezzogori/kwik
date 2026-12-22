"""Tests for the layout of the import statements that change."""

import libcst
import libcst.matchers as m
import pytest
from kwik_migrate.convert.import_blocks import Change, edit_imports, new_import


def edited(source: str, *changes: tuple[str, str]) -> str:
    """
    Return a module with its import statements changed, each by the names it loses and those it gets.

    ``("a b", "x.c x.d=e")`` is for a statement without ``a`` and ``b``, beside which ``c`` and ``d as e`` of the module
    ``x`` are imported.
    """
    module = libcst.parse_module(source)
    statements = m.findall(module, m.Import() | m.ImportFrom())
    found = {}
    for statement, (removed, added) in zip(statements, changes, strict=False):
        if removed or added:
            names = [name.partition("=") for name in added.split()]
            new = [
                (name.rpartition(".")[0], new_import(name.rpartition(".")[2], alias or None))
                for name, _, alias in names
            ]
            found[statement] = Change(set(removed.split()), new)
    code = edit_imports(module, found, "app").code
    compile(code, "m", "exec")
    return code


NAMES = [
    # sorted as it was: constants, classes, then the rest
    ("from x import A, c\n", ("A", "x.B"), "from x import B, c\n"),
    ("from x import MAX, A, c\n", ("", "x.B x.MIN x.b"), "from x import MAX, MIN, A, B, b, c\n"),
    ("from x import T, a\n", ("", "x.S x.X"), "from x import S, T, X, a\n"),
    ("from x import b\n", ("", "x.a x.c"), "from x import a, b, c\n"),
    ("from x import Zeta, alpha\n", ("", "x.Beta x.zoo"), "from x import Beta, Zeta, alpha, zoo\n"),
    ("from x import b, d\n", ("b", "x.e"), "from x import d, e\n"),
    # not sorted: in the place of the old name, or where a sorted list would have it
    ("from x import d, b, c\n", ("b", "x.e"), "from x import d, e, c\n"),
    ("from x import b\n", ("b", "x.a=z"), "from x import a as z\n"),
    ("from x import b as y, c\n", ("y", "x.a"), "from x import a, c\n"),
    # names that go
    ("from x import a, b, c\n", ("b", ""), "from x import a, c\n"),
    ("from x import a, b, c\n", ("c", ""), "from x import a, b\n"),
    ("from x import a, b, c\n", ("a c", ""), "from x import b\n"),
    ("from x import (a, b, c)\n", ("a b", ""), "from x import (c)\n"),
    ("import a.b, c\n", ("a", ""), "import c\n"),
    ("import a, c\n", ("c", ""), "import a\n"),
    # one name on each line, with comments
    ("from x import (\n    a,\n    c,\n)\n", ("a", "x.d"), "from x import (\n    c,\n    d,\n)\n"),
    ("from x import (\n    a,\n    c,\n)\n", ("", "x.b x.d"), "from x import (\n    a,\n    b,\n    c,\n    d,\n)\n"),
    ("from x import (\n    a,\n    c\n)\n", ("", "x.d"), "from x import (\n    a,\n    c,\n    d\n)\n"),
    ("from x import (\n    a,\n)\n", ("", "x.b"), "from x import (\n    a,\n    b,\n)\n"),
    ("from x import (\n    a\n)\n", ("", "x.b"), "from x import (\n    a,\n    b\n)\n"),
    (
        "from x import (\n    a,  # one\n    c,  # three\n)\n",
        ("", "x.b x.d"),
        "from x import (\n    a,  # one\n    b,\n    c,  # three\n    d,\n)\n",
    ),
    ("from x import (\n    a,  # one\n    c,  # three\n)\n", ("c", ""), "from x import (\n    a,  # one\n)\n"),
    ("from x import (\n    a,  # one\n    c,  # three\n)\n", ("a", ""), "from x import (\n    c,  # three\n)\n"),
    (
        "from x import (\n    a,  # one\n    c,  # three\n)\n",
        ("c", "x.b"),
        "from x import (\n    a,  # one\n    b,  # three\n)\n",
    ),
    ("from x import (\n    a,\n    c,  # three\n)\n", ("c", ""), "from x import (\n    a,\n)\n"),
    ("from x import (\n    a,  # one\n    c)\n", ("c", ""), "from x import (\n    a,  # one\n    )\n"),
    ("from x import (  # all\n    a,\n)\n", ("", "x.b"), "from x import (  # all\n    a,\n    b,\n)\n"),
    ("from x import (\n    a, c,\n)\n", ("", "x.b"), "from x import (\n    a, b, c,\n)\n"),
]


@pytest.mark.parametrize(("source", "change", "expected"), NAMES)
def test_the_names_of_a_statement(source: str, change: tuple[str, str], expected: str) -> None:
    """Names are put where they belong, each comment stays with its name, and the last line ends as it did."""
    assert edited(source, change) == expected


LINES = [
    # beside the old statement: before it, with the blank lines, unless there is a comment, which is for the old one
    ("import a\n\nfrom y import b, c\n", (("", ""), ("b", "x.d")), "import a\n\nfrom x import d\nfrom y import c\n"),
    (
        "import a\n\n# b\nfrom y import b, c\n",
        (("", ""), ("b", "x.d")),
        "import a\n\n# b\nfrom y import c\nfrom x import d\n",
    ),
    ("from y import b\n", (("b", "x.d z.e"),), "from x import d\nfrom z import e\n"),
    ("from y import b, c\n", (("b", "x.d z.e"),), "from x import d\nfrom z import e\nfrom y import c\n"),
    # in a statement for the module, or in the one that is new, when only imports are between them
    (
        "from x import a\nimport b\nfrom y import c\n",
        (("", ""), ("", ""), ("c", "x.d")),
        "from x import a, d\nimport b\n",
    ),
    ("from y import c\nimport b\nfrom x import a\n", (("c", "x.d"),), "import b\nfrom x import a, d\n"),
    (
        "from y import c\nimport b\nfrom z import a\n",
        (("c", "x.d"), ("", ""), ("a", "x.e")),
        "from x import d, e\nimport b\n",
    ),
    (
        "from x import a\nb = 1\nfrom y import c\n",
        (("", ""), ("c", "x.d")),
        "from x import a\nb = 1\nfrom x import d\n",
    ),
    (
        "from y import c\nb = 1\nfrom z import a\n",
        (("c", "x.d"), ("a", "x.e")),
        "from x import d\nb = 1\nfrom x import e\n",
    ),
    ("from x import *\nfrom y import c\n", (("", ""), ("c", "x.d")), "from x import *\nfrom x import d\n"),
    ("from . import a\nfrom y import c\n", (("", ""), ("c", "app.d")), "from . import a, d\n"),
    ("from y import c\nfrom w import e\n", (("c", "x.d"), ("e", "z.f")), "from x import d\nfrom z import f\n"),
    (
        "from y import c, g\nfrom w import e, h\n",
        (("c", "x.d"), ("e", "z.f")),
        "from x import d\nfrom y import g\nfrom z import f\nfrom w import h\n",
    ),
    # what was before a line that goes is before the next one, or at the end
    ("import c\n# a\nimport a\nimport b\nx = 1\n", (("", ""), ("a", ""), ("b", "")), "import c\n# a\nx = 1\n"),
    ("import a\n\n# b\nfrom y import b\nimport c\n", (("", ""), ("b", "")), "import a\n\n# b\nimport c\n"),
    ("import a\n\nfrom y import b\n\n# c\nimport c\n", (("", ""), ("b", "")), "import a\n\n\n# c\nimport c\n"),
    ("import a\n# b\nfrom y import b\n", (("", ""), ("b", "")), "import a\n# b\n"),
    ("import a\nimport b\nx = 1\n", (("a", ""), ("b", "")), "x = 1\n"),
    # several statements on a line
    ("import a; from y import b; c = 1\n", (("", ""), ("b", "")), "import a; c = 1\n"),
    ("import a; from y import b\n", (("", ""), ("b", "")), "import a\n"),
    ("import a; from y import b\n", (("", ""), ("b", "x.d")), "from x import d\nimport a\n"),
    ("if a: from y import b; c = 1\n", (("b", "x.d x.e z.f"),), "if a: from x import d, e; from z import f; c = 1\n"),
    ("if a: from y import b\n", (("b", ""),), "if a: pass\n"),
    ("if a: from y import b\nelse: c = 1\n", (("", "y.a"),), "if a: from y import a, b\nelse: c = 1\n"),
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
