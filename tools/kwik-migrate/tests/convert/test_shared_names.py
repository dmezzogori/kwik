"""Tests for a name that stands for two functions, or for a class in one place and a function in another."""

from itertools import product as pairs
from pathlib import Path
from textwrap import indent

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert
from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo

from .conftest import project, write_files
from .snippets import HEADER, READ, ROUTE, awaited, blocked, codes, convert_files, names, source_analysis

KINDS = {
    "class": "class read:\n    def __init__(self, session: Session): session.scalar(1)\n",
    "def": "def read(session: Session):\n    return session.scalar(1)\n",
    "async": "async def read(session: Session):\n    return session.scalar(1)\n",
    "generator": "def read(session: Session):\n    yield session.scalar(1)\n",
    "wrapped": "@functools.wraps(made)\ndef read(session: Session):\n    return crud_users.get(session)\n",
    "property": "@property\ndef read(self):\n    return self.session.scalar(1)\n",
}
USES = """
    {0}(session)
    asyncio.to_thread({0}, session)
    table = {{'a': {0}}}
    table['a'](session)
    x = sum(map({0}, [session]))
    made({0}, partial({0}, session), key={0})
    with contextmanager({0})(session): ...
    [run(session) for run in ({0},)]
"""
PLACES = {
    "module": ("{}{}", "read"),
    "class": ("class Holder:\n    session: Session\n{}{}", "Holder().read"),
    "function": ("def outer():\n{}{}    return read\n", "outer()"),
    "branch": ("if made:\n{}else:\n{}", "read"),
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize(("one", "two"), [(a, b) for a, b in pairs(KINDS, KINDS) if (a == "class") != (b == "class")])
def test_a_function_and_a_class_of_one_name(tmp_path: Path, place: str, one: str, two: str) -> None:
    """The project is converted, whatever is done with the name, and a second run changes nothing."""
    source, name = PLACES[place]
    inside = "" if place == "module" else "    "
    code = source.format(*(indent(KINDS[kind], inside) for kind in (one, two)))
    code += f"{ROUTE}session.scalar(2)\n{USES.format(name)}d = Depends({name})\ndef each(x=Depends({name})): ...\n"
    write_files(tmp_path, {"src/app/m.py": HEADER + code, "pyproject.toml": ""})
    config, manifest = Config.load(tmp_path), Manifest.load()
    result = convert(tmp_path, config, manifest)
    assert not any("was not converted" in entry.message for entry in result.entries)
    assert "async def route" in result.sources[tmp_path / "src/app/m.py"]
    (tmp_path / "src/app/m.py").write_text(result.sources[tmp_path / "src/app/m.py"])
    assert convert(tmp_path, config, manifest).sources == {}


def test_the_tables_of_a_shared_name(tmp_path: Path) -> None:
    """Each has the last definition of its kind."""
    symbols = project(tmp_path, {"src/app/m.py": HEADER + KINDS["def"] + KINDS["class"] + KINDS["async"]})
    assert isinstance(symbols.functions["app.m.read"], FunctionInfo)
    assert symbols.functions["app.m.read"].is_async
    assert isinstance(symbols.classes["app.m.read"], ClassInfo)


@pytest.mark.parametrize("order", [("class", "def"), ("def", "class")])
def test_a_call_of_a_shared_name(tmp_path: Path, order: tuple[str, str]) -> None:
    """It may run the function, which is converted, and is reported: a class cannot be awaited."""
    code = "".join(
        KINDS[kind].replace("session.scalar(1)", "...") if kind == "class" else KINDS[kind] for kind in order
    )
    a = source_analysis(tmp_path, f"{code}{ROUTE}session.flush()\n    return read(session)\n")
    assert (names(a), blocked(a)) == ({"read", "route"}, [("read(session)", "CV022")])
    assert awaited(a) == ["session.scalar(1)", "session.flush()"]


def test_a_shared_name_with_an_async_function(tmp_path: Path) -> None:
    """The function is a coroutine function already, and no sync variant of another one."""
    code = f"if made:\n    class read: ...\nelse:\n{indent(KINDS['async'], '    ')}"
    a = source_analysis(tmp_path, f"{code}{ROUTE}session.flush()\n    return read(session)\n")
    assert (names(a), a.sync_only) == ({"route"}, {})


# -- two functions of one name ---------------------------------------------------------------------------------

OTHERS = (
    READ.replace("read", "load")
    + "def count(e):\n    with e.connect() as c:\n        c.scalar(1)\n"
    + "async def rows(session: Session):\n    yield session.scalar(1)\n"
    + "pool, engine = made(), create_engine(1)\n"
)
IN_FIRST = {
    "pool": "pool.submit(load, session)",
    "map": "list(map(partial(load, session), [1]))",
    "key": "sorted([1], key=session.scalar)",
    "partial": "found = partial(session.scalar, 1)\n    found()",
    "thread": "from threading import Thread as T\n    T(target=load, args=(session,)).start()",
    "engine": "from threading import Thread as T\n    e = engine\n    T(target=count, args=(e,)).start()",
    "listener": "from sqlalchemy import event as events\n    events.listen(session, 'after_commit', load)",
    "generator": "from itertools import chain\n    list(chain(rows(session)))",
}
"""What the first one does with another function, or with a method; the second one has none of its variables."""
SECOND = "session.flush()"
ONE, TWO = "def read(session: Session):\n    session.flush()\n    {0}\n", "def {2}(session: Session):\n    {1}\n"
TWICE = {
    "routes": f"@router.get('/a')\n{ONE}@router.get('/b')\n{TWO}",
    "branches": f"try:\n{indent(ONE, '    ')}except ImportError:\n{indent(TWO, '    ')}",
    "nested": f"def outer(session: Session):\n{indent(ONE + TWO, '    ')}    return session.scalar(1)\n",
    "methods": f"class Store:\n{indent(ONE + TWO, '    ').replace('(session: S', '(self, session: S')}",
}


@pytest.mark.parametrize("place", TWICE)
@pytest.mark.parametrize("first", IN_FIRST)
def test_two_functions_of_one_name(tmp_path: Path, first: str, place: str) -> None:
    """Each is read with its own variables: what comes out is the same as with a name for each."""
    first = IN_FIRST[first] if place == "routes" else IN_FIRST[first].replace("\n", "\n    ")
    found = []
    for name in ("read", "read_again"):
        source = f"{HEADER}{OTHERS}{TWICE[place].format(first, SECOND, name)}"
        project = convert_files(tmp_path / name, {"src/app/m.py": source})
        entries = [(entry.code, entry.line, entry.message, entry.fix) for entry in project.entries]
        found.append(f"{project.files['src/app/m.py']}{entries}".replace("read_again", "read"))
    assert found[0] == found[1]


def test_two_event_handlers_of_one_name(tmp_path: Path) -> None:
    """What the first one gives an object is the sync session that SQLAlchemy gives it, whatever the second one has."""
    audit = "class Audit:\n    def __init__(self, db): self.db = db\n    def run(self): self.db.scalar(1)\n"
    first = "@event.listens_for(Session, 'before_flush')\ndef on(session, *_):\n    Audit(session).run()\n"
    second = "@event.listens_for(Session, 'after_flush')\ndef {}(one, *_): ...\n"
    found = [
        source_analysis(tmp_path / name, f"{audit}{first}{second.format(name)}{ROUTE}Audit(session).run()\n")
        for name in ("on", "on_end")
    ]
    assert [codes(a) for a in found] == [["CV022"], ["CV022"]]
    assert [item.reason for a in found for item in a.blocked] == [found[0].blocked[0].reason] * len(found)
