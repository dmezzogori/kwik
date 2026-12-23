"""
Tests of what someone reads who imports a name that kwik 2.0 removed.

The names come from the API table (`kwik_2_0.toml`, shipped with `kwik-migrate`), so a row that is added there needs the
error too.
"""

from __future__ import annotations

import re
import tomllib
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import pytest

from tests.testing.inner_run import INI, LIMIT_SECONDS

if TYPE_CHECKING:
    from pytest import Pytester  # noqa: PT013

ROOT = Path(__file__).resolve().parents[1]
TOOL_ROOT = ROOT / "tools" / "kwik-migrate"
TABLE_PATH = TOOL_ROOT / "src" / "kwik_migrate" / "data" / "kwik_2_0.toml"
HANDBOOK = ROOT / "docs" / "handbook"

if not TOOL_ROOT.is_dir():
    pytest.skip("kwik-migrate is not part of this source distribution", allow_module_level=True)

GUIDE = "https://davide.mezzogori.com/kwik/migration-2.0/#removed-names"
FIXTURES_MODULE = "kwik.testing.fixtures"
# The 1.x module of the test client, which has no names in 2.0, and those of its fixtures, which are in the package.
WORKER_CLIENT_MODULE = f"{FIXTURES_MODULE}.worker_client"
WORKER_CLIENT_FIXTURES = ("auth_store", "client", "kwik_allowed_thread_prefixes", "kwik_app")
# Names that Python, pytest, `inspect` and `mock` ask of modules, and one with a typo.
NAMES_NO_MODULE_HAS = ("__path__", "__wrapped__", "__all__", "pytest_plugins", "pytestmark", "_sort_querry")

SYMBOLS: list[dict[str, Any]] = tomllib.loads(TABLE_PATH.read_text("utf-8"))["symbol"]
# The replacement of each removed name, by every path that 1.x had for it. A method is an attribute of its class: no
# import names it.
REMOVED = {
    path: symbol["replacement"]
    for symbol in SYMBOLS
    if symbol["fate"] == "removed" and symbol["kind"] != "method"
    for path in (symbol["name"], *symbol["aliases"])
}
MODULES = sorted({path.rpartition(".")[0] for path in REMOVED})


def expected_text(path: str) -> str:
    """Return the text of the error for a removed path."""
    name = path.rpartition(".")[2]
    replacement = f", use {REMOVED[path]}" if REMOVED[path] else ""
    return f"{name} was removed in kwik 2.0{replacement}; see the migration guide: {GUIDE}"


def slug(heading: str) -> str:
    """Return the anchor that the handbook gives a heading, as the `toc` extension of Markdown makes it."""
    return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", heading).strip().lower())


def test_table_has_removed_names() -> None:
    """The table gives names with and without a replacement, of each module that 2.0 took some from."""
    assert set(map(bool, REMOVED.values())) == {True, False}
    assert {WORKER_CLIENT_MODULE, FIXTURES_MODULE, "kwik.crud.autocrud"} <= set(MODULES)


@pytest.mark.parametrize("name", WORKER_CLIENT_FIXTURES)
def test_fixture_of_the_1_x_module_has_a_removed_row(name: str) -> None:
    """The path in the 1.x module is gone, and its row names the path in the package, which stays."""
    assert REMOVED[f"{WORKER_CLIENT_MODULE}.{name}"] == f"{FIXTURES_MODULE}.{name}"


def test_star_import_from_the_1_x_module_says_where_to_read() -> None:
    """A conftest that takes its fixtures by `import *` gets the error, and not a module without names."""
    with pytest.raises(ImportError, match=rf" was removed in kwik 2\.0, use {FIXTURES_MODULE}\.\w+; see .*{GUIDE}$"):
        exec(f"from {WORKER_CLIENT_MODULE} import *", {})  # noqa: S102 - the statement that a conftest has


@pytest.mark.parametrize("path", sorted(REMOVED))
def test_import_of_a_removed_name_says_where_to_read(path: str) -> None:
    """`from module import name` names the replacement, when there is one, and the migration guide."""
    module, _, name = path.rpartition(".")

    with pytest.raises(ImportError) as raised:
        exec(f"from {module} import {name}", {})  # noqa: S102 - the statement that an application has

    assert str(raised.value) == expected_text(path)


@pytest.mark.parametrize("path", sorted(REMOVED))
def test_attribute_of_a_removed_name_says_where_to_read(path: str) -> None:
    """`module.name` gives the same error, and so does `hasattr`, which does not return False."""
    module_name, _, name = path.rpartition(".")
    module = import_module(module_name)

    for read in (getattr, hasattr):
        with pytest.raises(ImportError) as raised:
            read(module, name)
        assert str(raised.value) == expected_text(path)


def test_every_public_fixture_is_named_by_the_1_x_module() -> None:
    """Whatever the package makes public, asked of the 1.x module, is said to be in the package."""
    package = import_module(FIXTURES_MODULE)
    module = import_module(WORKER_CLIENT_MODULE)

    for name in package.__all__:
        with pytest.raises(ImportError, match=rf"^{name} was removed in kwik 2\.0, use {FIXTURES_MODULE}\.{name}; see"):
            getattr(module, name)


@pytest.mark.parametrize("module_name", MODULES)
def test_other_missing_names_give_the_error_of_python(module_name: str) -> None:
    """A name that was never there is an `AttributeError` with Python's own text, and `hasattr` is False."""
    module = import_module(module_name)
    missing = [name for name in NAMES_NO_MODULE_HAS if name not in vars(module)]
    assert missing

    for name in missing:
        with pytest.raises(AttributeError) as of_python:
            getattr(ModuleType(module_name), name)
        with pytest.raises(AttributeError) as raised:
            getattr(module, name)
        assert str(raised.value) == str(of_python.value)
        assert not hasattr(module, name)


def test_guide_has_the_heading_that_the_error_links_to() -> None:
    """The address in the error is a page of the handbook, and its anchor is the slug of a heading there."""
    site = re.search(r"^site_url: (\S+)$", (HANDBOOK / "mkdocs.yml").read_text("utf-8"), re.MULTILINE)
    assert site is not None
    assert GUIDE.startswith(site[1])

    address = urlsplit(GUIDE.removeprefix(site[1]))
    page = HANDBOOK / "docs" / f"{address.path.rstrip('/')}.md"
    headings = re.findall(r"^#+ (.+)$", page.read_text("utf-8"), re.MULTILINE)
    assert address.fragment in map(slug, headings)


def test_pytest_loads_the_fixtures_as_a_plugin_without_noise(pytester: Pytester) -> None:
    """Pytest asks a plugin for names that it does not have: no error and no warning comes of it."""
    pytester.makeini(INI)
    pytester.makeconftest(f'pytest_plugins = ("{FIXTURES_MODULE}",)\n')
    pytester.makepyfile("def test_x():\n    pass\n")

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-W", "error", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1)
    assert result.stderr.lines == []
