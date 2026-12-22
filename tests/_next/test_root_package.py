"""The root package imports the test tools only when they are used."""

from __future__ import annotations

import subprocess
import sys

import pytest

import kwik._next


def test_testing_is_imported_on_first_use() -> None:
    """`import kwik` leaves `kwik.testing` and the packages it needs alone, and the attribute imports it."""
    script = (
        "import sys, kwik._next as kwik; name = f'{kwik.__name__}.testing'; "
        "print(name in sys.modules, kwik.testing is sys.modules[name])"
    )

    result = subprocess.run(  # noqa: S603 - the interpreter and the script are this test's own
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert result.stdout.split() == ["False", "True"]


def test_other_missing_attributes_are_errors() -> None:
    """The root package has no other attribute that it makes up."""
    with pytest.raises(AttributeError, match=r"^module 'kwik\S*' has no attribute 'tasting'$"):
        _ = kwik._next.tasting  # type: ignore[attr-defined]
