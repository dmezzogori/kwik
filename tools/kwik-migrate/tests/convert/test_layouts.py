"""Tests for the places that a project may have its code in, and the names by which it imports that."""

import re
from itertools import product
from pathlib import Path
from typing import NamedTuple

import pytest
from kwik_migrate import cli
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.pipeline import convert
from kwik_migrate.convert.run import convert_project

from tests.conftest import write

SOURCES = {
    "models": "from kwik.models import Base\n\n\nclass Book(Base): ...\n",
    "crud": """from kwik.crud import AutoCRUD, NoUserCtx
from {models} import Book


class BooksCRUD(AutoCRUD[NoUserCtx, Book, Book, Book, int]):
    list_allowed_fields = set()

    def titled(self, title: str, context: NoUserCtx) -> Book | None:
        return context.session.scalar(title)


crud_books = BooksCRUD()
""",
    "service": """from kwik.crud import NoUserCtx
from sqlalchemy.orm import Session
from {crud} import crud_books


def count(session: Session) -> int:
    return session.scalar("count")


def find(title: str, context: NoUserCtx):
    found = crud_books.titled(title, context=context)
    return found or crud_books.get(entity_id=1, context=context)
""",
    "routes": """from fastapi import APIRouter
from kwik.dependencies import NoUserContext, Session
from {package} import service
from {service} import find

router = APIRouter()


@router.get("/count")
def show_count(session: Session) -> int:
    return service.count(session)


@router.get("/find")
def show(context: NoUserContext):
    return find("a", context)
""",
}
TEST = """from sqlalchemy.orm import Session
from {package} import service
from {service} import count


def test_count(session: Session) -> None:
    assert count(session) == service.count(session)
"""
CONVERTED = {
    "models": ["class Book(Base): ..."],
    "crud": [
        "class BooksCRUD(AutoCRUD[NoUserCtx, Book, Book, Book, int]):",
        "    list_allowed_fields = set()",
        "    async def titled(self, title: str, context: NoUserCtx) -> Book | None:",
        "        return await context.session.scalar(title)",
        "crud_books = BooksCRUD()",
    ],
    "service": [
        "async def count(session: AsyncSession) -> int:",
        '    return await session.scalar("count")',
        "async def find(title: str, context: NoUserCtx):",
        "    found = await crud_books.titled(title, context=context)",
        "    return found or (await crud_books.get(entity_id=1, context=context))",
    ],
    "routes": [
        "router = APIRouter()",
        '@router.get("/count")',
        "async def show_count(session: Session) -> int:",
        "    return await service.count(session)",
        '@router.get("/find")',
        "async def show(context: NoUserContext):",
        '    return await find("a", context)',
    ],
    "test_service": [
        "async def test_count(session: AsyncSession) -> None:",
        "    assert (await count(session)) == (await service.count(session))",
    ],
}
"""The lines of each file once it is converted, without its imports."""


class Layout(NamedTuple):
    """Where a project has its code: the package of the services, that of the routes, and how code names both."""

    services: str
    routes: str
    prefix: str = ""
    """What code writes before the names of these directories below ``src``, or of all of them."""
    prefix_in_tests: str | None = None
    """The same for the tests, when they write another one."""


LAYOUTS = {
    "app": Layout("app", "app"),
    "src/app": Layout("src/app", "src/app"),
    "src/app as src.app": Layout("src/app", "src/app", "src."),
    "src/app, src.app in the tests": Layout("src/app", "src/app", "", "src."),
    "src/app as src.app, app in the tests": Layout("src/app", "src/app", "src.", ""),
    "src as a package": Layout("src", "src", "src."),
    "in src": Layout("src", "src"),
    "in src, src in the tests": Layout("src", "src", "", "src."),
    "in src as src, without it in the tests": Layout("src", "src", "src.", ""),
    "src/a and src/b": Layout("src/a", "src/b"),
    "src/a and src/b as src.a and src.b": Layout("src/a", "src/b", "src."),
    "src/company/app": Layout("src/company/app", "src/company/app"),
    "src/company/app as src.company.app": Layout("src/company/app", "src/company/app", "src."),
    "company/app": Layout("company/app", "company/app"),
}
ONLY_ABSOLUTE = {"in src", "in src as src, without it in the tests", "src/a and src/b"}
"""A relative import there leads to ``src``, which has to be a package for the tests too."""
CASES = [
    (name, is_relative, has_packages)
    for name in LAYOUTS
    for is_relative in ([False] if name in ONLY_ABSOLUTE else [False, True])
    for has_packages in (True, False)
]


