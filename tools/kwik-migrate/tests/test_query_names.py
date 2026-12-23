"""Tests for names in capitals in ``prepare query``: they are models when their class is in the files of the run."""

from pathlib import Path
from textwrap import dedent

import pytest
from kwik_migrate.prepare import query

from .conftest import write

MODELS = """
from sqlalchemy import Column, Table
from sqlalchemy.orm import DeclarativeBase
class Base(DeclarativeBase): ...
class ISBN(Base):
    __tablename__ = "isbns"
class EAN(ISBN): ...
class COLUMNS:
    BOOK = 1
BOOKS = Table("books", Base.metadata)
ISBN_ID = Column()
NEW = EAN
if BOOKS:
    class TWICE(Base): ...
else:
    TWICE = None
"""
FILES = {
    "src/app/models/__init__.py": "from app.models.isbn import BOOKS, ISBN\nfrom .isbn import EAN as GTIN\n",
    "src/app/models/isbn.py": MODELS,
    "src/app/models/every.py": "from .isbn import *\n",
    "src/app/models/circle.py": "from app.models.circle import LOOP\n",
}
TRANSLATED = "session.execute(select({}).filter({}.shelf_id == 1)).scalars().unique().all()"


def codes_of(tmp_path: Path, source: str, paths: tuple[str, ...] = ("src",)) -> tuple[list[str], str]:
    """Return the codes of a run over some paths, and the new source of the module with the queries."""
    for name, text in {**FILES, "src/app/crud.py": source}.items():
        write(tmp_path / name, dedent(text).lstrip())
    report, _, files = query.run([tmp_path / path for path in paths], root=tmp_path)
    crud = tmp_path / "src/app/crud.py"
    return [entry.code for entry in report.entries], files.converted.get(crud, crud.read_bytes()).decode()


@pytest.mark.parametrize(
    ("imports", "name"),
    [
        ("from app.models import ISBN", "ISBN"),
        ("from app.models.isbn import ISBN", "ISBN"),
        ("from .models import ISBN", "ISBN"),
        ("from app.models import GTIN", "GTIN"),
        ("from app.models.isbn import EAN as CODE", "CODE"),
        ("from app.models.every import ISBN", "ISBN"),
        ("from app import models", "models.ISBN"),
        ("from app.models import isbn as tables", "tables.EAN"),
        ("import app.models", "app.models.ISBN"),
        ("import app.models as models", "models.ISBN"),
    ],
)
def test_a_model_with_a_name_in_capitals(tmp_path: Path, imports: str, name: str) -> None:
    """The class is found where it is defined, also through other modules that import it."""
    source = f"{imports}\ndef read(session):\n    return session.query({name}).filter({name}.shelf_id == 1).all()\n"
    codes, new = codes_of(tmp_path, source)
    assert codes == ["QY001"]
    assert TRANSLATED.format(name, name) in new


def test_a_column_of_such_a_model(tmp_path: Path) -> None:
    """An attribute of it is a column, as that of any other model."""
    source = "from app.models import ISBN\ndef read(session):\n    return session.query(ISBN.ID).all()\n"
    codes, new = codes_of(tmp_path, source)
    assert (codes, "session.execute(select(ISBN.ID)).all()" in new) == (["QY001"], True)


@pytest.mark.parametrize(
    ("imports", "name"),
    [
        ("from app.models import BOOKS", "BOOKS"),
        ("from app.models.isbn import ISBN_ID", "ISBN_ID"),
        ("from app.models.isbn import COLUMNS", "COLUMNS"),
        ("from app.models.isbn import COLUMNS", "COLUMNS.BOOK"),
        ("from app.models.isbn import TWICE", "TWICE"),
        ("from app.models.isbn import MISSING", "MISSING"),
        ("from app.models.circle import LOOP", "LOOP"),
        ("from vendor.models import ISBN", "ISBN"),
        ("from app import models", "models.BOOKS"),
        ("from app import models\nmodels = make()", "models.ISBN"),
    ],
)
def test_other_names_in_capitals(tmp_path: Path, imports: str, name: str) -> None:
    """A table, a column, a class that is no model, and what the files do not define stay undecidable."""
    source = f"{imports}\ndef read(session):\n    return session.query({name}).all()\n"
    codes, new = codes_of(tmp_path, source)
    assert codes == ["QY012"]
    assert new == source


def test_a_class_outside_the_files_of_the_run(tmp_path: Path) -> None:
    """Nothing says what the name is when the command does not get its module."""
    source = "from app.models import ISBN\ndef read(session):\n    return session.query(ISBN).all()\n"
    assert codes_of(tmp_path, source, ("src/app/crud.py",))[0] == ["QY012"]
    assert codes_of(tmp_path, source, ("src/app/crud.py", "src/app/models"))[0] == ["QY001"]
