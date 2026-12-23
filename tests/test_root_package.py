"""The root package imports the test tools only when they are used, and works without the packages that they need."""

from __future__ import annotations

import re
import subprocess
import sys
from importlib.metadata import requires

import pytest
from packaging.requirements import Requirement

import kwik

# What the extra `testing` installs: the names of the projects, and those of their modules.
TESTING_PACKAGES = {
    "httpx2": "httpx2",
    "pytest": "pytest",
    "pytest-asyncio": "pytest_asyncio",
    "testcontainers": "testcontainers",
}
# Python refuses to import a module that is None in `sys.modules`, with the error for one that is not installed.
WITHOUT = "import sys; sys.modules.update(dict.fromkeys({modules!r}))\n"
# `walk_packages` passes over a package that cannot be imported, which `kwik.testing` is here.
IMPORT_ALL = """
import importlib, pkgutil
from kwik import *
import kwik
for info in pkgutil.walk_packages(kwik.__path__, "kwik."):
    if not info.name.startswith("kwik.testing"):
        importlib.import_module(info.name)
Kwik(settings=kwik.settings.BaseKwikSettings(), api_router=api_router)
"""


def run_python(script: str) -> subprocess.CompletedProcess[str]:
    """Run the script in a new interpreter."""
    return subprocess.run(  # noqa: S603 - the interpreter and the script are this module's own
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )


def test_testing_is_imported_on_first_use() -> None:
    """`import kwik` leaves `kwik.testing` and the packages it needs alone, and the attribute imports it."""
    result = run_python(
        "import sys, kwik; print('kwik.testing' in sys.modules, kwik.testing is sys.modules['kwik.testing'])"
    )

    assert result.stdout.split() == ["False", "True"], result.stderr


def test_other_missing_attributes_are_errors() -> None:
    """The root package has no other attribute that it makes up."""
    with pytest.raises(AttributeError, match=r"^module 'kwik' has no attribute 'tasting'$"):
        _ = kwik.tasting  # type: ignore[attr-defined]


def test_the_packages_for_tests_are_an_extra() -> None:
    """An installation of kwik alone asks for none of the packages that only `kwik.testing` imports."""
    requirements = [Requirement(line) for line in requires("kwik") or []]
    always = {found.name for found in requirements if found.marker is None or found.marker.evaluate({"extra": ""})}
    extra = {found.name for found in requirements if found.marker and found.marker.evaluate({"extra": "testing"})}

    assert always
    assert always.isdisjoint(TESTING_PACKAGES)
    assert extra - always == set(TESTING_PACKAGES)


def test_kwik_works_without_the_packages_for_tests() -> None:
    """Every module outside of `kwik.testing` can be imported without them, and an application can be made."""
    result = run_python(WITHOUT.format(modules=list(TESTING_PACKAGES.values())) + IMPORT_ALL)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "statement", ["import kwik.testing", "import kwik.testing.fixtures", "from kwik import testing"]
)
@pytest.mark.parametrize("module", TESTING_PACKAGES.values())
def test_testing_without_one_of_its_packages_names_the_extra(module: str, statement: str) -> None:
    """Whichever package is missing, the error says what to install."""
    result = run_python(WITHOUT.format(modules=[module]) + statement)

    last_line = result.stderr.splitlines()[-1]
    assert re.match(rf"^ImportError: .*'{module}'.*: pip install \"kwik\[testing\]\"$", last_line), result.stderr