def names_in(layout: Layout, prefix: str, *, relative_to: str | None = None) -> dict[str, str]:
    """Return how code names the modules: absolute with a prefix, or relative to the directory that it is in."""
    found = {}
    for name in ("models", "crud", "service", "package"):
        inside = layout.services.removeprefix("src").removeprefix("/").replace("/", ".")
        module = inside if name == "package" else f"{inside}.{name}".removeprefix(".")
        if relative_to is None:
            found[name] = f"{prefix}{module}".removesuffix(".")
        elif relative_to == layout.services:
            found[name] = "." if name == "package" else f".{name}"
        else:
            found[name] = f"..{module}"
    return found


def files_of(layout: Layout, *, is_relative: bool, has_packages: bool) -> dict[str, str]:
    """Return the files of a project with a layout, those of the packages included."""
    files = {}
    for name, source in SOURCES.items():
        directory = layout.routes if name == "routes" else layout.services
        text = source.format(**names_in(layout, layout.prefix, relative_to=directory if is_relative else None))
        files[f"{directory}/{name}.py"] = text.replace("from  import", "import")
    prefix = layout.prefix if layout.prefix_in_tests is None else layout.prefix_in_tests
    files["tests/test_service.py"] = TEST.format(**names_in(layout, prefix)).replace("from  import", "import")
    directories = {parent for name in files for parent in Path(name).parents if parent != Path()}
    if "src" not in {prefix.removesuffix("."), layout.prefix.removesuffix("."), layout.services}:
        directories.discard(Path("src"))
    return files | {f"{one}/__init__.py": "" for one in directories if has_packages}


def lines_of(source: str) -> list[str]:
    """Return the lines of a source without its imports, which differ between the layouts."""
    return [line for line in source.splitlines() if line and not re.match("from |import ", line)]


@pytest.mark.parametrize(("layout", "is_relative", "has_packages"), CASES)
def test_the_place_of_the_code_changes_nothing(
    tmp_path: Path, layout: str, *, is_relative: bool, has_packages: bool
) -> None:
    """Each call is awaited wherever the code is, however it is imported, and a second run changes nothing."""
    for name, text in files_of(LAYOUTS[layout], is_relative=is_relative, has_packages=has_packages).items():
        write(tmp_path / name, text)
    result = convert(tmp_path, Config(tmp_path), Manifest.load())
    assert (result.entries, result.unmatched) == ([], ())
    for path, source in result.sources.items():
        write(path, source)
    found = {path.stem: lines_of(path.read_text()) for path in tmp_path.rglob("*.py") if path.name != "__init__.py"}
    assert found == CONVERTED
    again = convert(tmp_path, Config(tmp_path), Manifest.load())
    assert (again.sources, again.entries) == ({}, [])


@pytest.mark.parametrize("target", ["project/python", "elsewhere"])
def test_a_link_for_src(tmp_path: Path, target: str) -> None:
    """The modules in the directory that it leads to have the names of those in ``src``."""
    root = tmp_path / "project"
    for name, text in files_of(LAYOUTS["src/app"], is_relative=False, has_packages=True).items():
        write((tmp_path / target if name.startswith("src/") else root) / name.removeprefix("src/"), text)
    (root / "src").symlink_to(tmp_path / target)
    result = convert(root, Config(root), Manifest.load())
    assert (result.entries, result.unmatched) == ([], ())
    changed = {path.stem: lines_of(source) for path, source in result.sources.items()}
    assert changed == {name: lines for name, lines in CONVERTED.items() if name != "models"}


