"""Tests for the names that ``from library import *`` may give another value."""

import subprocess
import sys
from pathlib import Path

import pytest
from kwik_migrate.convert.libraries import names_given_by

from .snippets import Project, convert_files

IMPORTS = "from sqlalchemy.orm import Session\nfrom kwik.crud import crud_users\n"
ROUTE = "def route(s: Session):\n    s.commit()\n    return crud_users.get(entity_id=1, context=s)\n"
VENDOR = "from vendor import *\n"


def convert_below(tmp_path: Path, star: str, models: str = "", imports: str = IMPORTS) -> Project:
    """Convert a module with ``star`` below its imports; ``app.models`` is another one."""
    return convert_files(tmp_path, {"src/app/m.py": f"{imports}{star}{ROUTE}", "src/app/models.py": models})


@pytest.mark.parametrize(
    ("star", "models"),
    [
        ("from sqlalchemy import *\n", ""),
        ("from app.models import *\n", "from sqlalchemy import *\nfrom typing import *\n"),
        ("from sqlalchemy.orm import *\n", ""),
        ("from typing import *\nfrom collections.abc import *\n", ""),
        ("from app.models import *\n", f"{VENDOR}__all__ = ['thing']\n"),
    ],
)
def test_a_library_that_does_not_give_the_name(tmp_path: Path, star: str, models: str) -> None:
    """The import above it still says what the name is."""
    found = convert_below(tmp_path, star, models)
    assert "async def route(s: AsyncSession):\n    await s.commit()\n    return await" in found.files["src/app/m.py"]
    assert found.codes == []


@pytest.mark.parametrize(
    "imports", ["from sqlalchemy.orm import *\n", "from sqlalchemy import *\nfrom sqlalchemy.orm import *\n"]
)
def test_a_library_that_gives_the_name(tmp_path: Path, imports: str) -> None:
    """The name is that of the library, as if it were imported alone."""
    found = convert_below(tmp_path, "from kwik.crud import crud_users\n", imports=imports)
    assert "async def route(s: AsyncSession):\n    await s.commit()" in found.files["src/app/m.py"]


@pytest.mark.parametrize(
    ("star", "models", "path", "line"),
    [(VENDOR, "", "m.py", 3), ("from app.models import *\n", f"import os\nMAX = 1\n{VENDOR}", "models.py", 3)],
)
def test_a_library_that_is_not_known(tmp_path: Path, star: str, models: str, path: str, line: int) -> None:
    """One finding at its import names what it may hide, also in the modules that get its names from another one."""
    found = convert_below(tmp_path, star, models)
    [entry] = found.entries
    assert (entry.code, entry.path.name, entry.line) == ("CV011", path, line)
    assert "`from vendor import *`" in entry.message
    assert "`Session`, `crud_users` in `app.m`" in entry.message
    assert "`MAX`" not in entry.message
    assert found.files["src/app/m.py"] == f"{IMPORTS}{star}{ROUTE}"


@pytest.mark.parametrize(
    "code",
    [
        "def route(s: 'Session | None'):\n    s.commit()\n",
        "def route(e):\n    with create_session(e) as s:\n        s.commit()\n",
        "def route(e):\n    s = create_session(e)\n    s.commit()\n",
        "def route(e):\n    s: Session = e.state\n    s.commit()\n",
        "def route(e):\n    create_session(e).execute(1)\n    crud_users.get(1, context=e)\n",
    ],
)
def test_calls_of_what_a_library_may_hide(tmp_path: Path, code: str) -> None:
    """The finding at the import covers them, and no advice at a call would help; another object has its own."""
    imports = f"{IMPORTS}from kwik.database import create_session\n{VENDOR}"
    files = {"src/app/m.py": f"{imports}{code}def other(x):\n    x.commit()\n"}
    found = convert_files(tmp_path, files)
    assert [(entry.code, entry.line) for entry in found.entries] == [
        ("CV011", imports.count("\n")),
        ("CV010", files["src/app/m.py"].count("\n")),
    ]


ROUTER = (
    "from typing import Annotated\nfrom fastapi import APIRouter, Depends\nfrom sqlalchemy.orm import Session\n"
    "from kwik.database import create_engine, create_session\n{}router = APIRouter()\nengine = create_engine(1)\n"
    "def get_db():\n    with create_session(engine) as session:\n        yield session\n"
    "Db = Annotated[Session, Depends(get_db)]\n"
)
ROUTES = (
    "{}@router.get('/')\ndef one(session: Db):\n    session.commit()\n"
    "def two(session: Session):\n    session.commit()\n"
    "router.add_api_route('/two', two, dependencies=[Depends(get_db)])\n"
)


def test_routes_below_a_library_that_is_not_known(tmp_path: Path) -> None:
    """The one finding stands for the routes of a router that is not known because of it, in any module."""
    names = "from app.db import Db, Depends, Session, get_db, router\n"
    split = {"src/app/db.py": ROUTER.format(VENDOR), "src/app/m.py": ROUTES.format(names)}
    settings = {"pyproject.toml": ""}
    for number, files in enumerate((split, {"src/app/m.py": ROUTER.format(VENDOR) + ROUTES.format("")})):
        found = convert_files(tmp_path / str(number), settings | files)
        assert found.codes == ["CV011"]
        assert "`from vendor import *`" in found.entries[0].message
        above = {name: f"{VENDOR}{source.replace(VENDOR, '')}" for name, source in files.items()}
        followed = convert_files(tmp_path / f"followed{number}", settings | above)
        assert followed.codes == []
        assert followed.files["src/app/m.py"].count("    await session.commit()") == ROUTES.count("commit()")


def test_the_finding_of_a_star_import_is_followed(tmp_path: Path) -> None:
    """Above the other imports, it hides none of them."""
    found = convert_below(tmp_path, "", imports=f"{VENDOR}{IMPORTS}")
    assert "await s.commit()" in found.files["src/app/m.py"]
    assert found.codes == []


@pytest.mark.parametrize(
    "module", ["sqlalchemy", "sqlalchemy.orm", "sqlalchemy.types", "typing", "datetime", "json", "logging", "uuid"]
)
def test_the_names_that_a_library_gives(module: str) -> None:
    """They are those of the installed version."""
    code = f"given = {{}}\nexec('from {module} import *', given)\nprint(*given)"
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    given = run.stdout.split()
    known = names_given_by(module)
    assert known is not None
    assert set(given) - {"__builtins__"} == known


def test_a_library_without_known_names() -> None:
    """It may give any name."""
    assert names_given_by("vendor") is None
