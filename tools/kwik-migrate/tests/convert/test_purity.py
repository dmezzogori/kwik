"""Tests for the dependencies that only compute."""

from pathlib import Path

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.purity import is_pure

from .conftest import build, project
from .snippets import convert_files

HEADER = (
    "import time\nfrom datetime import timedelta\nfrom functools import partial\nfrom typing import Annotated\n"
    "import requests\nfrom fastapi import Depends, FastAPI, HTTPException\nfrom kwik.crud import crud_users\n"
    "from kwik.security import get_password_hash\nfrom vendor import LOCK, deco, other\n"
    "class A:\n    def __init__(self, x):\n        self.x = x\n    @property\n    def y(self):\n        return self.x\n"
    "    @property\n    def slow(self):\n        return open(self.x)\n    def z(self):\n        return self.y\n"
    "class Slow:\n    def __init__(self):\n        time.sleep(1)\n"
    "def helper(x):\n    return x\ndef blocks(x):\n    return requests.get(x)\n"
    "def twice(x):\n    return helper(helper(x))\ndef again(x):\n    return again(x - 1) if x else twice(x)\n"
)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("return x + 1", True),
        ("return {'x': int(x), 'y': [*range(len(x))]}", True),
        ("if not x:\n        raise HTTPException(404)\n    raise ValueError(x)", True),
        ("return timedelta(seconds=x)", True),
        ("return x.strip().split(',')", False),  # nothing says what ``x`` is
        ("return twice(x)", True),
        ("return again(x)", True),
        ("return A(x).z()", True),
        ("return A(x).y", True),
        ("return sorted(x, key=helper)", True),
        ("return [helper(y) for y in x]", True),
        ("return (lambda y: helper(y))(x)", False),
        ("yield x", True),
        ("return blocks(x)", False),
        ("return [blocks(y) for y in x]", False),
        ("return sorted(x, key=blocks)", False),
        ("return partial(blocks, x)", False),
        ("return A(x).slow", False),
        ("return Slow()", False),
        ("return open(x)", False),
        ("print(x)", False),
        ("time.sleep(x)", False),
        ("return get_password_hash(x)", False),
        ("return crud_users.sort(x)", False),
        ("return other(x)", False),
        ("return x.other()", False),
        ("with LOCK:\n        return x", False),
    ],
)
def test_what_is_pure(tmp_path: Path, body: str, expected: bool) -> None:  # noqa: FBT001
    """Everything that a function runs has to be known, and to compute only."""
    symbols = project(tmp_path, {"src/app/m.py": f"{HEADER}def f(x):\n    {body}\n"})
    assert is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path)) is expected


def test_the_methods_of_plain_types(tmp_path: Path) -> None:
    """An annotation says what they are."""
    symbols = project(tmp_path, {"src/app/m.py": "def f(x: str, y: dict[str, int]):\n    return y.get(x.strip())\n"})
    assert is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path))


def test_the_functions_that_block_by_the_setting(tmp_path: Path) -> None:
    """The project may name its own, or one that is pure for the others."""
    write = {"src/app/m.py": f"{HEADER}def f(x):\n    return twice(x)\ndef g(x):\n    return sorted(x)\n"}
    setting = '[tool.kwik-migrate]\nblocking_modules = ["app.m.helper", "builtins.sorted"]\n'
    symbols = project(tmp_path, write | {"pyproject.toml": setting})
    config = Config.load(tmp_path)
    assert not any(
        is_pure(symbols.functions[f"app.m.{name}"], symbols, symbols.manifest, config) for name in ("f", "g")
    )


def test_a_function_with_several_definitions(tmp_path: Path) -> None:
    """Which of them runs is not known."""
    symbols = build_with(tmp_path, "def f(x):\n    return x\ndef f(x):\n    return 1\n")
    assert not is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path))


def build_with(tmp_path: Path, source: str):  # noqa: ANN201
    """Return the symbols of a project with one module."""
    project(tmp_path, {"src/app/m.py": source})
    return build(tmp_path)


PAGE = "def page(x: int = 0):\n    return x\n"
USED = "app = FastAPI()\n@app.get('/')\ndef route(x=Depends(page)): ...\n"


