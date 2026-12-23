"""Tests for the static lazy-relationship analysis."""

from pathlib import Path

import pytest
from kwik_migrate.cli import main
from kwik_migrate.index import ProjectIndex
from kwik_migrate.prepare.lazy_static import LazyRelationship, analyse
from kwik_migrate.report import Report

from .conftest import write

USAGE_ERROR = 2
MODELS = "src/app/models.py"
FIRST_READ_LINE = 8
HEADER = "from sqlalchemy.orm import DynamicMapped, Mapped, WriteOnlyMapped, relationship\n\n\n"


def _analyse(root: Path) -> tuple[list[LazyRelationship], Report]:
    return analyse(ProjectIndex.build([root / "src"], root=root))


def test_lazy_and_dynamic_classified(lazy_project: Path) -> None:
    """Lazy and dynamic relationships are listed, eager ones are not."""
    rels, report = _analyse(lazy_project)
    lazy = {(r.model, r.attribute, r.lazy) for r in rels}
    assert ("app.models.Book", "shelf", "select") in lazy
    assert ("app.models.Book", "author", "select") in lazy
    assert ("app.models.Shelf", "books", "dynamic") in lazy
    assert not any(r.attribute == "labels" for r in rels)
    assert report.counts()["LZ002"] == 1


def test_model_and_subclass_code_reading_lazy_relationships(lazy_project: Path) -> None:
    """Methods of the model and of its subclasses reading a lazy relationship are reported."""
    _, report = _analyse(lazy_project)
    assert sorted(e.message for e in report.entries if e.code == "LZ003") == [
        "Book.shelf_name reads lazy relationship Book.shelf",
        "RareBook.author_label reads lazy relationship Book.author",
    ]