SERVICE = """from sqlalchemy.orm import Session
from {code} import gateway


def count(session: Session) -> int:
    return session.scalar("count")


def send(session: Session) -> int:
    return gateway.client.send(session)
"""
GATEWAY = """from sqlalchemy.orm import Session


class Client:
    def send(self, session: Session) -> int:
        return session.scalar("send")


client = Client()
"""
ROUTER = """from fastapi import APIRouter
from kwik.dependencies import Session
from {code} import service

router = APIRouter()


@router.get("/count")
def show(session: Session) -> int:
    return service.count(session) + service.send(session)
"""
PLUGIN = """import pytest
from {code}.service import count


@pytest.fixture
def counted(session):
    return count(session)


@pytest.fixture
def db(session):
    return session
"""
CALLS = """import {tests}.service
import {tests}.service as renamed
from types import SimpleNamespace
from unittest.mock import patch

from {tests} import service
from {tests}.service import count

pytest_plugins = ["{text}.testing.plugin"]


def fake(session):
    return 3


def twice(session):
    return 2 * service.send(session)


def test_a_lambda(monkeypatch):
    monkeypatch.setattr("{text}.service.count", lambda session: 1)


def test_a_function(monkeypatch):
    monkeypatch.setattr("{text}.service.count", fake)


def test_a_coroutine(monkeypatch, session):
    monkeypatch.setattr("{text}.service.count", twice)
    assert twice(session) == 2


def test_a_namespace(monkeypatch):
    monkeypatch.setattr("{text}.gateway.client", SimpleNamespace(send=fake))


def test_several():
    with patch.multiple("{text}.service", count=None, send=None): ...


def test_calls(session, counted, db):
    db.commit()
    assert {tests}.service.count(session) == renamed.count(session) == service.count(session) == count(session)
"""


@pytest.mark.parametrize(("code", "tests", "text"), [*product(("app", "src.app"), repeat=3)])
def test_code_and_texts_with_the_other_name(tmp_path: Path, code: str, tests: str, text: str) -> None:
    """A project that imports ``src/app`` as ``app`` and as ``src.app`` has one module, and what names it is found."""
    files = {"service": SERVICE, "gateway": GATEWAY, "routes": ROUTER, "testing/plugin": PLUGIN}
    for name, source in files.items():
        write(tmp_path / "src/app" / f"{name}.py", source.format(code=code))
    test = write(tmp_path / "tests/test_calls.py", CALLS.format(tests=tests, text=text))
    result = convert(tmp_path, Config(tmp_path), Manifest.load())
    assert [(entry.code, entry.path.stem) for entry in result.entries] == [
        *[("CV011", "plugin")] * 2,
        *[("CV051", "test_calls")] * 2,
        *[("CV050", "test_calls")] * 2,
    ]
    assert "async def twice(session):\n    return 2 * (await service.send(session))\n" in result.sources[test]
    plugin = result.sources[tmp_path / "src/app/testing/plugin.py"]
    assert "async def counted(session):\n    return await count(session)\n" in plugin
    assert result.sources[test].endswith(
        "async def test_calls(session, counted, db):\n    await db.commit()\n"
        f"    assert (await {tests}.service.count(session)) == (await renamed.count(session)) == "
        "(await service.count(session)) == (await count(session))\n"
    )


HANDLERS = """from kwik.crud import crud_users
from sqlalchemy.orm import Session


class Store:
    def __init__(self, session):
        self.session = session

    def save(self):
        self.session.commit()


def handle(session):
    session.commit()


def kept(session: Session):
    session.commit()


def main(context=None):
    crud_users.get(entity_id=1, context=context)
"""
SETTINGS = """[project.scripts]
run = "{name}.handlers:main"

[tool.kwik-migrate]
async_roots = ["{name}.handlers:handle"]
keep_sync = ["{name}.handlers:kept"]
stores = ["{name}.handlers.Store"]
runner = "{name}.jobs:runner"
"""


@pytest.mark.parametrize("code", ["app", "src.app"])
def test_a_setting_takes_either_name(tmp_path: Path, code: str) -> None:
    """The settings and the scripts of a project may name a module as its imports do, or in the other form."""
    results = []
    for name in ("app", "src.app"):
        root = tmp_path / name
        write(root / "src/app/handlers.py", HANDLERS)
        write(root / "src/app/jobs.py", f"from {code}.handlers import handle\nrunner = object()\n")
        write(root / "pyproject.toml", SETTINGS.format(name=name))
        done = convert_project(root, Config.load(root))
        assert done.unmatched == ()
        found = [(entry.code, entry.line, entry.message, entry.fix) for entry in done.report.entries]
        assert "name a plain function there" in str(found)  # what `pyproject.toml` calls
        results.append((found, sorted(done.files.converted.values())))
        assert convert_project(root, Config(root, keep_sync=(name,))).unmatched == ()
    assert results[0] == results[1]