@pytest.mark.parametrize(
    ("source", "is_converted"),
    [
        (PAGE + USED, True),
        (f"{PAGE}Page = Annotated[int, Depends(page)]\n", True),
        (f"{PAGE}def g(x: 'Annotated[int, Depends(page)]'): ...\n", True),
        (f"{PAGE}{USED}def g(x=Depends(page, use_cache=False), y=Depends(dependency=page)): ...\n", True),
        # it is called, passed on, given another name, replaced or named in a test
        (f"{PAGE}{USED}def g():\n    return page(1)\n", False),
        (f"{PAGE}{USED}def g():\n    return [page for page in ()], page(1)\n", False),
        (f"{PAGE}{USED}def g():\n    return partial(page, 1)\n", False),
        (f"{PAGE}{USED}PAGES = [page]\n", False),
        (f"{PAGE}{USED}other_page = page\n", False),
        (f"{PAGE}{USED}app.dependency_overrides[page] = lambda: 1\n", False),
        (f"{PAGE}app = FastAPI()\napp.dependency_overrides[other] = page\n", False),
        (f"{PAGE}{USED}deco('app.m.page')\n", False),
        # a decorator or a class may do more with it
        (f"@deco\n{PAGE}{USED}", False),
        ("class B:\n    def page(self):\n        return 1\ndef g(x=Depends(B().page)): ...\n", False),
        ("class B:\n    def __call__(self):\n        return 1\ndef g(x=Depends(B())): ...\n", False),
        ("def make():\n    def page():\n        return 1\n    return page\ndef g(x=Depends(make())): ...\n", False),
        # it is a route as well, or not a dependency
        (f"app = FastAPI()\n@app.get('/x')\n{PAGE}@app.get('/')\ndef route(x=Depends(page)): ...\n", False),
        (PAGE, False),
        (f"{PAGE}{PAGE}{USED}", False),
        # it delegates, or a sync caller gives it a session
        (f"def page():\n    yield from (1, 2)\n{USED}", False),
    ],
)
def test_which_dependencies_are_converted(tmp_path: Path, source: str, is_converted: bool) -> None:  # noqa: FBT001
    """A pure one is when nothing but ``Depends`` uses it: whatever else does would get a coroutine."""
    done = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    assert done.files["src/app/m.py"] == (HEADER + source).replace(PAGE, f"async {PAGE}" if is_converted else PAGE)
    assert done.codes.count("CV001") == is_converted
    for entry in done.entries if is_converted else ():
        assert (entry.severity, "`app.m.page` only computes" in entry.message) == ("info", True)
        assert entry.line == f"{HEADER}{source}".splitlines().index("def page(x: int = 0):") + 1


@pytest.mark.parametrize(
    "files",
    [
        {"src/app/other.py": "from app.m import page\nprint(page(1))\n"},
        {"tests/test_m.py": "from app import m\ndef test_page():\n    assert m.page(1) == 1\n"},
        {
            "tests/test_m.py": (
                "from app.m import app, page\ndef test_x():\n    app.dependency_overrides[page] = lambda: 1\n"
            )
        },
        {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.m:page"]\n'},
        {"pyproject.toml": '[tool.kwik-migrate]\nblocking_modules = ["app.m.page"]\n'},
        {"pyproject.toml": '[project.scripts]\npage = "app.m:page"\n'},
    ],
)
def test_a_dependency_that_others_use(tmp_path: Path, files: dict[str, str]) -> None:
    """Other modules, tests, scripts and the settings count."""
    done = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{PAGE}{USED}"} | files)
    assert ("\ndef page(" in done.files["src/app/m.py"], "CV001" in done.codes) == (True, False)


def test_a_dependency_of_another_module(tmp_path: Path) -> None:
    """The import of a function is no use of it."""
    files = {
        "src/app/m.py": PAGE,
        "src/app/api.py": f"from fastapi import Depends, FastAPI\nfrom app.m import page\n{USED}",
    }
    done = convert_files(tmp_path, files | {"pyproject.toml": ""})
    assert (done.files["src/app/m.py"], done.codes) == (f"async {PAGE}", ["CV001"])
    assert done.files["src/app/api.py"] == files["src/app/api.py"]


def test_a_pure_generator(tmp_path: Path) -> None:
    """It becomes an async one, with its annotation."""
    source = (
        "from collections.abc import Iterator\nfrom fastapi import Depends\n"
        "def page() -> Iterator[int]:\n    yield 1\ndef g(x=Depends(page)): ...\n"
    )
    done = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    assert done.files["src/app/m.py"] == (
        "from collections.abc import AsyncIterator\nfrom fastapi import Depends\n"
        "async def page() -> AsyncIterator[int]:\n    yield 1\ndef g(x=Depends(page)): ...\n"
    )
