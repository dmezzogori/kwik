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
REGISTRY = """
import enum
from enum import Enum
from types import SimpleNamespace
from typing import ClassVar
from sqlalchemy.orm import aliased
from app.models.isbn import EAN, ISBN
class MODELS(Enum):
    BOOK = ISBN
    Book = EAN
class Models(enum.Enum):
    BOOK = ISBN
    Book = EAN
class Kinds(Models): ...
class NAMES:
    BOOK = ISBN
    Title = ISBN.title
class Names:
    BOOK = ISBN
    Title = ISBN.title
    Typed: ClassVar = ISBN
    class Inner(Enum):
        BOOK = ISBN
class Others(Names): ...
class Mapped: ...  # by ``registry.map_imperatively``, elsewhere
SPACE = SimpleNamespace(Book=ISBN)
Space = SimpleNamespace(Book=ISBN)
Title = ISBN.title
Alias = aliased(ISBN)
Same = ISBN
KEPT = Models
Kept = Models
try:
    from vendor import Fast
except ImportError:
    Fast = None
"""
FILES = {
    "src/app/models/registry.py": REGISTRY,
    "src/app/models/__init__.py": "from app.models.isbn import BOOKS, ISBN\nfrom .isbn import EAN as GTIN\n",
    "src/app/models/isbn.py": MODELS,
    "src/app/models/every.py": "from .isbn import *\n",
    "src/app/models/circle.py": "from app.models.circle import LOOP\n",
    "src/app/models/one.py": "from app.models.two import *\nfrom app.models.registry import *\n",
    "src/app/models/two.py": "from app.models.one import *\n",
}
READ = "def read(session):\n    return session.query(ISBN).filter(ISBN.shelf_id == 1).all()\n"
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
        ("import app.models as M", "M.ISBN"),
        ("import app.models as Models", "Models.ISBN"),
        ("from app import models as M", "M.ISBN"),
        ("from app.models import isbn as M", "M.EAN"),
    ],
)
def test_a_model_with_a_name_in_capitals(tmp_path: Path, imports: str, name: str) -> None:
    """The class is found where it is defined, also through other modules that import it."""
    source = f"{imports}\ndef read(session):\n    return session.query({name}).filter({name}.shelf_id == 1).all()\n"
    codes, new = codes_of(tmp_path, source)
    assert codes == ["QY001"]
    assert TRANSLATED.format(name, name) in new


@pytest.mark.parametrize("name", ["models.isbn", "models", "models.every"])
def test_a_model_of_a_project_that_imports_src(tmp_path: Path, name: str) -> None:
    """Its modules have the names of its imports, which begin with ``src`` too."""
    files = {**FILES, "src/app/crud.py": f"from app.{name} import ISBN\n{READ}"}
    for path, text in files.items():
        write(tmp_path / path, dedent(text).lstrip().replace("from app.", "from src.app."))
    report, _, _ = query.run([tmp_path / "src"], root=tmp_path)
    assert [entry.code for entry in report.entries] == ["QY001"]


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


@pytest.mark.parametrize(
    "name",
    [
        *("MODELS.BOOK.value", "MODELS.Book.value", "Models.BOOK.value", "Models.Book.value", "Kinds.BOOK.value"),
        *("NAMES.BOOK", "NAMES.Title", "Names.BOOK", "Names.Title", "Names.Typed", "Names.Inner.BOOK.value"),
        *("Others.BOOK", "SPACE.Book", "Space.Book", "Title", "KEPT.BOOK.value", "Kept.Book.value"),
    ],
)
def test_a_class_or_constant_with_models_in_it(tmp_path: Path, name: str) -> None:
    """An enum and a namespace are no models, however they are named: what they have may be a model or a column."""
    leading, dot, rest = name.partition(".")
    sources = {
        name: f"from app.models.registry import {leading}\n",
        f"Own{dot}{rest}": f"from app.models.registry import {leading} as Own\n",
        f"registry.{name}": "from app.models import registry\n",
        f"app.models.registry.{name}": "import app.models.registry\n",
        f"two.{name}": "from app.models import two\n",
    }
    for shown, imports in sources.items():
        source = f"{imports}def read(session):\n    return session.query({shown}).all()\n"
        codes, new = codes_of(tmp_path, source)
        assert (shown, codes, new) == (shown, ["QY012"], source)


@pytest.mark.parametrize("name", ["MODELS.BOOK.value", "Models.Book.value", "NAMES.BOOK", "Names.BOOK", "Space.Book"])
def test_such_a_class_in_the_module_of_the_query(tmp_path: Path, name: str) -> None:
    """It is read there as in any other module."""
    source = f"{REGISTRY.lstrip()}def read(session):\n    return session.query({name}).all()\n"
    assert codes_of(tmp_path, source) == (["QY012"], source)


@pytest.mark.parametrize(
    "lines",
    [
        "    Own = Names\n    return session.query(Own.BOOK).all()\n",
        "    class Own(Enum): BOOK = ISBN\n    return session.query(Own.BOOK.value).all()\n",
    ],
)
def test_such_a_class_with_a_name_in_a_function(tmp_path: Path, lines: str) -> None:
    """Only modules are read, so an attribute of a name that a function gives itself is not known to be a column."""
    imports = "from enum import Enum\nfrom app.models import ISBN\nfrom app.models.registry import Names\n"
    source = f"{imports}def read(session):\n{lines}"
    assert codes_of(tmp_path, source) == (["QY012"], source)


@pytest.mark.parametrize(
    ("name", "entity"),
    [("Mapped", True), ("Mapped.title", False), ("Alias", True), ("Same", True), ("Same.title", False), ("Fast", True)],
)
def test_other_names_that_lead_to_a_model(tmp_path: Path, name: str, entity: bool) -> None:  # noqa: FBT001
    """A class that is mapped elsewhere, an alias and another name of a model are as the model itself."""
    source = f"from app.models import registry\ndef read(session):\n    return session.query(registry.{name}).all()\n"
    codes, new = codes_of(tmp_path, source)
    assert (codes, ".scalars()" in new) == (["QY001"], entity)


def test_a_class_outside_the_files_of_the_run(tmp_path: Path) -> None:
    """Nothing says what the name is when the command does not get its module."""
    source = "from app.models import ISBN\ndef read(session):\n    return session.query(ISBN).all()\n"
    assert codes_of(tmp_path, source, ("src/app/crud.py",))[0] == ["QY012"]
    assert codes_of(tmp_path, source, ("src/app/crud.py", "src/app/models"))[0] == ["QY001"]