def test_cli_prints_report(lazy_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The subcommand prints the report with paths relative to the root and succeeds."""
    assert main(["prepare", "lazy-loads", str(lazy_project / "src")]) == 0
    out = capsys.readouterr().out
    assert "LZ002" in out
    assert all(line.startswith("src/app/models.py:") for line in out.splitlines())


def test_cli_json_format(lazy_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``--format json`` prints the JSON rendering."""
    assert main(["prepare", "lazy-loads", str(lazy_project / "src"), "--format", "json"]) == 0
    assert '"LZ002": 1' in capsys.readouterr().out


def test_cli_missing_path_is_usage_error(tmp_path: Path) -> None:
    """A path that does not exist is a usage error."""
    assert main(["prepare", "lazy-loads", str(tmp_path / "nope")]) == USAGE_ERROR


@pytest.mark.parametrize(
    "source", [b"name = '\xe9\xff'\n", b"# -*- coding: nope -*-\nx = 1\n"], ids=["no coding line", "unknown cookie"]
)
def test_cli_reports_an_undecodable_file_and_continues(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], source: bytes
) -> None:
    """``prepare lazy-loads`` reports a file that cannot be decoded as PARSE and still analyses the others."""
    (tmp_path / "bad.py").write_bytes(source)
    write(tmp_path / MODELS, f'{HEADER}class Book:\n    shelf = relationship("Shelf")\n')
    assert main(["prepare", "lazy-loads", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "bad.py:1: PARSE" in out
    assert "LZ001 Book.shelf" in out


def test_the_fix_names_what_eager_loading_changes(tmp_path: Path) -> None:
    """``refresh`` loads the relationship before rows are added by their foreign key: no exception shows it."""
    write(tmp_path / MODELS, f'{HEADER}class Shelf:\n    books = relationship("Book")\n')
    [entry] = _analyse(tmp_path)[1].entries
    fix = entry.fix or ""
    assert fix.startswith('use lazy="selectin" or load it explicitly')
    assert "run the tests after each change" in fix
    assert fix.endswith('`session.refresh(<object>, ["books"])`')


@pytest.mark.parametrize("value", ["joined", "selectin", "subquery", "raise", "raise_on_sql", "noload", "immediate"])
def test_eager_string_values_are_not_lazy(tmp_path: Path, value: str) -> None:
    """Eager loading strategies produce no finding."""
    write(tmp_path / MODELS, f'{HEADER}class Book:\n    shelf = relationship("Shelf", lazy="{value}")\n')
    rels, report = _analyse(tmp_path)
    assert rels == []
    assert report.entries == []


@pytest.mark.parametrize("value", ["None", "False"])
def test_noload_and_false_are_not_lazy(tmp_path: Path, value: str) -> None:
    """``None`` and ``False`` are not lazy."""
    write(tmp_path / MODELS, f'{HEADER}class Book:\n    shelf = relationship("Shelf", lazy={value})\n')
    assert _analyse(tmp_path)[0] == []


def test_true_and_non_literal_values_load_lazily(tmp_path: Path) -> None:
    """``True`` and a non-literal value are reported as lazy; the latter is flagged as non-literal."""
    write(
        tmp_path / MODELS,
        f'{HEADER}class Book:\n    a = relationship("A", lazy=True)\n    b = relationship("B", lazy=STRATEGY)\n',
    )
    rels, report = _analyse(tmp_path)
    assert [(r.attribute, r.lazy) for r in rels] == [("a", "True"), ("b", "STRATEGY")]
    assert [e.code for e in report.entries] == ["LZ001", "LZ001"]
    assert "lazy value not a literal" in report.entries[1].message


def test_mapped_annotations_and_write_only(tmp_path: Path) -> None:
    """Dynamic and write-only annotations and values are reported as LZ002, annotated assignments included."""
    write(
        tmp_path / MODELS,
        HEADER
        + "class Book:\n"
        + '    a: DynamicMapped["A"] = relationship()\n'
        + '    b: WriteOnlyMapped["B"] = relationship()\n'
        + '    c: Mapped[list["C"]] = relationship(lazy="write_only")\n'
        + '    d: Mapped[list["D"]] = relationship(lazy="selectin")\n',
    )
    rels, report = _analyse(tmp_path)
    assert [(r.attribute, r.lazy) for r in rels] == [("a", "dynamic"), ("b", "write_only"), ("c", "write_only")]
    assert report.counts() == {"LZ002": 3}


def test_subclass_in_other_module_via_relative_import(tmp_path: Path) -> None:
    """A subclass in another module, imported relatively, is checked against the inherited relationships."""
    write(tmp_path / "src/app/__init__.py", "")
    write(tmp_path / MODELS, f'{HEADER}class Book:\n    shelf = relationship("Shelf")\n')
    write(
        tmp_path / "src/app/rare.py",
        "from .models import Book\n\n\nclass RareBook(Book):\n    def label(self):\n        return self.shelf\n",
    )
    _, report = _analyse(tmp_path)
    assert [e.message for e in report.entries if e.code == "LZ003"] == [
        "RareBook.label reads lazy relationship Book.shelf",
    ]


def test_eager_override_in_subclass_is_not_reported(tmp_path: Path) -> None:
    """A subclass redefining the relationship eagerly shadows the inherited lazy one."""
    write(
        tmp_path / MODELS,
        f'{HEADER}class Book:\n    shelf = relationship("Shelf")\n\n\n'
        'class RareBook(Book):\n    shelf = relationship("Shelf", lazy="joined")\n\n    def label(self):\n'
        "        return self.shelf\n",
    )
    _, report = _analyse(tmp_path)
    assert [e.code for e in report.entries] == ["LZ001"]


def test_same_method_name_in_several_classes_is_reported_for_each(tmp_path: Path) -> None:
    """A method name read in one class does not hide the same method name in other classes of the module."""
    write(
        tmp_path / MODELS,
        f'{HEADER}class Book:\n    shelf = relationship("Shelf")\n\n'
        "    def label(self):\n        return self.shelf\n\n\n"
        "class RareBook(Book):\n    def label(self):\n        return self.shelf\n\n\n"
        "class Zine(Book):\n    def label(self):\n        return self.shelf\n",
    )
    _, report = _analyse(tmp_path)
    assert sorted(e.message for e in report.entries if e.code == "LZ003") == [
        "Book.label reads lazy relationship Book.shelf",
        "RareBook.label reads lazy relationship Book.shelf",
        "Zine.label reads lazy relationship Book.shelf",
    ]


def test_repeated_reads_in_one_method_yield_one_entry(tmp_path: Path) -> None:
    """Several reads of the same relationship in a method are reported once, at the first read."""
    write(
        tmp_path / MODELS,
        f'{HEADER}class Book:\n    shelf = relationship("Shelf")\n\n    def label(self):\n'
        "        first = self.shelf\n        return first, self.shelf\n",
    )
    _, report = _analyse(tmp_path)
    assert [e.line for e in report.entries if e.code == "LZ003"] == [FIRST_READ_LINE]


def test_plain_writes_are_not_reads_but_augmented_assignment_is(tmp_path: Path) -> None:
    """Assigning, annotating or deleting the attribute is not a read; an augmented assignment is."""
    write(
        tmp_path / MODELS,
        f'{HEADER}class Book:\n    shelf = relationship("Shelf")\n    tags = relationship("Tag")\n\n'
        "    def __init__(self, shelf):\n        self.shelf = shelf\n        self.shelf, self.tags = shelf, []\n"
        "        self.shelf: object = shelf\n\n    def drop(self):\n        del self.shelf\n\n"
        "    def grow(self):\n        self.tags += []\n",
    )
    _, report = _analyse(tmp_path)
    assert [e.message for e in report.entries if e.code == "LZ003"] == [
        "Book.grow reads lazy relationship Book.tags",
    ]


DEFERRED = "from sqlalchemy.orm import column_property, deferred, mapped_column\n\n\nclass Shelf:\n    notes = "


@pytest.mark.parametrize(
    ("value", "note"),
    [
        ("mapped_column(deferred=True)", ""),
        ("mapped_column(Text, deferred_group='texts')", ""),
        ("deferred(mapped_column(Text))", ""),
        ("column_property(select(1).scalar_subquery(), deferred=True)", ""),
        ("mapped_column(deferred=IS_LONG)", " (`deferred` is not a literal)"),
    ],
)
def test_deferred_columns_are_listed(tmp_path: Path, value: str, note: str) -> None:
    """A read of one sends a query of its own, and one that nothing reads may stay deferred: a review."""
    write(tmp_path / MODELS, f"{DEFERRED}{value}\n")
    rels, report = _analyse(tmp_path)
    assert rels == []
    [entry] = report.entries
    assert (entry.code, entry.line, entry.severity) == ("LZ004", 5, "review")
    assert entry.message == f"Shelf.notes is a deferred column, which its first read loads with a query{note}"
    assert "`undefer(Shelf.notes)`" in (entry.fix or "")


@pytest.mark.parametrize(
    "value",
    [
        "mapped_column()",
        "mapped_column(deferred=False)",
        "column_property(select(1).scalar_subquery())",
        "deferred(mapped_column(), raiseload=True)",  # to read it raises already
        "mapped_column(deferred_raiseload=True)",
        "other.deferred(mapped_column())",
    ],
)
def test_columns_that_no_read_loads_are_not_listed(tmp_path: Path, value: str) -> None:
    """A column that comes with the object has no entry, and neither has one that 1.x cannot read either."""
    write(tmp_path / MODELS, f"{DEFERRED}{value}\n")
    assert _analyse(tmp_path)[1].entries == []


def test_a_deferred_column_that_a_function_makes(tmp_path: Path) -> None:
    """A function of the project that returns one is followed, from another module too, unless it is a method."""
    write(
        tmp_path / "src/app/counts.py",
        "from sqlalchemy.orm import column_property\n\n\n"
        "def count_of(model):\n    return column_property(count(model), deferred=True)\n\n\n"
        "def name_of(model):\n    return column_property(model.name)\n",
    )
    write(
        tmp_path / MODELS,
        "from . import counts\nfrom .counts import count_of, name_of\n\n\nclass Shelf:\n"
        "    counted: Mapped[int] = count_of(Book)\n    others = counts.count_of(Label)\n    name = name_of(Label)\n",
    )
    _, report = _analyse(tmp_path)
    assert [(e.code, e.path.name, e.line, e.message.partition(" is ")[0]) for e in report.entries] == [
        ("LZ004", "models.py", 6, "Shelf.counted"),
        ("LZ004", "models.py", 7, "Shelf.others"),
    ]


def test_a_method_that_reads_a_deferred_column(tmp_path: Path) -> None:
    """It has the entry of one that reads a relationship, with the option for a column."""
    write(
        tmp_path / MODELS,
        f"{DEFERRED}deferred(mapped_column())\n\n    def start(self):\n        return self.notes[:10]\n",
    )
    [_, entry] = _analyse(tmp_path)[1].entries
    assert (entry.code, entry.message) == ("LZ003", "Shelf.start reads deferred column Shelf.notes")
    assert "undefer" in (entry.fix or "")


def test_a_deferred_column_that_a_model_gets_after_its_class(tmp_path: Path) -> None:
    """A column that counts the objects of a later class is written so; what a statement in a function sets is none."""
    count = "column_property(select(1).scalar_subquery(), deferred=True)"
    write(
        tmp_path / MODELS,
        f"from sqlalchemy.orm import column_property\n\n\nclass Shelf:\n    pass\n\n\nShelf.counted = {count}\n"
        f"Shelf.name = column_property(select(1).scalar_subquery())\nother.counted = {count}\n\n\n"
        f"def change(Shelf):\n    Shelf.other = {count}\n",
    )
    [entry] = _analyse(tmp_path)[1].entries
    assert (entry.code, entry.line) == ("LZ004", 8)
    assert entry.message.startswith("Shelf.counted is a deferred column")