def test_a_library_with_the_name_of_a_module_in_src(tmp_path: Path) -> None:
    """In a project that imports ``src.redis``, ``redis`` is the library, and what blocks in it is reported."""
    imports = "import redis\nfrom fastapi import APIRouter\nfrom redis import Redis\nfrom src.redis import client\n"
    route = "router = APIRouter()\n@router.get('/x')\nasync def read():\n    client\n    Redis().get('x')\n"
    write(tmp_path / "src/redis.py", "from redis import Redis\nclient = Redis()\n")
    write(tmp_path / "src/routes.py", f"{imports}{route}    redis.Redis().get('y')\n")
    result = convert(tmp_path, Config(tmp_path), Manifest.load())
    assert [(entry.code, entry.path.stem) for entry in result.entries] == [("CV070", "routes")] * 2


def told_of(tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]) -> list[str]:
    """Return what the command says of a project before its numbers."""
    for name, text in {"pyproject.toml": "", **files}.items():
        write(tmp_path / name, text)
    assert cli.main(["convert", str(tmp_path), "--dry-run"]) == 0
    return capsys.readouterr().err.partition("functions_converted=")[0].splitlines()


STOCK = "def count(session): ...\n"
ELSEWHERE = [
    # A directory above the one that the imports start from.
    ({"backend/app/a.py": "from app.stock import count\n", "backend/app/stock.py": STOCK}, "app.stock", "backend"),
    ({"backend/app/a.py": "from app import stock\n", "backend/app/stock.py": STOCK}, "app.stock", "backend"),
    ({"backend/app/a.py": "import app.stock\n", "backend/app/stock.py": STOCK}, "app.stock", "backend"),
    ({"backend/a.py": "from stock import count\n", "backend/stock.py": STOCK}, "stock", "backend"),
    ({"backend/a.py": "def f():\n    from stock import count\n", "backend/stock.py": STOCK}, "stock", "backend"),
    # One with a ``src`` of its own, imported in both ways, and one below ``src``.
    ({"api/src/app/a.py": "from app.stock import count\n", "api/src/app/stock.py": STOCK}, "app.stock", "api"),
    ({"api/src/app/a.py": "from src.app.stock import count\n", "api/src/app/stock.py": STOCK}, "src.app.stock", "api"),
    ({"src/api/app/a.py": "from app.stock import count\n", "src/api/app/stock.py": STOCK}, "app.stock", "src/api"),
]


@pytest.mark.parametrize(("files", "path", "directory"), ELSEWHERE)
def test_a_root_above_the_one_of_the_imports_is_told(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], path: str, directory: str
) -> None:
    """Nothing follows these imports, so one line for each directory names it, with the first of them."""
    [told] = told_of(tmp_path, capsys, files | {f"{directory}/zoo/b.py": "import zoo.c\n", f"{directory}/zoo/c.py": ""})
    [stock] = (name for name, text in files.items() if text == STOCK)
    module = stock.removeprefix("src/").removesuffix(".py").replace("/", ".")
    assert told.startswith(f"kwik-migrate: `{path}` is imported from `{directory}`, and is `{module}` for the tool")
    assert f"give the directory `{directory}` as ROOT" in told


@pytest.mark.parametrize(
    "files",
    [
        # A library, beside a module of its name.
        {
            "app/a.py": "from redis import Redis\nfrom app.redis import client\n",
            "app/redis.py": "from redis import Redis\n",
        },
        {"app/a.py": "import redis\nimport redis.asyncio\n", "app/redis.py": "client = 1\n"},
        {"app/a.py": "from celery.schedules import crontab\n", "app/celery/schedules.py": "DAILY = 1\n"},
        {"app/a.py": "from logging import config\n", "app/logging/config.py": ""},
        # What pytest finds, or a test of another directory.
        {"app/a.py": "", "tests/base.py": STOCK, "tests/test_a.py": "from base import count\n"},
        {"app/a.py": "", "tests/base.py": STOCK, "tests/api/test_a.py": "from base import count\n"},
        {"app/a.py": "from app.missing import x\nfrom vendor import app\n"},
    ],
)
def test_other_imports_that_lead_nowhere_are_not_told(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str]
) -> None:
    """Nothing shows that they are of the project."""
    assert told_of(tmp_path, capsys, files) == []
