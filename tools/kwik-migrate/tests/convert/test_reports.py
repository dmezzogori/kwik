"""Tests for the entries of the pipeline together, on one project: no place has two of them for one cause."""

import re
from dataclasses import dataclass

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert

from .conftest import write_files
from .snippets import HEADER, KWIK, LOAD, ROUTE

EXPECTED = re.compile(r"# (CV\d{3})$")
MODELS = (
    "from kwik.models import Base\nfrom sqlalchemy.orm import Mapped, relationship\n"
    "class Shelf(Base):\n    name: Mapped[str]\nclass Book(Base):\n    shelf: Mapped[Shelf] = relationship()\n"
)
IMPORTS = f"{HEADER}from kwik.crud import AutoCRUD, UserCtx\nfrom app.models import Book\n"
OF_APP = "@router.get('/')\ndef route(app):\n    "
OWN = "with Session(eng) as own:\n            own.scalar(1)\n"


@dataclass(frozen=True)
class Meeting:
    """
    Code of which two rules have something to say.

    A comment ``# CV021`` at the end of a line says that the line has an entry with that code, and no other one: that
    of the rule that wins, and not the ``left`` one. ``kept`` is code of a module that stays sync, and has the names of
    the other one.
    """

    left: str
    source: str
    kept: str = ""


MEETINGS = [
    Meeting("CV045", f"{ROUTE}book = session.get(Book, 1)\n    session.expire(book)\n    made(book.shelf)  # CV037\n"),
    # A function that is split, with a session of its own beside the one that it passes on.
    Meeting(
        "CV021",
        (
            f"{ROUTE}shared(session)\ndef shared(session: Session):  # CV020\n    if made():\n        {OWN}"
            "    deep(session)\ndef deep(session: Session):  # CV020\n    session.scalar(1)\n"
        ),
        kept="def main():\n    shared(Session(eng))\n",
    ),
    # One that is split because of the method that it overrides, whose entry names it.
    Meeting(
        "CV021",
        (
            f"{ROUTE}A().go(session)\n"
            "class A:\n    def go(self, session: Session):  # CV020\n        session.scalar(1)\n"
            f"class B(A):\n    def go(self, session: Session):\n        {OWN}"
        ),
        kept="def main():\n    A().go(Session(eng))\n",
    ),
    Meeting("CV021", "", kept=f"def main():\n    Session(eng).scalar(1)\n    {KWIK}  # CV022\n"),
    # A method that a library calls and that reaches a coroutine through another one, and one that kwik awaits.
    Meeting(
        "CV021",
        (
            f"{LOAD}class H(Hook):\n    def emit(self):  # CV031\n        {OWN}        self._one()\n"
            "    def _one(self):\n        load()\n"
        ),
    ),
    Meeting(
        "CV021",
        (
            "class Books(AutoCRUD[UserCtx, Book, BaseModel, BaseModel, int]):\n    session: Session\n    @property\n"
            "    def get(self):  # CV031\n        self.session.scalar(1)\n"
        ),
    ),
    Meeting(
        "CV021",
        (
            f"{ROUTE}made(Item(session).size)\n"
            "class Item:\n    def __init__(self, session: Session):\n        self.session = session\n"
            "    @property\n    def size(self):\n        return self.session.query(Book)  # CV039\n"
        ),
    ),
    Meeting(
        "CV021", f"import pytest\n@pytest.fixture\ndef db(flag):  # CV011\n    if flag:\n        {OWN}    yield flag\n"
    ),
    # The session factory of the application: registered in a lambda, called in one, and with a query.
    Meeting("CV036", "def use(app):\n    app.dependency_overrides[made] = lambda: app.state.SessionLocal()  # CV011\n"),
    Meeting("CV036", f"{OF_APP}return lambda: app.state.SessionLocal().scalar(1)  # CV022\n"),
    Meeting("CV036", f"{OF_APP}return app.state.SessionLocal().query(Book)  # CV039\n"),
    # What the special rewrites say of a call: of its function, or of what makes the session, there is no more to say.
    Meeting("CV021", f"async def run():\n    load()\ndef load():\n    {OWN.replace('own:', 'own:  # CV024')}"),
    Meeting("CV021", f"{ROUTE}save(ctx)\ndef save(ctx: Context):\n    ctx.session.bulk_save_objects([])  # CV025\n"),
    Meeting(
        "CV021",
        (
            f"{ROUTE}with begun(ctx):\n        session.flush()\n"
            "def begun(ctx: Context):\n    return ctx.session.begin()  # CV032\n"
        ),
    ),
    Meeting("CV036", f"{OF_APP}t = app.state.SessionLocal.begin()  # CV032\n    t.commit()\n"),
    Meeting(
        "CV036",
        f"{OF_APP}event.listen(app.state.SessionLocal, 'before_flush', made)  # CV030\n",
        kept="def main(app):\n    event.listen(app.state.SessionLocal, 'before_flush', made)  # CV036\n",
    ),
    Meeting("CV036", f"{OF_APP}event.remove(app.state.SessionLocal, 'after_commit', made)  # CV072\n"),
    # In a function that stays sync, whose entry says what to do.
    Meeting("CV036", "class H(Hook):\n    def emit(self, app):  # CV021\n        app.state.SessionLocal().scalar(1)\n"),
]
ALONE = (
    f"{ROUTE}made(session.get(Book, 1).shelf)  # CV045\n"
    "def use(app, session: Session):  # CV021\n    made(app.state.SessionLocal)  # CV036\n    session.scalar(1)\n"
    f"{OF_APP}made(app.state.SessionLocal.begin())  # CV036\n"
)
"""Code with each entry that is left elsewhere."""


@pytest.fixture(scope="module")
def found(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[tuple[int, str]]]:
    """Return the lines and codes of the entries of each module of the project with all these pieces of code."""
    root = tmp_path_factory.mktemp("reports")
    sources = {"models": MODELS, "alone": IMPORTS + ALONE}
    for number, one in enumerate(MEETINGS):
        sources[f"p{number}"] = IMPORTS + one.source
        sources[f"kept{number}"] = f"{IMPORTS}{one.kept}from app.p{number} import *\n"
    keep_sync = ", ".join(f'"app.kept{number}"' for number in range(len(MEETINGS)))
    files = {f"src/app/{name}.py": source for name, source in sources.items()}
    write_files(root, files | {"pyproject.toml": f"[tool.kwik-migrate]\nkeep_sync = [{keep_sync}]\n"})
    found: dict[str, list[tuple[int, str]]] = {name: [] for name in sources}
    for entry in convert(root, Config.load(root), Manifest.load()).entries:
        found[entry.path.stem].append((entry.line, entry.code))
    return found


def announced(source: str) -> list[tuple[int, str]]:
    """Return the lines of a module that announce an entry, with its code."""
    lines = enumerate((IMPORTS + source).splitlines(), start=1)
    return [(number, match[1]) for number, line in lines if (match := EXPECTED.search(line))]


@pytest.mark.parametrize("number", range(len(MEETINGS)))
def test_one_entry_for_one_cause(found: dict[str, list[tuple[int, str]]], number: int) -> None:
    """The analysis wins over a report, and what is certain over what has to be checked."""
    one = MEETINGS[number]
    assert found[f"p{number}"] == announced(one.source)
    assert found[f"kept{number}"] == announced(one.kept)
    assert one.left in {code for _, code in found["alone"]}


def test_entries_that_meet_no_other(found: dict[str, list[tuple[int, str]]]) -> None:
    """The same rules give their entry where nothing else has one."""
    assert found["alone"] == announced(ALONE)
    assert found["models"] == []
