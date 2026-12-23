"""Tests for ``scoped_session``, which gives a session for each thread, in code that shares that of the event loop."""

from pathlib import Path

import pytest
from kwik_migrate.report import Entry

from .snippets import convert_files

IMPORTS = (
    "import sqlalchemy\nfrom fastapi import APIRouter, Depends\nfrom kwik.crud import crud_users\n"
    "from kwik.database import create_engine, create_session_factory\nfrom kwik.dependencies import UserContext\n"
    "from sqlalchemy.orm import Session, scoped_session, sessionmaker\n"
    "router = APIRouter()\nengine = create_engine('x')\nold = sqlalchemy.create_engine('y')\n"
)
KWIK = "crud_users.get(entity_id=1, context=context)"
ROUTE = f"@router.get('/')\ndef route(context: UserContext):\n    {KWIK}\n    "
DB = "Db = scoped_session(create_session_factory(engine))\n"
LINE = IMPORTS.count("\n") + 1


def entries_of(tmp_path: Path, source: str, **files: str) -> list[Entry]:
    """Convert a module ``app.m`` twice, and return the entries of the first run."""
    others = {f"src/app/{name}.py": IMPORTS + text for name, text in files.items()}
    settings = {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.kept"]\n'}
    return convert_files(tmp_path, settings | {"src/app/m.py": IMPORTS + source} | others).entries


@pytest.mark.parametrize(
    "source",
    [
        f"{DB}{ROUTE}Db.execute(1)\n    Db.commit()\n    Db.remove()\n",
        f"{DB}{ROUTE}with Db() as s:\n        s.execute(1)\n",
        f"{DB}{ROUTE}s = Db()\n    s.execute(1)\n    s.commit()\n",
        f"{DB}def helper():\n    Db.commit()\n{ROUTE}helper()\n",
        f"Db = scoped_session(sessionmaker(engine))\n{ROUTE}Db.execute(1)\n",
        f"Db = scoped_session(sessionmaker(old))\n{ROUTE}Db.execute(1)\n",
        # Another use of the engine makes the factory an async one, whoever uses the session.
        f"{DB}{ROUTE}with create_session_factory(engine)() as s:\n        s.commit()\n",
        # What makes the factory in its place, or reads that of the application, has no entry of its own.
        (
            f"Db = scoped_session(sessionmaker(engine))\n{ROUTE}Db.execute(1)\n"
            "    with create_session_factory(engine)() as s:\n        s.commit()\n"
        ),
        f"Db = scoped_session(made.app.state.SessionLocal)\n{ROUTE}Db.execute(1)\n",
        # The application gets it from a dependency.
        (
            f"{DB}def get_db():\n    try:\n        yield Db()\n    finally:\n        Db.remove()\n"
            "@router.get('/')\ndef route(db: Session = Depends(get_db)):\n    db.execute(1)\n"
        ),
    ],
)
def test_a_session_that_all_requests_would_share(tmp_path: Path, source: str) -> None:
    """The entry is where it is made, and there is none for what is done with it."""
    entries = entries_of(tmp_path, source)
    assert [(entry.code, entry.severity, entry.line) for entry in entries] == [("CV024", "edit", LINE)]
    assert "async_scoped_session" in (entries[0].fix or "")
    assert "one session" in entries[0].message


def test_a_session_of_an_object(tmp_path: Path) -> None:
    """It is followed to the attribute of the object, and to other modules."""
    service = (
        "class Service:\n    def __init__(self, engine):\n"
        "        self.db = scoped_session(create_session_factory(engine))\n"
        "    def go(self):\n        self.db.execute(1)\n        self.db.commit()\n"
    )
    [entry] = entries_of(tmp_path, f"from app.service import Service\n{ROUTE}Service(old).go()\n", service=service)
    assert (entry.code, entry.path.name, entry.line) == ("CV024", "service.py", LINE + 2)
    assert "`app.service.Service.go`" in entry.message


def test_a_session_with_a_scope_of_its_own(tmp_path: Path) -> None:
    """A request has its own then, but nothing awaits it."""
    source = f"Db = scoped_session(create_session_factory(engine), scopefunc=made)\n{ROUTE}Db.execute(1)\n"
    [entry] = entries_of(tmp_path, source)
    assert (entry.code, "one session" in entry.message) == ("CV024", False)
    assert "async_scoped_session(factory, scopefunc=...)" in (entry.fix or "")


@pytest.mark.parametrize(
    "source",
    [
        f"{DB}{ROUTE}print(1)\n",
        # In a thread for each request, as before.
        "Db = scoped_session(sessionmaker(old))\n@router.get('/')\ndef route():\n    Db.execute(1)\n    Db.remove()\n",
    ],
)
def test_a_session_that_no_coroutine_uses(tmp_path: Path, source: str) -> None:
    """It is right as it is."""
    assert entries_of(tmp_path, source) == []


def test_a_session_of_code_that_stays_sync(tmp_path: Path) -> None:
    """A script has one thread, and one session."""
    assert entries_of(tmp_path, "", kept=f"{DB}def main():\n    Db.execute(1)\n    Db.commit()\n") == []


@pytest.mark.parametrize(
    ("body", "codes"),
    [
        ("Db = scoped_session(create_session_factory(engine))\n    yield Db\n    Db.remove()\n", ["CV024"]),
        ("factory = create_session_factory(engine)\n    return scoped_session(factory)\n", ["CV024"]),
        ("return scoped_session(sessionmaker(engine))\n", ["CV030"]),  # what makes the factory has its entry
        ("return scoped_session(sessionmaker(create_engine('x')))\n", []),
    ],
)
def test_a_session_of_the_tests(tmp_path: Path, body: str, codes: list[str]) -> None:
    """One at a time runs, so it is shared by nothing, but its sessions are sync ones, and kwik's engine is async."""
    conftest = (
        "import pytest\nfrom kwik.database import create_engine, create_session_factory\n"
        "from sqlalchemy.orm import scoped_session, sessionmaker\npytest_plugins = ('kwik.testing.fixtures',)\n"
        f"@pytest.fixture\ndef db(engine, kwik_schema):\n    {body}"
    )
    files = {"tests/conftest.py": conftest, "tests/test_m.py": "def test_a(db):\n    db.execute(1)\n"}
    result = convert_files(tmp_path, {"src/app/m.py": ""} | files)
    assert result.codes == codes
    fixes = [entry.fix or "" for entry in result.entries if entry.code == "CV024"]
    assert all("request the fixture `session`" in fix for fix in fixes)


def test_a_call_that_has_another_session(tmp_path: Path) -> None:
    """What is not known to be this one keeps its entry."""
    entries = entries_of(tmp_path, f"{DB}{ROUTE}Db.execute(1)\n    made.session.commit()\n")
    assert [entry.code for entry in entries] == ["CV024", "CV010"]
